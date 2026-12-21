# Phase 7B - Task 3：字典物理值落译、结果集反向中文回译与白盒透出（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
打通标准字典的双向翻译闭环：编译 `WHERE` 条件时按目标数据源/对象将逻辑码精准落译为底层物理值；只读查询并脱敏前置后，将结果集中的物理枚举码自动反向回译为业务标准中文，并在 `caliber_card` 与 SSE 中透出实体路径与值命中白盒。

## 2. 具体开发内容
1. **编译期物理值落译（`ChatbiPlatform/cokecatalog/app/services/sql_compiler.py`）**：
   - 编译 `filters` 时，若目标 `pool_id` 绑定了 `dict_id`，调用 `dictionary_service.to_physical_value(dict_id, filter_val, datasource_id=plan.datasource_id, object_id=target_obj_id)`：
     - 支持 `=`、`!=`、`IN`、`NOT IN` 四类操作符（`IN` 列表逐项翻译）。
     - 同一逻辑码 `BUY` 在 ClickHouse 自动落译为 `'BUY'`，在配置了覆盖值的 MySQL 库自动落译为 `'1'`。
2. **执行后反向中文回译器（`ChatbiPlatform/cokecatalog/app/services/dict_translator.py`）**：
   - 实现 `translate_result_rows(rows, columns_meta, datasource_id)`：
     - 遍历结果列中绑定了 `dict_id` 的枚举列，调用 `dictionary_service.to_display_label(dict_id, raw_val, datasource_id=datasource_id)` 将物理码回译为业务标准中文（如 `'BUY'` / `'1'` → `'买入'`）。
     - 未命中字典项或 `NULL` 值安全原样保留，不抛异常。
3. **编排层串联与白盒透出（`ChatbiPlatform/cokecatalog/app/services/query_orchestrator.py`）**：
   - 严格保证执行顺序：**只读查询 → `masking_service` 敏感列脱敏前置 → `dict_translator` 枚举中文回译 → 图表与 NLG 生成**。
   - 捕获 `UnrelatedEntitiesError` 与 `CrossDatasourceNotSupportedError`，以友好业务提示消息返回（不报 500 堆栈）。
   - 收到 `cokeai` 返回的 `NEED_ROLE_CLARIFICATION` 时，推送标准 SSE `event: role_clarification` + `done`。
   - 将路由器产出的 `entity_paths` 与 `cokeai` 产出的 `value_grounding` 写入 `caliber_card`，同步透出至前端。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase7b_dict_translation.py` 100% 通过：
1. 同一 DSL 过滤 `pool_trade_side = 'BUY'`，针对 CK 编译出 `side = 'BUY'`，针对配置了 `'1'` 覆盖值的 MySQL 编译出 `side = '1'`。
2. `dict_translator` 将物理结果 `'BUY'` 与 `'1'` 均准确回译为 `'买入'`，且脱敏列在回译前已完成脱敏。
3. 编排层遇到无关系实体或跨物理库错误时返回清晰友好提示；遇到角色歧义时推送 `event: role_clarification`。