# Phase 6A - Task 4：`cokeweb` 多轮改写回显、软歧义轻切换与会话管理器（`cokeweb`）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeweb` 中打通多轮上下文改写的透明展示与软歧义一键口径切换，收束左侧历史会话栏并交付支持搜索、筛选与批量归档/删除的独立会话管理器。

## 2. 具体开发内容
1. **契约刷新**：运行 `npm run gen:api` 更新 `src/api/schema.d.ts`，并在 `src/api/types.ts`、`src/api/queryStream.ts` 补齐 `rewritten_question`、`alternative_interpretations` 及会话批量治理接口类型。
2. **流程改写回显与软歧义切换条**：
   - 升级 `src/components/ExecutionFlow.vue`：当第 1 步（`SEMANTIC_PARSE`）存在 `rewritten_question` 时，在摘要区清晰展示浅蓝提示 `已结合上轮理解为：<rewritten_question>`。
   - 新增 `src/components/AlternativeBar.vue` 并嵌入 `ChatView.vue` 结果卡片顶部：当 `alternative_interpretations` 非空时，以轻量浅色胶囊条展示（如 `当前按默认口径展示 · [切换为按「产品类型」汇总看环比]`），点击直接调用 `/api/v1/query/rerun-dsl` 秒级重算并更新当前展示。
3. **侧边栏收束与会话管理器（`src/components/SessionManagerModal.vue` & `src/views/ChatView.vue`）**：
   - 左侧会话栏默认仅拉取 `status=active` 的活跃会话，按“置顶 / 今天 / 近 7 天 / 更早”分组，单条悬停提供置顶、重命名、归档、删除快捷图标按钮。
   - 侧边栏底部新增 **“管理全部会话”** 按钮，打开 `SessionManagerModal.vue`（顶部附 12px 灰色导语说明“归档会话将从侧边栏隐藏，可随时恢复；删除仅清理对话上下文，不影响审计与快照”）：
     - 支持关键词搜索、状态 Tab 切换（`全部 / 活跃 / 已归档`）。
     - 支持复选框多选与“全选当前列表”，底部浮动操作栏提供 **“批量归档”**、**“批量恢复”** 与 **“批量删除”**（删除前二次确认），操作完成后即时刷新侧边栏。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 0 报错通过。