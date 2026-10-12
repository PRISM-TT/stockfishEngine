import secrets
import time

from . import game
from .store import fingerprint, token_hash


def uid(prefix):
    return prefix + "-" + secrets.token_hex(12)


class Practice:
    def __init__(self, settings, store, monotonic=time.monotonic):
        self.settings, self.store, self.now = settings, store, monotonic
        self.engine_identity = None
        self.enqueue = lambda _: None
        self.can_enqueue = lambda: True

    def create_team(self, name, team_id=None):
        token = secrets.token_urlsafe(32)
        team_id = team_id or uid("team")
        with self.store.transaction() as tx:
            if tx.get("team", team_id, False):
                raise ValueError("Team already exists")
            tx.put(
                "team",
                team_id,
                {
                    "id": team_id,
                    "name": name,
                    "token_hash": token_hash(token),
                    "rating": self.settings.initial_rating,
                    "rated_games": 0,
                },
            )
        return {"id": team_id, "name": name, "token": token}

    def rotate(self, team_id):
        token = secrets.token_urlsafe(32)
        with self.store.transaction() as tx:
            team = tx.get("team", team_id)
            team["token_hash"] = token_hash(token)
            tx.put("team", team_id, team)
        return {"token": token}

    def authenticate(self, token):
        hashed = token_hash(token)
        with self.store.transaction() as tx:
            team = next(
                (t for t in tx.all("team") if secrets.compare_digest(t["token_hash"], hashed)), None
            )
        if team is None:
            raise PermissionError("Invalid team credential")
        return team["id"]

    def profile(self, level, clock):
        value = {
            "version": "practice-v1",
            "level": level,
            "skill_level": round((level - 1) * 20 / 9),
            "engine": self.engine_identity,
            "options": {"Threads": 1, "Hash": self.settings.hash_mb, "UCI_LimitStrength": False},
            "search": {
                "seconds": self.settings.search_seconds,
                "nodes": self.settings.search_nodes,
            },
            "time_control": clock,
            "rating_anchor": 600 + 200 * level,
            "rating_calibration": "provisional internal anchor; not measured human/FIDE Elo",
        }
        value["options"]["Skill Level"] = value["skill_level"]
        value["id"] = fingerprint(value)
        return value

    def policy(self):
        return {
            "version": "internal-elo-v1-"
            + fingerprint(
                {
                    "initial": self.settings.initial_rating,
                    "k": self.settings.rating_k,
                    "anchors": "600+200*level",
                }
            )[:12],
            "initial_rating": self.settings.initial_rating,
            "k": self.settings.rating_k,
            "provisional_games": 20,
            "calibration": "provisional internal scale; anchors 600 + 200 * level for all supported clocks",
            "migration": "Existing session profiles and updates are immutable. Changes require a new policy version and an explicit migration.",
            "abandonment": "participant timeout/idle expiration/resignation count as losses; infrastructure failure/restart and pre-move cancellation are unrated",
        }

    def settle(self, tx, session):
        if session["status"] == "ended" and session.get("rating_update") is None:
            team = tx.get("team", session["team_id"])
            old, anchor = team["rating"], session["opponent"]["rating_anchor"]
            score = (
                0.5
                if session["result"] == "1/2-1/2"
                else float(session["result"] == ("1-0" if session["colour"] == "white" else "0-1"))
            )
            expected = 1 / (1 + 10 ** ((anchor - old) / 400))
            policy = session["rating_policy"]
            new = old + policy["k"] * (score - expected)
            update = {
                "session_id": session["id"],
                "team_id": team["id"],
                "before": old,
                "after": new,
                "opponent_anchor": anchor,
                "score": score,
                "expected": expected,
                "k": policy["k"],
                "policy_version": policy["version"],
            }
            session["rating_update"] = update
            team.update(rating=new, rated_games=team["rated_games"] + 1)
            tx.put("rating", session["id"], update)
            tx.put("team", team["id"], team)
        tx.put("session", session["id"], session)

    def owned(self, tx, team_id, session_id):
        session = tx.get("session", session_id)
        if session["team_id"] != team_id:
            raise PermissionError("Session belongs to another team")
        return session

    def create(self, team_id, request):
        now = self.now()
        data = request.model_dump()
        identity = team_id + ":" + data["request_id"]
        with self.store.transaction() as tx:
            previous = tx.get("create", identity, False)
            if previous:
                if previous["digest"] != fingerprint(data):
                    raise ValueError("request_id reused with different settings")
                session = self.owned(tx, team_id, previous["session_id"])
                game.tick(session, now, self.settings.idle_seconds)
                self.settle(tx, session)
                return game.observe(session, now)
            active = []
            for existing in tx.active_sessions():
                if existing["status"] == "running":
                    game.tick(existing, now, self.settings.idle_seconds)
                    self.settle(tx, existing)
                    if existing["status"] == "running":
                        active.append(existing)
            if any(s["team_id"] == team_id for s in active):
                raise ValueError("One active session per team")
            if len(active) >= self.settings.max_active_sessions:
                raise ValueError("Session capacity exhausted; retry later with the same request_id")
            colour = (
                secrets.choice(["white", "black"]) if data["colour"] == "random" else data["colour"]
            )
            if colour == "black" and not self.can_enqueue():
                raise ValueError("Engine queue capacity exhausted; retry the same create later")
            clock = data["time_control"]
            session = {
                "id": uid("session"),
                "team_id": team_id,
                "source": "personal",
                "colour": colour,
                "initial_fen": game.chess.STARTING_FEN,
                "moves": [],
                "move_log": [],
                "position_version": 0,
                "status": "running",
                "result": None,
                "reason": None,
                "clock": clock,
                "time_control": clock,
                "remaining": {"white": clock["white"], "black": clock["black"]},
                "anchor": now,
                "last_action": now,
                "invalid_attempts": 0,
                "actions": {},
                "engine_pending": colour == "black",
                "agent": data["agent"],
                "created_at": time.time(),
                "opponent": self.profile(data["level"], clock),
                "rating_policy": self.policy(),
                "rating_update": None,
            }
            tx.put("session", session["id"], session)
            tx.put("create", identity, {"digest": fingerprint(data), "session_id": session["id"]})
        if session["engine_pending"]:
            self.enqueue(session["id"])
        return game.observe(session, now)

    def read(self, team_id, session_id):
        now = self.now()
        with self.store.transaction() as tx:
            session = self.owned(tx, team_id, session_id)
            game.tick(session, now, self.settings.idle_seconds)
            self.settle(tx, session)
        return game.observe(session, now)

    def action(self, team_id, session_id, request):
        now = self.now()
        data = request.model_dump()
        with self.store.transaction() as tx:
            session = self.owned(tx, team_id, session_id)
            previous = session["actions"].get(data["action_id"])
            if previous:
                if previous["digest"] != fingerprint(data):
                    raise ValueError("action_id reused with different contents")
                game.tick(session, now, self.settings.idle_seconds)
                self.settle(tx, session)
                return {**previous["response"], "session": game.observe(session, now)}
            if len(session["actions"]) >= self.settings.max_plies * 4 and data["action"] == "move":
                raise ValueError("Session action budget exhausted; resign or wait for expiration")
            if (
                data["action"] == "move"
                and session["status"] == "running"
                and not self.can_enqueue()
            ):
                raise ValueError("Engine queue capacity exhausted; retry the same action later")
            game.tick(session, now, self.settings.idle_seconds)
            accepted, reason = False, "session_closed"
            if session["status"] == "running":
                if data["position_version"] != session["position_version"]:
                    reason = "stale_position"
                elif data["action"] == "cancel":
                    if session["moves"]:
                        reason = "play_started; use resign"
                    else:
                        game.end(session, None, "pre_move_cancellation", now, "cancelled")
                        accepted, reason = True, "cancelled"
                elif data["action"] == "resign":
                    game.end(
                        session,
                        "0-1" if session["colour"] == "white" else "1-0",
                        "resignation",
                        now,
                    )
                    accepted, reason = True, "resignation"
                elif game.side(game.board_of(session)) != session["colour"]:
                    reason = "not_your_turn"
                else:
                    try:
                        game.push(session, data["uci"], now, "participant", self.settings.max_plies)
                    except (ValueError, TypeError, AttributeError):
                        reason = "illegal_move"
                        session["invalid_attempts"] += 1
                        if session["invalid_attempts"] >= self.settings.invalid_limit:
                            game.end(
                                session,
                                "0-1" if session["colour"] == "white" else "1-0",
                                "invalid_attempt_limit",
                                now,
                            )
                    else:
                        accepted, reason = True, "legal_move"
                        session["last_action"] = now
                        session["engine_pending"] = session["status"] == "running"
            self.settle(tx, session)
            response = {
                "accepted": accepted,
                "reason": reason,
                "action_id": data["action_id"],
                "position_version": session["position_version"],
            }
            session["actions"][data["action_id"]] = {
                "digest": fingerprint(data),
                "response": response,
            }
            tx.put("session", session_id, session)
        if session["engine_pending"]:
            self.enqueue(session_id)
        return {**response, "session": game.observe(session, now)}

    def commit_engine(self, session_id, version, uci):
        now = self.now()
        with self.store.transaction() as tx:
            session = tx.get("session", session_id)
            if session["status"] != "running" or session["position_version"] != version:
                return
            game.tick(session, now, self.settings.idle_seconds)
            if session["status"] == "running":
                try:
                    game.push(session, uci, now, "stockfish", self.settings.max_plies)
                except (ValueError, TypeError, AttributeError):
                    game.end(session, None, "illegal_engine_move", now, "invalid")
                session["engine_pending"] = False
                session["last_action"] = now
            self.settle(tx, session)

    def invalidate(self, session_id, reason):
        with self.store.transaction() as tx:
            session = tx.get("session", session_id)
            if session["status"] == "running":
                game.end(session, None, reason, self.now(), "invalid")
                self.settle(tx, session)

    def recover(self, reason="service_restart"):
        with self.store.transaction() as tx:
            for session in tx.active_sessions():
                if session["status"] == "running":
                    game.end(session, None, reason, session["anchor"], "invalid")
                    self.settle(tx, session)

    def maintain(self):
        with self.store.transaction() as tx:
            for session in tx.active_sessions():
                if session["status"] == "running":
                    game.tick(session, self.now(), self.settings.idle_seconds)
                    self.settle(tx, session)

    def history(self, team_id, limit=50, offset=0):
        with self.store.transaction() as tx:
            team = tx.get("team", team_id)
            total, sessions = tx.history(team_id, limit, offset)
        return {
            "team_id": team_id,
            "rating": team["rating"],
            "rated_games": team["rated_games"],
            "provisional": team["rated_games"] < 20,
            "source": "personal",
            "total": total,
            "sessions": [game.observe(s, self.now()) for s in sessions],
            "rating_policy": self.policy(),
        }
