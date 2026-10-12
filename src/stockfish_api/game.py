import chess
import chess.pgn


def board_of(session):
    board = chess.Board(session["initial_fen"])
    for uci in session["moves"]:
        board.push_uci(uci)
    return board


def side(board):
    return "white" if board.turn else "black"


def balances(session, now):
    result = dict(session["remaining"])
    if session["status"] == "running":
        colour = side(board_of(session))
        result[colour] = max(0, result[colour] - max(0, now - session["anchor"]))
    return result


def end(session, result, reason, now, status="ended"):
    session["remaining"] = balances(session, now)
    session.update(status=status, result=result, reason=reason, engine_pending=False)


def tick(session, now, idle_seconds):
    if session["status"] != "running":
        return
    board = board_of(session)
    colour = side(board)
    if now >= session["anchor"] + session["remaining"][colour]:
        if colour != session["colour"]:
            end(session, None, "engine_deadline", now, "invalid")
        else:
            result = (
                "1/2-1/2"
                if board.has_insufficient_material(not board.turn)
                else "0-1"
                if board.turn
                else "1-0"
            )
            end(session, result, "timeout", now)
    elif now - session["last_action"] >= idle_seconds and colour == session["colour"]:
        end(session, "0-1" if colour == "white" else "1-0", "abandonment", now)


def push(session, uci, now, actor, max_plies):
    board = board_of(session)
    move = chess.Move.from_uci(uci)
    if move not in board.legal_moves:
        raise ValueError("Illegal move")
    before = balances(session, now)
    colour = side(board)
    session["remaining"] = dict(before)
    session["remaining"][colour] += session["time_control"]["increment"]
    session["move_log"].append(
        {
            "uci": uci,
            "actor": actor,
            "before": before,
            "after": dict(session["remaining"]),
            "chargeable_seconds": max(0, now - session["anchor"]),
        }
    )
    session["anchor"] = now
    session["moves"].append(uci)
    session["position_version"] += 1
    board.push(move)
    outcome = board.outcome()
    if outcome:
        end(session, outcome.result(), outcome.termination.name.lower(), now)
    elif board.is_repetition(3):
        end(session, "1/2-1/2", "threefold_repetition", now)
    elif board.is_fifty_moves():
        end(session, "1/2-1/2", "fifty_moves", now)
    elif len(session["moves"]) >= max_plies:
        end(session, "1/2-1/2", "published_ply_limit", now)


def observe(session, now):
    board = board_of(session)
    private = {"anchor", "last_action", "remaining", "actions", "create_digest"}
    value = {k: v for k, v in session.items() if k not in private}
    return {
        **value,
        "fen": board.fen(),
        "clock": balances(session, now),
        "side_to_move": side(board),
        "legal_moves": [m.uci() for m in board.legal_moves]
        if session["status"] == "running"
        else [],
        "pgn_url": f"/v1/sessions/{session['id']}/pgn",
    }


def pgn(session):
    replay = chess.pgn.Game.from_board(board_of(session))
    replay.headers.update(
        Event="Triad Tactics personal practice",
        White=session["team_id"] if session["colour"] == "white" else "Stockfish",
        Black=session["team_id"] if session["colour"] == "black" else "Stockfish",
        Result=session["result"] or "*",
        Termination=session["reason"] or "unterminated",
        SessionId=session["id"],
        ProfileId=session["opponent"]["id"],
    )
    return str(replay)
