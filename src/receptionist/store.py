"""Local SQLite record of every call, appointment, message and outgoing job. It is the source of truth when a service is down."""

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  n INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT UNIQUE NOT NULL, started_at TEXT, ended_at TEXT, seen_at REAL NOT NULL,
  from_number TEXT DEFAULT '', after_hours INTEGER DEFAULT 0, caller_name TEXT DEFAULT '', language TEXT DEFAULT '',
  intent TEXT DEFAULT '', outcome TEXT DEFAULT '', summary TEXT DEFAULT '', transcript TEXT DEFAULT '', seconds REAL DEFAULT 0,
  cost_cents REAL DEFAULT 0, transferred INTEGER DEFAULT 0, review TEXT DEFAULT '', errors TEXT DEFAULT '', finished INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS appointments (
  id TEXT PRIMARY KEY, call_id TEXT NOT NULL, calendar TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, service TEXT NOT NULL,
  name TEXT NOT NULL, phone TEXT NOT NULL, language TEXT NOT NULL, sms_ok INTEGER NOT NULL, address TEXT DEFAULT '', postcode TEXT DEFAULT '',
  status TEXT NOT NULL, event_id TEXT NOT NULL, revision INTEGER DEFAULT 0, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_time ON appointments (calendar, start);
CREATE INDEX IF NOT EXISTS by_phone ON appointments (phone);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, call_id TEXT NOT NULL, name TEXT, phone TEXT, body TEXT NOT NULL, urgent INTEGER, created_at TEXT, UNIQUE (call_id, body)
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, dedupe TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'waiting',
  attempts INTEGER DEFAULT 0, next_at REAL NOT NULL, error TEXT DEFAULT '', result TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS log (id INTEGER PRIMARY KEY, at TEXT NOT NULL, call_id TEXT, step TEXT NOT NULL, input TEXT, result TEXT, error TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS weeks (n INTEGER PRIMARY KEY AUTOINCREMENT, week TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, folder: Path):
        self.path = folder / "receptionist.db"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        """Takes the write lock first, so 'check then insert' cannot interleave with another caller."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def rows(self, sql: str, *args) -> list[dict]:
        with self.connect() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def one(self, sql: str, *args) -> dict | None:
        found = self.rows(sql, *args)
        return found[0] if found else None

    def run(self, sql: str, *args) -> int:
        with self.connect() as db:
            return db.execute(sql, args).rowcount

    def see_call(self, call_id: str, **fields) -> dict:
        with self.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO calls (call_id, started_at, seen_at) VALUES (?,?,?)",
                (call_id, now_iso(), time.time()),
            )
            if fields:
                db.execute(
                    f"UPDATE calls SET {', '.join(k + '=?' for k in fields)} WHERE call_id=?",
                    (*fields.values(), call_id),
                )
            return dict(db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone())

    def log(self, call_id: str, step: str, given="", result="", error: str = "") -> None:
        text = [v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str) for v in (given, result)]
        self.run(
            "INSERT INTO log (at, call_id, step, input, result, error) VALUES (?,?,?,?,?,?)",
            now_iso(),
            call_id,
            step,
            *text,
            error,
        )
        if error and call_id:
            self.run(
                "UPDATE calls SET errors = substr(errors || CASE errors WHEN '' THEN '' ELSE ' | ' END || ?, 1, 1000) WHERE call_id=? "
                "AND instr(errors, ?) = 0",
                f"{step}: {error}",
                call_id,
                f"{step}: {error}",
            )

    def enqueue(self, dedupe: str, kind: str, payload: dict, replace: bool = False, at: float | None = None) -> None:
        """One row per real world effect. The dedupe key makes a repeated request harmless."""
        sql = "INSERT INTO outbox (dedupe, kind, payload, next_at) VALUES (?,?,?,?) ON CONFLICT(dedupe) DO "
        sql += (
            "UPDATE SET payload=excluded.payload, status='waiting', attempts=0, next_at=excluded.next_at, error=''"
            if replace
            else "NOTHING"
        )
        self.run(sql, dedupe, kind, json.dumps(payload, ensure_ascii=False), at or time.time())

    def setting(self, key: str, default: str = "") -> str:
        row = self.one("SELECT value FROM settings WHERE key=?", key)
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.run("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, value)
