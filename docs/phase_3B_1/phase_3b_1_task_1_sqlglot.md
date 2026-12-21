# Phase 3B-1 - Task 1：治理元数据迁移与 `sqlglot` 三方言全链路血缘解析引擎（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_3B_1/phase3b_1_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
完成 Phase 3B-1 元数据迁移，基于 `sqlglot` 构建覆盖 PostgreSQL / MySQL 8.0 / ClickHouse 24.8 三方言的五级全链路血缘解析引擎，并提供列级精度的变更前置影响评估 API。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase3b_1.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`（幂等执行），创建总纲 2.1 节定义的 4 张新表并扩展 `meta_data_object`。
   - 当 `IM_MOCK_ENABLED=true` 时，写入 1 条默认指向本地 Mock Sink 的 `meta_governance_alert_channel` 便于本地验收。
2. **治理模型定义（`ChatbiPlatform/cokecatalog/app/models/governance.py`）**：
   - 定义血缘图谱节点/边、变更影响评估请求与响应、巡检报告及告警渠道 Pydantic 模型。
3. **全链路血缘解析引擎（`ChatbiPlatform/cokecatalog/app/services/lineage_service.py`）**：
   - **SQL 物理表与列血缘提取**：按数据对象所属数据源的 `dialect`（`postgres`/`mysql`/`clickhouse`）调用 `sqlglot.parse_one(sql, read=dialect)`，剔除 CTE 内部别名，提取真实上游物理表（规范化为 `{datasource_id}::{table_name}`）及投影列来源信息。
   - **五级全链路血缘构建**：
     1. `PHYSICAL_TABLE` → `DATA_OBJECT`（`EXTRACTS_FROM`）
     2. `DATA_OBJECT` → `FIELD_POOL`（基于 `meta_field_mapping`，记录 `physical_col` 与 `is_primary`）
     3. `FIELD_POOL` → `FORMULA_POOL`（基于 `formula_deps`）
     4. `FIELD_POOL / FORMULA_POOL` → `SUBSCRIPTION`（解析 `meta_subscription.dsl_json` 全部引用池）
     5. `FIELD_POOL / FORMULA_POOL` → `FAVORITE`（解析 `user_favorite_query.dsl_json` 全部引用池）
   - **影响评估算法（`assess_impact`）**：支持从任意物理表（可选精确到 `column_name`，仅追踪映射到该列的字段池）、数据对象或字段池出发执行有向 BFS，输出受影响的下游对象、字段池、公式池、订阅、收藏及风险等级（波及启用中定时订阅判为 `HIGH`，波及衍生公式或多字段池判为 `MEDIUM`，其余 `LOW`）。
4. **自动刷新钩子与路由挂载**：
   - 在 `meta_service.py` 与 `subscription_service.py` 写操作后自动触发血缘刷新。
   - 新增 `ChatbiPlatform/cokecatalog/app/api/governance_routes.py`（强制 `require_roles(["ADMIN"])`）并在 `app/main.py` 挂载，先暴露 `/lineage/graph`、`/lineage/rebuild`、`/lineage/impact`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_1_lineage.py` 100% 通过：
1. 准确解析 PG、MySQL、ClickHouse 三方言数据对象的底层物理表，不把 CTE 临时表名误判为物理表。
2. 完整产出 `物理表 → 数据对象 → 基础字段池 → 衍生公式池 → 定时订阅` 五级连通路径。
3. 传入物理表与特定物理列名调用 `assess_impact`，精准命中依赖该列的字段池、公式与订阅，不误报同表无关字段池。