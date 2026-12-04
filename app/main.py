"""FastAPI 路由：会议录入、排班、实录确认、违规与状态查询。"""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import db
from .models import (
    MAX_INTERPRETERS,
    MAX_SESSIONS,
    ActualIn,
    ActualOut,
    Assignment,
    ConferenceIn,
    ConferenceOut,
    SessionPlan,
    ViolationOut,
)
from .scheduler import (
    Assignment as EngineAssignment,
    Interp,
    WorkState,
    build_plans,
    validate_actual,
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = db.connect()
    db.init_db(conn)
    conn.close()
    yield


app = FastAPI(
    title="同传轮休排班 API",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "录入至多 5 节议程（发言语种 + 听众所需语种）与至多 6 名译员的听译方向，"
        "自动排班：每路最多两次翻译（最多一次串译）、每人每节一路、连译两节休一节。"
        "支持节末实录确认、违规退回、按实录续排与缺班提示。"
    ),
)


def get_conn() -> sqlite3.Connection:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


def _load_domain(conn: sqlite3.Connection, cid: int):
    conf = db.get_conference(conn, cid)
    if conf is None:
        raise HTTPException(404, f"会议 {cid} 不存在")
    rows = db.get_sessions(conn, cid)
    sessions = [
        {
            "slot": r["slot"],
            "title": r["title"],
            "source": r["source"],
            "targets": json.loads(r["targets_json"]),
        }
        for r in rows
    ]
    interp_rows = db.get_interpreters(conn, cid)
    interpreters = [
        Interp(id=r["id"], name=r["name"],
               directions=frozenset(db.get_directions(conn, r["id"])))
        for r in interp_rows
    ]
    return conf, sessions, interpreters


def _recompute(conn: sqlite3.Connection, cid: int,
               sessions: list[dict], interpreters: list[Interp]) -> list[dict]:
    """基于已确认实录重建整场排班，并落库计划。"""
    actual_rows = db.list_actuals(conn, cid)
    actuals: dict[int, list[EngineAssignment]] = {}
    for r in actual_rows:
        actuals[r["slot"]] = [
            EngineAssignment(
                interpreter_id=e["interpreter_id"],
                source=e["source"],
                channel=e["channel"],
                hops=e["hops"],
            )
            for e in json.loads(r["entries_json"])
        ]
    plans = build_plans(sessions, interpreters, actuals)
    for p in plans:
        db.upsert_plan(conn, cid, p["slot"], p)
    return plans


# ---------------- conference ----------------

@app.post("/conferences", response_model=ConferenceOut, status_code=201,
          tags=["会议"])
def create_conference(payload: ConferenceIn, conn=Depends(get_conn)):
    if len(payload.sessions) > MAX_SESSIONS:
        raise HTTPException(422, f"议程最多 {MAX_SESSIONS} 节")
    if len(payload.interpreters) > MAX_INTERPRETERS:
        raise HTTPException(422, f"译员最多 {MAX_INTERPRETERS} 名")
    config = payload.model_dump()
    cid = db.create_conference(
        conn, payload.name, config,
        [s.model_dump() for s in payload.sessions],
        [i.model_dump() for i in payload.interpreters],
    )
    conf, sessions, interpreters = _load_domain(conn, cid)
    plans = _recompute(conn, cid, sessions, interpreters)
    return _conference_out(conf, interpreters)


@app.get("/conferences", tags=["会议"])
def list_conferences(conn=Depends(get_conn)):
    out = []
    for r in db.list_conferences(conn):
        cfg = json.loads(r["config_json"])
        out.append({"id": r["id"], "name": r["name"],
                    "session_count": len(cfg["sessions"]),
                    "interpreter_count": len(cfg["interpreters"]),
                    "created_at": r["created_at"]})
    return out


@app.get("/conferences/{cid}", response_model=ConferenceOut, tags=["会议"])
def get_conference(cid: int, conn=Depends(get_conn)):
    conf, _s, interpreters = _load_domain(conn, cid)
    return _conference_out(conf, interpreters)


def _conference_out(conf: sqlite3.Row, interpreters: list[Interp]) -> dict:
    cfg = json.loads(conf["config_json"])
    return {
        "id": conf["id"],
        "name": conf["name"],
        "sessions": cfg["sessions"],
        "interpreters": [
            {"id": p.id, "name": p.name,
             "directions": [{"source": s, "target": t} for s, t in sorted(p.directions)]}
            for p in interpreters
        ],
        "created_at": conf["created_at"],
    }


# ---------------- plan ----------------

@app.post("/conferences/{cid}/plan", response_model=list[SessionPlan],
          tags=["排班"])
def replan(cid: int, conn=Depends(get_conn)):
    _conf, sessions, interpreters = _load_domain(conn, cid)
    return _recompute(conn, cid, sessions, interpreters)


@app.get("/conferences/{cid}/plan", response_model=list[SessionPlan],
         tags=["排班"])
def get_plan(cid: int, conn=Depends(get_conn)):
    _conf, sessions, interpreters = _load_domain(conn, cid)
    rows = db.get_plans(conn, cid)
    if not rows:
        return _recompute(conn, cid, sessions, interpreters)
    return [json.loads(r["plan_json"]) for r in rows]


# ---------------- actuals ----------------

def _state_before_slot(interpreters: list[Interp],
                       actual_entries: dict[int, list[EngineAssignment]],
                       slot: int) -> WorkState:
    """按已确认实录推进到 slot 之前的译员连译状态。"""
    state = WorkState()
    for s in range(1, slot):
        working = {a.interpreter_id for a in actual_entries.get(s, [])}
        state = state.advance(s, working)
    return state


@app.post("/conferences/{cid}/sessions/{slot}/actual",
          response_model=ActualOut, tags=["实录确认"])
def confirm_actual(cid: int, slot: int, payload: ActualIn,
                   conn=Depends(get_conn)):
    _conf, sessions, interpreters = _load_domain(conn, cid)
    slot_map = {s["slot"]: s for s in sessions}
    if slot not in slot_map:
        raise HTTPException(404, f"节次 {slot} 不存在（共 {len(sessions)} 节）")

    # 必须按节次顺序确认
    for s in range(1, slot):
        if db.get_actual(conn, cid, s) is None:
            raise HTTPException(409, f"须先确认第 {s} 节实录后才能确认第 {slot} 节")
    if db.get_actual(conn, cid, slot) is not None:
        raise HTTPException(409, f"第 {slot} 节实录已确认，不可覆盖（出勤照旧）")

    actual_rows = db.list_actuals(conn, cid)
    known: dict[int, list[EngineAssignment]] = {}
    for r in actual_rows:
        known[r["slot"]] = [
            EngineAssignment(e["interpreter_id"], e["source"], e["channel"], e["hops"])
            for e in json.loads(r["entries_json"])
        ]

    session = slot_map[slot]
    state = _state_before_slot(interpreters, known, slot)
    raw = [e.model_dump() for e in payload.entries]
    result = validate_actual(
        session["source"], session["targets"], raw, interpreters, state
    )

    if not result.ok:
        # 结构性违规：整体退回，不写出勤；此前已确认的出勤不受影响
        for code, detail in result.violations:
            db.add_violation(conn, cid, slot, code, detail, raw)
        raise HTTPException(
            422,
            {"error": "实录校验未通过，已退回且不写出勤",
             "violations": [{"code": c, "detail": d} for c, d in result.violations]},
        )

    # 合法实录：写出勤（即使有缺班也保留），并用它续排
    entries = result.entries
    by_id = {p.id: p for p in interpreters}
    entry_dicts = [a.to_dict(by_id[a.interpreter_id]) for a in entries]
    relay = sorted(a.channel for a in entries if a.relayed)

    prev_working: Optional[set[int]] = None
    if slot > 1:
        prev = known.get(slot - 1)
        if prev is not None:
            prev_working = {a.interpreter_id for a in prev}
    working = {a.interpreter_id for a in entries}
    changes = None if prev_working is None else len(working - prev_working)

    missing = result.missing
    if missing:
        # 缺班留痕（提示性质，不阻断实录确认）
        db.add_violation(
            conn, cid, slot, "shortfall",
            f"合法实录已确认，但听众所需频道未接通：{', '.join(missing)}",
            {"missing_channels": missing, "confirmed_entries": raw},
        )

    db.insert_actual(conn, cid, slot, entry_dicts, relay, missing, changes)
    _recompute(conn, cid, sessions, interpreters)

    saved = db.get_actual(conn, cid, slot)
    return {
        "id": saved["id"],
        "slot": slot,
        "entries": json.loads(saved["entries_json"]),
        "relay_channels": json.loads(saved["relay_json"]),
        "missing_channels": json.loads(saved["missing_json"]),
        "changes_from_prev": saved["changes_from_prev"],
        "confirmed_at": saved["confirmed_at"],
    }


@app.get("/conferences/{cid}/actuals", response_model=list[ActualOut],
         tags=["实录确认"])
def list_actuals(cid: int, conn=Depends(get_conn)):
    _load_domain(conn, cid)
    return [
        {
            "id": r["id"],
            "slot": r["slot"],
            "entries": json.loads(r["entries_json"]),
            "relay_channels": json.loads(r["relay_json"]),
            "missing_channels": json.loads(r["missing_json"]),
            "changes_from_prev": r["changes_from_prev"],
            "confirmed_at": r["confirmed_at"],
        }
        for r in db.list_actuals(conn, cid)
    ]


@app.get("/conferences/{cid}/violations",
         response_model=list[ViolationOut], tags=["违规"])
def get_violations(cid: int, conn=Depends(get_conn)):
    _load_domain(conn, cid)
    return [
        {
            "id": r["id"],
            "conference_id": r["conference_id"],
            "slot": r["slot"],
            "code": r["code"],
            "detail": r["detail"],
            "rejected_payload": json.loads(r["payload_json"]),
            "created_at": r["created_at"],
        }
        for r in db.list_violations(conn, cid)
    ]


@app.get("/conferences/{cid}/status", tags=["状态总览"])
def conference_status(cid: int, conn=Depends(get_conn)):
    """一页看全：排班、已确认实录、缺班、违规。"""
    _conf, sessions, interpreters = _load_domain(conn, cid)
    plans = _recompute(conn, cid, sessions, interpreters)
    actual_slots = {r["slot"] for r in db.list_actuals(conn, cid)}
    violations = db.list_violations(conn, cid)
    shortfalls = [
        {"slot": p["slot"], "missing_channels": p["missing_channels"]}
        for p in plans if p["missing_channels"]
    ]
    return {
        "conference_id": cid,
        "total_slots": len(sessions),
        "confirmed_slots": sorted(actual_slots),
        "plans": plans,
        "shortfalls": shortfalls,
        "violation_count": len(violations),
        "violations": [
            {"slot": r["slot"], "code": r["code"], "detail": r["detail"]}
            for r in violations
        ],
    }
