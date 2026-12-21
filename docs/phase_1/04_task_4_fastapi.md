# Task 4：FastAPI 核心接口与端到端编排服务

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行接口冒烟测试并展示结果，等待确认。

---

## 1. 开发目标
打通从 HTTP 请求到数据库执行、审计落库的完整后端链路，并实现元数据管理后台所需的全部 CRUD 与校验接口。

## 2. 具体开发内容

### 2.1 端到端问数编排器（`app/services/query_orchestrator.py`）
实现 `ask(question: str, user_id: str) -> AskResponse`：
1. 生成 `trace_id`（UUID）并记录开始时间。
2. 执行主链路：`recall_service.recall_pools` → `llm_service.parse_dsl`。
3. 若 `dsl.status` 为 `NEED_CLARIFICATION` 或 `OUT_OF_SCOPE`，直接封装响应并落审计日志，不执行 SQL。
4. 若 `dsl.status == 'READY'`：
   - 调用 `sql_router.route_query` → `sql_compiler.compile_sql`。
   - 通过 `get_warehouse_ro_conn()` 只读执行 `compiled_sql`，获取 `columns` 与 `rows`。
   - 调用 `llm_service.generate_nlg_summary` 生成结论摘要。
5. 将完整链路信息（入参、召回池、DSL、SQL、口径胶囊、行数、耗时、状态）写入 `query_audit_log`。

### 2.2 元数据管理服务（`app/services/meta_service.py`）
- 实现数据对象、字段池、池-对象映射、关联拓扑边的 CRUD。
- **数据对象 SQL 预检（Dry-Run）**：保存数据对象前，通过 `get_warehouse_ro_conn()` 执行 `SELECT * FROM (<sql>) LIMIT 0`，校验语法正确性并自动提取返回物理列名列表。
- **主映射唯一性校验**：保存映射时强制校验同一 `pool_id` 有且仅有 1 条 `is_primary=1`。
- **索引热刷新**：字段池新增/修改/删除后，自动调用 `recall_service.rebuild_index()`。

### 2.3 API 路由与启动入口（`app/api/` & `main.py`）
- `app/api/query_routes.py`：
  - `POST /api/v1/query/ask`（读取 Header `X-User-Id`，默认 `admin`）
  - `POST /api/v1/query/feedback`（更新 `query_audit_log.user_feedback`）
  - `GET /api/v1/users`（返回 `admin` / `mgr_a` / `mgr_b` 角色列表及权限说明）
  - `GET /api/v1/audit/logs`（返回最近 20 条审计日志）
- `app/api/meta_routes.py`：
  - `GET/POST/PUT/DELETE` `/api/v1/meta/pools`
  - `GET/POST/PUT/DELETE` `/api/v1/meta/objects` + `POST /api/v1/meta/objects/dry-run`
  - `GET/POST/DELETE` `/api/v1/meta/mappings`
  - `GET/POST/DELETE` `/api/v1/meta/edges`
- `main.py`：初始化 FastAPI，挂载上述路由，并在启动事件中确保数据库已初始化、召回索引已加载，挂载 `static/` 静态目录。

## 3. 验收标准（DoD）
使用 FastAPI `TestClient` 编写接口冒烟测试并运行通过：
1. 调用 `/api/v1/query/ask` 成功返回数据、白盒口径胶囊与 `trace_id`。
2. 切换 `X-User-Id` 为 `mgr_a` 和 `mgr_b` 返回不同行数。
3. 调用 `/api/v1/query/feedback` 成功更新审计日志。
4. 调用 `/api/v1/meta/objects/dry-run` 传入非法 SQL 返回明确的语法错误拦截。