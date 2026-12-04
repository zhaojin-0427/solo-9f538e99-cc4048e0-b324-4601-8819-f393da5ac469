"""排班引擎（纯函数，不依赖数据库）。

规则：
1. 每节有一个原声语种 floor；每个听众所需语种 target != floor 都要接通一路。
2. 一路 = 一名译员听 source 译出 channel。source == floor 为直听（1 跳）；
   source 为另一路频道则为串译，链路 floor -> pivot -> channel 共 2 跳，
   即最多经过两次翻译，不允许更深链路。
3. 每名译员每节最多译一路；连译两节后下一节必须休息（forced_rest）。
4. 译员必须具备对应 (source, channel) 听译方向。
5. 找不到全员方案时按"最少缺班 -> 最少串译 -> 最少换人 -> 最少用人"给出
   尽力方案，缺的频道写入 missing_channels，不丢弃任何已有实录。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

MAX_HOPS = 2


@dataclass(frozen=True)
class Interp:
    id: int
    name: str
    directions: frozenset[tuple[str, str]]


@dataclass
class WorkState:
    """某节开排前译员的累计状态。"""

    consecutive: dict[int, int] = field(default_factory=dict)  # 已连续工作节数
    last_slot_worked: dict[int, int] = field(default_factory=dict)

    def forced_rest(self, slot: int) -> set[int]:
        return {i for i, c in self.consecutive.items() if c >= 2}

    def advance(self, slot: int, working: set[int]) -> "WorkState":
        nxt = WorkState(dict(self.consecutive), dict(self.last_slot_worked))
        for iid in working:
            nxt.consecutive[iid] = self.consecutive.get(iid, 0) + 1 if (
                self.last_slot_worked.get(iid) == slot - 1
            ) else 1
            nxt.last_slot_worked[iid] = slot
        for iid in set(self.consecutive) - working:
            # 本节休息，连续计数清零
            nxt.consecutive[iid] = 0
        return nxt


@dataclass
class Assignment:
    interpreter_id: int
    source: str
    channel: str
    hops: int

    @property
    def relayed(self) -> bool:
        return self.hops == 2

    def to_dict(self, interp: Interp) -> dict:
        return {
            "interpreter_id": interp.id,
            "interpreter_name": interp.name,
            "source": self.source,
            "channel": self.channel,
            "hops": self.hops,
            "relayed": self.relayed,
        }


@dataclass
class SlotSolution:
    slot: int
    assignments: list[Assignment]
    # 已确定来源的频道 -> (来源语种, 跳数)
    channel_depth: dict[str, tuple[str, int]]
    missing: list[str]
    auxiliary: list[str]

    @property
    def feasible(self) -> bool:
        return not self.missing

    def used_ids(self) -> set[int]:
        return {a.interpreter_id for a in self.assignments}

    def relay_channels(self) -> list[str]:
        return sorted(a.channel for a in self.assignments if a.relayed)


def _candidates(interp: Interp, source_lang: str, target_lang: str, hops: int) -> bool:
    return hops <= MAX_HOPS and (source_lang, target_lang) in interp.directions


def solve_slot(
    slot: int,
    floor: str,
    required: list[str],
    interpreters: list[Interp],
    state: WorkState,
    prev_working: Optional[set[int]],
) -> SlotSolution:
    """回溯求单节最优（尽力）方案。

    评分元组越小越优：(缺班频道数, 串译路数, 换人数, 上岗人数)。
    辅助中转频道（pivot 不在 required 内）同样计入串译/用人，仅在需要时引入。
    """
    targets = [t for t in dict.fromkeys(required) if t != floor]
    rest = state.forced_rest(slot)
    by_id = {p.id: p for p in interpreters}

    best: Optional[SlotSolution] = None
    best_score: tuple[int, int, int, int] | None = None

    # channel -> (source, hops)；floor 自身深度为 0
    depth: dict[str, tuple[str, int]] = {floor: (floor, 0)}
    chosen: list[Assignment] = []
    used: set[int] = set()

    def score(sol: SlotSolution) -> tuple[int, int, int, int]:
        relay = sum(1 for a in sol.assignments if a.relayed)
        working = sol.used_ids()
        changes = len(working - prev_working) if prev_working is not None else 0
        return (len(sol.missing), relay, changes, len(working))

    def finalize(missing: list[str]) -> SlotSolution:
        aux = sorted(
            c for c in depth if c != floor and c not in targets
        )
        return SlotSolution(slot, list(chosen), dict(depth), list(missing), aux)

    def consider(missing: list[str]) -> None:
        nonlocal best, best_score
        sol = finalize(missing)
        sc = score(sol)
        if best_score is None or sc < best_score:
            best, best_score = sol, sc

    def dfs(pos: int, missing: list[str]) -> None:
        nonlocal best, best_score
        # 下界剪枝：当前缺班已不可能优于已知最优
        if best_score is not None and len(missing) > best_score[0]:
            return
        if pos == len(targets):
            consider(missing)
            return

        channel = targets[pos]
        # 该频道可能已作为前面频道的中转被建出
        if channel in depth:
            dfs(pos + 1, missing)
            return

        # 候选来源：floor（直听）+ 已建频道（串译，深度+1 <= 2）
        source_options: list[tuple[str, int]] = []
        for src, (_s, h) in depth.items():
            if src == channel:
                continue
            hops = h + 1
            if hops <= MAX_HOPS:
                source_options.append((src, hops))
        # 直听优先，便于先找到高质量解
        source_options.sort(key=lambda x: x[1])

        for src, hops in source_options:
            for p in interpreters:
                if p.id in used or p.id in rest:
                    continue
                if not _candidates(p, src, channel, hops):
                    continue
                # 落子
                used.add(p.id)
                depth[channel] = (src, hops)
                chosen.append(Assignment(p.id, src, channel, hops))
                dfs(pos + 1, missing)
                chosen.pop()
                del depth[channel]
                used.discard(p.id)
        # 允许缺班：放弃该频道继续排后面（best-effort）
        dfs(pos + 1, missing + [channel])

    dfs(0, [])
    assert best is not None
    # 结果按频道稳定排序
    order = {t: i for i, t in enumerate(targets)}
    best.assignments.sort(key=lambda a: (order.get(a.channel, 99), a.hops))
    best.missing = [t for t in targets if t not in best.channel_depth]
    return best


def build_plans(
    sessions: list[dict],
    interpreters: list[Interp],
    actuals: Optional[dict[int, list[Assignment]]] = None,
) -> list[dict]:
    """对整场会议生成（或基于实录续排）排班。

    sessions: [{"slot":1,"title":...,"source":...,"targets":[...]}]
    actuals:  {slot: [Assignment, ...]}，已确认的合法实录；对应节直接采用，
              并用实录推进译员连译状态。
    """
    actuals = actuals or {}
    state = WorkState()
    out: list[dict] = []
    prev_working: Optional[set[int]] = None

    for s in sessions:
        slot = s["slot"]
        floor = s["source"]
        targets = s["targets"]
        if slot in actuals:
            entries = actuals[slot]
            depth = {floor: (floor, 0)}
            for a in sorted(entries, key=lambda x: x.hops):
                depth[a.channel] = (a.source, a.hops)
            wanted = [t for t in dict.fromkeys(targets) if t != floor]
            missing = [t for t in wanted if t not in depth]
            aux = sorted(c for c in depth if c != floor and c not in wanted)
            sol = SlotSolution(slot, list(entries), depth, missing, aux)
        else:
            sol = solve_slot(slot, floor, targets, interpreters, state, prev_working)

        working = sol.used_ids()
        changes = None if prev_working is None else len(working - prev_working)
        out.append({
            "slot": slot,
            "title": s.get("title", ""),
            "floor_source": floor,
            "required_targets": targets,
            "assignments": [a.to_dict(by_id_lookup(interpreters, a.interpreter_id)) for a in sol.assignments],
            "relay_channels": sol.relay_channels(),
            "auxiliary_channels": sol.auxiliary,
            "missing_channels": sol.missing,
            "changes_from_prev": changes,
            "feasible": sol.feasible,
        })
        state = state.advance(slot, working)
        prev_working = working
    return out


def by_id_lookup(interpreters: list[Interp], iid: int) -> Interp:
    for p in interpreters:
        if p.id == iid:
            return p
    raise KeyError(iid)


# ---------- 实录合法性校验 ----------

@dataclass
class ValidationResult:
    ok: bool
    violations: list[tuple[str, str]]
    entries: list[Assignment]
    missing: list[str]


def validate_actual(
    floor: str,
    required: list[str],
    entries: list[dict],
    interpreters: list[Interp],
    state: WorkState,
) -> ValidationResult:
    """校验一节结束后登记的实际上岗。

    entries: [{"interpreter_id":int,"source":str,"channel":str}]
    结构性违规（任一即整体退回，不写出勤）：
      duplicate_interpreter / unknown_interpreter / forced_rest /
      unknown_direction / bad_relay_source / chain_too_long / cycle /
      duplicate_channel
    缺班（合法译路未覆盖全部所需频道）不是违规：ok=True，
    未接通频道放入 missing，由调用方保留实录并提示缺班。
    """
    by_id = {p.id: p for p in interpreters}
    violations: list[tuple[str, str]] = []
    rest = state.forced_rest(0)  # slot 不参与判定，consecutive 已含状态

    seen_interp: set[int] = set()
    seen_channel: set[str] = set()
    parsed: list[Assignment] = []
    depth: dict[str, int] = {floor: 0}

    # 先做逐条校验，再按跳数拓扑检查链路
    for e in entries:
        iid = e["interpreter_id"]
        src, ch = e["source"], e["channel"]
        p = by_id.get(iid)
        if p is None:
            violations.append(("unknown_interpreter", f"译员 id={iid} 不存在"))
            continue
        if iid in seen_interp:
            violations.append(("duplicate_interpreter", f"译员 {p.name} 本节登记了多路，每人每节只译一路"))
        seen_interp.add(iid)
        if iid in rest:
            violations.append(("forced_rest", f"译员 {p.name} 连译两节后本节须休息"))
        if ch in seen_channel:
            violations.append(("duplicate_channel", f"频道 {ch} 被登记了多次"))
        seen_channel.add(ch)
        if (src, ch) not in p.directions:
            violations.append(("unknown_direction",
                               f"译员 {p.name} 不具备方向 {src}->{ch}"))
        parsed.append(Assignment(iid, src, ch, 0))  # 跳数稍后补

    # 拓扑推导跳数：每轮把来源已知名义深度的条目接上
    pending = list(parsed)
    resolved: list[Assignment] = []
    guard = 0
    while pending and guard <= len(parsed) + 1:
        guard += 1
        left: list[Assignment] = []
        for a in pending:
            if a.source == floor:
                a.hops = 1
                depth[a.channel] = 1
                resolved.append(a)
            elif a.source in depth:
                hops = depth[a.source] + 1
                if hops > MAX_HOPS:
                    violations.append(("chain_too_long",
                                       f"频道 {a.channel} 链路 {floor}->{a.source}->{a.channel} 超过两次翻译"))
                a.hops = hops
                depth.setdefault(a.channel, hops)
                resolved.append(a)
            else:
                left.append(a)
        if len(left) == len(pending):
            break
        pending = left

    for a in pending:
        violations.append(("bad_relay_source",
                           f"频道 {a.channel} 的听源 {a.source} 在本节不存在（既非原声也无对应译路）"))
    # 环路：未解析且互相指向
    if pending:
        violations.append(("cycle", "存在听源互相依赖的串译环路，无法从原声接通"))

    # 覆盖：所有所需语种（除原声外）必须接通。
    # 注意：缺班不是结构性违规——已登记译路本身合法时实录仍可确认，
    # 未接通频道作为 missing 返回，由调用方标记缺班并保留实录。
    wanted = [t for t in dict.fromkeys(required) if t != floor]
    missing = [t for t in wanted if t not in depth]

    return ValidationResult(not violations, violations, resolved, missing)
