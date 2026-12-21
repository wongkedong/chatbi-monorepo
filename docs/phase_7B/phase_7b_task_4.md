# Phase 7B - Task 4：`cokeweb`《取数说明书》升级、角色消歧卡与值锚定诊断

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeweb` 中把 Phase 7B 的实体路径、字典双向翻译与主数据角色消歧直观呈现给业务与运维人员，延续极简浅色设计规范。

## 2. 具体开发内容
1. **契约刷新**：运行 `npm run gen:api` 更新 `src/api/schema.d.ts`，并在 `src/api/types.ts`、`src/api/queryStream.ts` 补齐 `entity_paths`、`value_grounding` 与 `role_clarification` SSE 事件解析。
2. **升级《人话版取数说明书》（`src/components/CaliberCapsule.vue`）**：
   - **实体关联路径条**：当 `caliber_card.entity_paths` 非空时，以轻量横排胶囊直观展示实体连通路径（如 `机构主体 —[托管于]→ 资管产品 —[发生交易]→ 逐笔成交`）。
   - **字典与主数据命中标签**：
     - 字典归一化标签（浅绿）：如 `枚举识别：「做多」→ 买入 (BUY)`。
     - 主数据主体锚定标签（浅蓝）：如 `主体识别：「招行」→ 托管行：招商银行股份有限公司`。
3. **新增主体角色消歧澄清卡（`src/components/RoleClarifyCard.vue` & 集成至 `ChatView.vue`）**：
   - 收到 `event: role_clarification` 时，在对话流中渲染清爽浅色卡片，展示识别到的机构/实体名称与候选角色按钮（如 `[作为托管行]`、`[作为发行主体]`）；业务人员点选后自动带明确角色追问并无缝出数。
4. **召回调试沙盒升级（`src/components/RecallDebugSandbox.vue`）**：
   - 新增 **「值级锚定与实体连通诊断」** 面板，实时可视化展示问句命中的标准字典项、主数据别名归一、角色触发词以及参与连通的实体集合，方便运维快速定位配置问题。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并更新 `dist/`。