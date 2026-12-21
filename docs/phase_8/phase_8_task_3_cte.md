# Phase 8 - Task 3：内层本体 CTE 安全翻译器与脱敏 `PENDING` 记忆回流（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中实现核心的 `s2sql_translator.py`——采用“**内层确定性本体 CTE（焊死单库、1:N 锚点、N:M 防膨胀与 RLS）+ 外层受控 S2SQL 改写**”架构将 S2SQL 安全下降为 PG/MySQL/ClickHouse 物理 SQL；并打通成功问答经 PII 脱敏后自动写入 `PENDING` 记忆库的反馈闭环。

## 2. 具体开发内容
1. **内层本体 CTE 安全翻译器（`ChatbiPlatform/cokecatalog/app/services/s2sql_translator.py`）**：
   - **Step 1：AST 安全白名单审校**：
     - 用 `sqlglot.parse_one(corrected_s2sql)` 解析，强制仅允许单条 `SELECT`（含 `WITH` CTE），严禁 `INSERT/UPDATE/DELETE/DROP`、禁止函数白名单外危险调用；提取全部引用的语义 `pool_id` 与外层 `GROUP BY` 维度集合。
     - 若出现未知语义标识符，直接抛出清晰校验错误。
   - **Step 2：逻辑实体连通性与严格单物理库守卫**：
     - 复用 Phase 7B `sql_router.py` 的双层下降路由：校验全部涉及实体在 `meta_entity_relation` 中连通（不连通抛出 `UnrelatedEntitiesError`），并锁定单一物理数据源（跨物理库抛出 `CrossDatasourceNotSupportedError`）。
   - **Step 3：生成内层安全本体 CTE（`WITH __coke_ontology_base AS (...)`）**：
     - 内层 CTE 完全由确定性引擎构建：按 1:N 锚点与实体关系展开 `JOIN`、遇到 `N:M` 边自动先按外层维度聚合防膨胀、应用公共水位线对齐、**强制注入当前用户的 CTE 级 RLS 行级过滤条件**，输出以标准 `pool_id` 命名的安全逻辑列。
   - **Step 4：外层 S2SQL 改写、字典物理码落译与方言编译**：
     - 将外层 S2SQL 的 `FROM` 指向 `__coke_ontology_base`。
     - 遍历外层 `WHERE`/`HAVING` 中的字面量：若目标列绑定了标准字典，调用 `dictionary_service.to_physical_value` 落译为目标数据源真实物理值（如 MySQL `'1'` / CK `'BUY'`）。
     - 注入安全 `LIMIT` 上限并用 `sqlglot` 转译为目标方言（`postgres` / `mysql` / `clickhouse`，CK 自动附加 `join_use_nulls=1`）。
     - **严禁**再将产出物理 SQL 送回 LLM 修改。
2. **脱敏 `PENDING` 记忆回流服务（`app/services/memory_feedback_service.py` & `app/api/modelops_routes.py`）**：
   - 在 `query_orchestrator.py` 执行成功且返回有效结果时，异步将 `(question, engine_mode, dsl_json, corrected_s2sql)` 经 Phase 3B-2 的 **PII 脱敏清洗器**清洗后写入 `ai_memory_candidate`（`status = 'PENDING'`，按问句去重）。
   - 在 `modelops_routes.py` 新增 `/api/v1/modelops/memories`（GET 列表、POST `/{memory_id}/approve` 一键转正写入 `meta_few_shot` 并热刷新 `cokeai`、POST `/{memory_id}/reject`，强制 `ADMIN` 角色）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase8_s2sql_translator.py` 100% 通过：
1. 含 `HAVING` 复合过滤与 `CASE WHEN` 条件计数的 S2SQL 成功翻译为合法 PG 与 ClickHouse 物理 SQL，并在真实测试库执行返回准确结果。
2. `mgr_a` 提交企图查全量产品的 S2SQL，翻译后的物理 SQL 内层 CTE 100% 强制包含 `manager_id = 'MGR_A'` 隔离条件，无法越权。
3. 无关系实体 S2SQL 抛出 `UnrelatedEntitiesError`；跨 PG×CK 物理库 S2SQL 抛出 `CrossDatasourceNotSupportedError`。
4. 成功查询含手机号的问句后，`ai_memory_candidate` 落库记录绝不含明文手机号；管理员 `approve` 后成功转正进入 Few-Shot。