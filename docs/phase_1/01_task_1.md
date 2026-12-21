# Task 1：工程骨架、模拟数仓与元数据初始化

> **前置依赖**：请先完整阅读 `00_SPEC_OVERVIEW.md` 并严格遵守其中的第 0 节协作规范。本轮**只执行 Task 1**，完成后停止并等待确认。

---

## 1. 开发目标
搭建完整的项目基础骨架，实现 `metadata.db` 与 `warehouse.db` 的双库隔离连接管理，并编写幂等的初始化脚本，灌入用于后续选优降级、公共水位线、RLS 权限演示的完整模拟数据。

## 2. 具体开发内容

### 2.1 基础配置与依赖
- 创建 `00_SPEC_OVERVIEW.md` 中定义的目录结构。
- 编写 `requirements.txt`（包含 `fastapi`, `uvicorn`, `pydantic`, `pydantic-settings`, `openai`, `rank-bm25`, `jieba`, `pytest`, `httpx`）。
- 编写 `.env.example` 与 `app/config.py`（支持配置 `LLM_MODE=mock|openai`、`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`METADATA_DB_PATH`、`WAREHOUSE_DB_PATH`）。

### 2.2 双库连接管理（`app/db/database.py`）
- 封装 `get_meta_conn()`：用于 `data/metadata.db` 读写，开启 `row_factory = sqlite3.Row`。
- 封装 `get_warehouse_ro_conn()`：用于 `data/warehouse.db` **严格只读执行**（使用 SQLite URI `file:...?mode=ro`），从驱动层彻底杜绝任何 `DROP/DELETE/UPDATE` 注入风险。

### 2.3 建表与种子数据脚本（`app/db/init_seed.py`）
支持直接运行 `python -m app.db.init_seed` 幂等重建并初始化两库：

1. **模拟业务数仓（`warehouse.db`）**：
   - 建表并灌入 `dwd_prod_info`（6 只产品，`MGR_A` 4 只、`MGR_B` 2 只）、`dws_prod_val_daily`（10 个交易日，最新日 `2026-12-18`）、`dws_prod_perf_daily`（最新日 `2026-12-17`）、`dim_trade_calendar`（2026 年全年）。
2. **元数据库（`metadata.db`）**：
   - 建立 6 张核心表：`meta_field_pool`、`meta_data_object`、`meta_pool_mapping`、`meta_join_edge`、`meta_rls_rule`、`query_audit_log`。
   - 灌入 **3 个数据对象**：`obj_prod_master`（主数据）、`obj_prod_valuation`（估值持仓，`latest_biz_date='2026-12-18'`）、`obj_prod_perf`（业绩数据，`latest_biz_date='2026-12-17'`）。
   - 灌入 **12+ 个字段池**，必须满足以下关键配置：
     - `pool_prod_code`（产品代码）：`lock_level='SOFT'`，主映射 `obj_prod_master`，副映射 `obj_prod_valuation` 和 `obj_prod_perf`（用于触发单表 0-JOIN 降级）。
     - `pool_prod_name`（产品名称）：`lock_level='HARD'`，仅主映射 `obj_prod_master`。
     - `pool_holding_share`（持仓份额）：`lock_level='HARD'`，同义词含 `["份额", "持有份额", "头寸"]`，主映射 `obj_prod_valuation`。
     - `pool_prod_type`（产品类型）：`enum_values_json='{"权益类": "01", "固收类": "02", "混合类": "03"}'`。
     - `pool_trade_date`（交易日期）：`is_time_axis=1`，`lock_level='SOFT'`。
     - 其余池子覆盖：`pool_risk_level`、`pool_manager_name`、`pool_nav`、`pool_aum`、`pool_return_1m`、`pool_return_ytd`、`pool_max_drawdown`。
   - 灌入关联拓扑边（`meta_join_edge`）：主数据与估值表（`1:N`）、主数据与业绩表（`1:N`）、估值表与业绩表（`1:1`，按 `prod_code + trade_date` 关联）。
   - 灌入 RLS 规则（`meta_rls_rule`）：`policy_key='rls_fund_manager'`，`filter_expr='manager_id IN (:allowed_ids)'`。

## 3. 验收标准（DoD）
编写并运行 `pytest tests/test_seed.py`，必须全部通过：
1. 验证 `metadata.db` 与 `warehouse.db` 所有表存在且种子数据行数符合预期。
2. 验证 `meta_pool_mapping` 中每个活跃字段池有且仅有 1 条 `is_primary=1` 的映射。
3. 验证通过 `get_warehouse_ro_conn()` 执行 `DELETE FROM dwd_prod_info` 会抛出只读异常。