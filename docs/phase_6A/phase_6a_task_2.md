# Phase 6A - Task 2：历史会话归档、置顶与批量管理后端（`cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中完善历史会话的生命周期治理，支持会话搜索、按状态筛选、置顶、重命名、单条/批量归档、取消归档与软删除，并严守审计日志与 IM 快照数据卫生红线。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase6a.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`。
   - 为会话存储表（`chat_session` 或现有会话持久化表）扩展：`is_archived BOOLEAN DEFAULT FALSE`、`archived_at TIMESTAMP`、`is_pinned BOOLEAN DEFAULT FALSE`、`deleted_at TIMESTAMP`、`turn_count INT DEFAULT 0`、`first_question TEXT`（同时为后续 Task 3 预留 `meta_field_pool` 的 `scope_type`、`owner_object_id`、`column_comment` 列）。
2. **会话治理服务升级（`ChatbiPlatform/cokecatalog/app/services/session_service.py`）**：
   - 列表查询 `list_sessions(user_id, status='active', q=None, limit=50, offset=0)`：
     - `status='active'` 仅返回未归档且未删除会话（侧边栏默认调用），按 `is_pinned DESC, updated_at DESC` 排序。
     - `status='archived'` 返回已归档未删除会话；`status='all'` 返回全部未删除会话（供会话管理器使用）。
     - 支持按标题与 `first_question` 模糊检索 `q`。
   - 单条更新 `update_session(user_id, session_id, title?, is_pinned?, is_archived?)`。
   - 批量操作 `batch_manage_sessions(user_id, session_ids, action)`：
     - 严格校验所有 `session_ids` 均归属当前 `user_id`，若包含他人会话直接抛出 `403`。
     - `ARCHIVE`：置 `is_archived=TRUE`、`archived_at=NOW()`，并清理 Redis 对应活跃上下文 Key。
     - `UNARCHIVE`：置 `is_archived=FALSE`、`archived_at=NULL`。
     - `DELETE`：置 `deleted_at=NOW()` 软删除，清理 Redis 对应缓存 Key；**严禁删除 `query_audit_log` 与 `query_snapshot`**。
3. **路由扩展（`ChatbiPlatform/cokecatalog/app/api/session_routes.py`）**：
   - 升级 `GET /api/v1/sessions` 支持 `status`、`q`、`limit`、`offset`。
   - 新增 `PATCH /api/v1/sessions/{session_id}`（重命名、置顶、归档切换）。
   - 新增 `POST /api/v1/sessions/batch`（批量归档/恢复/删除）。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase6a_session_mgmt.py` 100% 通过：
1. 批量归档 3 条会话后，`status=active` 列表不再返回这 3 条，`status=archived` 可查回，且对应 Redis Key 已清理；取消归档后恢复可见。
2. 批量删除会话后，所有列表均不再返回，但此前生成的 `query_snapshot` 仍可正常 `GET /api/v1/snapshots/{id}` 访问，`query_audit_log` 完整保留。
3. `mgr_b` 尝试在批量接口中混入 `mgr_a` 的 `session_id` 返回 `403`。