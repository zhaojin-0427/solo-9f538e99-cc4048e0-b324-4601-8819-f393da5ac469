"""FastAPI 路由：会议录入、排班、实录确认、违规、状态查询与劳务费结算。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Optional

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import billing, db
from .models import (
    MAX_INTERPRETERS,
    MAX_SESSIONS,
    ActualIn,
    ActualOut,
    Assignment,
    BudgetIn,
    BudgetOut,
    ConferenceIn,
    ConferenceOut,
    SessionPlan,
    SettlementIn,
    SettlementResultOut,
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
    title="同传轮休排班与劳务费结算 API",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "录入至多 5 节议程（发言语种 + 听众所需语种）与至多 6 名译员的听译方向，"
        "自动排班：每路最多两次翻译（最多一次串译）、每人每节一路、连译两节休一节。"
        "支持节末实录确认、违规退回、按实录续排与缺班提示。"
        "财务侧每场会议登记一次总预算与直译/串译单价（整数分），"
        "按已确认实录逐节结算劳务费：直听按直译价、串译按串译价（中转译员同样计费），"
        "整节付齐才入账，余额只够部分可部分结清或整批退回，并发结算受本场总预算约束。"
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
    """一页看全：排班、已确认实录、缺班、违规、预算与已结节次。"""
    _conf, sessions, interpreters = _load_domain(conn, cid)
    plans = _recompute(conn, cid, sessions, interpreters)
    actual_slots = {r["slot"] for r in db.list_actuals(conn, cid)}
    violations = db.list_violations(conn, cid)
    shortfalls = [
        {"slot": p["slot"], "missing_channels": p["missing_channels"]}
        for p in plans if p["missing_channels"]
    ]
    status = {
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
    budget = db.get_budget(conn, cid)
    if budget is not None:
        settlements = db.list_settlements(conn, cid)
        spent = sum(r["fee_total"] for r in settlements)
        status["budget"] = {
            "total_budget": budget["total_budget"],
            "direct_price": budget["direct_price"],
            "relay_price": budget["relay_price"],
            "spent_amount": spent,
            "balance": budget["total_budget"] - spent,
            "settled_slots": [r["slot"] for r in settlements],
            "registered_at": budget["registered_at"],
        }
    else:
        status["budget"] = None
    return status


# ---------------- 财务：预算与劳务费结算 ----------------

def _budget_or_409(conn: sqlite3.Connection, cid: int) -> sqlite3.Row:
    budget = db.get_budget(conn, cid)
    if budget is None:
        raise HTTPException(409, f"会议 {cid} 尚未登记劳务费预算，请先调用预算登记接口")
    return budget


def _settled_out(row: sqlite3.Row, deducted_now: bool) -> dict:
    return {
        "slot": row["slot"],
        "fee_total": row["fee_total"],
        "deducted_now": deducted_now,
        "settled_at": row["settled_at"],
        "lines": json.loads(row["lines_json"]),
    }


def _interpreter_totals(conn: sqlite3.Connection, cid: int) -> list[dict]:
    """截至当前，本场全部已结明细按译员汇总（重启后仍可复算）。"""
    all_lines: list[billing.FeeLine] = []
    for r in db.list_settlements(conn, cid):
        for e in json.loads(r["lines_json"]):
            all_lines.append(billing.FeeLine(
                interpreter_id=e["interpreter_id"],
                interpreter_name=e["interpreter_name"],
                slot=r["slot"], source=e["source"], channel=e["channel"],
                hops=e["hops"], kind=e["kind"],
                unit_price=e["unit_price"], amount=e["amount"],
            ))
    return billing.sum_by_interpreter(all_lines)


def _budget_view(conn: sqlite3.Connection, cid: int) -> dict:
    budget = _budget_or_409(conn, cid)
    spent = db.spent_amount(conn, cid)
    return {
        "conference_id": cid,
        "total_budget": budget["total_budget"],
        "direct_price": budget["direct_price"],
        "relay_price": budget["relay_price"],
        "spent_amount": spent,
        "balance": budget["total_budget"] - spent,
        "settled_slots": [r["slot"] for r in db.list_settlements(conn, cid)],
        "registered_at": budget["registered_at"],
    }


@app.post("/conferences/{cid}/budget", response_model=BudgetOut, status_code=201,
          tags=["财务结算"])
def register_budget(cid: int, payload: BudgetIn, conn=Depends(get_conn)):
    """每场会议登记一次总预算和直译/串译单价（金额整数分），不可重复登记。"""
    _load_domain(conn, cid)  # 会议不存在 -> 404
    if db.get_budget(conn, cid) is not None:
        raise HTTPException(409, f"会议 {cid} 已登记预算，本场预算只允许登记一次")
    db.insert_budget(conn, cid, payload.total_budget,
                     payload.direct_price, payload.relay_price)
    return _budget_view(conn, cid)


@app.get("/conferences/{cid}/budget", response_model=BudgetOut, tags=["财务结算"])
def get_budget(cid: int, conn=Depends(get_conn)):
    _load_domain(conn, cid)
    return _budget_view(conn, cid)


@app.post("/conferences/{cid}/settlements", response_model=SettlementResultOut,
          tags=["财务结算"])
def settle_sessions(cid: int, payload: SettlementIn, conn=Depends(get_conn)):
    """按已确认实录合报结算一节或多节劳务费。

    - 仅已确认实录的节次可结，未确认的列入未结原因 actual_not_confirmed（待结）；
    - 每节须整节付齐才入账；已结节次重报返回原明细且不重复扣款；
    - partial：余额只够付其中一部分时，先结清付得起的节次；
    - all_or_none：余额不能付齐全批待结节次时，整批退回、不扣任何款项；
    - 并发请求经 BEGIN IMMEDIATE 写锁串行化，始终守住本场总预算。
    """
    _conf, sessions, _interps = _load_domain(conn, cid)
    valid_slots = {s["slot"] for s in sessions}
    for slot in payload.slots:
        if slot not in valid_slots:
            raise HTTPException(404, f"节次 {slot} 不存在（本场共 {len(sessions)} 节）")

    request_id = uuid.uuid4().hex
    try:
        # 入口即取写锁：并发结算在此排队，保证余额读取与扣款在同一临界区内
        with db.immediate_transaction(conn):
            budget = _budget_or_409(conn, cid)
            direct_price, relay_price = budget["direct_price"], budget["relay_price"]
            spent = db.spent_amount(conn, cid)
            balance = budget["total_budget"] - spent

            # 1) 逐节计价：已结 / 未确认 / 可结（含费用明细）
            priced: list[dict] = []
            settled_out: list[dict] = []
            unsettled: list[dict] = []
            for slot in payload.slots:
                prior = db.get_settlement(conn, cid, slot)
                if prior is not None:
                    settled_out.append(_settled_out(prior, deducted_now=False))
                    continue
                actual = db.get_actual(conn, cid, slot)
                if actual is None:
                    unsettled.append({
                        "slot": slot,
                        "reason": "actual_not_confirmed",
                        "detail": f"第 {slot} 节实录尚未确认，待确认后才能结算",
                        "fee_total": None,
                        "lines": [],
                    })
                    continue
                entries = json.loads(actual["entries_json"])
                lines, fee_total = billing.slot_fee(
                    slot, entries, direct_price, relay_price
                )
                priced.append({
                    "slot": slot,
                    "fee_total": fee_total,
                    "lines": [ln.to_dict() for ln in lines],
                })

            # 2) 按模式判定扣款。只对本次新结的 priced 节次占用余额；
            #    已结节次重报不重复扣款，也不再占用预算。
            newly_settled: list[dict] = []
            rejected = False
            if priced:
                if payload.mode == "all_or_none":
                    need = sum(p["fee_total"] for p in priced)
                    if need > balance:
                        rejected = True
                        for p in priced:
                            unsettled.append({
                                "slot": p["slot"],
                                "reason": "insufficient_balance",
                                "detail": (
                                    f"all_or_none 整批退回：待结合计 {need} 分，"
                                    f"当前余额仅 {balance} 分，差额 {need - balance} 分"
                                ),
                                "fee_total": p["fee_total"],
                                "lines": p["lines"],
                            })
                    else:
                        for p in priced:
                            db.insert_settlement(
                                conn, cid, p["slot"], p["fee_total"], p["lines"],
                                request_id,
                            )
                            row = db.get_settlement(conn, cid, p["slot"])
                            newly_settled.append(_settled_out(row, deducted_now=True))
                            balance -= p["fee_total"]
                else:  # partial：按请求顺序逐节尝试，付不起的跳过并继续后面的节
                    for p in priced:
                        if p["fee_total"] <= balance:
                            db.insert_settlement(
                                conn, cid, p["slot"], p["fee_total"], p["lines"],
                                request_id,
                            )
                            row = db.get_settlement(conn, cid, p["slot"])
                            newly_settled.append(_settled_out(row, deducted_now=True))
                            balance -= p["fee_total"]
                        else:
                            unsettled.append({
                                "slot": p["slot"],
                                "reason": "insufficient_balance",
                                "detail": (
                                    f"本节应付 {p['fee_total']} 分，当前余额仅 "
                                    f"{balance} 分，无法整节付齐，留待财务重选"
                                ),
                                "fee_total": p["fee_total"],
                                "lines": p["lines"],
                            })

            # 3) 出参：已结（新扣 + 重报原明细）保持请求顺序，未结同理
            settled_rows = {r["slot"]: r for r in db.list_settlements(conn, cid)}
            settled: list[dict] = []
            for slot in payload.slots:
                if slot in settled_rows and not any(
                    u["slot"] == slot for u in unsettled
                ):
                    row = settled_rows[slot]
                    deducted = any(s["slot"] == slot for s in newly_settled)
                    settled.append(_settled_out(row, deducted_now=deducted))

            final_spent = db.spent_amount(conn, cid)
            result = {
                "conference_id": cid,
                "mode": payload.mode,
                "total_budget": budget["total_budget"],
                "direct_price": direct_price,
                "relay_price": relay_price,
                "spent_amount": final_spent,
                "balance": budget["total_budget"] - final_spent,
                "settled": settled,
                "unsettled": unsettled,
                "interpreter_totals": _interpreter_totals(conn, cid),
                "rejected_whole_batch": rejected,
            }
    except sqlite3.OperationalError as exc:  # 锁等待超时等
        raise HTTPException(409, f"结算冲突，请重试：{exc}") from exc

    if rejected:
        # 事务已回滚、未扣任何款项；用 409 表达整批退回，正文仍给出完整对账信息
        raise HTTPException(409, {
            "error": "all_or_none 余额不足，整批退回未扣款",
            "result": result,
        })
    return result


@app.get("/conferences/{cid}/settlements", tags=["财务结算"])
def list_settlements(cid: int, conn=Depends(get_conn)):
    """查询本场全部已结明细（落库持久化，服务重启后仍可查）。"""
    _load_domain(conn, cid)
    rows = db.list_settlements(conn, cid)
    budget = db.get_budget(conn, cid)
    spent = sum(r["fee_total"] for r in rows)
    return {
        "conference_id": cid,
        "budget_registered": budget is not None,
        "total_budget": budget["total_budget"] if budget else None,
        "direct_price": budget["direct_price"] if budget else None,
        "relay_price": budget["relay_price"] if budget else None,
        "spent_amount": spent,
        "balance": (budget["total_budget"] - spent) if budget else None,
        "settled_slots": [r["slot"] for r in rows],
        "settlements": [
            {
                "slot": r["slot"],
                "fee_total": r["fee_total"],
                "request_id": r["request_id"],
                "settled_at": r["settled_at"],
                "lines": json.loads(r["lines_json"]),
            }
            for r in rows
        ],
        "interpreter_totals": _interpreter_totals(conn, cid),
    }
