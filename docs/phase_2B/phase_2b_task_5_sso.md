# Phase 2B - Task 5：`ChatbiPlatform/cokeweb` 前端升级（SSO 登录、多轮工作台、多数据源与安全配置）

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
在现有 `ChatbiPlatform/cokeweb` 工程基础上增量升级，接入 JWT/SSO 登录态与菜单级权限隔离，打造带会话边栏与轮次回溯的多轮问数工作台，并在管理后台补齐多数据源与 RLS/脱敏配置能力。

## 2. 具体开发内容
1. **契约刷新与鉴权拦截**：
   - 在 `ChatbiPlatform/cokeweb` 下运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
   - 更新 `src/api/client.ts`、`src/api/sse.ts` 与 `src/api/queryStream.ts`：统一自动注入 `Authorization: Bearer <token>`，遇 `401` 清理登录态并跳转登录页（移除旧版仅靠 `X-User-Id` 的明文切换逻辑）。
2. **SSO 登录页与状态升级**：
   - 直接升级现有 `src/stores/user.ts`（避免留下死代码），托管 JWT Token、用户信息、角色列表与 `isAdmin` 计算属性。
   - 新增 `src/views/LoginView.vue`：展示 4 个企业演示身份卡片，点击调用 `/api/v1/auth/sso/mock-login` 获取真实 JWT；在 `src/App.vue` 仅对 `ADMIN` 角色展示“元数据配置后台”与“审计日志”导航 Tab。
3. **多轮问数工作台（`src/views/ChatView.vue` & 新增 `src/stores/session.ts`）**：
   - 左侧新增多轮会话边栏（新建对话、历史切换、清空上下文 Reset）。
   - 消息流支持：`增量追问` 徽章与 `change_notes`、“回溯至此轮上下文”按钮；升级 `CaliberCapsule.vue` 展示 `数据源名称 + 方言` 与 `缓存命中` 标；升级 `DataTable.vue` 对 `masked_columns` 列头渲染小锁图标提示。
4. **管理后台增强（`src/views/MetaAdminView.vue`）**：
   - 新增 **“多数据源管理”Tab**（方言选择、密码不回显、一键“测试连通性”并复用 `useToast.ts` 提示）；数据对象表单新增所属数据源下拉。
   - 新增 **“RLS 权限策略管理”Tab**；字段池表单新增脱敏规则下拉与允许明文角色配置。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并正常更新 `dist/` 目录。