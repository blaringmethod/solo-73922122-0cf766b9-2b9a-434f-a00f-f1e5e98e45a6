"""FastAPI 试灯服务。

流程
----
1. POST /sessions          录入灯号/通道号，生成整套试灯单（最多 6 轮）。
2. POST /sessions/{id}/ticket
       取当前未回填的试灯单（同一未回填单重复取返回原单，不跳轮）。
3. POST /sessions/{id}/rounds/{no}/result
       灯光师凭单号回填亮起的灯号；同号同结果重传幂等，异值重传 409 退回。
4. GET  /sessions/{id}     查看进度：多解继续试灯、唯一给出对照表、无解报矛盾。

推断模型：至多一轮整份记录有误（见 app/codes.py 的容错证明）。

并发与崩溃一致性
----------------
* 同轮回填由 ``BEGIN IMMEDIATE`` 写事务串行裁定：先落库者保留，异值后到者
  收到 409；亮灯号集合相同的重传仍按幂等返回成功，不产生重复记录。
* 推断在写事务之外完成，不持锁、不阻塞其他任务回填；回填结果与推断结论在
  同一事务内一起生效。进程在落库前/事务提交前退出，重启后仍是完整旧状态，
  该轮可重新提交；提交后则同时可见新结果与新状态，不会出现“记录已收、
  结论仍旧”导致的误发单。
* 启动期按已持久化记录对账重算状态，重启后只会看到完整的旧状态或新状态；
  一旦结论为记录矛盾，取单接口持续 409 停发。
"""

import json
import os
import sqlite3
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException

from . import db
from .codes import build_codebook, verify_codebook
from .schemas import (
    CreateSessionRequest,
    ResultRequest,
    RoundOut,
    SessionOut,
    TicketOut,
)
from .solver import infer_candidates, mismatching_rounds

DB_PATH = os.environ.get("LIGHTTEST_DB", "data/lighttest.db")

_db_lock = threading.Lock()
_pool: db.ConnectionPool | None = None


def _get_pool() -> db.ConnectionPool:
    """惰性建立连接池并完成一次性建表/码本自检。"""
    global _pool
    if _pool is None:
        with _db_lock:
            if _pool is None:
                pool = db.ConnectionPool(DB_PATH)
                conn = pool.acquire()
                try:
                    db.init_db(conn)
                    # 启动期码本自检（码距 >= 3、码长 <= 7）
                    for n in range(2, 9):
                        verify_codebook(build_codebook(n))
                finally:
                    pool.release(conn)
                _pool = pool
    return _pool


def get_conn():
    """FastAPI 依赖：每请求借用一条独立连接，响应后归还连接池。"""
    pool = _get_pool()
    conn = pool.acquire()
    try:
        yield conn
    finally:
        pool.release(conn)


def reset_pool() -> None:
    """关闭并丢弃连接池（测试模拟进程重启用）；下次请求按同一库文件重建。"""
    global _pool
    with _db_lock:
        if _pool is not None:
            _pool.dispose()
        _pool = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动期对账：把“回填已落库但推断结论未及落定”的残留状态收敛到与
    # 记录一致的完整状态，保证重启后只可能看到完整的旧状态或新状态。
    pool = _get_pool()
    conn = pool.acquire()
    try:
        db.reconcile_statuses(conn, _recompute_status)
    finally:
        pool.release(conn)
    yield
    reset_pool()


app = FastAPI(
    title="试灯 API",
    version="1.0.0",
    description="分轮试灯，在至多一轮误记下查明每盏灯所接通道（一一对应）。",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# 辅助函数
# --------------------------------------------------------------------------- #
class _MemoryRow:
    """内存行：让事务外的假设性推断复用只做键访问的记录读取逻辑。"""

    def __init__(self, data: dict):
        self._data = data

    def __getitem__(self, key):
        return self._data[key]


def _row_session(row: sqlite3.Row) -> dict:
    channels = json.loads(row["channels"])
    codeword_list = json.loads(row["codewords"])  # 与 channels 同序的码字数组
    return {
        "id": row["id"],
        "lights": json.loads(row["lights"]),
        "channels": channels,
        # 推断器按通道号查码字：重建为 dict（键类型与通道号一致）
        "codewords": dict(zip(channels, codeword_list)),
        "total_rounds": row["total_rounds"],
        "status": row["status"],
    }


def _require_session(conn, session_id: str) -> tuple[dict, list[sqlite3.Row]]:
    row = db.get_session(conn, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="试灯任务不存在")
    return _row_session(row), db.list_rounds(conn, session_id)


def _recorded_pairs(round_rows: list[sqlite3.Row]):
    pairs = []
    for r in round_rows:
        if r["result"] is not None:
            pairs.append((r["round_no"] - 1, frozenset(json.loads(r["result"]))))
    return pairs


def _rounds_out(round_rows: list[sqlite3.Row]) -> list[RoundOut]:
    return [
        RoundOut(
            round_no=r["round_no"],
            lit_channels=json.loads(r["lit_channels"]),
            result=json.loads(r["result"]) if r["result"] is not None else None,
            recorded_at=r["recorded_at"],
        )
        for r in round_rows
    ]


def _extra_round_lit(channels: list, extra_index: int) -> list:
    """超出码本后的加试轮：确定性二分序列。

    以通道顺序的下标 bit(extra_index) 决定点亮，集合逐轮不同，配合枚举
    推断继续二分候选排列。最多只会用到 1 轮（码本最多 6 轮，上限 7 轮）。
    """
    return [ch for i, ch in enumerate(channels) if (i >> extra_index) & 1]


def _build_snapshot(conn, sess: dict, round_rows: list[sqlite3.Row]) -> SessionOut:
    recorded = _recorded_pairs(round_rows)
    candidates = infer_candidates(
        sess["lights"], sess["channels"], sess["codewords"], recorded
    )
    mapping = None
    suspected = None
    if len(candidates) == 1:
        mapping = candidates[0]
        bad = mismatching_rounds(mapping, sess["codewords"],
                                 sess["lights"], recorded)
        suspected = bad[0] + 1 if bad else None
    return SessionOut(
        session_id=sess["id"],
        lights=sess["lights"],
        channels=sess["channels"],
        status=sess["status"],
        total_rounds=sess["total_rounds"],
        filled_rounds=len(recorded),
        candidate_count=len(candidates),
        mapping=mapping,
        suspected_bad_round=suspected,
        rounds=_rounds_out(round_rows),
    )


def _compute_status(sess: dict, round_rows: list[sqlite3.Row]) -> str:
    """根据当前回填记录推断任务状态（纯计算，不落库）。"""
    recorded = _recorded_pairs(round_rows)
    candidates = infer_candidates(
        sess["lights"], sess["channels"], sess["codewords"], recorded
    )
    if len(candidates) == 0:
        return "contradiction"
    if len(candidates) == 1:
        return "unique"
    return "open"


def _recompute_status(sess_row: sqlite3.Row,
                      round_rows: list[sqlite3.Row]) -> str:
    """供启动期对账调用：输入原始行，返回应有的状态。"""
    return _compute_status(_row_session(sess_row), round_rows)


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #
@app.post("/sessions", status_code=201, response_model=SessionOut,
          summary="创建试灯任务并生成整套试灯单")
def create_session(payload: CreateSessionRequest,
                   conn: sqlite3.Connection = Depends(get_conn)):
    if len(payload.lights) != len(payload.channels):
        raise HTTPException(
            status_code=422,
            detail="灯号与通道数量必须相同（实接一灯一路）",
        )
    if len(set(payload.lights)) != len(payload.lights):
        raise HTTPException(status_code=422, detail="灯号存在重复")
    if len(set(payload.channels)) != len(payload.channels):
        raise HTTPException(status_code=422, detail="通道号存在重复")

    lights = list(payload.lights)
    channels = list(payload.channels)
    codebook = build_codebook(len(lights))
    # 落库用与 channels 同序的码字数组，避免 JSON 对象键被强制转字符串
    session_id = db.create_session(
        conn,
        lights=lights,
        channels=channels,
        codewords=codebook,
        total_rounds=len(codebook[0]),
    )
    sess, round_rows = _require_session(conn, session_id)
    return _build_snapshot(conn, sess, round_rows)


@app.post("/sessions/{session_id}/ticket", response_model=TicketOut,
          summary="取一张试灯单（未回填时重复取返回原单）")
def get_ticket(session_id: str,
               conn: sqlite3.Connection = Depends(get_conn)):
    sess, round_rows = _require_session(conn, session_id)

    if sess["status"] == "contradiction":
        raise HTTPException(
            status_code=409,
            detail="记录矛盾：没有任何一一接法能与回填记录相容（至多容忍 1 轮误记）",
        )

    row = db.first_unfilled_round(conn, session_id)
    if row is not None:
        lit = json.loads(row["lit_channels"])
        note = None
        if sess["status"] == "unique":
            note = "接法已唯一，剩余试灯单仅用于复核；对照表见 GET 接口"
    else:
        # 所有单据已回填
        if sess["status"] == "unique":
            raise HTTPException(
                status_code=409,
                detail="接法已唯一且试灯单已全部回填，"
                       "可在 GET /sessions/{session_id} 查看对照表",
            )
        # 计划轮次已填满但仍多解（说明 >= 2 轮记录有问题）：在 7 轮上限内加试
        base_rounds = len(build_codebook(len(sess["lights"])))
        extra_index = sess["total_rounds"] - base_rounds
        lit = _extra_round_lit(sess["channels"], extra_index)
        try:
            # 原子检查/追加：并发取单时后到者复用前者刚插入的同一轮，不跳轮
            row, created = db.get_or_append_round(conn, session_id, lit)
        except db.RoundCapReached:
            raise HTTPException(
                status_code=409,
                detail=f"已试满 {db.MAX_ROUNDS} 轮仍有多解，超出约定容错范围，"
                       "请人工复核回填记录",
            )
        lit = json.loads(row["lit_channels"])
        note = "计划轮次仍有多解，自动追加加试轮" if created else None

    remaining = db.MAX_ROUNDS - row["round_no"]
    return TicketOut(
        session_id=session_id,
        round_no=row["round_no"],
        lit_channels=lit,
        remaining_tickets=remaining,
        note=note,
    )


@app.post("/sessions/{session_id}/rounds/{round_no}/result",
          response_model=SessionOut,
          summary="回填某轮亮起的灯号")
def submit_result(session_id: str, round_no: int, payload: ResultRequest,
                  conn: sqlite3.Connection = Depends(get_conn)):
    sess, round_rows = _require_session(conn, session_id)

    if round_no < 1 or round_no > sess["total_rounds"]:
        raise HTTPException(
            status_code=404,
            detail=f"轮号超出范围（1..{sess['total_rounds']}）",
        )
    if len(payload.lights_on) != len(set(payload.lights_on)):
        raise HTTPException(status_code=422, detail="回填灯号存在重复")
    unknown = set(payload.lights_on) - set(sess["lights"])
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"回填了未登记的灯号: {sorted(unknown, key=str)}",
        )

    row = db.get_round(conn, session_id, round_no)
    assert row is not None
    incoming = list(payload.lights_on)

    if row["result"] is not None:
        # 快速路径：已回填轮的幂等/冲突判定（并发场景下最终以原子写入的复查为准）
        previous = json.loads(row["result"])
        if set(previous) == set(incoming):
            return _build_snapshot(conn, sess, round_rows)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "异值重传退回：该轮已有不同的回填结果",
                "round_no": round_no,
                "existing": previous,
                "rejected": incoming,
            },
        )

    # 推断在写事务之外完成（仅读内存中的会话/记录），耗时再长也不会阻塞
    # 其他任务回填；同任务的并发请求随后由 BEGIN IMMEDIATE 串行裁定。
    prospective = [
        {"round_no": r["round_no"], "result": r["result"]}
        for r in round_rows
    ]
    for item in prospective:
        if item["round_no"] == round_no:
            item["result"] = json.dumps(incoming)
            break
    new_status = _compute_status(sess, [_MemoryRow(item) for item in prospective])

    # 回填结果与推断结论在同一事务里一起生效：要么都不出现（进程此刻退出，
    # 重启后仍是完整旧状态，可重新提交），要么同时出现（完整新状态）。
    outcome = db.save_result_atomic(
        conn, session_id, round_no, incoming, new_status
    )
    if outcome["status"] == "exists":
        # 并发落败：另一请求已先落库。同值集合 => 幂等成功；异值 => 409，
        # 先落库的那份保留，绝不覆盖。
        previous = outcome["result"]
        if set(previous) == set(incoming):
            round_rows = db.list_rounds(conn, session_id)
            return _build_snapshot(conn, sess, round_rows)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "异值并发回填退回：该轮已被另一请求先落库",
                "round_no": round_no,
                "existing": previous,
                "rejected": incoming,
            },
        )

    round_rows = db.list_rounds(conn, session_id)
    sess["status"] = new_status
    return _build_snapshot(conn, sess, round_rows)


@app.get("/sessions/{session_id}", response_model=SessionOut,
         summary="查看任务进度与推断结果")
def get_session(session_id: str,
                conn: sqlite3.Connection = Depends(get_conn)):
    sess, round_rows = _require_session(conn, session_id)
    return _build_snapshot(conn, sess, round_rows)


@app.get("/health", summary="健康检查")
def health():
    return {"status": "ok"}
