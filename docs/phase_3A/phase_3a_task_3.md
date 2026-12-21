# Phase 3A - Task 3：常用问数收藏、结果快照与定时推数订阅引擎（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `cokecatalog` 实现用户级隔离的问数收藏与冻结快照机制（支撑 IM 卡片回跳），并构建基于 APScheduler + Redis 分布式锁的定时推数订阅引擎（严防后台任务提权）。

## 2. 具体开发内容
1. **依赖更新（`ChatbiPlatform/cokecatalog/requirements.txt`）**：新增 `apscheduler`、`croniter`。
2. **常用问数收藏（`app/services/favorite_service.py` & `app/api/favorite_routes.py`）**：
   - 实现 `POST/GET/DELETE /api/v1/favorites`，严格校验 `user_id` 归属隔离。
3. **结果快照服务（`app/services/snapshot_service.py` & `app/api/snapshot_routes.py`）**：
   - 每次成功问数、定时推数或 IM 问答均写入不可篡改的 `query_snapshot`（默认 30 天有效），在 SSE `event: result` 返回 `snapshot_id`。
   - `GET /api/v1/snapshots/{snapshot_id}`：仅允许 `owner_user_id == current_user.sub` 或 `ADMIN` 访问，越权返回 `403`。
4. **定时推数订阅引擎（`app/services/subscription_service.py` & `app/api/subscription_routes.py`）**：
   - 实现 `/api/v1/subscriptions` CRUD（校验 `cron_expr`，`webhook_url` 与 `sign_secret` 经 Fernet 加密存储，GET 接口掩码）、`POST /{sub_id}/toggle`、`POST /{sub_id}/run-now` 与 `GET /{sub_id}/logs`。
   - FastAPI `lifespan` 启动 `AsyncIOScheduler` 每分钟扫描到期订阅，通过 Redis `SETNX` 锁（`chatbi:lock:sub:{sub_id}:{minute}`）防重复推送。
   - **权限红线**：执行时按订阅保存的 `owner_user_id`、`owner_roles`、`owner_attrs` 构造 `CurrentUser`，完整跑通 RLS + 脱敏 + 快照 + 推卡，并写入 `subscription_run_log`。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3a_sub_fav.py` 100% 通过：
1. 跨用户访问他人快照或删除他人收藏返回 `403`。
2. 订阅 Webhook 落库为 Fernet 密文，API 响应不含明文。
3. `mgr_a` 创建订阅并调 `run-now`，验证结果仅含 `MGR_A` 的 4 只产品（RLS 生效）、敏感列已脱敏且产出 `snapshot_id` 与运行日志。