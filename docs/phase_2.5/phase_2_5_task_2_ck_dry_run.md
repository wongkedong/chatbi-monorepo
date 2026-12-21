# Phase 2.5 - Task 2：`cokecatalog` ClickHouse 驱动、Dry-Run 与方言编译适配

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中补齐 ClickHouse 的生产级只读连接池、结果 `NaN/Inf` 清洗、Dry-Run 列名提取以及 `sqlglot`（`postgres -> clickhouse`）方言转译校准。

## 2. 具体开发内容
1. **依赖更新（`ChatbiPlatform/cokecatalog/requirements.txt`）**：新增 `clickhouse-connect`。
2. **多数据源管理器升级（`ChatbiPlatform/cokecatalog/app/db/ds_manager.py`）**：
   - 补全 `dialect == "clickhouse"` 分支：使用 `clickhouse_connect.get_client(host=..., port=..., username=..., password=..., database=..., connect_timeout=3, send_receive_timeout=timeout_sec)`。
   - `test_connection`：执行 `SELECT 1` 探活，并返回明确成功/失败原因。
   - `execute_readonly_query`：
     - 每次查询强制下发 `settings={"readonly": 1, "max_execution_time": timeout_sec, "max_result_rows": 10000, "result_overflow_mode": "break", "max_bytes_to_read": 500000000}`。
     - **结果安全清洗**：统一遍历返回行，将 `float` 类型的 `NaN`/`Inf`/`-Inf` 转为 `None`，将 `Decimal` 转为 `float`，将 `date`/`datetime`/`UUID` 转为 `str`，防止 FastAPI JSON 序列化崩溃。
3. **Dry-Run 适配（`ChatbiPlatform/cokecatalog/app/services/meta_service.py`）**：
   - 数据对象保存前的语法预检与列名提取：针对 `clickhouse` 数据源，先执行 `EXPLAIN AST <sql>` 校验语法，再执行 `SELECT * FROM (<sql>) AS _dry_run LIMIT 0` 通过 `column_names` 提取物理列名列表。
4. **方言编译校准（`ChatbiPlatform/cokecatalog/app/services/sql_compiler.py`）**：
   - 核对并校准 `sqlglot.transpile(pg_sql, read="postgres", write="clickhouse")` 的输出：
     - 确保多层 CTE（常规 CTE + `N:M` 防膨胀 `agg_cte`）在 ClickHouse 24.8 中合法可执行。
     - 确保日期字面量比较、中文列别名、`ILIKE`、`BETWEEN`、`IN`、RLS 模板（含 Fail-Closed `AND 1 = 0`）与衍生公式 `NULLIF` 除零保护全部转译无误。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase2_5_ck.py`（真实在 `clickhouse-trade` 上执行校验）100% 通过：
1. 动态注册 `ds_ck_trade` 并调用 `test_connection` 返回成功。
2. 对 `dwd_trade_execution` 执行 Dry-Run 正确提取全部物理列名，非法 SQL 返回明确语法错误。
3. 真实在 CK 上执行通过：单表 0-JOIN、跨表 JOIN、衍生公式（含分母为 0 验证返回 `None` 不崩溃）、半可加时点保护、RLS `desk_id` 隔离（含 `1=0` Fail-Closed）。
4. 构造同时引用 PG 对象与 CK 对象的查询，验证被 `CrossDatasourceJoinError` 精准拦截。