# Phase 9 - Task 3：逐句数值核验器、SSE 异步管线与审计持久化（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中落地毫秒级“中文分句缓冲 + 数值正则核验 + 100% 确定性模板降级”守门员，将异步流式总结无缝接入 `/api/v1/query/ask/stream`（不阻塞首屏 `event: result`），并持久化总结文本、核验状态与 RLS 声明至审计日志和 IM 快照。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase9.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`，为 `query_audit_log` 与 `query_snapshot` 新增：`summary_text TEXT`、`summary_mode VARCHAR(24)`（`LLM_VERIFIED` | `TEMPLATE_FALLBACK` | `SKIPPED`）、`is_truncated BOOLEAN DEFAULT FALSE`、`aggregation_scope VARCHAR(32)`、`rls_scope_text TEXT`。
2. **逐句数值核验器与确定性模板降级（`ChatbiPlatform/cokecatalog/app/services/summary_verifier.py`）**：
   - **中文分句缓冲**：消费 `cokeai` 的流式文本，按 `。`、`；`、`！`、`\n` 切分完整句子。
   - **数值提取与核验（`verify_sentence(sentence, fact_pack)`）**：
     - 正则提取句子中全部阿拉伯数字、千分位数值、百分比与带 `万/亿` 单位的金额，归一化后与 `fact_pack.valid_number_pool`（及样例行数值集合）逐一比对（允许预设四舍五入容差 `1e-2`）。
     - 同时检查是否存在越界禁用词（如当命中 RLS 行级限制时，禁止出现“全公司”“全市场”）。
     - **发现幻觉数字或越界词**：该句**绝不下发前端**，中断当前流并带精准 `correction_feedback` 触发 1 次快速重写；若重写仍不通过，直接调用 `render_deterministic_template(fact_pack)` 输出 100% 确定性模板摘要，并标记 `summary_mode = "TEMPLATE_FALLBACK"`。
3. **升级异步 SSE 编排管线（`ChatbiPlatform/cokecatalog/app/services/query_orchestrator.py`）**：
   - 严格保证时序：
     1. 主查询执行（`LIMIT N+1`）→ `masking_service` 脱敏 → `dict_translator` 中文回译 → **立即推送 `event: result`**（首屏零等待）。
     2. 调用 `result_profiler.should_auto_summarize(...)`：若为 `False`（0 行或单行单值），直接推送 `event: summary_done`（`summary_mode="SKIPPED"`）并结束。
     3. 若为 `True`：推送 `event: summary_start` → 若截断则执行伴随全局聚合 → 构建 `Fact Pack` → 调用 `cokeai` `/internal/v1/summary/stream` 并经 `summary_verifier` 逐句核验后推送 `event: summary_chunk` → 最终推送 `event: summary_done` 并异步回写 `query_audit_log` 与 `query_snapshot`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase9_verifier_sse.py` 100% 通过：
1. 故意注入幻觉数字（如把 `1.23亿` 篡改为 `12.3亿`）或 RLS 越界词（“全公司”）时，核验器 100% 拦截该句不发往前端，并成功触发重写或无缝降级为 `TEMPLATE_FALLBACK`。
2. 0 行与单行单标量查询自动跳过 LLM 总结（`summary_mode == "SKIPPED"`）。
3. 流式事件顺序严格满足 `result` 先于 `summary_start → summary_chunk → summary_done`，且审计日志与快照完整落库 `summary_text` 与 `rls_scope_text`。