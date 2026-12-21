# Phase 3B-1 - Task 3：熔断故障转移与 `cokeai` 优雅降级闭环（`cokecatalog` + `cokeai`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
打通巡检结果与在线问数、定时订阅的联动闭环：实现路由器对熔断对象的自动隔离与备选映射故障转移、`cokeai` 动态 Schema 剔除失效池，以及用户问及熔断指标时的友好降级提示。

## 2. 具体开发内容
1. **路由器熔断过滤与故障转移（`ChatbiPlatform/cokecatalog/app/services/sql_router.py`）**：
   - Layer 1 硬过滤所有 `health_status == 'BROKEN'` 的数据对象。
   - 若字段池的主映射对象已 `BROKEN`，但存在另一 `HEALTHY` 对象的可用映射，自动无缝切换至健康备选映射并在 `caliber_card` 记录 `failover_notes`。
   - 若字段池（或公式池的任意依赖池）无健康映射可用，抛出清晰异常 `DegradedMetricError`。
2. **快照分离健康池与熔断池（`ChatbiPlatform/cokecatalog/app/services/meta_service.py`）**：
   - `GET /internal/v1/meta/snapshot` 计算各活跃池有效健康态：基础池至少有 1 条指向非 `BROKEN` 对象的映射方可用；公式池所有 `formula_deps` 均可用方可用。
   - 将不可用池从 `pools` 移入 `broken_pools`（附带故障原因）。
3. **定时订阅熔断保护（`ChatbiPlatform/cokecatalog/app/services/subscription_service.py`）**：
   - 订阅执行前检查 `dsl_json` 涉及的字段池是否处于熔断态；若已熔断，跳过常规推数并写入 `subscription_run_log`（`push_status='FAILED'`, `error_msg='依赖指标已熔断维护'`）。
4. **`cokeai` 优雅降级（`ChatbiPlatform/cokeai/`，保持零数据库直连）**：
   - 同步 `models/dsl.py` 新增 `MAINTENANCE_DEGRADED` 状态与 `degraded_pools` 字段。
   - `recall_service.py`：`reload` 接收并缓存 `broken_pools`；常规召回仅在健康 `pools` 上进行，新增 `match_broken_pools(question)` 检测问句是否明确命中已熔断指标名称或同义词。
   - `llm_service.py`：动态 JSON Schema 严格排除 `broken_pools`；当问句强命中 `broken_pools` 且无健康替代时，返回 `status = "MAINTENANCE_DEGRADED"` 及维护原因（OpenAI 模式与 Mock 模式均需支持）。
5. **编排层降级事件（`ChatbiPlatform/cokecatalog/app/services/query_orchestrator.py`）**：
   - 收到 `MAINTENANCE_DEGRADED` 或 `DegradedMetricError` 时，推送标准 SSE `event: maintenance_degraded` + `done`，审计日志记为 `exec_status = 'DEGRADED'`。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokeai/tests/test_phase3b_1_degradation.py ChatbiPlatform/cokecatalog/tests/test_phase3b_1_circuit_breaker.py` 100% 通过：
1. 唯一映射对象置 `BROKEN` 并同步后，`cokeai` 动态 Schema 排除该池；问及该指标精确返回 `MAINTENANCE_DEGRADED` 与维护说明。
2. 存在主/备双映射的字段池在主对象熔断后，`sql_router` 自动故障转移至健康备选对象正常出数。
3. 定时订阅依赖熔断池时，`run-now` 记录治理阻断日志且不发脏数据。