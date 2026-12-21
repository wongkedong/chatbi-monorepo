# 智能问数平台 MVP Demo：总纲与全局契约（SPEC OVERVIEW）

> **使用方式**：将本文件作为全局上下文，按顺序依次配合 `01_TASK1` ~ `06_TASK6` 投喂给 AI 编程工具。  
> **核心范式**：大模型管语义，规则引擎管确定性。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严禁跳步与一把梭**：本项目拆分为 6 个独立 Task。每次只允许执行用户指定的单个 Task；完成该 Task 的编码、自测并展示验证结果后，**必须停止并等待用户确认**，严禁自行开始下一个 Task。
2. **核心架构红线（不可违背）**：
   - **禁止让大模型直接生成 SQL**：大模型只能输出符合 Pydantic 约束的 JSON DSL。
   - **禁止将行级权限（RLS）写进 Prompt**：RLS 必须由确定性 SQL 编译器在 CTE 子查询层强制拼接。
   - **禁止硬编码写死查询逻辑**：所有选表、关联、字段映射、枚举翻译必须从元数据库动态读取计算。
3. **测试驱动验收**：每个后端 Task 必须附带可执行的 `pytest` 单元测试或验证脚本，且必须亲自运行通过（Exit Code 0）才算完成。
4. **代码整洁度**：使用 Python 3.10+ 类型注解（Type Hints），关键算法（单表降级、BFS 寻路、RLS 注入、公共水位线）需保留清晰中文注释。

---

## 1. Demo 技术栈与运行方式

* **后端框架**：Python 3.10+ / FastAPI / Uvicorn / Pydantic v2
* **数据库**：SQLite3（内置于 Python，分两个库文件：`data/metadata.db` 存元数据与审计日志，`data/warehouse.db` 存模拟金融数仓表）
* **字段池召回**：`rank-bm25` + `jieba`（中文分词）+ 精确同义词命中保底
* **大模型客户端**：官方 `openai` Python SDK（支持通过 `.env` 配置私有化 vLLM 部署的 27B/32B 模型，开启 `guided_json`；**同时内置 `LLM_MODE=mock` 模式**，无需显卡/API Key 即可完整跑通演示与测试）
* **前端界面**：零构建静态单页应用（Vue 3 CDN + Tailwind CSS CDN），由 FastAPI StaticFiles 托管，`http://127.0.0.1:8000` 一键访问。

---

## 2. 项目目录结构

```text
chatbi-mvp-demo/
├── .env.example                 # 环境变量模板（LLM_MODE, LLM_BASE_URL, LLM_API_KEY, LLM_MODEL）
├── requirements.txt             # 依赖清单
├── README.md                    # 一键启动与演示说明
├── main.py                      # FastAPI 启动入口
├── app/
│   ├── __init__.py
│   ├── config.py                # 配置加载
│   ├── db/
│   │   ├── database.py          # SQLite 连接管理（metadata.db 与 warehouse.db 只读执行）
│   │   └── init_seed.py         # 建表 DDL 与金融业务模拟数据初始化脚本
│   ├── models/
│   │   ├── dsl.py               # 标准 JSON DSL Pydantic 模型与动态 Enum Schema 生成器
│   │   └── meta.py              # 元数据与 API 请求/响应模型
│   ├── services/
│   │   ├── meta_service.py      # 元数据 CRUD、主映射校验、数据对象 SQL Dry-Run 校验
│   │   ├── recall_service.py    # 混合召回（精确同义词 + BM25 Top 15）
│   │   ├── llm_service.py       # 27B OpenAI/vLLM 客户端 + 受控 Schema 解码 + Mock 引擎 + NLG 解读
│   │   ├── sql_router.py        # 选优路由（硬过滤 → 强锁定校验 → 单表最小覆盖降级 → BFS 拓扑寻路）
│   │   ├── sql_compiler.py      # CTE 物理 SQL 编译、枚举翻译、公共水位线时间下推、RLS 强注入、防爆闸门
│   │   └── query_orchestrator.py# 端到端问数编排、白盒口径胶囊生成、审计日志落库
│   └── api/
│       ├── query_routes.py      # /api/v1/query/ask, /api/v1/query/feedback, /api/v1/users
│       └── meta_routes.py       # /api/v1/meta/* 管理接口
├── static/
│   └── index.html               # 完整前端工作台（问数对话 Tab + 元数据管理 Tab + 审计日志 Tab）
├── data/                        # SQLite 数据文件目录（自动创建）
└── tests/
    ├── test_seed.py             # Task 1 验证
    ├── test_sql_engine.py       # Task 2 验证
    ├── test_semantic.py         # Task 3 验证
    └── test_e2e.py              # Task 6 端到端 8 大验收场景自动化测试
```

---

## 3. 核心业务数据与协议契约

### 3.1 模拟业务数仓（`warehouse.db`）
1. **`dwd_prod_info`（产品主数据表，粒度：`PRODUCT`）**
   - 字段：`prod_code`, `prod_name`, `prod_type`（`'01'`=权益类, `'02'`=固收类, `'03'`=混合类）, `risk_level`（`'R2'`/`'R3'`/`'R4'`）, `manager_id`, `manager_name`, `setup_date`
   - 数据：至少 6 只产品（含 `Y001` `"Y产品(稳健权益)"`、`Y002` `"蓝筹精选混合"` 等），分属 `MGR_A`（4只）与 `MGR_B`（2只）。
2. **`dws_prod_val_daily`（产品每日估值持仓表，粒度：`PRODUCT_DATE`）**
   - 字段：`prod_code`, `trade_date`, `holding_share`（份）, `nav`, `aum`（元）, `manager_id`
   - 数据：覆盖最近 10 个交易日（`2026-12-07` 至 `2026-12-18`），最新日期为 `2026-12-18`。
3. **`dws_prod_perf_daily`（产品每日业绩表，粒度：`PRODUCT_DATE`）**
   - 字段：`prod_code`, `trade_date`, `return_1m`（%）, `return_ytd`（%）, `max_drawdown`（%）, `manager_id`
   - 数据：最新日期故意停留在 `2026-12-17`（比估值表晚一天，用于验证跨表 `LATEST` 公共就绪日对齐）。
4. **`dim_trade_calendar`（交易日历表）**
   - 字段：`cal_date`, `is_trading_day`（1/0），覆盖 2026 年全年，周末为 0。

### 3.2 模拟登录角色（RLS 权限演示）
通过请求头 `X-User-Id` 传递：
* `admin`：全量数据权限（`ALL`）
* `mgr_a`：仅可查 `manager_id IN ('MGR_A')`（4 只产品）
* `mgr_b`：仅可查 `manager_id IN ('MGR_B')`（2 只产品）

### 3.3 标准 JSON DSL 契约（27B 输出协议）
```json
{
  "status": "READY",
  "clarification_msg": null,
  "select": [
    { "pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码" },
    { "pool_id": "pool_holding_share", "agg": "SUM", "alias": "总持仓份额" }
  ],
  "time_range": {
    "time_pool_id": "pool_trade_date",
    "type": "LATEST",
    "relative_unit": null,
    "relative_value": null,
    "start_date": null,
    "end_date": null
  },
  "filters": {
    "logic": "AND",
    "conditions": [
      { "pool_id": "pool_prod_type", "agg": "NONE", "op": "EQ", "value": ["权益类"] }
    ]
  },
  "order_by": [
    { "pool_id": "pool_holding_share", "agg": "SUM", "direction": "DESC" }
  ],
  "limit": 10
}
```
* `status`：`READY` | `NEED_CLARIFICATION` | `OUT_OF_SCOPE`
* `agg`：`NONE` | `SUM` | `AVG` | `COUNT` | `COUNT_DISTINCT` | `MAX` | `MIN`
* `time_range.type`：`LATEST` | `RELATIVE` | `YTD` | `ABSOLUTE`
* `op`：`EQ` | `NEQ` | `GT` | `GTE` | `LT` | `LTE` | `IN` | `NOT_IN` | `LIKE` | `BETWEEN` | `IS_NULL`
* **约束**：不设 `group_by`（由编译器自动推导）；`filters.conditions[].value` 统一为数组 `List`。