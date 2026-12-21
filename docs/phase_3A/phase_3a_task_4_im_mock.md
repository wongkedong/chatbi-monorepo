# Phase 3A - Task 4：统一企业 IM 机器人网关、签名回调与 Mock 接收槽（`cokecatalog`）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
抽象统一的企业 IM 推送与回调适配层，支持企微、钉钉、飞书与本地 `mock_webhook` 渠道，实现“IM 内安全问数 → 返回带快照深链接的交互卡片”以及定时订阅推卡闭环。

## 2. 具体开发内容
1. **统一 IM 适配器（`ChatbiPlatform/cokecatalog/app/services/im_adapter.py`）**：
   - 内置 4 种渠道格式器：`wecom`（企微 Markdown/卡片）、`dingtalk`（钉钉 ActionCard + HMAC-SHA256 签名）、`feishu`（飞书 Interactive Card）、`mock_webhook`（通用 JSON 卡片，投递至本地 Mock Sink）。
   - 推送卡片固定包含：标题、白盒口径摘要（数据截止日/数据源/RLS 范围）、Top 5 数据预览、27B 核心解读及深链接 `{PUBLIC_WEB_URL}/#/snapshots/{snapshot_id}`。
2. **IM 回调与绑定接口（`ChatbiPlatform/cokecatalog/app/api/im_routes.py`，挂载至 `app/main.py`）**：
   - `POST /api/v1/im/callback/{channel}`：
     - 校验回调签名（读取 `IM_CALLBACK_SECRET`），非法签名返回 `401`。
     - 按 `(channel, im_open_id)` 查 `im_user_binding` 映射平台用户，未绑定直接返回引导绑定提示，绝不匿名放行。
     - 执行完整 RLS + 脱敏 + 图表推荐 + 快照生成，返回对应渠道卡片 JSON。
   - `GET/POST/DELETE /api/v1/im/bindings`（仅 `ADMIN`）。
   - **Mock Sink 接收槽**（`IM_MOCK_ENABLED=true` 开启）：`POST /api/v1/im/mock-sink`、`GET /api/v1/im/mock-sink/messages`、`DELETE /api/v1/im/mock-sink/messages`。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3a_im.py` 100% 通过：
1. 错误签名返回 `401`；未绑定 `im_open_id` 拒绝查库并返回提示。
2. 合法签名以 `im_mgr_a` 回调提问，返回含 `MGR_A` 范围数据、已脱敏字段与有效 `/#/snapshots/{id}` 链接的卡片。
3. 定时订阅推数成功送达 `/api/v1/im/mock-sink` 且可读取完整卡片 JSON。