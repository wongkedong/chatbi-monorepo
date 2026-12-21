# Phase 3A 总纲与全局契约：高阶分析算子、ECharts 可视化、定时订阅与 IM 接入

> **使用方式**：将本文件放于 `docs/phase_3A/` 作为全局上下文，按顺序依次配合 `phase3a_01_TASK1` ~ `phase3a_06_TASK6` 投喂给 AI 编程工具。  
> **核心目标**：突破基础声明式取数边界，补齐 PG / MySQL / ClickHouse 三方言 YoY/MoM 同比环比、分组 TopN、滚动窗口、ECharts 自动图表、Python 归因沙箱、定时推数订阅与企微/钉钉/飞书 IM 机器人触达。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 6 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有开发必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 内增量演进，新增沙箱位于 `ChatbiPlatform/cokesandbox`，**严禁另建 `services/` 或 `apps/` 目录**；Compose 变更需同步维护 `docker-compose.yml` 与 `docker-compose.dev.yml`。
3. **Phase 3A 架构安全与方言铁律（严禁违背）**：
   - **沙箱绝对隔离**：`cokesandbox` 仅连接 `sandbox_net`（`internal: true`），严禁接入 `db_net` 或公网（无法解析 `postgres`、`mysql-risk`、`clickhouse-trade`、`redis`）；执行代码前必须经过 AST 安全检查（禁止 `os/subprocess/socket/open/eval/exec`），且仅接收 `cokecatalog` **已脱敏、已过 RLS** 的数据快照。
   - **ClickHouse 对比防畸变**：`ds_manager.py` 执行 ClickHouse 查询时必须下发 `join_use_nulls=1`，防止同比/环比 `LEFT JOIN` 将缺失的上期值填充为 `0` 导致增长率算错。
   - **后台订阅严禁提权**：定时推数任务与 IM 机器人回调必须绑定具体用户身份，强制经过 `sql_compiler`（RLS）与 `masking_service`（脱敏前置），严禁以管理员身份代查推送。
   - **Webhook 密钥加密**：`meta_subscription` 中的 IM Webhook URL/签名密钥必须复用 `app/security/crypto.py`（Fernet）加密存储，GET 接口掩码返回。
   - **服务边界不变**：`cokeai` 继续保持零数据库、零 Redis 直连。
   - **向后零退化**：Phase 1.5、Phase 2A、Phase 2B 与 Phase 2.5（ClickHouse）的核心 E2E 验收测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke
├── docker-compose.yml                         # 新增 cokesandbox (仅挂 internal: true 的 sandbox_net)
├── docker-compose.dev.yml                     # 同步挂载 cokesandbox 与 IM_MOCK_ENABLED=true
├── ChatbiPlatform/
│   ├── cokesandbox/                           # 【新增】隔离 Python 归因分析沙箱服务
│   │   ├── Dockerfile                         # 非 root 用户运行，仅装 fastapi/uvicorn/pandas/numpy
│   │   ├── requirements.txt
│   │   └── app/{main.py, executor.py}
│   ├── cokecatalog/app/
│   │   ├── db/
│   │   │   ├── ds_manager.py                  # 确保 ClickHouse 查询默认启用 join_use_nulls=1
│   │   │   └── migrations/phase3a.sql         # 新增 5 张业务表 + 历史同比环比种子数据
│   │   ├── models/{dsl.py, phase3a.py}
│   │   ├── services/
│   │   │   ├── sql_compiler.py                # YoY/MoM、分组 TopN、滚动窗口及 PG/MySQL/CK 三方言转译
│   │   │   ├── sandbox_client.py              # 【新增】调用 cokesandbox 执行脱敏数据归因
│   │   │   ├── favorite_service.py            # 【新增】常用问数收藏 CRUD
│   │   │   ├── snapshot_service.py            # 【新增】结果快照持久化与鉴权读取
│   │   │   ├── subscription_service.py        # 【新增】APScheduler + Redis 分布式锁定时推数
│   │   │   ├── im_adapter.py                  # 【新增】企微/钉钉/飞书/MockWebhook 统一推卡与回调
│   │   │   └── query_orchestrator.py          # 串联高阶 SQL、图表推荐、沙箱兜底与快照生成
│   │   └── api/{favorite_routes.py, snapshot_routes.py, subscription_routes.py, im_routes.py}
│   ├── cokeai/app/
│   │   ├── models/dsl.py
│   │   ├── services/{llm_service.py, chart_service.py}
│   │   └── api/internal_routes.py             # 新增 /chart/recommend 与 /semantic/generate-analysis-code
│   └── cokeweb/src/
│       ├── components/{ChartRenderer.vue, SandboxCodeDrawer.vue}
│       └── views/{ChatView.vue, SubscriptionView.vue, SnapshotView.vue}
└── tests/e2e/test_phase3a_e2e.py              # Phase 3A 12 项全栈黑盒验收测试
```

---

## 2. 核心协议与表结构契约

### 2.1 高阶分析 JSON DSL 扩展
在现有 `QueryDSL` 顶层新增 3 个可选块（默认 `null`/`[]`，100% 向后兼容）及 1 个新状态 `COMPLEX_ANALYSIS`：
* `comparisons`：`[{"type": "YOY|MOM|DOD", "pool_id": "...", "agg": "SUM", "output_mode": "RATE_AND_DIFF", "alias_prefix": "..."}]`
* `window_rank`：`{"partition_by": [...], "order_by_pool_id": "...", "agg": "SUM", "direction": "DESC", "top_n": 2, "rank_alias": "类内排名"}`
* `rolling`：`[{"pool_id": "...", "agg": "AVG", "window_size": 5, "unit": "TRADING_DAY", "alias": "近5交易日均值"}]`
* `status == "COMPLEX_ANALYSIS"` 时附带 `analysis_plan`：`{"objective": "...", "base_fetch_dsl": {...}}`。

### 2.2 智能图表推荐与沙箱契约
* **`cokeai` `POST /internal/v1/chart/recommend`**：返回 `ChartSpec`（`chart_type`: `line|bar|pie|combo|kpi|table_only`，含 `title`、`x_axis`、`series`、`y_axes`、`reason`），嵌入 SSE `event: result` 的 `chart_spec` 字段。
* **`cokeai` `POST /internal/v1/semantic/generate-analysis-code`**：接收脱敏 `rows_preview` 与 `objective`，返回 `def analyze(df: pd.DataFrame) -> dict` 脚本。
* **`cokesandbox` `POST /execute`**：接收 `code`、`columns`、`rows`、`timeout_sec`，返回 `status`（`OK|SECURITY_REJECTED|TIMEOUT|RUNTIME_ERROR`）、`columns`、`rows`、`insights`、`error`。

### 2.3 新增业务表（`chatbi_meta` — `phase3a.sql`）
1. `user_favorite_query`：`fav_id` (UUID PK), `user_id`, `fav_name`, `question`, `dsl_json`, `chart_spec_json`, `created_at`
2. `query_snapshot`：`snapshot_id` (UUID PK), `owner_user_id`, `question`, `dsl_json`, `caliber_card_json`, `columns_json`, `rows_json`, `chart_spec_json`, `summary`, `analysis_mode`, `sandbox_code`, `created_at`, `expires_at`
3. `meta_subscription`：`sub_id` (UUID PK), `owner_user_id`, `owner_roles_json`, `owner_attrs_json`, `sub_name`, `question`, `dsl_json`, `cron_expr`, `channel_type`, `webhook_url_encrypted`, `sign_secret_encrypted`, `is_enabled`, `last_run_at`, `last_status`, `created_at`, `updated_at`
4. `subscription_run_log`：`run_id` (BIGSERIAL PK), `sub_id`, `snapshot_id`, `trigger_type`, `row_count`, `push_status`, `error_msg`, `latency_ms`, `executed_at`
5. `im_user_binding`：`id` (BIGSERIAL PK), `channel_type`, `im_open_id`, `platform_user_id`, `status`