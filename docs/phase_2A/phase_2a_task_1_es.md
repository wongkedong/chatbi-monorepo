# Phase 2A - Task 1：元数据扩展 DDL、ES 容器编排与限额域模拟底表

> **前置依赖**：请先阅读 `phase2a_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
在现有容器底座上引入隔离的 Elasticsearch 服务，完成 PostgreSQL 元数据表的向后兼容扩展，并在数仓中准备好“合规限额”与“申赎流水（N:M）”物理底表（**严禁预先写入限额元数据，留待 Task 6 检验零代码接入**）。

## 2. 具体开发内容
1. **更新 `docker-compose.yml`**：
   - 新增单节点轻量 `elasticsearch` 容器（镜像 `docker.elastic.co/elasticsearch/elasticsearch:8.14.3`，配置 `discovery.type=single-node`、`xpack.security.enabled=false`、`ES_JAVA_OPTS=-Xms512m -Xmx512m` 与健康检查）。
   - **网络隔离红线**：`elasticsearch` 仅挂载至 `internal_ai_net`，`ai-service` 继续不加入 `db_net`。
2. **幂等迁移脚本（`services/core-service/app/db/migrations/phase2a.sql` 并集成至 `init_seed.py`）**：
   - 在 `chatbi_meta` 新增 `meta_domain`、`meta_few_shot`、`meta_entity_config`，扩展 `meta_field_pool` 与 `meta_data_object`。
   - 老产品域数据自动归入 `dom_product`；将 `pool_holding_share` 与 `pool_aum` 设为 `SEMI_ADDITIVE_LAST`；将 `pool_prod_name` 绑定 `entity_index_key = 'idx_product'`；补充 1 条产品域默认衍生公式池与 3 条默认 `meta_few_shot`。
   - **在 `chatbi_warehouse` 新增 3 张物理表并灌入测试数据**：
     - `dwd_limit_rule`（`limit_id`, `limit_name`, `portfolio_id`, `desk_id`, `limit_type`, `limit_cap`, `warn_ratio`）：至少 5 条限额规则，分属 `DESK_A` 和 `DESK_B`。
     - `dws_limit_usage_daily`（`limit_id`, `trade_date`, `used_exposure`, `desk_id`）：覆盖 `2026-12-07` 至 `2026-12-18`，包含正常、预警（>=80%）、超限（>=100%）三种状态。
     - `dws_prod_flow_daily`（`flow_id`, `prod_code`, `trade_date`, `flow_type`, `amount`, `manager_id`）：一天同一产品有多条申赎流水，用于与估值表构成典型 `N:M` 防膨胀验证场景。
   - 授予 `wh_readonly` 对新增物理表的只读 `SELECT` 权限。
3. **扩展角色属性**：为 `mgr_a` 补充 `allowed_desk_ids = ['DESK_A']`，为 `mgr_b` 补充 `allowed_desk_ids = ['DESK_B']`。

## 3. 验收标准（DoD）
1. `docker compose up -d postgres elasticsearch` 均进入 `healthy` 状态。
2. 运行 `pytest services/core-service/tests/test_phase2a_migration.py` 100% 通过：验证新表/新列结构、`wh_readonly` 只读限制、`chatbi_meta` 中此时**不存在** `dom_limit` 元数据但 `chatbi_warehouse` 已存在限额表与申赎流水表。