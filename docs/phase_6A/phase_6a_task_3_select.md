# Phase 6A - Task 3：禁 `SELECT *` 三方言注释展开与语义字段一键导入引擎（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中落地 `SELECT *` AST 强拦截与三方言（PostgreSQL / MySQL 8.0 / ClickHouse）原生列注释自动抽取展开能力，并提供从显式 SQL 一键导入语义字段及“单表语义字段 ↔ 跨表公共池”平滑管理接口。

## 2. 具体开发内容
1. **三方言原生列注释抽取（`ChatbiPlatform/cokecatalog/app/db/ds_manager.py`）**：
   - 新增 `get_table_column_comments(ds_id, table_names: List[str]) -> Dict[str, Dict[str, str]]`（走只读连接池）：
     - **PostgreSQL**：查询 `information_schema.columns` 关联 `pg_description` 提取 `col_description`。
     - **MySQL 8.0**：查询 `information_schema.COLUMNS` 提取 `COLUMN_COMMENT`。
     - **ClickHouse**：查询 `system.columns` 提取 `comment`。
2. **`SELECT *` 拦截与带注释展开引擎（`ChatbiPlatform/cokecatalog/app/services/sql_expander.py`）**：
   - `detect_select_star(sql_definition, dialect) -> bool`：使用 `sqlglot.parse_one` 遍历最外层与子查询投影，检测任意 `exp.Star`（包含 `SELECT *` 与 `t.*`）。
   - `inspect_and_expand_sql(ds_id, sql_definition)`：
     - 先通过 `ds_manager.inspect_object_schema` 干跑获取真实输出列名与归一化类型，并从 AST 提取底层物理表名调用 `get_table_column_comments`。
     - 若存在 `SELECT *`，将 `*` 自动替换为显式列投影，并为有注释的列追加标准块注释，例如：`SELECT prod_code /*产品代码*/, holding_share /*持仓份额*/ FROM ...`（无底库注释的列保留纯列名）。
     - 若本身已是显式 SQL，则正则/AST 提取每列自带的 `/*块注释*/` 或 `-- 行注释`，返回 `has_star=False` 及完整 `columns` 元信息（`physical_col`, `comment`, `inferred_type`, `suggested_role`）。
3. **语义字段一键导入与公共池兼容（`app/services/meta_service.py` & `app/api/meta_routes.py`）**：
   - **保存数据对象强校验**：在新建/更新 `meta_data_object` 时调用 `detect_select_star`，若存在 `*` 拒绝保存并返回 `400`（提示“禁止使用 SELECT *，请使用自动展开功能转换为显式字段”）。
   - 新增 `POST /api/v1/meta/objects/inspect-and-expand-sql`（仅 `ADMIN`）。
   - 新增 `POST /api/v1/meta/objects/{object_id}/import-semantic-fields`（仅 `ADMIN`）：
     - 解析对象已保存的显式 SQL，将每个输出列（及其 `/*注释*/`）批量导入为 `scope_type='LOCAL_FIELD'` 的语义字段及主映射（已存在则增量同步注释不覆盖人工编辑的同义词），成功后自动刷新血缘与 `cokeai` 快照。
   - 扩展字段池更新接口支持将 `LOCAL_FIELD` 升级/关联为 `SHARED_POOL`（跨表公共一致性池）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase6a_semantic_fields.py`（真实连接 PG、MySQL 8.0、ClickHouse）100% 通过：
1. 对含 `SELECT *` 的 SQL 调用正式保存接口返回 `400` 拦截错误。
2. 对 PG / MySQL / CK 的 `SELECT *` 语句调用 `/inspect-and-expand-sql`，均准确返回 `has_star=True` 及带 `/*注释*/` 的显式 `expanded_sql` 与列清单。
3. 保存展开后的显式 SQL 并调用 `/import-semantic-fields`，验证所有列自动入库为 `LOCAL_FIELD` 语义字段与物理映射，且自动填充注释与推断类型；前序路由与血缘测试零退化。