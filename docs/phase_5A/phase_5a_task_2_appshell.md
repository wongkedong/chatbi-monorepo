# Phase 5A - Task 2：全站极简浅色设计系统、AppShell 三布局引擎与灰色微文案规范（`cokeweb`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeweb` 中引入 `lucide-vue-next` 统一图标体系，建立极简浅色设计规范，落地 `100vh` 锁定视口与 **左侧常驻 / 悬浮抽屉 / 顶部通栏** 3 种可热切导航布局，并在全站所有功能模块下统一添加简短的 12px 灰色说明文字。

## 2. 具体开发内容
1. **依赖与基础视觉体系**：
   - 在 `ChatbiPlatform/cokeweb` 安装 `lucide-vue-next`（`npm install lucide-vue-next`），并运行 `npm run gen:api` 刷新 `src/api/schema.d.ts`。
   - 升级 `src/style.css`：定义清爽浅色 CSS 变量（画布背景 `#F8FAFC`、卡片纯白 `#FFFFFF`、边框 `#E2E8F0`、主文字 `#0F172A`、辅助灰字 `#64748B`、品牌蓝 `#2563EB`）、细窄柔和滚动条及 `.tabular-nums` 工具类。
2. **布局状态管理（`src/stores/layout.ts`）**：
   - 管理 `navMode: 'left' | 'drawer' | 'top'`（默认 `'left'`）与 `sidebarCollapsed: boolean`，自动持久化至 `localStorage`。
3. **全站外框布局引擎（`src/components/AppShell.vue` & 改造 `src/App.vue`）**：
   - **100vh 锁定视口**：外层 `h-screen w-screen overflow-hidden flex`，导航区永久固定，仅主内容区 `<main class="flex-1 min-h-0 overflow-hidden">` 内部按页面需求独立滚动。
   - **3 种导航模式热切换**（顶部/侧栏提供清晰的 3 图标切换器）：
     - `left`：左侧常驻菜单栏（224px，支持一键折叠为 64px 图标窄栏 + Tooltip）。
     - `drawer`：极简顶栏 + 左上角汉堡按钮，点击平滑滑出半透明遮罩抽屉菜单（ESC 或点击外部关闭）。
     - `top`：固定顶部通栏，水平展示一级导航 Tab，主工作区获得 100% 横向宽度。
   - 严格保留 RBAC 菜单可见性：普通用户仅见“智能问数”、“收藏与订阅”；`ADMIN` 额外可见“元数据配置”、“血缘与巡检”、“审计日志”、“标注与模型提效”。
4. **全站 12px 灰色微文案规范（`src/components/PageHeader.vue`）**：
   - 封装 `<PageHeader title="..." description="..." />`，在标题正下方统一以 `text-xs text-slate-500`（12px 柔和灰字）展示一句话功能介绍，右侧支持插槽放操作按钮。
   - 在 `ChatView.vue`、`SubscriptionView.vue`、`MetaAdminView.vue`、`GovernanceView.vue`、`AuditLogView.vue`、`ModelOpsView.vue` 的页面顶部与核心子 Tab 顶部全部接入简洁准确的中文微文案说明。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过；确认 3 种布局切换无滚动条溢出、无菜单越权显示。