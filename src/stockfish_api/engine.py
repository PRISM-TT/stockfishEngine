import asyncio
import hashlib
from pathlib import Path

import chess.engine

from . import game


class EnginePool:
    def __init__(self, practice):
        self.practice = practice
        self.queue = asyncio.Queue(maxsize=practice.settings.max_active_sessions)
        self.pending = set()
        self.tasks = []
        self.engines = []
        practice.enqueue = self.enqueue
        practice.can_enqueue = lambda: not self.queue.full()

    def enqueue(self, session_id):
        if session_id not in self.pending:
            self.queue.put_nowait(session_id)
            self.pending.add(session_id)

    async def spawn(self):
        _, engine = await asyncio.wait_for(
            chess.engine.popen_uci(self.practice.settings.engine_path),
            self.practice.settings.engine_timeout,
        )
        self.engines.append(engine)
        try:
            binary = Path(self.practice.settings.engine_path)
            hasher = hashlib.sha256()
            with binary.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    hasher.update(chunk)
            identity = {
                "id": engine.id,
                "binary_sha256": hasher.hexdigest(),
                "network": "EvalFile/EvalFileSmall as reported by UCI; bundled defaults identified by binary digest",
                "networks": {
                    k: v.default for k, v in engine.options.items() if k.startswith("EvalFile")
                },
            }
            if self.practice.engine_identity and self.practice.engine_identity != identity:
                raise ValueError("Engine identity changed; restart with a published new profile")
            self.practice.engine_identity = identity
            await asyncio.wait_for(
                engine.configure({"Threads": 1, "Hash": self.practice.settings.hash_mb}),
                self.practice.settings.engine_timeout,
            )
            return engine
        except BaseException:
            engine.close()
            self.engines.remove(engine)
            raise

    async def start(self):
        try:
            for _ in range(self.practice.settings.workers):
                engine = await self.spawn()
                self.tasks.append(asyncio.create_task(self.worker(engine)))
        except BaseException:
            await self.close()
            raise

    async def worker(self, engine):
        previous_session = None
        while True:
            session_id = await self.queue.get()
            try:
                with self.practice.store.transaction() as tx:
                    session = tx.get("session", session_id)
                if session["status"] != "running" or not session["engine_pending"]:
                    continue
                if engine is None:
                    engine = await self.spawn()
                profile = session["opponent"]
                if previous_session != session_id:
                    await engine.configure({"Clear Hash": None})
                await engine.configure(profile["options"])
                previous_session = session_id
                remaining = game.balances(session, self.practice.now())[
                    game.side(game.board_of(session))
                ]
                result = await asyncio.wait_for(
                    engine.play(
                        game.board_of(session),
                        chess.engine.Limit(
                            time=min(profile["search"]["seconds"], max(0.001, remaining * 0.5)),
                            nodes=profile["search"]["nodes"],
                        ),
                        game=session_id,
                    ),
                    self.practice.settings.engine_timeout,
                )
                self.practice.commit_engine(
                    session_id,
                    session["position_version"],
                    result.move.uci() if result.move else None,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self.practice.invalidate(session_id, "engine_failure")
                if engine:
                    engine.close()
                    self.engines.remove(engine)
                engine = None
            finally:
                self.pending.discard(session_id)
                self.queue.task_done()

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for engine in self.engines:
            try:
                await asyncio.wait_for(engine.quit(), timeout=2)
            except Exception:
                engine.close()
        self.engines.clear()
        self.tasks.clear()
