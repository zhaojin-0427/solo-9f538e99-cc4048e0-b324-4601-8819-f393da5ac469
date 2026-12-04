"""Pydantic 请求/响应模型。

语种统一用小写语言代码（如 zh/en/fr/de/ja），方向均为
"听源 -> 译出"，即 (source, target) 表示能听懂 source 并译成 target。
"""
from __future__ import annotations

from typing import Any, List, Optional

from pydantic import BaseModel, Field, field_validator

MAX_SESSIONS = 5
MAX_INTERPRETERS = 6
MAX_HOPS = 2  # 原声 -> 译语，最多经过两次翻译（最多一个中转语）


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
