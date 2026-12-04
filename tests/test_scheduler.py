"""排班引擎单元测试：串译、跳数上限、连休、缺班、换人。"""
from app.scheduler import Assignment, Interp, WorkState, build_plans, solve_slot, validate_actual


def P(i, name, pairs):
    return Interp(i, name, frozenset(pairs))


def test_direct_and_relay_paths():
    # zh 原声；无人会 zh->de，只能 zh->en 再 en->de（两次翻译）
    interpreters = [
        P(1, "A", {("zh", "en"), ("en", "zh")}),
        P(2, "B", {("en", "de")}),
        P(3, "C", {("zh", "ja")}),
    ]
    sessions = [{"slot": 1, "title": "", "source": "zh", "targets": ["en", "de"]}]
    plans = build_plans(sessions, interpreters)
    p1 = plans[0]
    assert p1["feasible"] is True
    by_ch = {a["channel"]: a for a in p1["assignments"]}
    assert by_ch["en"]["hops"] == 1 and by_ch["en"]["relayed"] is False
    assert by_ch["de"]["hops"] == 2 and by_ch["de"]["source"] == "en"
    assert by_ch["de"]["relayed"] is True
    assert p1["relay_channels"] == ["de"]
    assert p1["changes_from_prev"] is None  # 首节


def test_max_two_hops_no_three_chain():
    # zh->en->de->ja 需要三跳，规则只允许两次翻译 -> ja 缺班
    interpreters = [
        P(1, "A", {("zh", "en")}),
        P(2, "B", {("en", "de")}),
        P(3, "C", {("de", "ja")}),
    ]
    sessions = [{"slot": 1, "title": "", "source": "zh", "targets": ["en", "de", "ja"]}]
    plans = build_plans(sessions, interpreters)
    assert plans[0]["feasible"] is False
    assert plans[0]["missing_channels"] == ["ja"]
    assert {a["channel"] for a in plans[0]["assignments"]} == {"en", "de"}


def test_forced_rest_after_two_consecutive_slots():
    # 只有 A 能 zh->en：第 1、2 节连译，第 3 节须休 -> en 缺班
    interpreters = [P(1, "A", {("zh", "en")}), P(2, "B", {("zh", "fr")})]
    sessions = [
        {"slot": 1, "source": "zh", "targets": ["en", "fr"]},
        {"slot": 2, "source": "zh", "targets": ["en", "fr"]},
        {"slot": 3, "source": "zh", "targets": ["en", "fr"]},
    ]
    plans = build_plans(sessions, interpreters)
    assert plans[0]["feasible"] and plans[1]["feasible"]
    # 两名译员都连译两节，第 3 节同时须休 -> 两个频道均缺班
    assert plans[2]["missing_channels"] == ["en", "fr"]
    # A 出现在前两节、不在第三节
    assert {a["interpreter_id"] for a in plans[0]["assignments"]} == {1, 2}
    assert {a["interpreter_id"] for a in plans[1]["assignments"]} == {1, 2}
    assert 1 not in {a["interpreter_id"] for a in plans[2]["assignments"]}
    # 第 4 节 A 休完可回来
    sessions.append({"slot": 4, "source": "zh", "targets": ["en", "fr"]})
    plans = build_plans(sessions, interpreters)
    assert 1 in {a["interpreter_id"] for a in plans[3]["assignments"]}


def test_changes_count_and_preference_for_stability():
    interpreters = [
        P(1, "A", {("zh", "en")}),
        P(2, "B", {("zh", "en")}),  # 与 A 同方向，引擎应优先留用老人
        P(3, "C", {("zh", "fr")}),
    ]
    sessions = [
        {"slot": 1, "source": "zh", "targets": ["en", "fr"]},
        {"slot": 2, "source": "zh", "targets": ["en", "fr"]},
    ]
    plans = build_plans(sessions, interpreters)
    first = {a["channel"]: a["interpreter_id"] for a in plans[0]["assignments"]}
    second = {a["channel"]: a["interpreter_id"] for a in plans[1]["assignments"]}
    assert first == second
    assert plans[1]["changes_from_prev"] == 0


def test_one_interpreter_one_channel_per_slot():
    interpreters = [P(1, "A", {("zh", "en"), ("zh", "fr")})]
    sessions = [{"slot": 1, "source": "zh", "targets": ["en", "fr"]}]
    plans = build_plans(sessions, interpreters)
    assert plans[0]["missing_channels"] == ["fr"]  # A 只能占一路


def test_validate_actual_violations():
    interpreters = [
        P(1, "A", {("zh", "en")}),
        P(2, "B", {("en", "de")}),
    ]
    state = WorkState()
    # 方向不符
    r = validate_actual("zh", ["en"], [{"interpreter_id": 2, "source": "zh", "channel": "en"}],
                        interpreters, state)
    assert not r.ok and any(c == "unknown_direction" for c, _ in r.violations)
    # 串译听源不存在
    r = validate_actual("zh", ["de"], [{"interpreter_id": 2, "source": "en", "channel": "de"}],
                        interpreters, state)
    assert not r.ok and any(c == "bad_relay_source" for c, _ in r.violations)
    # 合法串译
    r = validate_actual(
        "zh", ["en", "de"],
        [{"interpreter_id": 1, "source": "zh", "channel": "en"},
         {"interpreter_id": 2, "source": "en", "channel": "de"}],
        interpreters, state)
    assert r.ok
    assert {a.channel: a.hops for a in r.entries} == {"en": 1, "de": 2}
    # 缺覆盖不算结构性违规：实录可确认，但 missing 标出缺班频道
    r = validate_actual("zh", ["en", "de"],
                        [{"interpreter_id": 1, "source": "zh", "channel": "en"}],
                        interpreters, state)
    assert r.ok
    assert r.missing == ["de"]


def test_validate_forced_rest():
    interpreters = [P(1, "A", {("zh", "en")})]
    state = WorkState().advance(1, {1}).advance(2, {1})  # 连译两节
    r = validate_actual("zh", ["en"],
                        [{"interpreter_id": 1, "source": "zh", "channel": "en"}],
                        interpreters, state)
    assert not r.ok and any(c == "forced_rest" for c, _ in r.violations)


def test_actual_drives_replan():
    # 实录与机器计划不同（同方向换人），后续节必须基于实录的连译状态续排
    interpreters = [
        P(1, "A", {("zh", "en")}),
        P(2, "B", {("zh", "en")}),
    ]
    sessions = [
        {"slot": 1, "source": "zh", "targets": ["en"]},
        {"slot": 2, "source": "zh", "targets": ["en"]},
        {"slot": 3, "source": "zh", "targets": ["en"]},
    ]
    actuals = {
        1: [Assignment(1, "zh", "en", 1)],
        2: [Assignment(1, "zh", "en", 1)],  # A 连译两节
    }
    plans = build_plans(sessions, interpreters, actuals)
    # 第 3 节 A 须休，B 顶上 -> 可行但换人
    p3 = plans[2]
    assert p3["feasible"]
    assert p3["assignments"][0]["interpreter_id"] == 2
    assert p3["changes_from_prev"] == 1
