# Phase 3B-1 - Task 5：三方言可逆表结构变更实测与全栈黑盒 E2E 验收

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行全量 E2E 验收并输出报告。

---

## 1. 开发目标
针对统一网关 `http://localhost:8080` 编写 10 项全栈黑盒验收测试，在 PG / MySQL 8.0 / ClickHouse 24.8 上通过严格可逆的真实 `ALTER TABLE` 漂移测试，端到端验证“血缘影响 → 巡检熔断 → IM 防风暴告警 → AI 降级 → 上游恢复自愈”完整闭环。

## 2. 具体开发内容
1. **编写全栈黑盒验收测试（`tests/e2e/test_phase3b_1_e2e.py`，所有 `ALTER TABLE` 必须包裹在 `try ... finally` 中确保 100% 还原）**：
   - **场景 1（RBAC 权限守卫）**：`mgr_a` 访问 `/api/v1/governance/*` 返回 `403`；`admin` 正常访问。
   - **场景 2（五级全链路血缘校验）**：触发 `/lineage/rebuild`，获取 `/lineage/graph`，断言同时包含 PG / MySQL / ClickHouse 物理表节点及 `物理表 → 数据对象 → 基础池 → 衍生公式池 → 定时订阅` 完整路径。
   - **场景 3（列级影响评估）**：调用 `/lineage/impact` 模拟变更 `dws_prod_val_daily` 的 `holding_share` 列，精准命中 `pool_holding_share` 及依赖公式与订阅，不误报无关指标。
   - **场景 4（三方言基线全量巡检）**：触发 `/inspection/run`，断言 PG / MySQL / ClickHouse 全部活跃对象均返回 `HEALTHY`。
   - **场景 5（PostgreSQL 真实列漂移 → 熔断 → 防风暴告警 → AI 降级 → 自愈）**：
     1. 临时 `ALTER TABLE dws_prod_val_daily RENAME COLUMN holding_share TO holding_share_tmp`；
     2. 触发巡检 → 断言 `obj_prod_val` 变 `BROKEN`（`MAPPED_COLUMN_MISSING`），Mock Sink 收到 1 条【熔断告警卡】；
     3. 重复巡检 → 断言不产生重复告警；
     4. 提问“查一下目前权益类产品的持仓份额” → 断言 SSE 返回 `event: maintenance_degraded`；
     5. `finally` 还原列名 → 复检恢复 `HEALTHY`、Mock Sink 收到【恢复通知卡】、重新问数恢复正常出数。
   - **场景 6（MySQL 8.0 真实列漂移检测与自愈）**：对 `mysql-risk` 的 `dws_credit_exposure_daily` 临时改列 → 巡检标 `BROKEN` → 还原并复检恢复 `HEALTHY`。
   - **场景 7（ClickHouse 真实列漂移检测与自愈）**：对 `clickhouse-trade` 的 `dws_trade_flow_daily` 临时改列（或专用测试表删列）→ 巡检标 `BROKEN` → 还原并复检恢复 `HEALTHY`。
   - **场景 8（备选映射自动故障转移）**：主对象熔断后自动切换至健康备选对象正常出数。
   - **场景 9（定时订阅熔断保护）**：依赖对象 `BROKEN` 时触发 `run-now`，验证记录治理阻断日志且不发脏数据。
   - **场景 10（Prometheus 治理指标与隔离复核）**：验证 `/metrics` 暴露 `chatbi_broken_objects_count` 与 `chatbi_object_health_status`，且 `cokeai` / `cokesandbox` 依然零数据库直连。
2. **更新根目录 `README.md`**：补充 Phase 3B-1 血缘图谱说明、`INSPECTION_CRON` 配置、治理告警接入与验收命令。

## 3. 验收标准（DoD）
全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase3b_1_e2e.py tests/e2e/test_phase3a_e2e.py tests/e2e/test_phase2_5_ck_e2e.py -v`，**100% 通过，零 Failure**。