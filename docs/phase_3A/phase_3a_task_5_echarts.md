# Phase 3A - Task 5：`ChatbiPlatform/cokeweb` 前端升级（ECharts 可视化、收藏订阅中心、IM 快照回跳）

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
为 `cokeweb` 引入 ECharts 自动图表渲染与导出能力，补充 Python 沙箱代码抽屉、收藏与定时订阅管理中心，以及支持登录后自动跳回的 IM 快照详情页。

## 2. 具体开发内容
1. **依赖与契约刷新**：在 `ChatbiPlatform/cokeweb` 安装 `echarts`，运行 `npm run gen:api` 更新 `src/api/schema.d.ts`、`types.ts` 与 `queryStream.ts`。
2. **新增可视化与沙箱组件**：
   - `src/components/ChartRenderer.vue`：基于 `chart_spec` 渲染 `line`/`bar`/`pie`/`combo`（双 Y 轴）/`kpi`；支持 `ResizeObserver` 自适应、一键切换柱/折/饼及导出 PNG。
   - `src/components/SandboxCodeDrawer.vue`：`analysis_mode == 'PYTHON_SANDBOX'` 时展示紫色徽章并可折叠查看脱敏执行代码。
3. **升级 `src/views/ChatView.vue`**：
   - 结果区新增“图表 / 表格 / 图表+表格”三态切换器。
   - 成功回答操作栏新增“收藏问数”与“设为定时订阅”快捷按钮（带入当前问题与 `dsl_json`）。
   - 预置示范问题补充 4 条高阶场景（持仓环比、分组 TopN、近 5 日滚动均值、净值波动率归因）。
4. **新增 `src/views/SubscriptionView.vue`**（导航栏新增“收藏与订阅”Tab，所有登录用户可见）：
   - 我的收藏：卡片列表 + “立即重跑”跳回对话页。
   - 定时推数订阅：新建/编辑（含快捷 Cron 选项、渠道选择、Webhook 录入）、启停开关、“立即测试推送”、查看历史日志与跳转快照。
5. **新增 `src/views/SnapshotView.vue`**（路由 `/snapshots/:snapshotId`）：
   - 未登录访问自动跳转 `LoginView` 并记录 `redirect`，登录后自动回跳。
   - 展示冻结口径胶囊、ECharts 图表、表格与摘要，提供“加载此口径继续追问”按钮。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并正常更新 `dist/` 目录。