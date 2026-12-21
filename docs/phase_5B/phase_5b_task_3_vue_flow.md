# Phase 5B - Task 3：Vue Flow 全链路血缘影响网图重构（`cokeweb`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
使用 **Vue Flow** 全面重构 `LineageGraph.vue`，将原 ECharts 静态五列图升级为支持自由缩放拖拽、语义边解释、Focus 聚焦高亮、节点搜索居中与右下角缩略图的交互式点线网图。

## 2. 具体开发内容
1. **重构 `src/components/LineageGraph.vue`**：
   - **五级差异化 Vue 节点卡片**：
     - `PHYSICAL_TABLE`（深蓝左边框 + 数据库图标）
     - `DATA_OBJECT`（青色左边框 + 表图标 + 方言徽章）
     - `FIELD_POOL`（翠绿左边框 + 字段图标）
     - `FORMULA_POOL`（紫色左边框 + 函数图标）
     - `SUBSCRIPTION / FAVORITE`（琥珀左边框 + 推送/星标图标）
     - 凡 `health_status === 'BROKEN'` 的节点强制渲染**红色呼吸光圈**与故障叹号角标。
   - **语义边说明**：连线上以轻巧浅色胶囊标注关系类型与关键元数据（如 `映射列: holding_share`、`公式依赖`、`订阅引用`），悬浮显示完整说明。
   - **双布局一键切换**：支持“层次拓扑布局（从左到右五级对齐）”与“自由网状分布”一键整理，内置右下角 `MiniMap` 与左下角 `Controls`（缩放/适配视口）。
   - **Focus 聚焦高亮模式**：点击任意节点立即调用 `/api/v1/governance/lineage/impact`，将全部上下游关联节点与连线设为高亮流动动画，**其余无关节点与连线淡出至 15% 透明度**，右侧抽屉展示影响清单与风险等级；点击画布空白处恢复全图。
   - **顶部节点模糊搜索**：输入表名、对象名或指标名实时下拉匹配，选中后自动平滑居中定位并触发 Focus 聚焦。
2. **集成至 `src/views/GovernanceView.vue`**：
   - 确保“重建血缘索引”与“物理表/列变更影响模拟器”与新版 Vue Flow 画布联动，模拟器触发后直接在网图上高亮爆炸半径路径。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过。