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
_db_conn: sqlite3.Connection | None = None


def get_conn() -> sqlite3.Connection:
    """惰性建立 SQLite 连接：多 worker / 测试场景均无需额外初始化。"""
    global _db_conn
    if _db_conn is None:
        with _db_lock:
            if _db_conn is None:
                conn = db.connect(DB_PATH)
                db.init_db(conn)
                # 启动期码本自检（码距 >= 3、码长 <= 7）
                for n in range(2, 9):
                    verify_codebook(build_codebook(n))
                _db_conn = conn
    return _db_conn


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    global _db_conn
    if _db_conn is not None:
        _db_conn.close()
        _db_conn = None


app = FastAPI(
    title="试灯 API",
    version="1.0.0",
    description="分轮试灯，在至多一轮误记下查明每盏灯所接通道（一一对应）。",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# 辅助函数
# --------------------------------------------------------------------------- #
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


def _refresh_status(conn, sess: dict, round_rows: list[sqlite3.Row]) -> None:
    """根据当前候选数刷新任务状态。"""
    recorded = _recorded_pairs(round_rows)
    candidates = infer_candidates(
        sess["lights"], sess["channels"], sess["codewords"], recorded
    )
    if len(candidates) == 0:
        new_status = "contradiction"
    elif len(candidates) == 1:
        new_status = "unique"
    else:
        new_status = "open"
    if new_status != sess["status"]:
        db.set_status(conn, sess["id"], new_status)
        sess["status"] = new_status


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
        if sess["total_rounds"] >= db.MAX_ROUNDS:
            raise HTTPException(
                status_code=409,
                detail=f"已试满 {db.MAX_ROUNDS} 轮仍有多解，超出约定容错范围，"
                       "请人工复核回填记录",
            )
        base_rounds = len(build_codebook(len(sess["lights"])))
        extra_index = sess["total_rounds"] - base_rounds
        lit = _extra_round_lit(sess["channels"], extra_index)
        db.append_round(conn, session_id, lit)
        round_rows = db.list_rounds(conn, session_id)
        row = db.first_unfilled_round(conn, session_id)
        note = "计划轮次仍有多解，自动追加加试轮"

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
        previous = json.loads(row["result"])
        if set(previous) == set(incoming):
            # 同号同结果重传：幂等，只算一次，不重复落库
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

    db.save_result(conn, session_id, round_no, incoming)
    round_rows = db.list_rounds(conn, session_id)
    _refresh_status(conn, sess, round_rows)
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
