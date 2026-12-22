# Phase 9 - Task 2：`cokeai` 受控 NLG 流式总结服务与 ModelOps 路由（`cokeai` + `cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeai` 中新增受控 NLG 流式总结接口 `/internal/v1/summary/stream`，将大模型严格约束为“只基于 `Fact Pack` 播报、强制声明 RLS 权限口径、严禁自算与表外归因”的播音员，并支持在 `ModelOps` 中为 `SUMMARY` 阶段独立绑定轻快小模型（如 7B/14B）。

## 2. 具体开发内容
1. **受控 NLG 流式总结服务（`ChatbiPlatform/cokeai/app/services/summary_service.py`）**：
   - **强约束 Prompt 模板**：
     - 明确指令：
       1. 必须先点明 `rls_scope_text`（权限口径）与统计范围（全量 N 条 / 前 1000 条样本），严禁出现“全公司”“全市场”等越界表述。
       2. 文中出现的每一个数字、百分比、金额单位与实体名，**必须原样引用自 `Fact Pack` 的预格式化字段或样例行**，严禁自行做加减乘除或万/亿单位换算。
       3. 仅做表内事实总结与极值对比，**严禁脑补未出现在数据中的市场/外部归因，严禁输出投资或操作建议**。
       4. 语言简练专业，控制在 2～4 句话以内。
   - **支持纠错重写模式**：接收可选参数 `correction_feedback`（当 Task 3 核验器发现幻觉数字触发重试时传入具体错误点），要求模型严格修正后重新流式输出。
   - **三轨兼容（OpenAI/vLLM 流式 + Mock 确定性流式）**：Mock 模式下直接依据 `Fact Pack` 逐句流式吐出规范中文总结，并预留测试钩子支持注入幻觉数字供 Task 3 核验测试。
2. **内部路由挂载（`ChatbiPlatform/cokeai/app/api/internal_routes.py`）**：
   - 新增 `POST /internal/v1/summary/stream`（`StreamingResponse`，`text/event-stream`），接收 `{fact_pack, model_version?, correction_feedback?}`，严守 `cokeai` 零数据库/零 Redis 直连。
3. **ModelOps 独立路由支持（`cokecatalog`）**：
   - 扩展 `ai_model_route` 配置支持 `SUMMARY` 专用模型绑定（如 `summary_model_version`）与开关，不抢占主解析模型资源。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase9_summary_service.py` 100% 通过：
1. `POST /internal/v1/summary/stream` 正常流式返回中文总结，首句完整包含 `rls_scope_text` 权限声明与统计范围。
2. 确认 `cokeai` 依然零业务数据库/零 Redis 驱动依赖。