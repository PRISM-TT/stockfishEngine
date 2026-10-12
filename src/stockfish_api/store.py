import fcntl
import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    def __init__(self, path):
        self.path = path
        self.mutex = threading.RLock()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, body TEXT, PRIMARY KEY(kind,id))"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS session_status ON records(json_extract(body, '$.status')) WHERE kind='session'"
        )
        self.lock = None

    def active_sessions(self):
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT body FROM records WHERE kind='session' AND json_extract(body, '$.status')='running'"
            )
        ]

    def history(self, team_id, limit, offset):
        total = self.db.execute(
            "SELECT count(*) FROM records WHERE kind='session' AND json_extract(body, '$.team_id')=?",
            (team_id,),
        ).fetchone()[0]
        rows = self.db.execute(
            "SELECT body FROM records WHERE kind='session' AND json_extract(body, '$.team_id')=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (team_id, limit, offset),
        )
        return total, [json.loads(row[0]) for row in rows]

    def acquire(self):
        if self.lock is not None:
            raise RuntimeError("Controller already started")
        if self.path == ":memory:":
            self.lock = True
            return
        handle = open(str(Path(self.path).resolve()) + ".lock", "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError(
                "Only one API process may own this database; use one Uvicorn worker"
            ) from None
        self.lock = handle

    def release(self):
        if self.lock not in (None, True):
            self.lock.close()
        self.lock = None

    @contextmanager
    def transaction(self):
        with self.mutex:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def get(self, kind, identity, required=True):
        row = self.db.execute(
            "SELECT body FROM records WHERE kind=? AND id=?", (kind, identity)
        ).fetchone()
        if not row and required:
            raise KeyError("Record not found")
        return json.loads(row[0]) if row else None

    def put(self, kind, identity, value):
        self.db.execute(
            "INSERT INTO records VALUES(?,?,?) ON CONFLICT(kind,id) DO UPDATE SET body=excluded.body",
            (kind, identity, json.dumps(value, allow_nan=False)),
        )

    def all(self, kind):
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT body FROM records WHERE kind=? ORDER BY rowid", (kind,)
            )
        ]

    def close(self):
        self.release()
        self.db.close()
