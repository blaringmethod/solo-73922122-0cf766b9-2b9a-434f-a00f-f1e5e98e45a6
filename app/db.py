"""SQLite 持久化层：试灯单（rounds）与回填结果落库，重启可续。

连接模型：每请求从连接池借用一条独立连接（WAL + 15s busy timeout）。
写事务一律显式 ``BEGIN IMMEDIATE``，跨线程/跨连接的并发写入由 SQLite
文件锁串行裁定，杜绝多线程共用连接时的事务状态串扰。
"""

import json
import queue
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MAX_ROUNDS = 7


class RoundCapReached(Exception):
    """加试轮已达 MAX_ROUNDS 上限，无法再追加试灯单。"""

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
    """打开一条隔离级别为 None（显式事务）的 SQLite 连接。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path), check_same_thread=False, timeout=15, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # busy_timeout 与 connect(timeout) 双保险：锁竞争时等待而非立即报错
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


class ConnectionPool:
    """按请求借还的 SQLite 连接池。

    每个请求拿到独立连接，请求结束归还；连接数量随并发峰值增长、随后复用，
    避免多线程共享单连接造成的事务嵌套与游标串扰。
    """

    def __init__(self, db_path: str | Path):
        self._db_path = str(db_path)
        self._idle: "queue.Queue[sqlite3.Connection]" = queue.Queue()
        self._all: list[sqlite3.Connection] = []

    def acquire(self) -> sqlite3.Connection:
        try:
            return self._idle.get_nowait()
        except queue.Empty:
            conn = connect(self._db_path)
            self._all.append(conn)
            return conn

    def release(self, conn: sqlite3.Connection) -> None:
        self._idle.put(conn)

    def dispose(self) -> None:
        """关闭全部连接（进程退出/测试模拟重启时调用）。"""
        while True:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            conn.close()
        for conn in self._all:
            try:
                conn.close()
            except sqlite3.ProgrammingError:
                pass
        self._all.clear()


@contextmanager
def transaction(conn: sqlite3.Connection):
    """串行化写事务，保证并发取单/回填的原子性。

    连接以 isolation_level=None 打开，事务边界完全由这里显式控制；
    BEGIN IMMEDIATE 立即取得保留锁，锁竞争时按 busy_timeout 等待，
    拿到锁后看到的一定是已提交的最新数据。
    """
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


def save_result_atomic(conn: sqlite3.Connection, session_id: str, round_no: int,
                       lights_on: list, new_status: str) -> dict:
    """条件写入回填结果并在**同一事务**内落定推断状态。

    并发安全（同轮两台终端同时回填）：
    * 事务以 BEGIN IMMEDIATE 立即取得保留写锁，两个请求只能串行进入；
    * 先在事务内复查 result 是否仍为 NULL——先提交者写入成功并一并更新状态，
      后到者不会覆盖，而是拿到先落库的结果由调用方判定 409/幂等；
    * 回填结果与推断结论同生共死：事务提交前外部只能看到上一完整状态，
      提交后同时看到新结果与新状态，不存在“结果已落库、状态仍旧”的中间态。

    返回 ``{"status": "saved"}`` 或
    ``{"status": "exists", "result": 已存结果 list}``。
    """
    now = utc_now()
    with transaction(conn):
        row = conn.execute(
            "SELECT result FROM rounds WHERE session_id = ? AND round_no = ?",
            (session_id, round_no),
        ).fetchone()
        if row is None:
            raise KeyError(f"轮次不存在: {session_id}#{round_no}")
        if row["result"] is not None:
            # 已有先落库的回填：本事务不做任何写操作，原样退回
            return {"status": "exists", "result": json.loads(row["result"])}
        conn.execute(
            "UPDATE rounds SET result = ?, recorded_at = ? "
            "WHERE session_id = ? AND round_no = ?",
            (json.dumps(lights_on), now, session_id, round_no),
        )
        conn.execute(
            "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, now, session_id),
        )
    return {"status": "saved"}


def get_or_append_round(conn: sqlite3.Connection, session_id: str,
                        lit_channels: list) -> tuple[sqlite3.Row, bool]:
    """原子地“取未回填单，没有则追加加试轮”。

    并发取单时，两个请求可能同时决定追加加试轮；整个检查+插入放在一个
    BEGIN IMMEDIATE 事务里，后到者会看到前者已插入的未回填单并直接复用，
    不会产生重复轮号（UNIQUE 主键冲突）或跳轮。

    返回 ``(round 行, 是否本次新建)``；已达 MAX_ROUNDS 且无未回填单时
    抛 :class:`RoundCapReached`。
    """
    with transaction(conn):
        existing = conn.execute(
            "SELECT * FROM rounds WHERE session_id = ? AND result IS NULL "
            "ORDER BY round_no LIMIT 1",
            (session_id,),
        ).fetchone()
        if existing is not None:
            return existing, False
        row = conn.execute(
            "SELECT total_rounds FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        next_no = row["total_rounds"] + 1
        if next_no > MAX_ROUNDS:
            raise RoundCapReached()
        conn.execute(
            "INSERT INTO rounds (session_id, round_no, lit_channels, "
            "result, recorded_at) VALUES (?, ?, ?, NULL, NULL)",
            (session_id, next_no, json.dumps(lit_channels)),
        )
        conn.execute(
            "UPDATE sessions SET total_rounds = ?, updated_at = ? WHERE id = ?",
            (next_no, utc_now(), session_id),
        )
        new_row = conn.execute(
            "SELECT * FROM rounds WHERE session_id = ? AND round_no = ?",
            (session_id, next_no),
        ).fetchone()
    return new_row, True


def reconcile_statuses(conn: sqlite3.Connection, compute_status) -> int:
    """启动期对账：依据已持久化的回填记录重算每个任务的状态并修正。

    旧版本可能在“回填已提交、状态未及更新”时退出（或外部只恢复了部分
    数据），重启后据此收敛到与记录一致的完整状态，保证重启后只会看到
    完整的旧状态或新状态，不会按过期状态继续发单。返回修正的任务数。

    ``compute_status(session_row, round_rows) -> 'open'|'unique'|'contradiction'``
    由应用层注入，持久化层不依赖推断模块。
    """
    fixed = 0
    for sess_row in conn.execute("SELECT * FROM sessions").fetchall():
        round_rows = list_rounds(conn, sess_row["id"])
        expected = compute_status(sess_row, round_rows)
        if expected != sess_row["status"]:
            with transaction(conn):
                conn.execute(
                    "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
                    (expected, utc_now(), sess_row["id"]),
                )
            fixed += 1
    return fixed
