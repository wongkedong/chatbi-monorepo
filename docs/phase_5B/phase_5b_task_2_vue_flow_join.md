# Phase 5B - Task 2：Vue Flow 数据对象 JOIN 关系编排画布与结构化连线抽屉（`cokeweb`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
引入 **Vue Flow**，在元数据配置后台打造可视化“数据对象 JOIN 关系编排画布”，支持拖拽连线、跨库连线实时阻断、结构化必填属性配置与业务人话实时预览，同时升级 `CaliberCapsule.vue` 消费后端自动拼装的关联解释。

## 2. 具体开发内容
1. **安装依赖与刷新契约**：
   - 在 `ChatbiPlatform/cokeweb` 安装 `@vue-flow/core`、`@vue-flow/background`、`@vue-flow/controls`、`@vue-flow/minimap`。
   - 运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **关系编排画布（`src/components/ObjectRelationCanvas.vue`）**：
   - **自定义对象节点卡片**：浅色精致卡片，顶部显示数据源方言徽章（PG/MySQL/CK）+ 健康绿/红点，中间显示对象名、粒度与主键/时间列，左右两侧带可拖拽连接桩（Handle）。
   - **跨库实时防呆**：拖拽连线结束时校验两端 `datasource_id`，若不一致立即阻断并用 `useToast` 弹出“不支持跨物理数据源建立 JOIN 关系”。
   - **语义连线胶囊**：每条边中点渲染紧凑胶囊（如 `N:M · 同日申赎流水`），`N:M` 边带柔和紫色高亮标识；悬浮或点击连线打开右侧编辑抽屉，顶部支持按数据源筛选、一键自动布局与“高亮孤立未关联对象”。
3. **结构化连线配置抽屉（`src/components/RelationEdgeDrawer.vue`）**：
   - 顶部明确标注方向（`起点对象 A → 终点对象 B`），严格按结构化表单呈现：
     1. **关系基数（必填下拉）**：`1:1` / `1:N` / `N:1` / `N:M`
     2. **连接方式（必填单选）**：`LEFT JOIN`（默认）/ `INNER JOIN`
     3. **关联键映射（必填多组配对）**：直接下拉选择两端对象已有的物理列，支持增删多组键
     4. **时间对齐方式（条件必填）**：`无需日期对齐（维表关联）` / `按交易日对齐（自动取公共水位线）`
     5. **关系简述（必填短文本，4～15 字）**：如 `归属基金经理`、`同日申赎流水`
     6. **防膨胀策略（只读自动派生标签）**：基数选 `N:M` 时自动亮出“已开启：先聚合再关联防重复计算”
     7. **路由优先级（高级折叠）**：`普通` / `优先路径`
   - 抽屉底部提供 **“业务端《取数说明书》实时预览卡”**，随表单选择即时渲染业务人员将看到的关联说明。
4. **集成与业务端反哺**：
   - 在 `MetaAdminView.vue` 的“对象关联关系”Tab 提供 **“可视化画布 / 列表视图”** 一键切换（默认可视化画布，附 12px 灰色操作导语）。
   - 升级 `src/components/CaliberCapsule.vue`：当 `caliber_card.join_explanations` 非空时，在《人话版取数说明书》中清晰展示每条跨表关联的 `human_text`。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过。