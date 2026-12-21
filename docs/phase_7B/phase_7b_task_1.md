# Phase 7B - Task 1：标准字典精确匹配器与主数据主体角色消歧引擎（`cokeai`）

> **前置依赖**：请先阅读 `docs/phase_7B/phase7b_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeai` 中构建零数据库直连的值级锚定引擎：对低基数枚举（如交易方向“做多/买进”）实现 100% 确定性词典匹配，对高基数主数据（如公司名“招行”）实现别名归一与基于关系触发词的角色消歧，并将高置信度线索注入混合 RAG 强制提权。

## 2. 具体开发内容
1. **模型扩展（`ChatbiPlatform/cokeai/app/models/dsl.py`）**：
   - 新增 `NEED_ROLE_CLARIFICATION` 状态、`ValueGroundingResult`（`dict_matches`、`master_matches`）与 `RoleClarifyOption` 模型。
2. **值级锚定与角色消歧服务（`ChatbiPlatform/cokeai/app/services/value_grounding_service.py`）**：
   - **快照热加载**：在 `index/reload` 时接收 `cokecatalog` 下发的 `dictionaries`、`master_value_sources`、`master_aliases`、`entity_relations` 并在内存中构建倒排词典（按词长降序最长匹配）。
   - **低基数标准字典精确匹配（`match_dictionaries(question)`）**：
     - 扫描问句中的标准项名称与同义词（如 `做多/买进/建仓` → `dict_trade_side:BUY`），产出 `(matched_text, dict_id, pool_id, logical_code, display_label)`。
   - **高基数主数据别名反查 + 角色消歧（`match_master_entities(question)`）**：
     - 先经内存 `master_aliases`（如 `招行 → 招商银行股份有限公司`）与 ES 主数据索引识别出标准主体值及所属 `entity_id`。
     - 若该主体绑定了多个角色字段（`role_pool_ids` 长度 > 1，如 `托管行`、`发行主体`、`交易对手`）：
       - 扫描问句局部窗口是否命中对应 `meta_entity_relation.trigger_keywords`（如“托管/托管行” → `pool_custodian_bank`，“发行/发行人” → `pool_issuer_name`）。
       - 命中唯一角色 → 直接锚定该字段；若零触发词且无多轮历史约束 → 标记 `ambiguous_roles` 供上层返回 `NEED_ROLE_CLARIFICATION`。
3. **接入混合 RAG 与 LLM（`recall_service.py`、`llm_service.py`、`internal_routes.py`）**：
   - `recall_service.py`：在三路混合召回前先运行 `value_grounding_service`，将已锚定的 `pool_id` 直接给予高权提分，确保目标语义字段 100% 进入 Top K。
   - `llm_service.py`：将锚定的 `(pool_id = logical_code / canonical_value)` 写入 Prompt 强提示；若存在未消歧的多角色主体，直接返回 `status="NEED_ROLE_CLARIFICATION"` 与 `role_options`。
   - `internal_routes.py`：在 `/internal/v1/rag/debug-recall` 中新增返回 `value_grounding` 诊断明细。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase7b_value_grounding.py` 100% 通过：
1. 问句“查做多方向的成交金额”100% 精准锚定 `dict_trade_side:BUY`（`买入`）并提权命中 `pool_trade_side`。
2. 问句“托管在招行的产品”精准锚定 `pool_custodian_bank = 招商银行股份有限公司`；问句“招行发行的信用债”精准锚定 `pool_issuer_name = 招商银行股份有限公司`。
3. 裸问“查一下招行相关数据”触发 `NEED_ROLE_CLARIFICATION` 并返回清晰候选角色列表，不瞎猜字段。