# Phase 10C - Task 2：`cokeweb` 问数输出精简收纳、召回白盒详情与内置「建模指南」抽屉

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
重构智能问数消息卡片的默认展示密度（默认只展核心结果，其余单行收纳按需展开），在执行轨迹详情中白盒展示“召回四件套 + 召回理由 + 噪声过滤”，清除前端所有“字段池”历史文案，并在数据资产管理页面内嵌「建模指南」抽屉。

## 2. 具体开发内容
1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts`、`src/api/types.ts` 与 `src/api/queryStream.ts`（接收 `recall_trace`）。
2. **问数输出区极简收纳改造（`ChatView.vue`、`CaliberCapsule.vue`、`ExecutionFlow.vue`、`StageProgress.vue`）**：
   - **默认展开区（核心结果，干净直观）**：
     1. `DataSummaryCard.vue`（AI 文字总结 / 文字答复，保留顶部一行极细的 RLS 口径与核验角标）；
     2. `ChartRenderer.vue`（可视化图表，有图时展示）；
     3. `DataTable.vue`（数据表格，支持导出）；
     4. *例外保持展开*：所有异常/澄清卡片（`DisambiguateCard`、`RoleClarifyCard`、`ZeroResultCard`、`DegradedNoticeCard`）。
   - **默认收纳区（位于结果下方/顶部，呈现为两行轻量浅灰摘要条，点击按需展开）**：
     - **取数说明书收纳条（`CaliberCapsule.vue`）**：默认 `isExpanded = false`，展示单行摘要（如 `📋 取数口径：{实体} · {时间基准} · {生效规则数} 条规则  [展开说明书与条件微调 ▾]`），展开后完整显示人话说明书与可点击微调胶囊。
     - **执行轨迹与召回详情收纳条（`ExecutionFlow.vue`）**：默认 `isExpanded = false`，展示单行状态（如 `⚡ 耗时 1.4s · 召回 8 字段 / 1 规则 · 智能 0-JOIN  [查看召回与执行轨迹 ▾]`）。查询**进行中**由 `StageProgress.vue` 展示单行实时进度，结果返回后自动收敛为该折叠条。
3. **执行轨迹召回详情白盒化（`ExecutionFlow.vue`）**：
   - 展开后内置清晰分栏 Tab：**「召回详情（为什么选这些字段）」** | **「执行步骤与耗时」** | **「SQL 与技术白盒」**。
   - 在「召回详情」Tab 中，按 `业务实体与分组`、`召回语义字段（表格/卡片列出：字段名、所属实体/分组、通道徽章、人话版召回理由）`、`字典与主数据值锚定`、`触发的业务口径规则` 清晰呈现；底部附可展开的 `已自动屏蔽 N 个仅关联外键/技术噪声列` 折叠提示。
4. **前端全面清除“字段池”字样**：
   - 全局检索 `ChatbiPlatform/cokeweb/src`，清理 `ExecutionFlow.vue`、`StageProgress.vue`、`CaliberCapsule.vue`、`ChatView.vue`、`RecallDebugSandbox.vue` 中所有残留的“字段池 / 公共池”文案，统一为“语义字段 / 语义资产”。
5. **内置轻量「建模指南」抽屉（`src/components/ModelingGuideDrawer.vue` & 挂载至 `views/assets/*.vue`）**：
   - 在「数据资产管理」7 个子页面的 `PageHeader` 右侧新增轻量按钮 `📖 建模指南`。
   - 点击滑出右侧抽屉，展示《数据资产与实体配置说明书》的精华版：**标准 8 步配置流程图（每步带快捷跳转链接至对应菜单）** + **“我该放哪儿？”5 组高频决策速查表** + **3 分钟验收自检清单**。

## 3. 验收标准（DoD）
1. 在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 均 0 报错通过并更新 `dist/`。
2. 全局检索 `ChatbiPlatform/cokeweb/src` 确认用户可见 UI 文案中零残留“字段池”“公共池”。