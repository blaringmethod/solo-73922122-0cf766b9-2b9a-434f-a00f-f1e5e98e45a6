"""Pydantic 请求/响应模型。"""

from typing import Any, Literal

from pydantic import BaseModel, Field

# 灯号/通道号允许整数或字符串，内部原样保留
Identifier = int | str


class CreateSessionRequest(BaseModel):
    lights: list[Identifier] = Field(
        ..., min_length=2, max_length=8, description="2~8 个互不相同的灯号"
    )
    channels: list[Identifier] = Field(
        ..., min_length=2, max_length=8, description="与灯号同数、互不相同的通道号"
    )


class ResultRequest(BaseModel):
    lights_on: list[Identifier] = Field(
        ..., description="本轮实际亮起的灯号；同号只算一次，异值重传退回"
    )


class RoundOut(BaseModel):
    round_no: int
    lit_channels: list[Any]
    result: list[Any] | None
    recorded_at: str | None


class TicketOut(BaseModel):
    session_id: str
    round_no: int
    lit_channels: list[Any]
    remaining_tickets: int
    note: str | None = None


class SessionOut(BaseModel):
    session_id: str
    lights: list[Any]
    channels: list[Any]
    status: Literal["open", "unique", "contradiction"]
    total_rounds: int
    filled_rounds: int
    candidate_count: int
    mapping: dict[Any, Any] | None = None          # status=unique 时给出
    suspected_bad_round: int | None = None         # 推断出的误记轮（1 起，可能为空）
    rounds: list[RoundOut]
