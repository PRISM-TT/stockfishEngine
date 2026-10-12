# Stockfish personal practice API

Independent personal testing for Triad Tactics Chess. Participants run their own
agents/models locally. Official hosted evaluation remains in `~/Chess` and cannot
reach this service.

Implemented: authenticated teams, White/Black/random colour, difficulty 1–10,
custom clocks (default **10 minutes each, zero increment**), asynchronous engine
moves, authoritative board/history, persistent internal team rating, private
history and PGN export. The SDK in `~/chessSDK` includes `PracticeClient` and
`chess-sdk practice`.

## Run

Python 3.11+, macOS/Linux. The supplied Stockfish 19 universal macOS binary is used
by default from `stockfish/`. On Linux, set `STOCKFISH_ENGINE_PATH` to an equivalent
Stockfish executable built for that host. Keep its source and license together.

```sh
cd ~/stockfishAPI
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/stockfish-api serve
```

API documentation: <http://127.0.0.1:8003/docs>. Health:
<http://127.0.0.1:8003/health>. `stockfish-api token` prints the operator token,
which is generated into `data/operator-token` with owner-only permissions unless
`STOCKFISH_OPERATOR_TOKEN` supplies a deployment secret.

Create a team with the operator token:

```sh
export STOCKFISH_OPERATOR_TOKEN="$(.venv/bin/stockfish-api token)"
curl -s http://127.0.0.1:8003/v1/operator/teams \
  -H "Authorization: Bearer $STOCKFISH_OPERATOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Example team","team_id":"event-team-01"}'
```

The response includes a practice team token once. Give that token to its team.
Use the same `team_id` as Chess when convenient, but credentials are separate;
there is no automatic access to the official event database or tokens. Repeated
registration of an existing ID fails instead of resetting its rating.

Participants can use the SDK:

```sh
cd ~/chessSDK
export STOCKFISH_TEAM_TOKEN='issued-practice-token'
export STOCKFISH_API_URL=http://127.0.0.1:8003
.venv/bin/chess-sdk practice --colour random --level 5
.venv/bin/chess-sdk practice --agent local_agent:choose --color black --level 10 \
  --white-minutes 10 --black-minutes 10 --increment 0
```

The local callback receives a session and returns a UCI string or `resign`.
Without a callback, the CLI accepts interactive moves. See the SDK's
`docs/practice.md` and [HTTP contract](docs/api.md).

## Defaults and strength

| Setting | Value |
| --- | --- |
| Colour / level | Random / 5 |
| White / Black / increment | 600 / 600 / 0 seconds |
| Time-control bounds | 10–3600 seconds per side; 0–30 second increment |
| API levels → UCI Skill Level | 1–10 → 0, 2, 4, 7, 9, 11, 13, 16, 18, 20 |
| Stockfish workers / threads / hash | 2 / 1 per worker / 32 MiB per worker |
| Search cap | 0.5 seconds or 100,000 nodes per move, whichever stops first |
| Active games | One per team, 128 overall |
| Invalid moves | Three cumulative attempts; duplicates do not count twice |
| Request quota | 20 requests/second/team, burst 40; 8 KiB streamed body cap |
| Session action cap / ply cap | 4,000 stored action receipts / 1,000 accepted plies |
| Inactivity | 900 seconds without a move; polling does not keep games alive |
| Engine watchdog | 10 seconds |
| Internal rating | Initial 1200, K=32, provisional for first 20 rated games |

Skill Level is an engine weakening control, not a universal Elo label. Native
Stockfish describes its [skill/strength options](https://official-stockfish.github.io/docs/stockfish-wiki/Stockfish-FAQ.html).
The exposed level 10 uses native Skill Level 20 within the service's search cap.
Profiles record binary SHA-256, engine/network identity, options, search budget,
time control and a stable digest. Each search restores its profile, retains the
complete move stack, and clears session analysis when switching games.

Internal opponent anchors are provisional: `600 + 200 × level`, across supported
clocks. This is an explicitly uncalibrated scale, not measured human/FIDE Elo.
Game results update the team's rating once, including draws and resignations.
Changing agent/model labels never resets it. Each game captures the full rating
policy and immutable update; changing rating settings gives a new policy digest.
Calibrate anchors and approve the event policies before advertising measured
strength. Numeric uncertainty estimates are not implemented.

## Operations

All settings can be supplied as `STOCKFISH_<UPPERCASE_FIELD>` environment variables;
see `src/stockfish_api/config.py`. Examples include `STOCKFISH_DATABASE`,
`STOCKFISH_WORKERS`, `STOCKFISH_SEARCH_SECONDS`, `STOCKFISH_HASH_MB` and
`STOCKFISH_ENGINE_PATH`. Run from the repository root for relative data paths.

Run exactly **one API process** for each SQLite database; a controller file lock
rejects a second owner. Workers are an in-process bounded UCI pool, not Uvicorn
processes. Engine searches use FIFO admission with at most one pending search per
session. Teams cannot expand capacity by opening more connections. A filled
queue rejects a new request before mutating its game; retry its existing ID.

Only the side to move loses time. The participant's local computation and network
travel count against its clock. Engine queue/search time counts against the engine
clock. An engine deadline/failure invalidates the game without a participant rating
loss. Participant timeout, invalid-attempt exhaustion and abandonment count as
losses; insufficient mating material on timeout produces a draw. A pre-move
cancellation is unrated. An accepted main draw ends this personal game without
Armageddon.

Disconnecting does not pause play. Reconnect with the session ID. Restart or
shutdown invalidates active sessions without rating changes: monotonic anchors
are never reused after a process restart. Completed results, action receipts and
ratings survive restarts. A crashed engine is removed and replaced for subsequent
searches; it never produces a fallback move. Operator invalidation is available
for active games; accepted terminal ratings are not silently rolled back.

For event deployment, use a supervised service on the selected CPU host, TLS at a
reverse proxy, restricted operator paths, and reserved CPU/RAM separate from
harnesses/inference. Rehearse 60-team traffic and database/engine failure recovery.
The macOS tests do not establish Linux host allocation or continuous event uptime.
Back up SQLite through its backup API while preserving configuration, binary and
operator secret separately. Restore to a test deployment first. Retention and
incident policies still need event approval. The service exposes private team
history, not a combined public participant portal.

## Verification

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check src tests
```

Tests include real Stockfish starts, difficulty isolation, rules/history,
idempotency, rating settlement, private access, bounded requests, clock deadlines,
persistence and single-controller ownership. Real-engine tests require a working
`STOCKFISH_ENGINE_PATH` on non-macOS hosts. Stockfish itself remains in its supplied
GPLv3 distribution with sources and notices intact.
