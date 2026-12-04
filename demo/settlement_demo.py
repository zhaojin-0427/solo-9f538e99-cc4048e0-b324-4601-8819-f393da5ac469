"""劳务费结算端到端实测脚本（对运行中的服务发真实 HTTP 请求）。

用法： BASE_URL=http://127.0.0.1:8000 python demo/settlement_demo.py

实测场景（交付要求）：
  A. 串译计费：直听原声按直译价、听译语按串译价、中转译员也计费；
  B. 首次扣款后重报已结节：返回原明细、不重复扣款；
  C. 两节合报而余额只够一节：partial 先结清一节 + all_or_none 整批退回；
  D. 并发两笔结算抢同一份预算：总预算不被突破；
  E. 已结明细落库，服务重启后仍可查（由运维重启后重跑 --check 验证）。

金额单位均为整数分。
"""
import os
import sys
import threading

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000")

DIRECT_PRICE = 1000   # 直译每路 10.00 元
RELAY_PRICE = 1500    # 串译每路 15.00 元
SLOT_FEE = DIRECT_PRICE + RELAY_PRICE  # 每节 2500 分

CONFERENCE = {
    "name": "财务实测-串译专场",
    "sessions": [
        {"title": "第一节", "source": "zh", "targets": ["en", "de"]},
        {"title": "第二节", "source": "zh", "targets": ["en", "de"]},
    ],
    "interpreters": [
        {"name": "甲", "directions": [{"source": "zh", "target": "en"}]},
        {"name": "乙", "directions": [{"source": "en", "target": "de"}]},
    ],
}


def banner(t: str) -> None:
    print("\n" + "=" * 72 + f"\n{t}\n" + "=" * 72)


def setup(c: httpx.Client, budget: int) -> int:
    """建会 + 登记预算 + 按排班确认两节实录。"""
    cid = c.post("/conferences", json=CONFERENCE).json()["id"]
    r = c.post(f"/conferences/{cid}/budget",
               json={"total_budget": budget, "direct_price": DIRECT_PRICE,
                     "relay_price": RELAY_PRICE})
    r.raise_for_status()
    plans = c.get(f"/conferences/{cid}/plan").json()
    for slot in (1, 2):
        p = plans[slot - 1]
        r = c.post(
            f"/conferences/{cid}/sessions/{slot}/actual",
            json={"entries": [
                {"interpreter_id": a["interpreter_id"],
                 "source": a["source"], "channel": a["channel"]}
                for a in p["assignments"]]})
        r.raise_for_status()
    return cid


def show_result(tag: str, r: httpx.Response) -> dict:
    print(f"[{tag}] HTTP {r.status_code}")
    body = r.json()
    result = body.get("detail", {}).get("result", body)  # 409 整批退回时
    for s in result.get("settled", []):
        flag = "本次扣款" if s["deducted_now"] else "重报原明细(未扣款)"
        print(f"  已结 第{s['slot']}节 合计={s['fee_total']} 分 [{flag}] "
              f"入账时间={s['settled_at']}")
        for ln in s["lines"]:
            print(f"    - {ln['interpreter_name']} {ln['source']}->"
                  f"{ln['channel']} hops={ln['hops']} 类型={ln['kind']} "
                  f"单价={ln['unit_price']} 金额={ln['amount']}")
    for u in result.get("unsettled", []):
        print(f"  未结 第{u['slot']}节 原因={u['reason']} "
              f"应付={u['fee_total']} 详情={u['detail']}")
    if result.get("interpreter_totals"):
        print("  按译员汇总:",
              {t["interpreter_name"]: t["total_amount"]
               for t in result["interpreter_totals"]})
    print(f"  已支用={result.get('spent_amount')} 余额={result.get('balance')} "
          f"整批退回={result.get('rejected_whole_batch')}")
    return result


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=20)

    banner("A. 串译计费 + B. 首次扣款与重报幂等")
    cid = setup(c, budget=10000)
    print(f"会议 id={cid}，每节应付 {SLOT_FEE} 分（甲直译 {DIRECT_PRICE} + 乙串译 {RELAY_PRICE}）")
    r1 = c.post(f"/conferences/{cid}/settlements", json={"slots": [1]})
    first = show_result("首次结算第1节", r1)
    assert r1.status_code == 200 and first["balance"] == 10000 - SLOT_FEE
    line_kinds = {ln["kind"]: ln["amount"]
                  for ln in first["settled"][0]["lines"]}
    assert line_kinds == {"direct": DIRECT_PRICE, "relay": RELAY_PRICE}, line_kinds

    r2 = c.post(f"/conferences/{cid}/settlements", json={"slots": [1]})
    again = show_result("重报第1节", r2)
    assert r2.status_code == 200
    assert again["spent_amount"] == SLOT_FEE, "重报不得重复扣款"
    assert again["settled"][0]["deducted_now"] is False
    assert again["balance"] == 10000 - SLOT_FEE

    banner("C1. 两节合报、余额只够一节：partial 先结清部分节次")
    cid_p = setup(c, budget=SLOT_FEE + 500)  # 3000 分，只够一节 2500
    r = c.post(f"/conferences/{cid_p}/settlements",
               json={"slots": [1, 2], "mode": "partial"})
    res = show_result("partial", r)
    assert r.status_code == 200
    assert [s["slot"] for s in res["settled"]] == [1]
    assert res["unsettled"][0]["reason"] == "insufficient_balance"
    assert res["balance"] == 500

    banner("C2. 同条件 all_or_none：整批退回、一分不扣")
    cid_a = setup(c, budget=SLOT_FEE + 500)
    r = c.post(f"/conferences/{cid_a}/settlements",
               json={"slots": [1, 2], "mode": "all_or_none"})
    res = show_result("all_or_none", r)
    assert r.status_code == 409 and res["rejected_whole_batch"] is True
    assert res["settled"] == [] and res["balance"] == SLOT_FEE + 500
    b = c.get(f"/conferences/{cid_a}/budget").json()
    assert b["spent_amount"] == 0, "整批退回后预算分文未动"

    banner("D. 并发两笔结算（各一节）抢同一份只够一节的预算")
    cid_c = setup(c, budget=SLOT_FEE + 500)
    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def worker(slot: int) -> None:
        barrier.wait()
        rr = c.post(f"/conferences/{cid_c}/settlements",
                    json={"slots": [slot], "mode": "partial"})
        outcomes.append(rr.json())

    threads = [threading.Thread(target=worker, args=(s,)) for s in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    settled = {s["slot"] for o in outcomes for s in o["settled"]}
    print("  两笔请求的已结节次:", sorted(settled))
    assert len(settled) == 1, "只允许一笔扣款成功"
    b = c.get(f"/conferences/{cid_c}/budget").json()
    print(f"  并发后已支用={b['spent_amount']} 余额={b['balance']} "
          f"已结节={b['settled_slots']}")
    assert b["spent_amount"] == SLOT_FEE and b["balance"] == 500, "总预算不得被突破"

    banner("E. 已结明细查询（持久化，重启后仍可查）")
    lst = c.get(f"/conferences/{cid}/settlements").json()
    print(f"  会议 {cid} 已结节次={lst['settled_slots']} "
          f"已支用={lst['spent_amount']} 余额={lst['balance']}")
    for st in lst["settlements"]:
        print(f"  第{st['slot']}节 request_id={st['request_id']} "
              f"合计={st['fee_total']} 明细条数={len(st['lines'])}")
    print("\n全部实测断言通过。重启服务后可执行：")
    print(f"  BASE_URL={BASE} python demo/settlement_demo.py --check {cid}")
    return 0


def check(cid: int) -> int:
    c = httpx.Client(base_url=BASE, timeout=20)
    banner(f"重启后核对会议 {cid} 的已结明细")
    lst = c.get(f"/conferences/{cid}/settlements")
    if lst.status_code == 404:
        print("会议不存在：", lst.text)
        return 1
    data = lst.json()
    print(f"  已结节次={data['settled_slots']} 已支用={data['spent_amount']} "
          f"余额={data['balance']}")
    for st in data["settlements"]:
        print(f"  第{st['slot']}节 合计={st['fee_total']} 入账时间={st['settled_at']}")
        for ln in st["lines"]:
            print(f"    - {ln['interpreter_name']} {ln['kind']} 金额={ln['amount']}")
    assert data["settled_slots"], "重启后应仍能查到已结明细"
    print("重启持久化核对通过。")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--check":
        sys.exit(check(int(sys.argv[2])))
    sys.exit(main())
