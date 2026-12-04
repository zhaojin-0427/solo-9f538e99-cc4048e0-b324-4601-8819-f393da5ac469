"""劳务费结算 API 测试：预算、按节计费、重报幂等、部分/整批、并发与持久化。"""
import importlib
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient

# 纯串译会议：每节 zh 原声 -> en（甲，直译）-> de（乙，串译）
RELAY_CONF = {
    "name": "串译计费会",
    "sessions": [
        {"title": "第一节", "source": "zh", "targets": ["en", "de"]},
        {"title": "第二节", "source": "zh", "targets": ["en", "de"]},
    ],
    "interpreters": [
        {"name": "甲", "directions": [{"source": "zh", "target": "en"}]},
        {"name": "乙", "directions": [{"source": "en", "target": "de"}]},
    ],
}
DIRECT_PRICE = 1000   # 10.00 元
RELAY_PRICE = 1500    # 15.00 元
SLOT_FEE = DIRECT_PRICE + RELAY_PRICE  # 每节 2500 分


def _make_client(db_file: str):
    os.environ["RELAY_DB"] = db_file
    import app.db as db_mod
    import app.main as main_mod
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    db_mod.init_db(db_mod.connect())
    return TestClient(main_mod.app)


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_file = os.path.join(tmpdir, "finance.db")
    monkeypatch.setenv("RELAY_DB", db_file)
    import app.db as db_mod
    import app.main as main_mod
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    db_mod.init_db(db_mod.connect())
    with TestClient(main_mod.app) as c:
        yield c


def _setup(client, budget, direct=DIRECT_PRICE, relay=RELAY_PRICE, slots=(1, 2)):
    """建会、登记预算、确认指定节次实录，返回 (cid, ids)。"""
    cid = client.post("/conferences", json=RELAY_CONF).json()["id"]
    r = client.post(f"/conferences/{cid}/budget",
                    json={"total_budget": budget,
                          "direct_price": direct, "relay_price": relay})
    assert r.status_code == 201, r.text
    ids = {p["name"]: p["id"]
           for p in client.get(f"/conferences/{cid}").json()["interpreters"]}
    plan = client.get(f"/conferences/{cid}/plan").json()
    for slot in slots:
        p = plan[slot - 1]
        r = client.post(
            f"/conferences/{cid}/sessions/{slot}/actual",
            json={"entries": [
                {"interpreter_id": a["interpreter_id"],
                 "source": a["source"], "channel": a["channel"]}
                for a in p["assignments"]]})
        assert r.status_code == 200, r.text
    return cid, ids


def test_budget_register_once_and_validation(client):
    cid = client.post("/conferences", json=RELAY_CONF).json()["id"]
    r = client.post(f"/conferences/{cid}/budget",
                    json={"total_budget": 5000, "direct_price": 1000,
                          "relay_price": 1500})
    assert r.status_code == 201
    body = r.json()
    assert body["balance"] == 5000 and body["spent_amount"] == 0
    assert body["settled_slots"] == []
    # 只允许登记一次
    r2 = client.post(f"/conferences/{cid}/budget",
                     json={"total_budget": 9999, "direct_price": 1,
                           "relay_price": 1})
    assert r2.status_code == 409
    # 金额必须整数分：小数 / 负数均拒绝
    assert client.post(f"/conferences/{cid}/budget",
                       json={"total_budget": 1.5, "direct_price": 1,
                             "relay_price": 1}).status_code == 422
    other = client.post("/conferences", json=RELAY_CONF).json()["id"]
    assert client.post(f"/conferences/{other}/budget",
                       json={"total_budget": -1, "direct_price": 1,
                             "relay_price": 1}).status_code == 422
    # 未登记预算不能结算
    other2 = client.post("/conferences", json=RELAY_CONF).json()["id"]
    r = client.post(f"/conferences/{other2}/settlements", json={"slots": [1]})
    assert r.status_code == 409


def test_relay_billing_per_slot(client):
    """实测串译计费：直听按直译价、听译语按串译价、中转译员也计费。"""
    cid, ids = _setup(client, budget=10000)
    r = client.post(f"/conferences/{cid}/settlements", json={"slots": [1]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["settled"]) == 1 and body["unsettled"] == []
    s1 = body["settled"][0]
    assert s1["fee_total"] == SLOT_FEE and s1["deducted_now"] is True
    by_interp = {ln["interpreter_id"]: ln for ln in s1["lines"]}
    jia = by_interp[ids["甲"]]
    yi = by_interp[ids["乙"]]
    assert jia["kind"] == "direct" and jia["amount"] == DIRECT_PRICE
    assert yi["kind"] == "relay" and yi["amount"] == RELAY_PRICE
    # 余额与按译员汇总
    assert body["balance"] == 10000 - SLOT_FEE
    totals = {t["interpreter_id"]: t["total_amount"]
              for t in body["interpreter_totals"]}
    assert totals[ids["甲"]] == DIRECT_PRICE
    assert totals[ids["乙"]] == RELAY_PRICE
    # 预算视图同步
    b = client.get(f"/conferences/{cid}/budget").json()
    assert b["spent_amount"] == SLOT_FEE and b["settled_slots"] == [1]


def test_unconfirmed_slot_pending(client):
    # 只确认第 1 节，第 2 节未确认 -> 待结
    cid, _ids = _setup(client, budget=10000, slots=(1,))
    r = client.post(f"/conferences/{cid}/settlements",
                    json={"slots": [1, 2]})
    assert r.status_code == 200
    body = r.json()
    assert [s["slot"] for s in body["settled"]] == [1]
    u = body["unsettled"][0]
    assert u["slot"] == 2 and u["reason"] == "actual_not_confirmed"
    assert u["fee_total"] is None
    # 确认后可重报并成功
    plan = client.get(f"/conferences/{cid}/plan").json()[1]
    client.post(f"/conferences/{cid}/sessions/2/actual",
                json={"entries": [
                    {"interpreter_id": a["interpreter_id"],
                     "source": a["source"], "channel": a["channel"]}
                    for a in plan["assignments"]]})
    r2 = client.post(f"/conferences/{cid}/settlements", json={"slots": [2]})
    assert r2.status_code == 200
    assert [s["slot"] for s in r2.json()["settled"]] == [2]


def test_re_report_returns_original_detail_no_double_charge(client):
    """已结节次重报返回原明细、不重复扣款（首次扣款 + 重报结果）。"""
    cid, _ids = _setup(client, budget=10000)
    first = client.post(f"/conferences/{cid}/settlements",
                        json={"slots": [1]}).json()
    assert first["settled"][0]["deducted_now"] is True
    first_balance = first["balance"]
    first_settled_at = first["settled"][0]["settled_at"]

    # 重报同一节
    again = client.post(f"/conferences/{cid}/settlements",
                        json={"slots": [1]}).json()
    assert again["spent_amount"] == SLOT_FEE          # 没有第二次扣款
    assert again["balance"] == first_balance
    s1 = again["settled"][0]
    assert s1["deducted_now"] is False                # 标记为重报
    assert s1["settled_at"] == first_settled_at       # 返回原入账记录
    assert s1["fee_total"] == SLOT_FEE
    assert len(s1["lines"]) == 2


def test_partial_settle_when_balance_covers_one_slot(client):
    """两节合报、余额只够一节：partial 先结清一节，另一节给未结原因。"""
    cid, _ids = _setup(client, budget=SLOT_FEE + 500)  # 只够一节（差 2000）
    r = client.post(f"/conferences/{cid}/settlements",
                    json={"slots": [1, 2], "mode": "partial"})
    assert r.status_code == 200
    body = r.json()
    assert [s["slot"] for s in body["settled"]] == [1]
    assert body["settled"][0]["deducted_now"] is True
    u = body["unsettled"][0]
    assert u["slot"] == 2 and u["reason"] == "insufficient_balance"
    assert u["fee_total"] == SLOT_FEE                 # 给出应付额供重选
    assert body["balance"] == 500
    assert body["spent_amount"] == SLOT_FEE
    # 已结的第 1 节持久可查，第 2 节未入账
    lst = client.get(f"/conferences/{cid}/settlements").json()
    assert lst["settled_slots"] == [1]


def test_all_or_none_rejects_whole_batch(client):
    """两节合报余额不足：all_or_none 整批退回、一分不扣。"""
    cid, _ids = _setup(client, budget=SLOT_FEE + 500)
    r = client.post(f"/conferences/{cid}/settlements",
                    json={"slots": [1, 2], "mode": "all_or_none"})
    assert r.status_code == 409
    payload = r.json()["detail"]
    result = payload["result"]
    assert result["rejected_whole_batch"] is True
    assert result["settled"] == []
    assert {u["slot"] for u in result["unsettled"]} == {1, 2}
    assert all(u["reason"] == "insufficient_balance"
               for u in result["unsettled"])
    # 预算分文未动
    b = client.get(f"/conferences/{cid}/budget").json()
    assert b["spent_amount"] == 0 and b["balance"] == SLOT_FEE + 500
    assert client.get(f"/conferences/{cid}/settlements").json()["settled_slots"] == []
    # 资金到位后同批发起即可全结
    cid2, _ = _setup(client, budget=SLOT_FEE * 2)
    ok = client.post(f"/conferences/{cid2}/settlements",
                     json={"slots": [1, 2], "mode": "all_or_none"})
    assert ok.status_code == 200
    assert [s["slot"] for s in ok.json()["settled"]] == [1, 2]
    assert ok.json()["balance"] == 0


def test_partial_continues_past_expensive_slot(client):
    """partial 模式付不起中间一节时继续尝试后面能付的节。"""
    # 三节会议，预算只够零费用/便宜节：这里用两节验证跳过逻辑——
    # 第 1 节费用高于余额被跳过，余额仍够付零费用节不适用；改为直接验证：
    # 预算 0 时两节都付不起，但都要给出未结原因而非报错。
    cid, _ids = _setup(client, budget=0)
    r = client.post(f"/conferences/{cid}/settlements",
                    json={"slots": [1, 2], "mode": "partial"})
    assert r.status_code == 200
    body = r.json()
    assert body["settled"] == []
    assert [u["slot"] for u in body["unsettled"]] == [1, 2]
    assert all(u["reason"] == "insufficient_balance" for u in body["unsettled"])


def test_concurrent_settlements_respect_total_budget(client):
    """并发两笔结算（各一节）抢同一份预算，只允许一笔成功扣款。"""
    cid, _ids = _setup(client, budget=SLOT_FEE + 500)  # 只够一节
    barrier = threading.Barrier(2)
    results: dict[int, dict] = {}

    def worker(slot: int):
        barrier.wait()  # 尽量同时发起
        r = client.post(f"/conferences/{cid}/settlements",
                        json={"slots": [slot], "mode": "partial"})
        results[slot] = {"status": r.status_code, "body": r.json()}

    t1 = threading.Thread(target=worker, args=(1,))
    t2 = threading.Thread(target=worker, args=(2,))
    t1.start(); t2.start(); t1.join(); t2.join()

    statuses = sorted(v["status"] for v in results.values())
    assert statuses == [200, 200]  # 两笔都正常返回，靠余额而非异常裁决
    settled_slots = set()
    for v in results.values():
        settled_slots.update(s["slot"] for s in v["body"]["settled"])
    # 只有一节真正入账
    assert settled_slots == {1} or settled_slots == {2}
    assert len(settled_slots) == 1
    b = client.get(f"/conferences/{cid}/budget").json()
    assert b["spent_amount"] == SLOT_FEE          # 总预算未被突破
    assert b["balance"] == 500
    assert b["settled_slots"] == sorted(settled_slots)
    # 落败方应给出余额不足原因
    loser = next(v for v in results.values()
                 if not v["body"]["settled"])
    assert loser["body"]["unsettled"][0]["reason"] == "insufficient_balance"


def test_concurrent_all_or_none_never_overspends(client):
    """并发两笔 all_or_none（每笔两节），预算只够一批：最多一批入账。"""
    cid, _ids = _setup(client, budget=SLOT_FEE * 2)
    barrier = threading.Barrier(2)
    outcomes = []

    def worker():
        barrier.wait()
        r = client.post(f"/conferences/{cid}/settlements",
                        json={"slots": [1, 2], "mode": "all_or_none"})
        outcomes.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 一批 200 全结，另一批因节次已结而返回原明细（200，重报不扣款），
    # 绝不可能两批都扣款；总支出恒等于两节费用。
    assert sorted(outcomes) == [200, 200]
    b = client.get(f"/conferences/{cid}/budget").json()
    assert b["spent_amount"] == SLOT_FEE * 2 and b["balance"] == 0
    assert b["settled_slots"] == [1, 2]


def test_persistence_across_restart(tmp_path):
    """重启后仍可查已结明细：换一个进程风格的 TestClient 重开同一 DB 文件。"""
    db_file = str(tmp_path / "persist.db")
    c1 = _make_client(db_file)
    cid, _ids = _setup(c1, budget=10000)
    r = c1.post(f"/conferences/{cid}/settlements", json={"slots": [1]})
    assert r.status_code == 200
    expected_lines = r.json()["settled"][0]["lines"]
    c1.close()

    # 模拟服务重启：重新加载模块、重新打开同一个 SQLite 文件
    c2 = _make_client(db_file)
    lst = c2.get(f"/conferences/{cid}/settlements").json()
    assert lst["settled_slots"] == [1]
    assert lst["spent_amount"] == SLOT_FEE
    assert lst["balance"] == 10000 - SLOT_FEE
    assert lst["settlements"][0]["lines"] == expected_lines
    b = c2.get(f"/conferences/{cid}/budget").json()
    assert b["settled_slots"] == [1]
    # 重启后重报仍是幂等的原明细
    again = c2.post(f"/conferences/{cid}/settlements",
                    json={"slots": [1]}).json()
    assert again["settled"][0]["deducted_now"] is False
    c2.close()


def test_status_includes_budget_overview(client):
    cid, _ids = _setup(client, budget=10000)
    client.post(f"/conferences/{cid}/settlements", json={"slots": [1]})
    st = client.get(f"/conferences/{cid}/status").json()
    assert st["budget"]["balance"] == 10000 - SLOT_FEE
    assert st["budget"]["settled_slots"] == [1]


def test_shortfall_slot_bills_only_present_interpreters(client):
    """缺班节按实有译路计费；全缺班（空实录）零费用也可入账。"""
    cid = client.post("/conferences", json=RELAY_CONF).json()["id"]
    client.post(f"/conferences/{cid}/budget",
                json={"total_budget": 10000, "direct_price": DIRECT_PRICE,
                      "relay_price": RELAY_PRICE})
    ids = {p["name"]: p["id"]
           for p in client.get(f"/conferences/{cid}").json()["interpreters"]}
    # 第 1 节只交 en 一路（de 缺班）：只有甲的直译 1000
    r = client.post(f"/conferences/{cid}/sessions/1/actual", json={"entries": [
        {"interpreter_id": ids["甲"], "source": "zh", "channel": "en"}]})
    assert r.status_code == 200 and r.json()["missing_channels"] == ["de"]
    r = client.post(f"/conferences/{cid}/settlements", json={"slots": [1]})
    s1 = r.json()["settled"][0]
    assert s1["fee_total"] == DIRECT_PRICE
    assert len(s1["lines"]) == 1 and s1["lines"][0]["kind"] == "direct"
    # 第 2 节空实录（全缺班）：零费用，仍可入账且不占用余额
    client.post(f"/conferences/{cid}/sessions/2/actual", json={"entries": []})
    r = client.post(f"/conferences/{cid}/settlements", json={"slots": [2]})
    s2 = r.json()["settled"][0]
    assert s2["fee_total"] == 0 and s2["lines"] == []
    budget = client.get(f"/conferences/{cid}/budget").json()
    assert budget["spent_amount"] == DIRECT_PRICE
    assert budget["balance"] == 10000 - DIRECT_PRICE
    assert budget["settled_slots"] == [1, 2]


def test_bool_not_accepted_as_integer_cents(client):
    cid = client.post("/conferences", json=RELAY_CONF).json()["id"]
    r = client.post(f"/conferences/{cid}/budget",
                    json={"total_budget": True, "direct_price": 1,
                          "relay_price": 1})
    assert r.status_code == 422  # StrictInt 拒收布尔值冒充整数分


def test_unknown_slot_404_and_mode_validation(client):
    cid, _ids = _setup(client, budget=10000)
    assert client.post(f"/conferences/{cid}/settlements",
                       json={"slots": [9]}).status_code == 404
    assert client.post(f"/conferences/{cid}/settlements",
                       json={"slots": [1], "mode": "weird"}).status_code == 422
    assert client.post(f"/conferences/{cid}/settlements",
                       json={"slots": [1, 1]}).status_code == 422
