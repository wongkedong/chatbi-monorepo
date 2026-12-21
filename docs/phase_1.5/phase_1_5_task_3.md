# Phase 1.5 - Task 3：构建 `services/core-service`（PG 引擎 + 双服务编排 + SSE）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
构建纯粹的确定性核心后端，完成 SQL 引擎向 PostgreSQL 方言的适配、与 `ai-service` 的跨服务调用，以及面向前端的 SSE 流式编排接口。

## 2. 具体开发内容
1. **双连接池（`app/db/`）**：`meta_pool`（`meta_app` 读写 `chatbi_meta`）与 `wh_ro_pool`（`wh_readonly` 只读 `chatbi_warehouse`）。
2. **PostgreSQL SQL 引擎适配（`sql_router.py` & `sql_compiler.py`）**：
   - 保持单表 0-JOIN 降级、BFS 拓扑寻路、公共最新就绪日水位线对齐、枚举翻译、自动 `GROUP BY`/`HAVING`、CTE 层 RLS 强制注入、分区防爆闸门。
   - 执行前注入 `SET LOCAL statement_timeout = '15000'` 防慢查询拖垮数仓。
3. **元数据服务与热同步（`meta_service.py`）**：
   - 数据对象保存前向 `wh_ro_pool` 执行 PostgreSQL `EXPLAIN` 语法预检。
   - 字段池增删改后，通过 `ai_client` 异步通知 `ai-service` 调用 `/internal/v1/index/reload` 刷新索引。
4. **AI 客户端与 SSE 编排（`ai_client.py` & `query_orchestrator.py`）**：
   - 保留 `POST /api/v1/query/ask`（同步 JSON）及 `/users`、`/feedback`、`/audit/logs`、`/meta/*`、`/internal/v1/meta/pools/snapshot`。
   - 新增 `POST /api/v1/query/ask/stream`：严格按总纲 2.2 节发送 `stage` → `result` → `summary_delta` → `done` SSE 事件流，响应头必须带 `X-Accel-Buffering: no`。

## 3. 验收标准（DoD）
启动 `postgres` 与本地 `ai-service`（8001），运行 `pytest services/core-service/tests/` 100% 通过：
1. MVP 全部 8 大黄金场景在 PostgreSQL 上零退化通过。
2. `/api/v1/query/ask/stream` 按正确顺序产出 `stage`、`result`、`summary_delta`、`done` 事件。
3. 通过 `/api/v1/meta/pools` 新增同义词后，自动同步至 `ai-service` 并立即生效。