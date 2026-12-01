"""SQLite 持久化层：试灯单（rounds）与回填结果落库，重启可续。"""

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MAX_ROUNDS = 7

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    lights      TEXT NOT NULL,          -- JSON 数组，保留原始灯号类型
    channels    TEXT NOT NULL,          -- JSON 数组
    codewords   TEXT NOT NULL,          -- JSON 二维数组：与 channels 同序的码字
    total_rounds INTEGER NOT NULL,      -- 计划轮数（<= 7）
    status      TEXT NOT NULL,          -- open / unique / contradiction
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rounds (
    session_id  TEXT NOT NULL,
    round_no    INTEGER NOT NULL,       -- 1 起
    lit_channels TEXT NOT NULL,         -- JSON 数组：本轮点亮的通道
    result      TEXT,                   -- JSON 数组：回填亮起的灯号；NULL=未回填
    recorded_at TEXT,
    PRIMARY KEY (session_id, round_no),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_session_id() -> str:
    return uuid.uuid4().hex[:12]


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """串行化写事务，保证并发取单/回填的原子性。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


def create_session(conn: sqlite3.Connection, *, lights: list, channels: list,
                   codewords: list, total_rounds: int) -> str:
    """codewords: 与 channels 同序的码字数组（每元素为 0/1 tuple）。"""
    if total_rounds > MAX_ROUNDS:
        raise ValueError(f"轮数 {total_rounds} 超过 {MAX_ROUNDS} 上限")
    if len(codewords) != len(channels):
        raise ValueError("码字数与通道数不一致")
    session_id = new_session_id()
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "INSERT INTO sessions (id, lights, channels, codewords, "
            "total_rounds, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
            (session_id, json.dumps(lights), json.dumps(channels),
             json.dumps(codewords), total_rounds, now, now),
        )
        for idx in range(total_rounds):
            lit = [ch for j, ch in enumerate(channels)
                   if codewords[j][idx] == 1]
            conn.execute(
                "INSERT INTO rounds (session_id, round_no, lit_channels, "
                "result, recorded_at) VALUES (?, ?, ?, NULL, NULL)",
                (session_id, idx + 1, json.dumps(lit)),
            )
    return session_id


def get_session(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()


def list_rounds(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM rounds WHERE session_id = ? ORDER BY round_no",
        (session_id,),
    ).fetchall()


def get_round(conn: sqlite3.Connection, session_id: str,
              round_no: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rounds WHERE session_id = ? AND round_no = ?",
        (session_id, round_no),
    ).fetchone()


def first_unfilled_round(conn: sqlite3.Connection,
                         session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rounds WHERE session_id = ? AND result IS NULL "
        "ORDER BY round_no LIMIT 1",
        (session_id,),
    ).fetchone()


def save_result(conn: sqlite3.Connection, session_id: str, round_no: int,
                lights_on: list) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE rounds SET result = ?, recorded_at = ? "
            "WHERE session_id = ? AND round_no = ?",
            (json.dumps(lights_on), utc_now(), session_id, round_no),
        )
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (utc_now(), session_id),
        )


def set_status(conn: sqlite3.Connection, session_id: str, status: str) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
            (status, utc_now(), session_id),
        )


def append_round(conn: sqlite3.Connection, session_id: str,
                 lit_channels: list) -> int:
    """追加一轮加试单，返回新轮号（1 起）。"""
    with transaction(conn):
        row = conn.execute(
            "SELECT total_rounds FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        next_no = row["total_rounds"] + 1
        if next_no > MAX_ROUNDS:
            raise ValueError(f"已达 {MAX_ROUNDS} 轮上限")
        conn.execute(
            "INSERT INTO rounds (session_id, round_no, lit_channels, "
            "result, recorded_at) VALUES (?, ?, ?, NULL, NULL)",
            (session_id, next_no, json.dumps(lit_channels)),
        )
        conn.execute(
            "UPDATE sessions SET total_rounds = ?, updated_at = ? WHERE id = ?",
            (next_no, utc_now(), session_id),
        )
    return next_no
