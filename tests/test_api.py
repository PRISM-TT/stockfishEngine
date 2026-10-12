import time

import pytest
from fastapi.testclient import TestClient

from stockfish_api.api import create_app
from stockfish_api.config import Settings
from stockfish_api.store import Store


@pytest.fixture
def fixture():
    now = [100.0]
    store = Store(":memory:")
    app = create_app(Settings(database=":memory:"), "operator", store, False, lambda: now[0])
    with TestClient(app) as client:
        team = client.post(
            "/v1/operator/teams",
            json={"name": "test"},
            headers={"Authorization": "Bearer operator"},
        ).json()
        client.headers["Authorization"] = "Bearer " + team["token"]
        yield client, app.state.practice, now, team
    store.close()


def create(client, **settings):
    response = client.post(
        "/v1/sessions", json={"request_id": "create", "colour": "white", **settings}
    )
    assert response.status_code == 201, response.text
    return response.json()


def action(client, session, uci=None, **settings):
    data = {"action_id": "move", "position_version": session["position_version"], **settings}
    if uci:
        data["uci"] = uci
    return client.post(f"/v1/sessions/{session['id']}/actions", json=data)


def test_defaults_and_create_idempotency(fixture):
    client, _, _, _ = fixture
    first = create(client)
    assert first["clock"] == {"white": 600, "black": 600}
    assert first["time_control"]["increment"] == 0
    assert create(client)["id"] == first["id"]
    assert (
        client.post("/v1/sessions", json={"request_id": "create", "colour": "black"}).status_code
        == 409
    )
    assert client.post("/v1/sessions", json={"request_id": "different"}).status_code == 409


@pytest.mark.parametrize("level", [0, 11, True, 2.5])
def test_level_validation(fixture, level):
    client, *_ = fixture
    assert client.post("/v1/sessions", json={"request_id": "a", "level": level}).status_code == 422


def test_colour_clock_profile(fixture):
    client, *_ = fixture
    session = create(
        client, colour="random", level=10, time_control={"white": 300, "black": 420, "increment": 2}
    )
    assert session["colour"] in ("white", "black")
    assert session["opponent"]["skill_level"] == 20
    assert session["time_control"] == {"white": 300, "black": 420, "increment": 2}
    profiles = client.get("/v1/profiles").json()
    assert len(profiles["levels"]) == 10
    assert profiles["levels"][0]["skill_level"] == 0


def test_move_retry_increment_and_stale_action(fixture):
    client, practice, now, _ = fixture
    session = create(client, time_control={"increment": 2})
    now[0] += 1
    response = action(client, session, "e2e4").json()
    assert response["accepted"]
    assert response["session"]["clock"]["white"] == 601
    practice.commit_engine(session["id"], 1, "e7e5")
    replayed = action(client, session, "e2e4").json()
    assert replayed["accepted"] == response["accepted"]
    assert replayed["position_version"] == response["position_version"]
    assert replayed["session"]["moves"] == ["e2e4", "e7e5"]
    current = client.get(f"/v1/sessions/{session['id']}").json()
    assert current["moves"] == ["e2e4", "e7e5"]
    assert action(client, session, "d2d4").status_code == 409
    rejected = action(client, session, "e2e4", action_id="stale").json()
    assert rejected["reason"] == "stale_position"
    assert rejected["session"]["invalid_attempts"] == 0


def test_illegal_retry_and_rating_once(fixture):
    client, _, _, _ = fixture
    session = create(client)
    first = action(client, session, "e2e5").json()
    assert not first["accepted"]
    assert action(client, session, "e2e5").json() == first
    action(client, session, "e2e5", action_id="second")
    final = action(client, session, "e2e5", action_id="third").json()
    assert final["session"]["reason"] == "invalid_attempt_limit"
    assert final["session"]["rating_update"]["score"] == 0
    for _ in range(3):
        client.get(f"/v1/sessions/{session['id']}")
    history = client.get("/v1/teams/me/history").json()
    assert history["rated_games"] == 1
    assert history["rating"] < 1200
    next_game = create(client, request_id="next", agent={"harness": "new agent"})
    assert next_game["team_id"] == history["team_id"]
    assert client.get("/v1/teams/me/history").json()["rating"] == history["rating"]


def test_timeout_at_deadline(fixture):
    client, _, now, _ = fixture
    session = create(client, time_control={"white": 10})
    now[0] += 10
    response = action(client, session, "e2e4").json()
    assert not response["accepted"]
    assert response["session"]["reason"] == "timeout"
    assert response["session"]["moves"] == []
    assert response["session"]["rating_update"]["score"] == 0


def test_infrastructure_restart_and_private_history(fixture):
    client, practice, _, team = fixture
    session = create(client)
    practice.recover()
    observed = client.get(f"/v1/sessions/{session['id']}").json()
    assert observed["status"] == "invalid"
    assert observed["rating_update"] is None
    other = practice.create_team("other")
    client.headers["Authorization"] = "Bearer " + other["token"]
    assert client.get(f"/v1/sessions/{session['id']}").status_code == 403
    assert client.get(f"/v1/sessions/{session['id']}/pgn").status_code == 403
    assert client.get("/v1/teams/me/history").json()["sessions"] == []
    practice.rotate(team["id"])
    assert (
        client.get(
            "/v1/teams/me/history", headers={"Authorization": "Bearer " + team["token"]}
        ).status_code
        == 403
    )


def test_cancel_before_move_and_resign_after_move(fixture):
    client, *_ = fixture
    session = create(client)
    closed = action(client, session, action="cancel").json()
    assert closed["session"]["status"] == "cancelled"
    assert closed["session"]["rating_update"] is None
    session = create(client, request_id="second")
    moved = action(client, session, "e2e4").json()["session"]
    assert not action(client, moved, action="cancel", action_id="close").json()["accepted"]
    result = action(client, moved, action="resign", action_id="resign").json()
    assert result["session"]["result"] == "0-1"
    assert result["session"]["rating_update"]["score"] == 0


def test_pgn_and_missing_and_size_limits(fixture):
    client, *_ = fixture
    session = create(client)
    action(client, session, "e2e4")
    assert "1. e4" in client.get(f"/v1/sessions/{session['id']}/pgn").text
    assert client.get("/v1/sessions/missing").status_code == 404
    assert client.post("/v1/sessions", content="x" * 9000).status_code == 413
    assert client.get("/v1/teams/me/history?limit=1000").status_code == 422


def test_real_stockfish_black_opening_and_options(tmp_path):
    settings = Settings(
        database=str(tmp_path / "practice.db"),
        workers=1,
        search_seconds=0.02,
        engine_path=Settings.from_env().engine_path,
    )
    store = Store(settings.database)
    app = create_app(settings, "operator", store)
    with TestClient(app) as client:
        team = app.state.practice.create_team("real-engine")
        client.headers["Authorization"] = "Bearer " + team["token"]
        assert client.get("/health").status_code == 200
        session = create(client, colour="black", level=1)
        assert session["engine_pending"]
        deadline = time.monotonic() + 5
        while session["engine_pending"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)
            session = client.get(f"/v1/sessions/{session['id']}").json()
        assert session["position_version"] == 1
        assert session["side_to_move"] == "black"
        assert session["status"] == "running"
        assert len(session["opponent"]["engine"]["binary_sha256"]) == 64
        move = session["legal_moves"][0]
        assert action(client, session, move).json()["accepted"]
    # Running games are invalidated on shutdown and never silently resumed.
    record = store.get("session", session["id"])
    assert record["status"] == "invalid"
    assert store.get("team", team["id"])["rated_games"] == 0
    store.close()


def test_repetition_draw_preserves_full_history_and_rates_once(fixture):
    client, practice, _, _ = fixture
    session = create(client)
    participant = ["g1f3", "f3g1", "g1f3", "f3g1"]
    engine = ["g8f6", "f6g8", "g8f6", "f6g8"]
    for index, (own, opponent) in enumerate(zip(participant, engine, strict=True)):
        session = action(client, session, own, action_id=f"turn-{index}").json()["session"]
        practice.commit_engine(session["id"], session["position_version"], opponent)
        session = client.get(f"/v1/sessions/{session['id']}").json()
    assert session["reason"] == "threefold_repetition"
    assert session["result"] == "1/2-1/2"
    assert len(session["moves"]) == 8
    assert session["rating_update"]["score"] == 0.5
    assert client.get("/v1/teams/me/history").json()["rated_games"] == 1


def test_checkmate_engine_win(fixture):
    client, practice, _, _ = fixture
    session = create(client)
    session = action(client, session, "f2f3", action_id="1").json()["session"]
    practice.commit_engine(session["id"], 1, "e7e5")
    session = client.get(f"/v1/sessions/{session['id']}").json()
    session = action(client, session, "g2g4", action_id="2").json()["session"]
    practice.commit_engine(session["id"], 3, "d8h4")
    session = client.get(f"/v1/sessions/{session['id']}").json()
    assert session["reason"] == "checkmate"
    assert session["rating_update"]["score"] == 0


def test_black_engine_timeout_does_not_penalize_team(fixture):
    client, _, now, _ = fixture
    session = create(client, colour="black", time_control={"white": 10})
    now[0] += 10
    session = client.get(f"/v1/sessions/{session['id']}").json()
    assert session["status"] == "invalid"
    assert session["reason"] == "engine_deadline"
    assert client.get("/v1/teams/me/history").json()["rated_games"] == 0


def test_idle_expiry_is_not_reset_by_polling(fixture):
    client, practice, now, _ = fixture
    practice.settings.idle_seconds = 10
    session = create(client)
    now[0] += 5
    assert client.get(f"/v1/sessions/{session['id']}").json()["status"] == "running"
    now[0] += 5
    session = client.get(f"/v1/sessions/{session['id']}").json()
    assert session["reason"] == "abandonment"
    assert session["rating_update"]["score"] == 0


def test_storage_survives_restart_and_single_process_lock(tmp_path):
    path = str(tmp_path / "practice.db")
    store = Store(path)
    app = create_app(Settings(database=path), "operator", store, False)
    with TestClient(app) as client:
        team = app.state.practice.create_team("persistent")
        client.headers["Authorization"] = "Bearer " + team["token"]
        session = create(client)
        action(client, session, action="resign")
        other_store = Store(path)
        with pytest.raises(RuntimeError, match="one API process"):
            other_store.acquire()
        other_store.close()
    store.close()
    reopened = Store(path)
    app = create_app(Settings(database=path), "operator", reopened, False)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + team["token"]
        history = client.get("/v1/teams/me/history").json()
        assert history["rated_games"] == 1
        assert history["total"] == 1
        assert history["sessions"][0]["id"] == session["id"]
    reopened.close()


def test_queue_capacity_rejects_before_mutating_board(fixture):
    client, practice, _, _ = fixture
    session = create(client)
    practice.can_enqueue = lambda: False
    assert action(client, session, "e2e4").status_code == 409
    assert client.get(f"/v1/sessions/{session['id']}").json()["moves"] == []
    practice.can_enqueue = lambda: True
    assert action(client, session, "e2e4").json()["accepted"]


def test_real_pool_resets_difficulty_between_sessions(tmp_path):
    settings = Settings(
        database=str(tmp_path / "pool.db"),
        workers=1,
        search_seconds=0.02,
        engine_path=Settings.from_env().engine_path,
    )
    store = Store(settings.database)
    app = create_app(settings, "operator", store)
    with TestClient(app) as client:
        team = app.state.practice.create_team("profiles")
        client.headers["Authorization"] = "Bearer " + team["token"]
        for level, skill in [(1, 0), (10, 20), (2, 2)]:
            session = create(client, request_id=str(level), colour="black", level=level)
            deadline = time.monotonic() + 5
            while session["engine_pending"]:
                assert time.monotonic() < deadline
                time.sleep(0.01)
                session = client.get(f"/v1/sessions/{session['id']}").json()
            assert session["position_version"] == 1, session
            assert app.state.pool.engines[0].config["Skill Level"] == skill
            assert action(client, session, action="resign", action_id="resign").json()["accepted"]
    store.close()


def test_participant_win_updates_rating(fixture):
    client, practice, _, _ = fixture
    session = create(client)
    for index, (own, opponent) in enumerate(
        zip(["e2e4", "d1h5", "f1c4"], ["e7e5", "b8c6", "g8f6"], strict=True)
    ):
        session = action(client, session, own, action_id=str(index)).json()["session"]
        practice.commit_engine(session["id"], session["position_version"], opponent)
        session = client.get(f"/v1/sessions/{session['id']}").json()
    session = action(client, session, "h5f7", action_id="mate").json()["session"]
    assert session["result"] == "1-0"
    assert session["rating_update"]["score"] == 1
    assert session["rating_update"]["after"] > session["rating_update"]["before"]


def test_team_request_quota(fixture):
    client, *_ = fixture
    responses = [client.get("/v1/teams/me/history") for _ in range(50)]
    throttled = [response for response in responses if response.status_code == 429]
    assert throttled
    assert throttled[0].headers["Retry-After"] == "1"
