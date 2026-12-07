"""SQLite storage: users, document registry, chunks, audit log, feedback, eval runs."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from app.config import settings

_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'employee',
    last_working_day TEXT,            -- NULL = active employee with no end date
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    policy_id TEXT NOT NULL,          -- groups versions of the same policy
    title TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT 'unknown',
    effective_date TEXT NOT NULL DEFAULT 'unknown',
    status TEXT NOT NULL DEFAULT 'unknown',   -- current | superseded | unknown
    status_locked INTEGER NOT NULL DEFAULT 0, -- admin override of status
    supersedes TEXT,                  -- doc_id of the previous version
    superseded_by TEXT,
    publisher TEXT NOT NULL DEFAULT 'unknown',
    source_note TEXT,
    allowed_roles TEXT NOT NULL,      -- JSON list
    file_name TEXT NOT NULL,
    file_type TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    num_pages INTEGER,
    num_chunks INTEGER NOT NULL DEFAULT 0,
    uploaded_by TEXT,
    uploaded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    section_path TEXT NOT NULL,
    section_title TEXT NOT NULL,
    page_start INTEGER,
    page_end INTEGER,
    text TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    quarantined INTEGER NOT NULL DEFAULT 0,  -- flagged by injection scan at ingestion
    quarantine_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,              -- ask | compare | login | login_refused | lwd_change | role_change | ingest | feedback | ...
    user_email TEXT,
    role TEXT,
    payload TEXT NOT NULL,            -- JSON (PII masked, no restricted text)
    prev_hash TEXT NOT NULL,
    row_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id INTEGER NOT NULL REFERENCES audit_log(id),
    reviewer TEXT NOT NULL,
    rating INTEGER NOT NULL,          -- +1 / -1
    note TEXT,
    ts TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    build TEXT NOT NULL,
    llm TEXT NOT NULL,
    summary TEXT NOT NULL,            -- JSON metrics
    details TEXT NOT NULL             -- JSON per-question results
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = _connect()
        _conn.executescript(SCHEMA)
        _conn.commit()
    return _conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    with _lock:
        c = conn()
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise


def query(sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, params).fetchall()]


def query_one(sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: tuple | list = ()) -> int:
    with tx() as c:
        cur = c.execute(sql, params)
        return cur.lastrowid


def reset_connection() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None


def doc_roles(doc: dict) -> list[str]:
    return json.loads(doc["allowed_roles"]) if isinstance(doc["allowed_roles"], str) else doc["allowed_roles"]
