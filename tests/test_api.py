"""API 端到端测试：录入、排班、串译、违规退回、实录续排、缺班留存。"""
from tests.conftest import create_demo, interp_ids


def test_create_and_plan_relay(client):
    cid = create_demo(client)
    r = client.get(f"/conferences/{cid}/plan")
    assert r.status_code == 200
    plans = r.json()
    assert len(plans) == 5
    # 第 1 节 zh 原声，要 en/fr/de 三个频道
    s1 = plans[0]
    assert s1["floor_source"] == "zh"
    assert {a["channel"] for a in s1["assignments"]} == {"en", "fr", "de"}
    # 每路都从原声或同节译语接通，跳数不超过 2
    for a in s1["assignments"]:
        assert a["hops"] in (1, 2)
        if a["relayed"]:
            assert a["source"] in {x["channel"] for x in s1["assignments"]}
            assert a["channel"] in s1["relay_channels"]
    # 每节每人最多一路
    for p in plans:
        ids = [a["interpreter_id"] for a in p["assignments"]]
        assert len(ids) == len(set(ids))


def test_demo_slot5_shortfall_kept(client):
    # 第 5 节 ja 原声：无人具备 ja->* 方向 -> zh/en 双双缺班，
    # 但其余 4 节排班照常生成，缺班通过 shortfalls 提示
    cid = create_demo(client)
    plans = client.get(f"/conferences/{cid}/plan").json()
    s5 = plans[4]
    assert s5["feasible"] is False
    assert s5["missing_channels"] == ["zh", "en"]
    assert s5["assignments"] == []
    # 缺班不影响其余节的排班仍然存在
    assert all(p["feasible"] for p in plans[:4])
    status = client.get(f"/conferences/{cid}/status").json()
    assert {"slot": 5, "missing_channels": ["zh", "en"]} in status["shortfalls"]


def test_actual_violation_rejected_but_attendance_kept(client):
    cid = create_demo(client)
    ids = interp_ids(client, cid)
    # 先合法确认第 1 节（用计划里的排班）
    plan = client.get(f"/conferences/{cid}/plan").json()[0]
    ok_payload = {"entries": [
        {"interpreter_id": a["interpreter_id"],
         "source": a["source"], "channel": a["channel"]}
        for a in plan["assignments"]
    ]}
    r = client.post(f"/conferences/{cid}/sessions/1/actual", json=ok_payload)
    assert r.status_code == 200, r.text

    # 第 2 节提交违规实录：让第 1 节译员重复登记同一路（一人两路）
    bad = {"entries": [
        {"interpreter_id": ids["甲"], "source": "en", "channel": "zh"},
        {"interpreter_id": ids["甲"], "source": "en", "channel": "fr"},
    ]}
    r = client.post(f"/conferences/{cid}/sessions/2/actual", json=bad)
    assert r.status_code == 422
    codes = {v["code"] for v in r.json()["detail"]["violations"]}
    assert "duplicate_interpreter" in codes
    assert "unknown_direction" in codes

    # 违规被退回：第 2 节无实录，第 1 节出勤照旧；违规逐条留痕
    actuals = client.get(f"/conferences/{cid}/actuals").json()
    assert [a["slot"] for a in actuals] == [1]
    viols = client.get(f"/conferences/{cid}/violations").json()
    assert {v["slot"] for v in viols} == {2}
    assert {v["code"] for v in viols} >= {"duplicate_interpreter", "unknown_direction"}


def test_actual_replan_flow_and_shortfall_retention(client):
    cid = create_demo(client)
    # 依次合法确认前 4 节，全部采用系统计划（含串译频道）
    plans = client.get(f"/conferences/{cid}/plan").json()
    for slot in range(1, 5):
        p = plans[slot - 1]
        payload = {"entries": [
            {"interpreter_id": a["interpreter_id"],
             "source": a["source"], "channel": a["channel"]}
            for a in p["assignments"]
        ]}
        r = client.post(f"/conferences/{cid}/sessions/{slot}/actual", json=payload)
        assert r.status_code == 200, r.text

    # 第 5 节 ja 原声无人能译：计划标缺班；提交空实录时合法部分为空，
    # 系统保留该节确认记录并把两个频道都标为缺班
    s5 = plans[4]
    assert s5["missing_channels"] == ["zh", "en"]
    r = client.post(f"/conferences/{cid}/sessions/5/actual", json={"entries": []})
    assert r.status_code == 200, r.text
    assert r.json()["missing_channels"] == ["zh", "en"]
    # 缺班在违规表以 shortfall 提示码留痕
    viols = client.get(f"/conferences/{cid}/violations").json()
    assert any(v["code"] == "shortfall" and v["slot"] == 5 for v in viols)

    # 前 4 节实录不受影响，连同第 5 节占位实录一并保留
    actuals = client.get(f"/conferences/{cid}/actuals").json()
    assert [a["slot"] for a in actuals] == [1, 2, 3, 4, 5]

    # 临场换人场景：第 4 节已确认后无法覆盖（演示固定数据），
    # 改用独立小会验证"合法实录续排 + 缺班提示且实录保留"
    payload = {
        "name": "临场缺班会",
        "sessions": [
            {"source": "zh", "targets": ["en", "de"]},
            {"source": "zh", "targets": ["en", "de"]},
        ],
        "interpreters": [
            {"name": "甲", "directions": [{"source": "zh", "target": "en"}]},
            {"name": "乙", "directions": [{"source": "en", "target": "de"}]},
        ],
    }
    cid2 = client.post("/conferences", json=payload).json()["id"]
    id2 = client.get(f"/conferences/{cid2}").json()["interpreters"]
    id_jia, id_yi = id2[0]["id"], id2[1]["id"]
    # 第 1 节只交 en 一路（de 临场缺人）：合法部分确认保留，缺班提示
    r = client.post(
        f"/conferences/{cid2}/sessions/1/actual",
        json={"entries": [{"interpreter_id": id_jia, "source": "zh", "channel": "en"}]})
    assert r.status_code == 200, r.text
    assert r.json()["missing_channels"] == ["de"]
    # 缺班在违规表留痕（shortfall 提示码），实录确实写出
    viols = client.get(f"/conferences/{cid2}/violations").json()
    assert any(v["code"] == "shortfall" and v["slot"] == 1 for v in viols)
    actuals = client.get(f"/conferences/{cid2}/actuals").json()
    assert len(actuals) == 1 and actuals[0]["missing_channels"] == ["de"]
    # 续排第 2 节：基于实录状态，de 仍可经 en 串译排齐
    plan2 = client.get(f"/conferences/{cid2}/plan").json()[1]
    assert plan2["feasible"] is True
    assert plan2["relay_channels"] == ["de"]
    # 第 2 节按计划确认（含乙的串译路）
    p2_entries = [{"interpreter_id": a["interpreter_id"],
                   "source": a["source"], "channel": a["channel"]}
                  for a in plan2["assignments"]]
    r = client.post(f"/conferences/{cid2}/sessions/2/actual", json={"entries": p2_entries})
    assert r.status_code == 200
    assert {a["channel"]: a["interpreter_id"] for a in r.json()["entries"]}["de"] == id_yi
    status = client.get(f"/conferences/{cid2}/status").json()
    assert status["confirmed_slots"] == [1, 2]
    assert status["shortfalls"] == [{"slot": 1, "missing_channels": ["de"]}]


def test_forced_rest_enforced_via_api(client):
    # 小会议：单译员连译两节后第三次提交应被拒
    payload = {
        "name": "微型会",
        "sessions": [
            {"source": "zh", "targets": ["en"]},
            {"source": "zh", "targets": ["en"]},
            {"source": "zh", "targets": ["en"]},
        ],
        "interpreters": [
            {"name": "独苗", "directions": [{"source": "zh", "target": "en"}]},
        ],
    }
    r = client.post("/conferences", json=payload)
    assert r.status_code == 201
    cid = r.json()["id"]
    iid = r.json()["interpreters"][0]["id"]
    entry = {"entries": [{"interpreter_id": iid, "source": "zh", "channel": "en"}]}
    assert client.post(f"/conferences/{cid}/sessions/1/actual", json=entry).status_code == 200
    assert client.post(f"/conferences/{cid}/sessions/2/actual", json=entry).status_code == 200
    r = client.post(f"/conferences/{cid}/sessions/3/actual", json=entry)
    assert r.status_code == 422
    assert r.json()["detail"]["violations"][0]["code"] == "forced_rest"
    # 计划侧第 3 节标缺班，前两节实录保留；空实录可确认占位并留缺班痕
    actuals = client.get(f"/conferences/{cid}/actuals").json()
    assert len(actuals) == 2
    plan3 = client.get(f"/conferences/{cid}/plan").json()[2]
    assert plan3["missing_channels"] == ["en"]
    r = client.post(f"/conferences/{cid}/sessions/3/actual", json={"entries": []})
    assert r.status_code == 200 and r.json()["missing_channels"] == ["en"]


def test_limits_and_validation(client):
    r = client.post("/conferences", json={
        "name": "超限",
        "sessions": [{"source": "zh", "targets": ["en"]}] * 6,
        "interpreters": [{"name": "x", "directions": []}],
    })
    assert r.status_code == 422
    r = client.post("/conferences", json={
        "name": "超限",
        "sessions": [{"source": "zh", "targets": ["en"]}],
        "interpreters": [{"name": str(i), "directions": []} for i in range(7)],
    })
    assert r.status_code == 422
    r = client.post("/conferences", json={
        "name": "空目标",
        "sessions": [{"source": "zh", "targets": []}],
        "interpreters": [{"name": "x", "directions": []}],
    })
    # 无目标语种：合法会议但计划为空且可行
    assert r.status_code == 201
    cid = r.json()["id"]
    plan = client.get(f"/conferences/{cid}/plan").json()
    assert plan[0]["feasible"] is True and plan[0]["assignments"] == []


def test_relay_actual_confirmed_and_replanned(client):
    # 纯串译场景：zh->en（甲），en->de（乙），确认含串译的实录并核对 hops
    payload = {
        "name": "串译专场",
        "sessions": [
            {"source": "zh", "targets": ["en", "de"]},
            {"source": "zh", "targets": ["en", "de"]},
        ],
        "interpreters": [
            {"name": "甲", "directions": [{"source": "zh", "target": "en"}]},
            {"name": "乙", "directions": [{"source": "en", "target": "de"}]},
        ],
    }
    cid = client.post("/conferences", json=payload).json()["id"]
    plan = client.get(f"/conferences/{cid}/plan").json()[0]
    assert plan["relay_channels"] == ["de"]
    r = client.post(f"/conferences/{cid}/sessions/1/actual", json={"entries": [
        {"interpreter_id": a["interpreter_id"], "source": a["source"], "channel": a["channel"]}
        for a in plan["assignments"]]})
    assert r.status_code == 200
    saved = {a["channel"]: a for a in r.json()["entries"]}
    assert saved["de"]["relayed"] is True and saved["de"]["hops"] == 2
    assert r.json()["relay_channels"] == ["de"]
    # 第 2 节两人连译一节后仍可上（未到两节），计划保持可行
    plan2 = client.get(f"/conferences/{cid}/plan").json()[1]
    assert plan2["feasible"] is True
