# Phase 10C - Task 1：后端 `recall_trace` 召回理由白盒透传与全链路去“字段池”化（`cokeai` + `cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_10C/phase10c_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `cokeai` 中为每一次召回产出结构化、带确定性人话理由的 `recall_trace`（含噪声列过滤清单）；在 `cokecatalog` 中通过 SSE 与审计日志完整透传给前端；并彻底清除 `cokeai` 与 `cokecatalog` 输出文案中的“字段池 / 公共池”旧称呼。

## 2. 具体开发内容
1. **`cokeai` 确定性召回理由生成（`app/models/dsl.py` & `app/services/recall_service.py`）**：
   - 定义 `RecallTracePayload` 及子项模型，挂载至 `/internal/v1/semantic/parse-dsl` 返回体。
   - 在召回各通道汇总时，零 LLM 成本确定性生成 `reason` 文案：
     - `BM25_EXACT`：`问句直接命中字段名/同义词「{term}」（BM25 得分 {score:.2f}）`
     - `VECTOR_RERANK`：`语义向量检索与重排召回（综合得分 {score:.2f}，Top {rank}）`
     - `GROUP_EXPANSION`：`问句命中「{entity_name} · {group_name}」主题分组，打包带出核心字段`
     - `VALUE_GROUNDING`：`问句值「{raw_text}」命中{source_label}，自动锁定过滤字段「{field_name}」`
     - `GRAPH_COMPLETION`：`为打通实体关联拓扑，自动补齐主键/关联字段「{field_name}」`
     - `BUSINESS_RULE`：`触发「{rule_name}」业务口径规则，自动引入「{field_name}」`
   - 收集被 `ai_visible=False` 或 `is_join_only=True` 屏蔽的噪声列数量与前 10 条样例写入 `filtered_noise`。
2. **`cokecatalog` 透传与审计持久化（`app/models/query.py` & `app/services/query_orchestrator.py`）**：
   - 在 SSE `event: stage`（召回阶段完成）与 `event: result` 的 `execution_trace` 中透出 `recall_trace`。
   - 将 `recall_trace` 随现有 `execution_trace_json` 一并持久化至 `query_audit_log`（复用已有 JSONB 字段，无需新增数据库迁移脚本）。
3. **后端全链路清除“字段池”旧文案**：
   - 全局扫描 `ChatbiPlatform/cokeai/app` 与 `ChatbiPlatform/cokecatalog/app` 中面向前端展示的 `stage_label`、错误提示、取数说明书文本：将所有“字段池 / 公共池 / 锁定字段池 / 召回字段池”统一替换为“语义字段 / 语义资产 / 召回语义字段与规则”（注：内部表名 `meta_field_pool` 与内部变量 `pool_id` 保持不变以确保向后兼容）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase10c_recall_trace.py ChatbiPlatform/cokecatalog/tests/test_phase10c_trace_cleanup.py` 100% 通过：
1. 泛化问句、字典值锚定问句与跨实体问句均产出完整 `recall_trace`，每条召回字段均含非空 `source_channel` 与可读中文 `reason`，且 `filtered_noise.count > 0` 准确记录屏蔽的 `JOIN_ONLY` 列。
2. SSE 事件与 `CaliberCard` 输出文本中不再包含任何“字段池”或“公共池”字样。
3. 确认 `cokeai` 依然零业务数据库/零 Redis 直连。