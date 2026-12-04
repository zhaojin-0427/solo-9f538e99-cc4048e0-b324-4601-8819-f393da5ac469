"""Pydantic 请求/响应模型。

语种统一用小写语言代码（如 zh/en/fr/de/ja），方向均为
"听源 -> 译出"，即 (source, target) 表示能听懂 source 并译成 target。
"""
from __future__ import annotations

from typing import Any, List, Optional

from pydantic import BaseModel, Field, StrictInt, field_validator

MAX_SESSIONS = 5
MAX_INTERPRETERS = 6
MAX_HOPS = 2  # 原声 -> 译语，最多经过两次翻译（最多一个中转语）
MAX_SETTLE_SLOTS = MAX_SESSIONS


def _lang(v: str) -> str:
    v = (v or "").strip().lower()
    if not v:
        raise ValueError("语种代码不能为空")
    if len(v) > 16:
        raise ValueError("语种代码过长")
    return v


class Direction(BaseModel):
    """一个听译方向：能听 source、译出 target。"""

    source: str
    target: str

    @field_validator("source", "target")
    @classmethod
    def _norm(cls, v: str) -> str:
        return _lang(v)


class InterpreterIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    directions: List[Direction] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("译员姓名不能为空")
        return v


class SessionIn(BaseModel):
    """一节议程：source 为发言原声语种，targets 为听众所需语种。"""

    title: str = Field(default="", max_length=128)
    source: str
    targets: List[str] = Field(default_factory=list)

    @field_validator("source")
    @classmethod
    def _src(cls, v: str) -> str:
        return _lang(v)

    @field_validator("targets")
    @classmethod
    def _targets(cls, v: List[str]) -> List[str]:
        out: list[str] = []
        for t in v:
            t = _lang(t)
            if t not in out:
                out.append(t)
        return out


class ConferenceIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    sessions: List[SessionIn] = Field(max_length=MAX_SESSIONS)
    interpreters: List[InterpreterIn] = Field(max_length=MAX_INTERPRETERS)

    @field_validator("sessions")
    @classmethod
    def _sessions(cls, v: List[SessionIn]) -> List[SessionIn]:
        if not v:
            raise ValueError("至少需要 1 节议程")
        return v

    @field_validator("interpreters")
    @classmethod
    def _interpreters(cls, v: List[InterpreterIn]) -> List[InterpreterIn]:
        if not v:
            raise ValueError("至少需要 1 名译员")
        return v


class Assignment(BaseModel):
    """排班/实录中的一路口译。

    source 为该译员的听源：等于本节原声表示一线直听，
    否则表示听另一路译语（串译）。channel 为最终译出频道语种。
    """

    interpreter_id: int
    interpreter_name: str
    source: str
    channel: str
    hops: int = Field(ge=1, le=MAX_HOPS, description="距原声的翻译次数：1=直听，2=一次串译")
    relayed: bool = Field(description="该频道是否经串译（hops=2）")


class SessionPlan(BaseModel):
    slot: int
    title: str
    floor_source: str = Field(description="本节发言原声语种")
    required_targets: List[str]
    assignments: List[Assignment]
    relay_channels: List[str] = Field(description="使用了串译的频道语种")
    auxiliary_channels: List[str] = Field(description="仅为串译中转、不在听众需求内的频道")
    missing_channels: List[str] = Field(description="排不齐的听众频道（缺班）")
    changes_from_prev: Optional[int] = Field(description="相对上一节实际上/计划的换人次数；首节为 null")
    feasible: bool


class ConferenceOut(BaseModel):
    id: int
    name: str
    sessions: List[SessionIn]
    interpreters: List[dict]
    created_at: str


class ActualEntryIn(BaseModel):
    """一节结束后登记的一路实际上岗。"""

    interpreter_id: int
    source: str
    channel: str

    @field_validator("source", "channel")
    @classmethod
    def _norm(cls, v: str) -> str:
        return _lang(v)


class ActualIn(BaseModel):
    entries: List[ActualEntryIn] = Field(default_factory=list)


class ViolationOut(BaseModel):
    id: int
    conference_id: int
    slot: int
    code: str
    detail: str
    rejected_payload: Any
    created_at: str


class ActualOut(BaseModel):
    id: int
    slot: int
    entries: List[Assignment]
    relay_channels: List[str]
    missing_channels: List[str]
    changes_from_prev: Optional[int]
    confirmed_at: str


# ---------------- 财务：预算与按节劳务费结算 ----------------

class BudgetIn(BaseModel):
    """每场会议登记一次的劳务费预算与单价（金额均为整数分）。"""

    total_budget: StrictInt = Field(ge=0, description="本场劳务费总预算（整数分）")
    direct_price: StrictInt = Field(ge=0, description="直听原声（直译）每路单价（整数分）")
    relay_price: StrictInt = Field(ge=0, description="听译语（串译）每路单价（整数分）")


class FeeLineOut(BaseModel):
    interpreter_id: int
    interpreter_name: str
    slot: int
    source: str
    channel: str
    hops: int
    kind: str = Field(description="direct=直听原声直译；relay=听译语串译")
    unit_price: int
    amount: int


class SettledSlotOut(BaseModel):
    slot: int
    fee_total: int = Field(description="本节应付合计（整数分），须付齐才入账")
    deducted_now: bool = Field(description="本次请求是否真的发生扣款；重报已结节为 false")
    settled_at: str
    lines: List[FeeLineOut]


class UnsettledSlotOut(BaseModel):
    slot: int
    reason: str = Field(
        description="actual_not_confirmed=实录未确认（待结）；"
                    "insufficient_balance=余额不足付齐整节；"
                    "slot_not_found=节次不存在"
    )
    detail: str
    fee_total: Optional[int] = Field(
        default=None, description="若可计价则给出本节应付额（整数分），供财务重选"
    )
    lines: List[FeeLineOut] = Field(default_factory=list)


class InterpreterFeeOut(BaseModel):
    interpreter_id: int
    interpreter_name: str
    total_amount: int
    line_count: int


class BudgetOut(BaseModel):
    conference_id: int
    total_budget: int
    direct_price: int
    relay_price: int
    spent_amount: int
    balance: int
    settled_slots: List[int]
    registered_at: str


class SettlementIn(BaseModel):
    slots: List[int] = Field(min_length=1, max_length=MAX_SETTLE_SLOTS,
                             description="本次合报结算的节次列表")
    mode: str = Field(
        default="partial",
        description="partial=余额只够部分时先结清能付的节次；"
                    "all_or_none=余额不能付齐全批则整批退回",
    )

    @field_validator("slots")
    @classmethod
    def _slots(cls, v: List[int]) -> List[int]:
        if any(s < 1 for s in v):
            raise ValueError("节次号必须 >= 1")
        if len(set(v)) != len(v):
            raise ValueError("节次列表存在重复")
        return v

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if v not in ("partial", "all_or_none"):
            raise ValueError("mode 仅支持 partial 或 all_or_none")
        return v


class SettlementResultOut(BaseModel):
    conference_id: int
    mode: str
    total_budget: int
    direct_price: int
    relay_price: int
    spent_amount: int
    balance: int
    settled: List[SettledSlotOut]
    unsettled: List[UnsettledSlotOut]
    interpreter_totals: List[InterpreterFeeOut] = Field(
        description="截至本次请求后，本场已结明细按译员汇总的金额（整数分）"
    )
    rejected_whole_batch: bool = Field(
        description="all_or_none 模式下余额不足、整批退回时为 true"
    )
