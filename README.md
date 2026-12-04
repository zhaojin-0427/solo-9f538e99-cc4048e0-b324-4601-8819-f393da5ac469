# 同传轮休排班 API（FastAPI + SQLite）

会议多语种接力传译的排班与实录服务。协调员录入议程与译员听译方向后，
系统自动排出每节上岗译员、听源、串译频道与换人次数；节末按实际上岗确认，
违规实录退回、已记出勤保留，合法实录用于后续续排，排不齐时保留实录并提示缺班。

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
| GET | `/conferences/{cid}/status` | 一页总览：排班 + 确认节次 + 缺班 + 违规 |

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

# 单元 + API 测试（15 个用例）
pytest -q
```

## 目录结构

```
app/
  models.py     Pydantic 入参/出参与上限校验
  db.py         sqlite3 存储层（WAL，表结构见文件头）
  scheduler.py  纯函数排班引擎：回溯搜索、连休状态、实录合法性校验
  main.py       FastAPI 路由与事务编排
demo/e2e_demo.py  真人视角端到端脚本
tests/          引擎规则与 API 全流程测试
Dockerfile / docker-compose.yml / requirements.txt
```
