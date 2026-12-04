"""端到端演示脚本：对运行中的服务演练完整业务流。

用法： BASE_URL=http://127.0.0.1:8000 python demo/e2e_demo.py
场景：
  1. 建会（5 节/6 译员，第 3 节含串译，第 5 节结构性缺班）
  2. 查看排班：逐节打印译员/听源/串译频道/换人次数
  3. 第 1 节合法确认 -> 第 2 节提交违规实录（一人两路+方向不符）被退回，出勤照旧
  4. 第 2 节改交合法实录（临场换人），系统按实录续排
  5. 缺班节提交部分合法实录 -> 实录保留并提示缺班
"""
import os
import sys

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000")

CONFERENCE = {
    "name": "多语种年会 2026（演示）",
    "sessions": [
        {"title": "开幕", "source": "zh", "targets": ["en", "fr", "de"]},
        {"title": "主旨", "source": "en", "targets": ["zh", "fr", "de"]},
        {"title": "圆桌", "source": "fr", "targets": ["zh", "en", "de"]},
        {"title": "技术", "source": "de", "targets": ["zh", "en", "fr"]},
        {"title": "闭幕", "source": "ja", "targets": ["zh", "en"]},
    ],
    "interpreters": [
        {"name": "甲", "directions": [
            {"source": "zh", "target": "en"}, {"source": "fr", "target": "zh"},
            {"source": "de", "target": "zh"}]},
        {"name": "乙", "directions": [
            {"source": "zh", "target": "fr"}, {"source": "fr", "target": "en"},
            {"source": "de", "target": "fr"}, {"source": "en", "target": "de"}]},
        {"name": "丙", "directions": [
            {"source": "zh", "target": "de"}, {"source": "en", "target": "de"},
            {"source": "de", "target": "en"}]},
        {"name": "丁", "directions": [
            {"source": "en", "target": "zh"}, {"source": "fr", "target": "en"},
            {"source": "de", "target": "en"}, {"source": "en", "target": "de"}]},
        {"name": "戊", "directions": [
            {"source": "en", "target": "fr"}, {"source": "fr", "target": "zh"},
            {"source": "de", "target": "zh"}]},
        {"name": "己", "directions": [
            {"source": "zh", "target": "ja"}]},
    ],
}


def banner(t: str) -> None:
    print("\n" + "=" * 72 + f"\n{t}\n" + "=" * 72)


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=10)
    banner("1) 建会")
    r = c.post("/conferences", json=CONFERENCE)
    r.raise_for_status()
    cid = r.json()["id"]
    ids = {p["name"]: p["id"] for p in r.json()["interpreters"]}
    print(f"会议 id={cid}，译员 ids={ids}")

    banner("2) 排班表（含听源/串译/换人次数/缺班）")
    plans = c.get(f"/conferences/{cid}/plan").json()
    for p in plans:
        print(f"\n第{p['slot']}节《{p['title']}》原声={p['floor_source']} "
              f"需求={p['required_targets']} 可行={p['feasible']} "
              f"换人={p['changes_from_prev']}")
        for a in p["assignments"]:
            tag = "串译" if a["relayed"] else "直听"
            print(f"  - {a['interpreter_name']}({a['interpreter_id']}) "
                  f"听 {a['source']} -> 频道 {a['channel']} [{tag}, {a['hops']}跳]")
        if p["relay_channels"]:
            print(f"  串译频道: {p['relay_channels']}")
        if p["missing_channels"]:
            print(f"  缺班频道: {p['missing_channels']}")

    banner("3) 第1节合法确认 + 第2节违规实录（应退回）")
    s1 = plans[0]["assignments"]
    r = c.post(f"/conferences/{cid}/sessions/1/actual", json={"entries": [
        {"interpreter_id": a["interpreter_id"], "source": a["source"],
         "channel": a["channel"]} for a in s1]})
    print("第1节确认:", r.status_code)
    r.raise_for_status()

    bad = {"entries": [
        {"interpreter_id": ids["甲"], "source": "en", "channel": "zh"},
        {"interpreter_id": ids["甲"], "source": "en", "channel": "fr"},
    ]}
    r = c.post(f"/conferences/{cid}/sessions/2/actual", json=bad)
    print("第2节违规提交:", r.status_code)
    for v in r.json()["detail"]["violations"]:
        print(f"  违规 {v['code']}: {v['detail']}")
    kept = c.get(f"/conferences/{cid}/actuals").json()
    print("已确认实录节次（第1节出勤照旧）:", [a["slot"] for a in kept])

    banner("4) 第2节改交合法实录（按系统计划，含临场换人计数）")
    s2 = plans[1]["assignments"]
    r = c.post(f"/conferences/{cid}/sessions/2/actual", json={"entries": [
        {"interpreter_id": a["interpreter_id"], "source": a["source"],
         "channel": a["channel"]} for a in s2]})
    print("第2节确认:", r.status_code, "换人次数:", r.json()["changes_from_prev"])
    r.raise_for_status()

    banner("5) 第3节串译实录确认（验证 hops=2 链路留存）")
    s3 = plans[2]["assignments"]
    r = c.post(f"/conferences/{cid}/sessions/3/actual", json={"entries": [
        {"interpreter_id": a["interpreter_id"], "source": a["source"],
         "channel": a["channel"]} for a in s3]})
    r.raise_for_status()
    print("第3节确认:", r.status_code, "串译频道:", r.json()["relay_channels"])
    for a in r.json()["entries"]:
        print(f"  {a['interpreter_name']}: {a['source']}->{a['channel']} "
              f"hops={a['hops']} relayed={a['relayed']}")

    banner("6) 第5节缺班：部分合法实录保留 + 缺班提示")
    # ja 原声无人能译 -> 空实录确认占位，缺班写入并留痕
    r = c.post(f"/conferences/{cid}/sessions/4/actual", json={"entries": [
        {"interpreter_id": a["interpreter_id"], "source": a["source"],
         "channel": a["channel"]} for a in plans[3]["assignments"]]})
    r.raise_for_status()
    r = c.post(f"/conferences/{cid}/sessions/5/actual", json={"entries": []})
    print("第5节空实录确认:", r.status_code, "缺班:", r.json()["missing_channels"])

    banner("7) 状态总览")
    st = c.get(f"/conferences/{cid}/status").json()
    print("已确认节次:", st["confirmed_slots"])
    print("缺班:", st["shortfalls"])
    print("违规/提示条数:", st["violation_count"])
    for v in st["violations"]:
        print(f"  第{v['slot']}节 {v['code']}: {v['detail']}")
    print("\n演示完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
