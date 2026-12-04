"""劳务费计费纯函数测试：直听/串译定价、中转译员计费、按译员汇总。"""
from app.billing import slot_fee, sum_by_interpreter


def _entry(iid, name, source, channel, hops):
    return {
        "interpreter_id": iid, "interpreter_name": name,
        "source": source, "channel": channel, "hops": hops,
    }


def test_direct_and_relay_pricing():
    # zh 原声：甲 zh->en 直听（直译价），乙 en->de 听译语（串译价）
    entries = [
        _entry(1, "甲", "zh", "en", 1),
        _entry(2, "乙", "en", "de", 2),
    ]
    lines, total = slot_fee(1, entries, direct_price=1000, relay_price=1500)
    assert total == 2500
    kinds = {ln.channel: (ln.kind, ln.amount, ln.unit_price) for ln in lines}
    assert kinds["en"] == ("direct", 1000, 1000)
    assert kinds["de"] == ("relay", 1500, 1500)


def test_pivot_interpreter_also_billed_direct():
    # 中转译员甲（建出 en 中转语）必须计费，按直译价；末端乙按串译价
    entries = [
        _entry(1, "甲", "zh", "en", 1),
        _entry(2, "乙", "en", "de", 2),
    ]
    lines, total = slot_fee(3, entries, direct_price=800, relay_price=1200)
    pivot = [ln for ln in lines if ln.interpreter_id == 1][0]
    assert pivot.kind == "direct" and pivot.amount == 800
    assert total == 2000
    # 按译员汇总
    totals = {t["interpreter_id"]: t for t in sum_by_interpreter(lines)}
    assert totals[1]["total_amount"] == 800 and totals[2]["total_amount"] == 1200


def test_empty_actual_zero_fee():
    lines, total = slot_fee(5, [], direct_price=1000, relay_price=1500)
    assert lines == [] and total == 0
    assert sum_by_interpreter([]) == []
