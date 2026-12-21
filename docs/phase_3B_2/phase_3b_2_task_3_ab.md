# Phase 3B-2 - Task 3：黄金集离线回归评测引擎与线上 AB 指标聚合（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
构建确定性 DSL 语义等价比对与三方言 SQL 编译干跑回归评测引擎，并基于审计日志实现线上多版本 AB 效果指标聚合。

## 2. 具体开发内容
1. **离线回归评测引擎（`ChatbiPlatform/cokecatalog/app/services/evaluation_service.py`）**：
   - **确定性 DSL 语义等价比对器（`compare_dsl_equivalence`）**：
     - `dsl_exact_match`：标准化 JSON 严格一致。
     - `dsl_semantic_equiv`：忽略展示别名与同级 `AND` 过滤顺序差异，严格比对 `status`、`select` 集合 `(pool_id, agg)`、规范化 `filters`、`time_range`、`order_by`、`limit`、`comparisons`、`window_rank`、`rolling`；不一致时生成可读 `diff_summary`。
   - **批量回归评测执行器（`run_evaluation`）**：
     - 拉取符合 `domain_id` / `split` 条件的 `VERIFIED` 黄金用例，逐条以 `force_model_version` 调用 `cokeai` `/internal/v1/semantic/parse-dsl`。
     - 对每条预测结果执行 `compare_dsl_equivalence` 及真实 `sql_router` + `sql_compiler` 干跑校验 `sql_compile_ok`。
     - 汇总写入 `ai_eval_run` 与 `ai_eval_item`，计算 `dsl_equiv_rate`、`sql_compile_pass_rate`、`avg_latency_ms`、`avg_prompt_tokens`。
2. **线上 AB 指标聚合（`ChatbiPlatform/cokecatalog/app/services/model_routing_service.py`）**：
   - 实现 `get_ab_metrics(days=7, domain_id=None)`：按 `model_version` + `prompt_mode` 分组统计总请求量、执行成功率、点赞率、P50/P95 延迟、平均 Prompt Token 及相对基座版本的 Token 节省率。
3. **暴露路由（`ChatbiPlatform/cokecatalog/app/api/modelops_routes.py`）**：
   - 新增 `POST /api/v1/modelops/eval/run`、`GET /api/v1/modelops/eval/runs`、`GET /api/v1/modelops/eval/runs/{eval_id}` 与 `GET /api/v1/modelops/ab-metrics`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_2_eval.py` 100% 通过：
1. DSL 等价比对单测：不同筛选顺序与别名判为 `dsl_semantic_equiv=True`；漏条件、错聚合或 `limit` 不符判为 `False` 且 `diff_summary` 准确指出差异。
2. 分别对 `base-27b` 与 `lora-finance-v1` 运行种子黄金集评测，两批次完整落库且 `lora-finance-v1` 的 `avg_prompt_tokens` 显著低于 `base-27b`。
3. 模拟双版本审计日志后调用 `/ab-metrics`，分组统计、P95 延迟与 Token 节省率计算精确。