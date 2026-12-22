# Phase 10B - Task 2：智能 0-JOIN 编译、业务规则落地与取数说明书透出（`cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中升级 `sql_router.py`、`sql_compiler.py` 与 `s2sql_translator.py`，落地安全可控的 **智能 0-JOIN** 编译策略（单表能满足列+RLS+默认口径时免连主表，否则自动锚定主表），确保命中的 `DEFAULT_SCOPE` / `NAMED_FILTER` 规则在编译期可靠生效，并在《人话版取数说明书》中清晰透出。

## 2. 具体开发内容
1. **智能 0-JOIN 物理选表决策器（`ChatbiPlatform/cokecatalog/app/services/sql_router.py`）**：
   - 当查询仅涉及单一实体（如 `ent_product`）且查询字段包含该实体的快照/明细对象（如 `dws_prod_val_daily`）以及具有**主/副映射**的业务键（如 `产品代码`）时，执行智能 0-JOIN 判定：
     - 检查 3 项硬条件是否全部满足：
       1. 本次查询引用的全部语义字段（含 `SELECT`、`WHERE`、`GROUP BY`、`ORDER BY`）均在该快照对象上存在有效物理列映射（含副映射）。
       2. 当前用户命中的 **RLS 行级隔离列** 在该快照对象上存在且语义等价（若 RLS 依赖主表独有列如 `manager_id` 且快照表无此列，则**不满足**）。
       3. 本次触发的 **`DEFAULT_SCOPE` 默认规则** 所需列均在该快照对象上存在（若规则如“排除已清盘产品”依赖主表 `status` 列，则**不满足**）。
     - **判定结果**：
       - 3 项全满足 → 采用 **`SMART_0_JOIN`**，直接基于该快照单表生成 SQL，跳过对 `ANCHOR` 主表的冗余 JOIN。
       - 任一项不满足 → 采用 **`ANCHOR_JOIN`**，自动拉入 `ANCHOR` 主表并按唯一业务主键关联，且 `产品代码` 统一优先取自 `ANCHOR` 主表。
2. **S2SQL 翻译器与规则兜底同步升级（`s2sql_translator.py` & `sql_compiler.py`）**：
   - `s2sql_translator.py` 构建内层 `__coke_ontology_base` CTE 时，完全复用 `sql_router.py` 的智能 0-JOIN 判定结果。
   - 若某条触发的 `NAMED_FILTER` 或 `DEFAULT_SCOPE` 配置了结构化 `filter_expr_json`，且 LLM 生成的 DSL/S2SQL 遗漏了该强制过滤条件时，编译器在确定性阶段自动补齐（或按配置校验告警），防止小模型漏写默认口径。
3. **《人话版取数说明书》与审计透出（`app/models/query.py` & `app/services/query_orchestrator.py`）**：
   - `CaliberCard` 新增 `triggered_rules: List[dict]`（规则名、类型、口径说明）与 `join_strategy: str`（`SMART_0_JOIN` | `ANCHOR_JOIN` | `MULTI_ENTITY_JOIN`）及人类可读说明（如“已启用智能单表优化，免除主表冗余关联”）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase10b_smart_0join.py` 100% 通过：
1. 无主表 RLS 限制的用户查询“按产品代码看昨日持仓份额前 10”，DSL 与 S2SQL 双引擎均命中 `SMART_0_JOIN`，生成的物理 SQL **不含 `JOIN` 主表**。
2. 同样的问句，一旦查询增加 `产品名称`、或切换为 RLS 依赖主表列的基金经理、或命中依赖主表状态的默认规则，双引擎均自动切换为 `ANCHOR_JOIN` 并以主表 `prod_code` 为准，0 越权、0 漏过滤。
3. `CaliberCard` 准确透出 `triggered_rules` 与 `join_strategy`。