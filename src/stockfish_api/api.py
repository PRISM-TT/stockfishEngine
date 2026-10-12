import asyncio
import contextlib
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import Field, model_validator

from . import game
from .config import Clock, Settings, Strict
from .engine import EnginePool
from .service import Practice
from .store import Store


class TeamInput(Strict):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    team_id: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$"
    )


class Agent(Strict):
    model: str | None = Field(default=None, max_length=200)
    adapter: str | None = Field(default=None, max_length=200)
    harness: str | None = Field(default=None, max_length=200)


class CreateInput(Strict):
    request_id: str = Field(min_length=1, max_length=128)
    colour: Literal["white", "black", "random"] = "random"
    level: int = Field(default=5, ge=1, le=10, strict=True)
    time_control: Clock = Field(default_factory=Clock)
    agent: Agent = Field(default_factory=Agent)


class ActionInput(Strict):
    action_id: str = Field(min_length=1, max_length=128)
    position_version: int = Field(ge=0, strict=True)
    action: Literal["move", "resign", "cancel"] = "move"
    uci: str | None = Field(default=None, max_length=5)

    @model_validator(mode="after")
    def validate_move(self):
        if self.action == "move" and self.uci is None:
            raise ValueError("A move requires uci")
        if self.action != "move" and self.uci is not None:
            raise ValueError("uci is only supported for moves")
        return self


class BodyLimit:
    def __init__(self, app, limit=8192):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.limit:
                return await JSONResponse(
                    {"detail": "Request exceeds 8192 bytes"}, status_code=413
                )(scope, receive, send)
            if not message.get("more_body"):
                break
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def bearer(authorization: Annotated[str | None, Header()] = None):
    if not authorization or not authorization.startswith("Bearer "):
        raise PermissionError("Bearer credential required")
    return authorization[7:]


def create_app(settings=None, operator_token=None, store=None, start_engines=True, monotonic=None):
    settings = settings or Settings.from_env()
    operator_token = operator_token or os.environ.get("STOCKFISH_OPERATOR_TOKEN")
    if not operator_token:
        raise ValueError("Set STOCKFISH_OPERATOR_TOKEN or use stockfish-api serve")
    store = store or Store(settings.database)
    practice = Practice(settings, store, **({"monotonic": monotonic} if monotonic else {}))
    pool = EnginePool(practice)

    async def maintain():
        while True:
            practice.maintain()
            await asyncio.sleep(0.1)

    @asynccontextmanager
    async def lifespan(app):
        store.acquire()
        task = None
        try:
            practice.recover()
            if start_engines:
                await pool.start()
            else:
                practice.enqueue = lambda _: None
                practice.engine_identity = {"id": "test-only"}
            task = asyncio.create_task(maintain())
            app.state.ready = True
            yield
        finally:
            app.state.ready = False
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await pool.close()
            practice.recover("service_shutdown")
            store.release()

    app = FastAPI(title="Triad Tactics Stockfish Practice", version="1.0", lifespan=lifespan)
    app.state.practice, app.state.pool, app.state.ready = practice, pool, False
    app.add_middleware(BodyLimit)

    @app.exception_handler(ValueError)
    async def conflict(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(PermissionError)
    async def forbidden(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(KeyError)
    async def missing(_, exc):
        return JSONResponse({"detail": "Record not found"}, status_code=404)

    async def operator(token: Annotated[str, Depends(bearer)]):
        if not secrets.compare_digest(token, operator_token):
            raise PermissionError("Operator credential required")

    request_buckets = {}

    async def team(token: Annotated[str, Depends(bearer)]):
        team_id = practice.authenticate(token)
        now = time.monotonic()
        tokens, at = request_buckets.get(team_id, (40.0, now))
        tokens = min(40.0, tokens + max(0, now - at) * 20)
        if tokens < 1:
            request_buckets[team_id] = (tokens, now)
            raise HTTPException(429, "Team request rate exceeded", headers={"Retry-After": "1"})
        request_buckets[team_id] = (tokens - 1, now)
        return team_id

    @app.get("/health")
    async def health():
        ready = app.state.ready and (
            not start_engines or any(not e.returncode.done() for e in pool.engines)
        )
        return JSONResponse(
            {
                "status": "ok" if ready else "unavailable",
                "source": "personal",
                "workers": settings.workers,
                "queue_depth": pool.queue.qsize(),
            },
            status_code=200 if ready else 503,
        )

    @app.get("/v1/profiles")
    async def profiles():
        return {
            "default_time_control": Clock().model_dump(),
            "levels": [practice.profile(level, Clock().model_dump()) for level in range(1, 11)],
            "time_control_limits": {"per_side_seconds": [10, 3600], "increment_seconds": [0, 30]},
            "limits": {
                "active_sessions_per_team": 1,
                "active_sessions": settings.max_active_sessions,
                "invalid_attempts": settings.invalid_limit,
                "idle_seconds": settings.idle_seconds,
                "max_plies": settings.max_plies,
                "request_bytes": 8192,
                "requests_per_second_per_team": 20,
                "request_burst": 40,
                "actions_per_session": settings.max_plies * 4,
            },
            "rating_policy": practice.policy(),
        }

    @app.post("/v1/operator/teams", status_code=201, dependencies=[Depends(operator)])
    async def create_team(body: TeamInput):
        return practice.create_team(body.name, body.team_id)

    @app.post("/v1/operator/teams/{team_id}/rotate", dependencies=[Depends(operator)])
    async def rotate(team_id: str):
        return practice.rotate(team_id)

    @app.post("/v1/operator/sessions/{session_id}/invalidate", dependencies=[Depends(operator)])
    async def invalidate(session_id: str):
        with store.transaction() as tx:
            session = tx.get("session", session_id)
            if session["status"] != "running":
                raise ValueError("Only an active attempt can be invalidated")
        practice.invalidate(session_id, "operator_invalidated")
        return {"status": "invalid"}

    @app.post("/v1/sessions", status_code=201)
    async def create(body: CreateInput, team_id: Annotated[str, Depends(team)]):
        return practice.create(team_id, body)

    @app.get("/v1/sessions/{session_id}")
    async def read(session_id: str, team_id: Annotated[str, Depends(team)]):
        return practice.read(team_id, session_id)

    @app.post("/v1/sessions/{session_id}/actions")
    async def action(session_id: str, body: ActionInput, team_id: Annotated[str, Depends(team)]):
        return practice.action(team_id, session_id, body)

    @app.get("/v1/sessions/{session_id}/pgn")
    async def pgn(session_id: str, team_id: Annotated[str, Depends(team)]):
        practice.read(team_id, session_id)
        with store.transaction() as tx:
            session = practice.owned(tx, team_id, session_id)
        return PlainTextResponse(game.pgn(session), media_type="application/x-chess-pgn")

    @app.get("/v1/teams/me/history")
    async def history(
        team_id: Annotated[str, Depends(team)],
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ):
        practice.maintain()
        return practice.history(team_id, limit, offset)

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app
