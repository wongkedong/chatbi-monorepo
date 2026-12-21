# Phase 3A - Task 1：高阶分析 DSL 扩展与 PG/MySQL/ClickHouse 三方言窗口/同比环比编译器

> **前置依赖**：请先阅读 `docs/phase_3A/phase3a_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
完成 Phase 3A 元数据迁移与三库历史同比/环比底表数据补充，扩展 `QueryDSL` 模型，并将 `sql_compiler` 与 `ds_manager` 升级至支持 **YoY/MoM/DoD 同比环比、分组 TopN 窗口排名、滚动交易日窗口**，且经 `sqlglot` 转译后在 **PostgreSQL、MySQL 8.0 与 ClickHouse 24.8** 均精确执行。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase3a.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`，创建总纲 2.3 节定义的 5 张新表，并写入默认 `im_user_binding`（`mock_webhook/im_admin -> admin`、`im_mgr_a -> mgr_a`、`im_mgr_b -> mgr_b`）。
   - **补充三库历史同比/环比种子数据**：
     - `chatbi_warehouse`（PG）：`dim_trade_calendar` 扩展 2025 年日历，`dws_prod_val_daily` 补充上月同期（`2026-11-18`）与去年同期（`2025-12-18`）数据。
     - `mysql-risk`（MySQL 8.0）：`dws_credit_exposure_daily` 补充 `2026-11-18` 数据。
     - `clickhouse-trade`（ClickHouse 24.8）：在 `infra/clickhouse/init_trade.sql`（或幂等种子脚本）中为 `trade_ck.dws_trade_flow_daily` 补充 `2026-11-18` 上月同期数据（刻意留空 1 个产品的上月记录，用于验证 `join_use_nulls=1` 返回 `NULL` 而非 `0`）。
2. **高阶 DSL 模型对齐**：
   - 同步扩展 `ChatbiPlatform/cokecatalog/app/models/dsl.py` 与 `ChatbiPlatform/cokeai/app/models/dsl.py`，支持 `comparisons`、`window_rank`、`rolling` 及 `COMPLEX_ANALYSIS`。
3. **ClickHouse `join_use_nulls=1` 防护（`ChatbiPlatform/cokecatalog/app/db/ds_manager.py`）**：
   - 在 ClickHouse 只读查询的 `settings` 字典中强制补充 `"join_use_nulls": 1`，确保同比/环比 `LEFT JOIN` 缺失上期数据时返回 `NULL` 而非默认值 `0`。
4. **高阶 SQL 编译器升级（`ChatbiPlatform/cokecatalog/app/services/sql_compiler.py`）**：
   - **同比/环比（`comparisons`）**：基于 `dim_trade_calendar` 精准定位对比交易日，生成 `curr_cte` 与 `prev_cte`（**二者均强制注入 RLS**），外层按非聚合维度 `LEFT JOIN`，输出上期值、变动额与防除零增长率 `ROUND((curr - prev) * 100.0 / NULLIF(ABS(prev), 0), 2)`，并在 `caliber_card` 记录对比基准日。
   - **分组 TopN（`window_rank`）**：外层包 `ranked_cte` 生成 `ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...) AS _rn`，最外层 `WHERE _rn <= top_n`。
   - **滚动窗口（`rolling`）**：自动将底层 CTE 起始日向前扩展 `window_size - 1` 个交易日，计算 `AVG/SUM(...) OVER (PARTITION BY ... ORDER BY ... ROWS BETWEEN N-1 PRECEDING AND CURRENT ROW)`，最外层再裁切回用户请求的展示区间。
   - **ClickHouse 别名遮蔽规避**：检查生成的多层 CTE 与窗口表达式，避免 `ORDER BY`/`GROUP BY` 与 `SELECT` 别名冲突引发 ClickHouse `ILLEGAL_AGGREGATION`。
5. **`cokeai` 识别升级（`ChatbiPlatform/cokeai/app/services/llm_service.py`）**：
   - 更新 System Prompt；扩展 `LLM_MODE=mock` 支持识别同比、环比、分组前 N 名、近 5 个交易日移动平均及复杂波动率归因问句（覆盖 PG、MySQL 与 ClickHouse 业务域）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3a_advanced_sql.py`（真实在 PG、MySQL 8.0 与 ClickHouse 24.8 执行校验）100% 通过：
1. PG 上 `MOM`/`YOY`/`DOD` 增长率与手工计算精确一致，上期为 0 返回 `NULL` 不报错，RLS 对当期/上期双生效。
2. 分组 TopN 每类严格不超过 2 条且组内排名正确；近 5 交易日移动平均首日已纳入前 4 个交易日数据。
3. MySQL 8.0（`ds_mysql_risk`）上分组 TopN 与 `MOM` 环比经 `sqlglot` 转译执行通过。
4. **ClickHouse 24.8（`ds_ck_trade`）验证通过**：`MOM` 环比（含上月无记录产品安全返回 `NULL` 而非 `0`）、分组 TopN 与近 5 交易日滚动均值经 `sqlglot` 转译后全部精确执行。