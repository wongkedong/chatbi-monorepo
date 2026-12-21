# Phase 6A - Task 1：多轮上下文独立改写与软/硬歧义分级（`cokeai` + `cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_6A/phase6a_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 RAG 召回之前引入前置的“上下文独立改写（Contextual Query Rewrite）”模块，解决多轮简短追问掉指标与误触 `NEED_CLARIFICATION` 的问题；同时实现软/硬歧义分级，让软歧义默认出数并附带一键切换的备选口径。

## 2. 具体开发内容
1. **模型扩展**：
   - 同步更新 `ChatbiPlatform/cokeai/app/models/dsl.py` 与 `ChatbiPlatform/cokecatalog/app/models/dsl.py`：新增 `rewritten_question: Optional[str]` 与 `alternative_interpretations: List[AlternativeInterpretation]`（含 `label`、`description`、`dsl`）。
2. **多轮前置改写服务（`ChatbiPlatform/cokeai/app/services/rewrite_service.py`）**：
   - **零首轮额外延迟**：当 `previous_dsl` 为空时直接跳过改写，原样返回 `question`。
   - 当存在 `previous_dsl`（第 2 轮及以上）时：
     - OpenAI/vLLM 模式：调用 LLM（支持通过 `.env` 的 `REWRITE_MODEL_NAME` 指定轻量模型，未配置则复用主模型），结合 `previous_question`、`previous_dsl` 摘要与本轮 `question`，输出 `{intent_type: "MODIFY_PREVIOUS" | "NEW_QUERY" | "RESET_CONTEXT", rewritten_question: "..."}`。
     - Mock 模式：实现确定性规则改写器，重点覆盖“追加分组 + 同比/环比”（如上轮查“产品代码和持仓份额”，本轮追问“按产品类型分组查看环比变化” → 改写为“按产品类型分组，查询目前各产品的产品代码、持仓份额及其环比变化”）、追加筛选、剔除某类、改 TopN、换时间与切换新话题。
3. **软/硬歧义分级（`ChatbiPlatform/cokeai/app/services/llm_service.py`）**：
   - 在 `parse_dsl` 入口先调用 `rewrite_service`，将 `rewritten_question` 送入 `recall_service` 进行完整指标召回。
   - **分级规则**：
     - **软歧义**（例如：保留原明细列按类型分组 vs 移除明细列按类型汇总）：直接返回 `status="READY"`（采用最高置信度口径），同时在 `alternative_interpretations` 填充备选口径 DSL 与清晰中文切换标签。
     - **硬歧义**（例如：实体消歧命中多个高相似产品且无历史约束、两个无关指标重名）：才返回 `status="NEED_CLARIFICATION"`。
4. **编排层透传（`ChatbiPlatform/cokecatalog/app/services/query_orchestrator.py`）**：
   - 在 SSE `event: stage`（`SEMANTIC_PARSE`）中附带 `rewritten_question`。
   - 在 SSE `event: result` 中透传 `alternative_interpretations`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase6a_rewrite.py ChatbiPlatform/cokecatalog/tests/test_phase6a_orchestrator.py` 100% 通过：
1. 第 1 轮“查一下目前各产品的产品代码和持仓份额？”跳过改写直接出数；第 2 轮追问“按产品类型分组查看环比变化”，断言 `rewritten_question` 完整包含“产品类型、产品代码、持仓份额、环比变化”，`status == "READY"`（绝不误触 `NEED_CLARIFICATION`），且 `alternative_interpretations` 包含“切换为按产品类型汇总”备选 DSL。
2. 追问全新无关话题（如“查一下昨天的成交滑点”）准确判定 `NEW_QUERY` 且不继承上轮产品持仓条件。
3. 真正的实体歧义问句依然正常触发 `NEED_CLARIFICATION`。