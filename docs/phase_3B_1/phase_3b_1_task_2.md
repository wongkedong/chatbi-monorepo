# Phase 3B-1 - Task 2：PG / MySQL / ClickHouse 三方言自动巡检引擎、告警推送与监控指标（`cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ds_manager.py` 实现三方言统一只读干跑探针，构建每日定时与手动可触发的自动巡检引擎，实现列缺失/类型变更精准熔断、IM 防风暴告警与 Prometheus 治理指标暴露。

## 2. 具体开发内容
1. **三方言统一只读探针（`ChatbiPlatform/cokecatalog/app/db/ds_manager.py`）**：
   - 新增 `inspect_object_schema(ds_id, sql_definition, timeout_sec=10)`：
     - **PostgreSQL**：只读事务 + `SET LOCAL statement_timeout = '10000'`，依次执行 `EXPLAIN (FORMAT JSON) <sql>` 与 `SELECT * FROM (<sql>) AS _coke_inspect LIMIT 0`，提取列名与归一化类型（`NUMERIC`/`STRING`/`DATE`/`BOOLEAN`/`OTHER`）。
     - **MySQL 8.0**：`SET SESSION TRANSACTION READ ONLY` + `read_timeout=10`，依次执行 `EXPLAIN <sql>` 与 `SELECT * FROM (<sql>) AS _coke_inspect LIMIT 0`，提取列名与归一化类型。
     - **ClickHouse**：通过 `clickhouse-connect` 透传 `settings={"readonly": 1, "max_execution_time": 10, "result_overflow_mode": "break"}`，依次执行 `EXPLAIN AST <sql>` 与 `SELECT * FROM (<sql>) LIMIT 0`，从 `column_names` 与 `column_types` 提取列名与归一化类型。
     - 统一归类标准 `error_code`（`DS_UNREACHABLE`/`SQL_SYNTAX_ERROR`/`TABLE_OR_COL_NOT_FOUND`/`TIMEOUT`）。
2. **自动巡检与告警引擎（`ChatbiPlatform/cokecatalog/app/services/inspection_service.py`）**：
   - **列缺失与类型兼容校验**：比对探针结果与 `meta_field_mapping` 期望列及 `meta_field_pool.data_type`：
     - SQL 报错或缺失任意已映射物理列 → 判定 `BROKEN`（`MAPPED_COLUMN_MISSING`）。
     - 数值池底列变为 `STRING` 或日期池底列变为非日期/非字符串 → 判定 `BROKEN`（`TYPE_MISMATCH`）；轻微数值精度变化判定 `WARNING`。
     - 异常时调用 `lineage_service.assess_impact` 计算波及的公式池与定时订阅并记入 `meta_inspection_item`。
   - **状态跃迁与热同步**：更新 `meta_data_object.health_status`、`health_message`、`last_inspected_at`；若存在任意对象状态变更，异步通知 `cokeai` 调用 `/internal/v1/index/reload`。
   - **IM 防风暴告警**：仅在 `prev_status != curr_status`（`HEALTHY/WARNING → BROKEN` 发【紧急熔断告警卡】；`BROKEN → HEALTHY` 发【恢复自愈通知卡】）时，复用 `im_adapter.py` 向启用的 `meta_governance_alert_channel` 推卡。
   - **定时调度与分布式锁**：在 FastAPI `lifespan` 注册每日巡检任务（`INSPECTION_CRON`，默认 `0 7 * * *`），使用 Redis `SETNX` 锁防多副本重复执行。
   - **Prometheus 指标与告警规则**：暴露 `chatbi_object_health_status{ds_id, dialect, object_id}`、`chatbi_broken_objects_count{dialect}`、`chatbi_inspection_runs_total{trigger_type, result}`，并新增 `infra/prometheus/alert_rules.yml`。
3. **补全治理路由（`ChatbiPlatform/cokecatalog/app/api/governance_routes.py`）**：
   - 暴露 `/inspection/run`、`/inspection/summary`、`/inspection/runs` 及 `/alert-channels/*`（CRUD + `POST /{channel_id}/test`，密码/URL 加密落库、GET 掩码）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_1_inspection.py` 100% 通过：
1. 对 PG、MySQL、ClickHouse 三套真实容器上的健康对象执行全量巡检，全部返回 `HEALTHY` 且准确提取列名与类型。
2. 构造引用不存在列的临时对象及数值池映射文本列的对象，验证精准标为 `BROKEN`，首次熔断推送 1 条 IM 告警至 Mock Sink，重复巡检不刷屏；修复后复检恢复 `HEALTHY` 并推送恢复通知。
3. 验证 `/metrics` 包含 `chatbi_broken_objects_count` 与 `chatbi_object_health_status`。