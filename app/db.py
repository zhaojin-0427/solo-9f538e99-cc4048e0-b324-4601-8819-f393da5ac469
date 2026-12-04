"""SQLite 存储层（标准库 sqlite3，WAL 模式）。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

DEFAULT_DB_PATH = os.environ.get("RELAY_DB", "/data/relay.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conferences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    conference_id INTEGER NOT NULL REFERENCES conferences(id),
    slot INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    targets_json TEXT NOT NULL,
    PRIMARY KEY (conference_id, slot)
);
CREATE TABLE IF NOT EXISTS interpreters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conference_id INTEGER NOT NULL REFERENCES conferences(id),
    name TEXT NOT NULL,
    UNIQUE (conference_id, name)
);
CREATE TABLE IF NOT EXISTS directions (
    interpreter_id INTEGER NOT NULL REFERENCES interpreters(id),
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    PRIMARY KEY (interpreter_id, source, target)
);
CREATE TABLE IF NOT EXISTS plans (
    conference_id INTEGER NOT NULL REFERENCES conferences(id),
    slot INTEGER NOT NULL,
    plan_json TEXT NOT NULL,
    feasible INTEGER NOT NULL,
    missing_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (conference_id, slot)
);
CREATE TABLE IF NOT EXISTS actuals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conference_id INTEGER NOT NULL REFERENCES conferences(id),
    slot INTEGER NOT NULL,
    entries_json TEXT NOT NULL,
    relay_json TEXT NOT NULL DEFAULT '[]',
    missing_json TEXT NOT NULL DEFAULT '[]',
    changes_from_prev INTEGER,
    confirmed_at TEXT NOT NULL,
    UNIQUE (conference_id, slot)
);
CREATE TABLE IF NOT EXISTS violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conference_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    code TEXT NOT NULL,
    detail TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection):
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------- conferences ----------

def create_conference(conn: sqlite3.Connection, name: str, config: dict,
                      sessions: Iterable[dict], interpreters: Iterable[dict]) -> int:
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO conferences(name, config_json, created_at) VALUES (?,?,?)",
            (name, json.dumps(config, ensure_ascii=False), _now()),
        )
        cid = cur.lastrowid
        for i, s in enumerate(sessions, start=1):
            conn.execute(
                "INSERT INTO sessions(conference_id, slot, title, source, targets_json) VALUES (?,?,?,?,?)",
                (cid, i, s.get("title", ""), s["source"], json.dumps(s["targets"])),
            )
        for interp in interpreters:
            cur = conn.execute(
                "INSERT INTO interpreters(conference_id, name) VALUES (?,?)",
                (cid, interp["name"]),
            )
            iid = cur.lastrowid
            for d in interp.get("directions", []):
                conn.execute(
                    "INSERT OR IGNORE INTO directions(interpreter_id, source, target) VALUES (?,?,?)",
                    (iid, d["source"], d["target"]),
                )
    return cid


def get_conference(conn: sqlite3.Connection, cid: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM conferences WHERE id=?", (cid,)).fetchone()


def list_conferences(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM conferences ORDER BY id").fetchall()


def get_sessions(conn: sqlite3.Connection, cid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sessions WHERE conference_id=? ORDER BY slot", (cid,)
    ).fetchall()


def get_interpreters(conn: sqlite3.Connection, cid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM interpreters WHERE conference_id=? ORDER BY id", (cid,)
    ).fetchall()


def get_directions(conn: sqlite3.Connection, interpreter_id: int) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT source, target FROM directions WHERE interpreter_id=?", (interpreter_id,)
    ).fetchall()
    return {(r["source"], r["target"]) for r in rows}


# ---------- plans ----------

def upsert_plan(conn: sqlite3.Connection, cid: int, slot: int, plan: dict) -> None:
    with transaction(conn):
        conn.execute(
            """INSERT INTO plans(conference_id, slot, plan_json, feasible, missing_json)
               VALUES (?,?,?,?,?)
               ON CONFLICT(conference_id, slot) DO UPDATE SET
                 plan_json=excluded.plan_json,
                 feasible=excluded.feasible,
                 missing_json=excluded.missing_json""",
            (cid, slot, json.dumps(plan, ensure_ascii=False),
             1 if plan["feasible"] else 0, json.dumps(plan["missing_channels"])),
        )


def get_plans(conn: sqlite3.Connection, cid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM plans WHERE conference_id=? ORDER BY slot", (cid,)
    ).fetchall()


# ---------- actuals ----------

def get_actual(conn: sqlite3.Connection, cid: int, slot: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM actuals WHERE conference_id=? AND slot=?", (cid, slot)
    ).fetchone()


def list_actuals(conn: sqlite3.Connection, cid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM actuals WHERE conference_id=? ORDER BY slot", (cid,)
    ).fetchall()


def insert_actual(conn: sqlite3.Connection, cid: int, slot: int, entries: list[dict],
                  relay_channels: list[str], missing_channels: list[str],
                  changes: Optional[int]) -> None:
    with transaction(conn):
        conn.execute(
            """INSERT INTO actuals(conference_id, slot, entries_json, relay_json,
                                   missing_json, changes_from_prev, confirmed_at)
               VALUES (?,?,?,?,?,?,?)""",
            (cid, slot, json.dumps(entries, ensure_ascii=False),
             json.dumps(relay_channels), json.dumps(missing_channels),
             changes, _now()),
        )


# ---------- violations ----------

def add_violation(conn: sqlite3.Connection, cid: int, slot: int, code: str,
                  detail: str, payload: Any) -> None:
    with transaction(conn):
        conn.execute(
            """INSERT INTO violations(conference_id, slot, code, detail, payload_json, created_at)
               VALUES (?,?,?,?,?,?)""",
            (cid, slot, code, detail, json.dumps(payload, ensure_ascii=False, default=str), _now()),
        )


def list_violations(conn: sqlite3.Connection, cid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM violations WHERE conference_id=? ORDER BY id", (cid,)
    ).fetchall()
