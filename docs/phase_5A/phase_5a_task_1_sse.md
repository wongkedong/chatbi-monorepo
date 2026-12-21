# Phase 5A - Task 1：后端 SSE 富阶段负载扩展与快捷联想接口（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_5A/phase5a_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中升级 SSE `event: stage` 事件负载，实时下发 5 个标准业务阶段的人话摘要、分支徽章与毫秒耗时，并新增 `/api/v1/query/suggest-terms` 接口支撑前端输入框 `/` 快捷联想。

## 2. 具体开发内容
1. **升级 `ChatbiPlatform/cokecatalog/app/services/query_orchestrator.py`**：
   - 封装统一的阶段事件发射辅助函数 `_emit_stage(step_key, step_index, title, status, summary, latency_ms=0, branch_badge=None, detail_tags=None)`，同时兼容保留旧字段 `stage` 与 `message`。
   - 在问数编排全链路中按 5 个标准节点精准埋点与计时：
     1. `SEMANTIC_PARSE`：开始时推 `running`；收到 `cokeai` 解析后推 `done`，摘要包含命中指标数与是否多轮继承（若触发消歧或维护降级，附带 `branch_badge`）。
     2. `ROUTE_AND_GUARD`：路由器完成后推 `done`，摘要包含目标方言/表数量、是否启用 `N:M` 防膨胀或故障转移（`branch_badge="N:M 防膨胀"` / `"故障转移"`）。
     3. `CALIBER_AND_AUTH`：编译完成后推 `done`，摘要包含对齐的数据截止日（若触发跨表水位线对齐则标注 `branch_badge="水位线对齐"`）及当前应用的 RLS 范围提示。
     4. `DATA_EXECUTION`：执行前推 `running`；完成后推 `done`，摘要包含返回行数与数据库耗时（若命中 Redis 缓存标 `branch_badge="缓存命中"`，若走 Python 沙箱标 `branch_badge="Python 沙箱"`）。
     5. `VISUAL_AND_EXPLAIN`：完成脱敏前置、图表推荐与解读后推 `done`，摘要包含推荐图表类型及脱敏列提示（如 `branch_badge="敏感列脱敏"`）。
2. **新增快捷联想接口（`ChatbiPlatform/cokecatalog/app/api/query_routes.py`）**：
   - 实现 `GET /api/v1/query/suggest-terms`（需登录态 `get_current_user`）。
   - 从元数据服务读取当前全部活跃且非熔断的 `FIELD_POOL`（含 `FORMULA`）及所属业务域名，支持按名称、同义词模糊匹配 `q`，返回最多 `limit` 条结构化联想项（包含 `term_type`、`label`、`pool_id`、`domain_name`、`hint`）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase5a_sse_suggest.py` 及既有 `test_stream_sync.py` 全部通过：
1. 发起一次正常问数流请求，断言依次收到 5 个标准 `step_key` 的 `stage` 事件，每个 `done` 事件均包含非空 `summary` 与 `latency_ms >= 0`。
2. 缓存命中、多轮追问、`N:M` 防膨胀等场景准确携带对应的 `branch_badge`。
3. `GET /api/v1/query/suggest-terms?q=持仓` 返回合法联想列表；已熔断字段池不出现在联想结果中；未登录请求返回 `401`。