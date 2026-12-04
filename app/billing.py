"""按节劳务费计费（纯函数，不依赖数据库）。

计费依据为节末**已确认实录**（actuals），金额一律用整数分：

- 直听原声（hops == 1，听源等于本节发言原声）按"直译单价"计费；
- 听译语串译（hops == 2，听源为同节另一译路）按"串译单价"计费；
- 中转译员（为后续串译建出中转语频道的一线译员）本身是一路直译，
  同样按直译价计费，不会漏算；
- 每名译员每节最多一路，因此每节每人只有一条计费明细；
- 缺班节没有上岗译员时，本节费用为 0，仍可正常入账（视为零费用已结）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class FeeLine:
    """一条按节计费明细。"""

    interpreter_id: int
    interpreter_name: str
    slot: int
    source: str
    channel: str
    hops: int
    kind: str  # direct=直听原声直译；relay=听译语串译
    unit_price: int
    amount: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "interpreter_id": self.interpreter_id,
            "interpreter_name": self.interpreter_name,
            "slot": self.slot,
            "source": self.source,
            "channel": self.channel,
            "hops": self.hops,
            "kind": self.kind,
            "unit_price": self.unit_price,
            "amount": self.amount,
        }


def fee_lines_for_slot(
    slot: int, entries: Iterable[dict], direct_price: int, relay_price: int
) -> list[FeeLine]:
    """按已确认实录的 entries 计算一节的计费明细。

    entries: 已确认实录条目，含 interpreter_id/interpreter_name/source/
             channel/hops（与 actuals.entries_json 同构）。
    """
    lines: list[FeeLine] = []
    for e in entries:
        hops = int(e["hops"])
        if hops >= 2:
            kind, unit = "relay", relay_price
        else:
            kind, unit = "direct", direct_price
        lines.append(
            FeeLine(
                interpreter_id=int(e["interpreter_id"]),
                interpreter_name=e.get("interpreter_name", str(e["interpreter_id"])),
                slot=slot,
                source=e["source"],
                channel=e["channel"],
                hops=hops,
                kind=kind,
                unit_price=unit,
                amount=unit,
            )
        )
    # 稳定排序：先频道再译员，便于对账与测试
    lines.sort(key=lambda x: (x.channel, x.interpreter_id))
    return lines


def slot_fee(
    slot: int, entries: Iterable[dict], direct_price: int, relay_price: int
) -> tuple[list[FeeLine], int]:
    """返回一节的（计费明细, 应付总额，单位分）。须整节付齐才入账。"""
    lines = fee_lines_for_slot(slot, entries, direct_price, relay_price)
    return lines, sum(line.amount for line in lines)


def sum_by_interpreter(lines: Iterable[FeeLine]) -> list[dict[str, Any]]:
    """把若干计费明细按译员汇总（按译员 id 稳定排序）。"""
    totals: dict[int, dict[str, Any]] = {}
    for line in lines:
        agg = totals.setdefault(
            line.interpreter_id,
            {
                "interpreter_id": line.interpreter_id,
                "interpreter_name": line.interpreter_name,
                "total_amount": 0,
                "line_count": 0,
            },
        )
        agg["total_amount"] += line.amount
        agg["line_count"] += 1
    return [totals[iid] for iid in sorted(totals)]
