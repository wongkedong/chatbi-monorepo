# Phase 1.5 - Task 4：构建独立前端工程 `apps/web`（Vite + Vue 3 + TS）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
彻底剥离 MVP 的单页 HTML，建立现代工程化的纯静态前端应用，接入 OpenAPI 自动类型生成与 `POST` SSE 流式渲染。

## 2. 具体开发内容
1. **工程初始化（`apps/web/`）**：Vite + Vue 3 (`<script setup lang="ts">`) + TypeScript + Tailwind CSS + Pinia。
2. **契约类型生成与本地代理**：
   - 在 `package.json` 配置 `openapi-typescript` 脚本（`npm run gen:api`），从 `core-service` 的 `/openapi.json` 生成 `src/api/schema.d.ts`。
   - 配置 `vite.config.ts` 将 `/api` 代理至 `http://127.0.0.1:8000`（不缓冲 SSE）。
3. **流式请求封装（`src/api/sse.ts`）**：
   - 基于原生 `fetch` + `response.body.getReader()` 实现 `POST` SSE 逐行解析器，自动携带 `X-User-Id` 请求头，支持按 `event:` 分发回调及 `AbortController` 中止。
4. **核心页面与组件重构**：
   - **全局顶栏**：Tab 切换（智能问数 / 元数据后台 / 审计日志）+ 身份切换下拉框（`admin` / `mgr_a` / `mgr_b`，存入 Pinia）。
   - **智能问数（`ChatView.vue`）**：6 个快捷演示问题、流式阶段进度条（`stage`）、白盒口径胶囊（`CaliberCapsule.vue`）、支持排序与 CSV 导出的表格（`DataTable.vue`）、打字机流式 NLG 解读、SQL/DSL 调试抽屉、点赞/点踩反馈。
   - **元数据后台（`MetaAdminView.vue`）**：字段池、数据对象（含 PostgreSQL 语法测试）、主映射与拓扑边管理。
   - **审计日志（`AuditLogView.vue`）**：历史记录列表与详情展开。

## 3. 验收标准（DoD）
在 `apps/web` 目录下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并正常产出 `dist/` 目录。