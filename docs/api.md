# HTTP contract: personal practice v1

All team endpoints use `Authorization: Bearer PRACTICE_TEAM_TOKEN`. Operator
endpoints use a separate operator credential. `/health` and `/v1/profiles` are
public. Request bodies are strict JSON: unknown fields, nonfinite numbers,
unsupported settings and bodies over 8 KiB are rejected. No arbitrary engine
options or FEN setups can be submitted. All games start from standard chess.

| Endpoint | Meaning |
| --- | --- |
| GET `/v1/profiles` | Effective levels, engine identity, defaults, bounds and rating policy |
| POST `/v1/sessions` | Idempotent create; one active game per team |
| GET `/v1/sessions/{id}` | Reconnect/poll current history, clocks and pending/terminal state |
| POST `/v1/sessions/{id}/actions` | Legal move, resignation or pre-move cancellation |
| GET `/v1/sessions/{id}/pgn` | Owner-only full replay |
| GET `/v1/teams/me/history?limit=50&offset=0` | Persistent rating and paginated private games; limit 1–100 |
| POST `/v1/operator/teams` | Register name, optional stable event team ID; return practice token once |
| POST `/v1/operator/teams/{id}/rotate` | Replace team token without resetting rating |
| POST `/v1/operator/sessions/{id}/invalidate` | Invalidate an active infrastructure attempt, unrated |

Create:

```json
{
  "request_id": "unique-create-id",
  "colour": "random",
  "level": 5,
  "time_control": {"white": 600, "black": 600, "increment": 0},
  "agent": {"model": "my-model", "adapter": null, "harness": "v2"}
}
```

Only `request_id` is required. Defaults are random colour, level 5 and 10 minutes
per side without increment. The returned session contains `id`, chosen `colour`,
`source: personal`, full effective `opponent`, `initial_fen`, `moves`, `fen`,
`position_version`, legal UCI moves, `side_to_move`, authoritative `clock`,
`engine_pending`, `status`, `result`, `reason`, and `rating_update` when ended.
When playing Black, poll until Stockfish has played its opening move.

Action:

```json
{"action_id":"unique-action-id","position_version":0,"action":"move","uci":"e2e4"}
```

Move is the default action. For resignation or cancellation, omit `uci` and use
`action: resign` or `action: cancel`. Resignation is permitted during either
side's turn against the current position version. Cancellation is permitted only
before any accepted move; after that, close via resignation. Castling is king UCI
(`e1g1`); promotion includes its piece suffix (`a7a8q`).

An action returns `accepted`, `reason`, `action_id`, acknowledged
`position_version`, and the **current** `session` snapshot. An identical retry
returns the same acknowledgement; the current snapshot may have advanced since
the first response. No move, increment, invalid-attempt counter or rating update
is applied again. Reusing an ID with different payload is HTTP 409. Creation
retries preserve the originally selected random colour and opponent profile.

An illegal move returns `accepted: false`, leaves the board intact, increments
its bounded fault counter, and keeps the participant clock running. Stale or
out-of-turn moves are rejected without an illegal-move penalty. Malformed HTTP
envelopes fail schema validation and the clock continues. Clock deadlines are
strict: a valid action must enter the application before expiry. API receipt time
is captured when the validated endpoint is entered; transport/schema overhead
counts. Poll for engine responses instead of resubmitting moves.

Statuses are `running`, `ended`, `invalid`, and `cancelled`. Only authoritative
`ended` sessions update rating. Result is `1-0`, `0-1`, `1/2-1/2`, or null for a
non-result. Engine/infrastructure failures and restarts produce `invalid`, never
participant losses. Game state and rating are committed together.

HTTP errors: 403 invalid/missing credentials or another team's session; 404 unknown
record; 409 conflicts/capacity; 413 oversized body; 422 schema/settings failure;
429 team request quota (retry after one second). Health returns 503 when not ready.
Serve the interactive `/docs` for the complete generated schemas.
