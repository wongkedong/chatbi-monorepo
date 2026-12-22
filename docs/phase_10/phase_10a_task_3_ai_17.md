# Phase 10A - Task 3：`cokeweb` 巨石拆解（数据映射 3 页 + 问答样例库）与全站 5 分组 17 菜单重构

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
彻底拆解并下线 161KB 的巨石组件 `MetaAdminView.vue` 与独立对象关联画布页；落地「数据映射管理」下的独立数据源与数据对象页、「AI 与召回中心」下的独立问答样例与记忆库页；重构 `AppShell` 与路由为 5 大分组 × 17 个独立子菜单，并重写全站 17 份灰色模块提示语（彻底清除旧过渡术语）。

## 2. 具体开发内容
1. **契约刷新**：运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **新拆「数据映射管理」纯物理层独立页（`src/views/mapping/`）**：
   - **`DatasourceView.vue`**：只负责 PG / MySQL / ClickHouse 数据源的增删改、密码加密更新与只读连接探针测试，不含任何其他模块入口。
   - **`DataObjectView.vue`**：只负责物理表浏览、逻辑 SQL 编辑（`SELECT *` 自动转 `/*注释*/`）、物理列提取与数据预览。点击“同步物理列到语义字段”时，调用 Task 2 的 `import-preview` 展示防重名建议弹窗（区分 `关联为副映射` / `标为仅关联外键` / `新建语义字段`）；底部只读展示已挂载的业务实体徽章（支持跳转，不可越界编辑）。
3. **新拆「AI 与召回中心 → 问答样例与记忆库」（`src/views/ai/FewShotMemoryView.vue`）**：
   - 将原散落在 `MetaAdminView` 的 Few-Shot 样例管理与 `ModelOpsView` 的 `PENDING` 待审记忆收件箱整合为独立双 Tab 页面（`精选 Few-Shot 样例` | `自动回流待审记忆`），支持一键审核转正与热刷新检索索引。
4. **彻底下线历史巨石与旧画布**：
   - 删除 `src/views/MetaAdminView.vue` 及独立的 `ObjectRelationCanvas.vue` 路由入口；在 `src/router/index.ts` 中为 `/meta` 等旧路径配置自动重定向至对应新页面。
5. **重构 5 大分组 × 17 菜单与全站灰色提示语重写（`AppShell.vue`、`router/index.ts`、`CommandPalette.vue`、`PageHeader.vue`）**：
   - 严格按总纲 2.2 节更新 5 大分组 17 个子菜单（适配左侧常驻折叠组、抽屉模式、顶部下拉菜单 3 种布局及 `Ctrl/Cmd + K` 快捷面板）。
   - 逐页重写全站 17 个子菜单的 12px 灰色模块提示语（`PageHeader` subtitle），按「核心职责 + 下游作用」一句话写清，**全站搜索确认零残留 `字段池`、`公共池`、`实体对齐`、`对象关联` 字样**。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 0 报错通过；全局检索确认 `MetaAdminView.vue` 已移除且 17 个页面的灰色提示语无任何旧过渡术语残留。