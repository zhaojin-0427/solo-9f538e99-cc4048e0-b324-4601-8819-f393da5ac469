# 同传轮休排班与劳务费结算 API（FastAPI + SQLite）

会议多语种接力传译的排班、实录与按节劳务费结算服务。协调员录入议程与译员听译方向后，
系统自动排出每节上岗译员、听源、串译频道与换人次数；节末按实际上岗确认，
违规实录退回、已记出勤保留，合法实录用于后续续排，排不齐时保留实录并提示缺班。
财务侧每场会议登记一次劳务费总预算与直译/串译单价（金额一律整数分），
按已确认实录逐节结算，整节付齐才入账，支持部分结清/整批退回与并发安全。

## 业务规则

- 至多 **5 节议程**、至多 **6 名译员**（Pydantic 入参强校验）。
- 每节有一个发言原声语种 `floor`，每个听众所需语种（除原声外）要接通一路口译。
- 一路 = 一名译员听 `source` 译出 `channel`：
  - `source == floor`：直听，1 跳；
  - `source` 为同节另一译语频道：串译，链路 `原声 -> 中转语 -> 目标语` 共 **2 跳**，
    即最多经过两次翻译；不允许三跳及以上。
- 每名译员每节最多译一路；**连译两节后下一节强制休息**。
- 译员必须具备对应的 `(source, target)` 听译方向。
- 排班按 `(缺班频道数, 串译路数, 换人数, 上岗人数)` 取最优；找不到全员方案时
  给出尽力方案，缺的频道进 `missing_channels`，不丢弃任何已确认实录。
- 节末实录校验：
  - **结构性违规**（一人多路、应休未休、方向不符、听源不存在、链路过长、环路、
    频道重复）→ 整体退回、不写出勤，逐条写入违规表；此前出勤照旧。
  - **缺班**（合法译路未覆盖全部频道）→ 合法部分照样确认保留，缺班频道写入
    `missing_channels` 并以 `shortfall` 提示码留痕。
- 合法实录一经确认即用于续排（连译状态、换人基准都以实录为准），不可覆盖。

## 劳务费结算规则（整数分）

- 每场会议**只登记一次**总预算与两个单价：`direct_price`（直听原声/直译每路）、
  `relay_price`（听译语/串译每路），金额全部为整数分（Pydantic `StrictInt`，拒收小数）。
- 仅按**已确认的节末实录**计费：
  - `hops=1` 直听原声 → 按直译单价；`hops=2` 听译语串译 → 按串译单价；
  - **中转译员**（建出中转语频道的一线译员）本身是一路直译，按直译价同样计费，不会漏算；
  - 每名译员每节最多一路，每节每人恰有一条计费明细；缺班节零上岗时本节费用为 0，仍可入账。
- **未确认的节次待结**（返回原因 `actual_not_confirmed`），确认后可再次提交结算。
- **每节须整节付齐才入账**，不允许只付一部分；已结节次重报返回**原明细**且
  `deducted_now=false`，不重复扣款（幂等）。
- 合报多节而余额只够付其中一部分时，由 `mode` 决定：
  - `partial`（默认）：按提交顺序先结清付得起的节次，付不起的给出
    `insufficient_balance` 原因与应付额，留待财务重选；
  - `all_or_none`：余额不能付齐全批待结节次时**整批退回**（HTTP 409），一分不扣。
- 并发结算经 SQLite `BEGIN IMMEDIATE` 写锁在临界区内串行化，两笔请求同时结算也
  **守住本场总预算**，不会把同一份余额花两遍。
- 回包列出：已结节次（含每节明细与是否本次扣款）、每位译员金额汇总、
  未结原因与应付额、已支用与余额；结算明细落库，**服务重启后仍可查**。

## 启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs （根路径 / 自动跳转 /docs）
```

SQLite 数据文件位于卷 `relay-data` 内的 `/data/relay.db`（可用环境变量 `RELAY_DB` 覆盖）。

本地无 Docker 时：

```bash
pip install -r requirements.txt
RELAY_DB=./relay.db uvicorn app.main:app --reload
```

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/conferences` | 录入议程（≤5 节）与译员（≤6 人），建会即排班 |
| GET | `/conferences` / `/conferences/{cid}` | 会议列表 / 详情 |
| GET | `/conferences/{cid}/plan` | 排班表：每节译员、听源、串译频道、缺班、换人次数 |
| POST | `/conferences/{cid}/plan` | 按最新实录重新续排 |
| POST | `/conferences/{cid}/sessions/{slot}/actual` | 节末实录确认（违规 422 退回；缺班 200 保留并提示） |
| GET | `/conferences/{cid}/actuals` | 已确认实录（出勤） |
| GET | `/conferences/{cid}/violations` | 违规退回记录与缺班提示（含被退回的原始报文） |
| GET | `/conferences/{cid}/status` | 一页总览：排班 + 确认节次 + 缺班 + 违规 + 预算/已结节次 |
| POST | `/conferences/{cid}/budget` | 登记一次总预算与直译/串译单价（整数分），重复登记 409 |
| GET | `/conferences/{cid}/budget` | 预算视图：总额、已支用、余额、已结节次 |
| POST | `/conferences/{cid}/settlements` | 合报结算一节或多节（`partial`/`all_or_none`），含已结/未结/译员汇总/余额 |
| GET | `/conferences/{cid}/settlements` | 已结劳务费明细（持久化，重启可查） |

排班对象字段：

```json
{
  "slot": 3,
  "floor_source": "fr",
  "required_targets": ["zh", "en", "de"],
  "assignments": [
    {"interpreter_id": 5, "interpreter_name": "戊", "source": "fr", "channel": "zh", "hops": 1, "relayed": false},
    {"interpreter_id": 4, "interpreter_name": "丁", "source": "fr", "channel": "en", "hops": 1, "relayed": false},
    {"interpreter_id": 3, "interpreter_name": "丙", "source": "zh", "channel": "de", "hops": 2, "relayed": true}
  ],
  "relay_channels": ["de"],
  "auxiliary_channels": [],
  "missing_channels": [],
  "changes_from_prev": 1,
  "feasible": true
}
```

## 演示与测试

```bash
# 端到端演示（需先启动服务）：建会 -> 看排班 -> 违规退回 -> 合法续排 -> 缺班留存
BASE_URL=http://127.0.0.1:8000 python demo/e2e_demo.py

# 劳务费结算实测（需先启动服务）：
#   串译计费、首次扣款与重报幂等、余额只够一节的两节合报(partial/整批退回)、
#   并发结算守预算、已结明细查询
BASE_URL=http://127.0.0.1:8000 python demo/settlement_demo.py
# 重启服务后核对已结明细仍在：
BASE_URL=http://127.0.0.1:8000 python demo/settlement_demo.py --check <会议id>

# 单元 + API 测试（30 个用例，含计费引擎、并发结算与重启持久化）
pytest -q
```

结算请求/回包示例：

```json
// POST /conferences/1/settlements
{"slots": [1, 2], "mode": "partial"}

// 200（余额只够第 1 节时）
{
  "conference_id": 1, "mode": "partial",
  "total_budget": 3000, "direct_price": 1000, "relay_price": 1500,
  "spent_amount": 2500, "balance": 500,
  "settled": [{
    "slot": 1, "fee_total": 2500, "deducted_now": true,
    "lines": [
      {"interpreter_id": 1, "interpreter_name": "甲", "slot": 1,
       "source": "zh", "channel": "en", "hops": 1, "kind": "direct",
       "unit_price": 1000, "amount": 1000},
      {"interpreter_id": 2, "interpreter_name": "乙", "slot": 1,
       "source": "en", "channel": "de", "hops": 2, "kind": "relay",
       "unit_price": 1500, "amount": 1500}
    ]
  }],
  "unsettled": [{
    "slot": 2, "reason": "insufficient_balance",
    "detail": "本节应付 2500 分，当前余额仅 500 分，无法整节付齐，留待财务重选",
    "fee_total": 2500, "lines": [ ]
  }],
  "interpreter_totals": [
    {"interpreter_id": 1, "interpreter_name": "甲", "total_amount": 1000, "line_count": 1},
    {"interpreter_id": 2, "interpreter_name": "乙", "total_amount": 1500, "line_count": 1}
  ],
  "rejected_whole_batch": false
}
```

## 目录结构

```
app/
  models.py     Pydantic 入参/出参与上限校验（含整数分预算/结算模型）
  db.py         sqlite3 存储层（WAL，表结构见文件头；BEGIN IMMEDIATE 写锁）
  scheduler.py  纯函数排班引擎：回溯搜索、连休状态、实录合法性校验
  billing.py    纯函数计费引擎：直听/串译定价、中转译员计费、按译员汇总
  main.py       FastAPI 路由与事务编排（排班、实录、财务结算）
demo/e2e_demo.py          真人视角端到端脚本
demo/settlement_demo.py   劳务费结算实测脚本（含并发与重启核对）
tests/          引擎规则、API 全流程、计费与并发/持久化测试
Dockerfile / docker-compose.yml / requirements.txt
```
