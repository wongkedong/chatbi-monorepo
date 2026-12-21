# Phase 2B - Task 2：多数据源动态连接池管理与 `sqlglot` 跨方言编译

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
打破单一 PostgreSQL 数仓限制，实现多数据源只读连接池动态管理、跨物理库关联守卫，以及基于 `sqlglot` 的跨方言（PostgreSQL → MySQL / ClickHouse）自动 SQL 转译。

## 2. 具体开发内容
1. **依赖更新（`ChatbiPlatform/cokecatalog/requirements.txt`）**：新增 `sqlglot`、`pymysql`（或 `aiomysql`）、`cryptography`、`redis`、`PyJWT`、`prometheus-fastapi-instrumentator`。
2. **多数据源连接池管理器（`ChatbiPlatform/cokecatalog/app/db/ds_manager.py`）**：
   - 按 `ds_id` 读取 `meta_datasource` 并解密密码，动态创建并缓存只读连接池（配置更新或删除时自动失效旧池）。
   - 实现 `test_connection(ds_config)`：3 秒超时连通性探测与 `SELECT 1` 探活。
   - 实现 `execute_readonly_query(ds_id, sql, timeout_sec=15)`：PG 设 `SET LOCAL statement_timeout = '15000'` + 只读事务；MySQL 设 `read_timeout=15` + `SET SESSION TRANSACTION READ ONLY`。
3. **路由器跨库守卫（`ChatbiPlatform/cokecatalog/app/services/sql_router.py`）**：
   - 校验本次路由涉及的所有数据对象的 `datasource_id`；若超过 1 个不同物理数据源，抛出清晰异常 `CrossDatasourceJoinError`。
   - 路由计划透传 `datasource_id` 与 `dialect`。
4. **跨方言编译器升级（`ChatbiPlatform/cokecatalog/app/services/sql_compiler.py`）**：
   - 内部先生成标准 PostgreSQL SQL，再经 `sqlglot.transpile(pg_sql, read="postgres", write=target_dialect)` 自动转译为目标方言。
   - 交易日历统一从主数仓共享日历表解析为精确 `YYYY-MM-DD` 字面量，不强依赖异构业务库自建日历表。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase2b_multids.py` 100% 通过：
1. 动态注册 `mysql-risk` 并调用 `test_connection` 返回成功。
2. 对 MySQL 对象编译含 CTE、聚合、`NULLIF`、中文别名、日期过滤和 `LIMIT` 的 SQL，经 `sqlglot` 转译后**真实在 `mysql-risk` 上执行返回精确数据**。
3. 构造跨 PG 与 MySQL 对象的联合查询，验证被 `CrossDatasourceJoinError` 精准拦截。