# Phase 3B-1 - Task 4：`cokeweb` 血缘与巡检治理中心及前台降级提示（`cokeweb`）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeweb` 中复用已安装的 ECharts 构建交互式五级血缘影响图谱与三方言巡检健康看板，并在对话工作台优雅呈现指标维护中降级提示卡。

## 2. 具体开发内容
1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts`，并在 `src/api/types.ts`、`src/api/queryStream.ts` 补齐治理接口与 `maintenance_degraded` SSE 事件解析。
2. **前台降级提示卡（`src/components/DegradedNoticeCard.vue` & `src/views/ChatView.vue`）**：
   - 收到 `maintenance_degraded` 事件时，在对话流中渲染琥珀色维护提示卡，展示受影响指标名、上游故障原因与引导文案。
3. **交互式血缘影响图谱（`src/components/LineageGraph.vue`）**：
   - 复用已安装的 `echarts`（Graph 关系图）按 5 列分层布局渲染 `物理表 → 数据对象 → 基础字段池 → 衍生公式池 → 订阅/收藏`，异常/熔断节点以红色高亮边框标出。
   - 支持按业务域/数据源筛选、缩放拖拽；点击任意节点调用 `/api/v1/governance/lineage/impact` 高亮上下游链路并在右侧抽屉展示影响详情与风险等级。
4. **管理员治理中心（`src/views/GovernanceView.vue`，导航栏新增“血缘与巡检”Tab，仅 `ADMIN` 可见）**：
   - **Tab 1（三方言巡检健康看板）**：顶部统计卡分别展示 PG / MySQL / ClickHouse 对象总数、健康数、熔断数与最近巡检时间；提供“立即全量巡检”与单对象“复检”按钮；表格展示对象状态、错误摘要、波及公式/订阅数及历史巡检抽屉。
   - **Tab 2（全链路血缘影响图谱）**：嵌入 `LineageGraph.vue`，提供“重建血缘索引”按钮与“物理表/列变更影响模拟器”。
   - **Tab 3（治理告警通道配置）**：增删改查 IM 治理告警 Webhook（URL/密钥掩码）、勾选熔断/恢复开关及“发送测试告警”按钮。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并正常更新 `dist/` 目录。