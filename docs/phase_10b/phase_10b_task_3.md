# Phase 10B - Task 3：`cokeweb` 《取数说明书》规则透出与“干净四件套”召回调试沙箱

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
升级前端《人话版取数说明书》（`CaliberCapsule.vue`）与 RAG 召回调试沙箱（`RecallDebugSandbox.vue`），让业务人员一眼看懂本次查询自动套用了哪些业务口径规则，让管理员在调试沙箱里直观验证“干净四件套”召回效果与噪声过滤数。

## 2. 具体开发内容
1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **升级《人话版取数说明书》（`src/components/CaliberCapsule.vue`）**：
   - 当 `caliber_card.triggered_rules` 非空时，在口径胶囊展开区新增 **「生效的业务口径与规则」** 标签列表，按类型展示柔和浅色徽章（如 `命名筛选：存续产品`、`默认口径：最新交易日`）。
   - 在“专家技术白盒”区域新增 **`关联优化策略`** 徽章：清晰标识 `智能 0-JOIN（单表直查）` 或 `主表 Anchor 锚定关联`。
3. **升级 RAG 召回调试沙箱（`src/components/RecallDebugSandbox.vue`）**：
   - 在召回结果面板新增 **「干净四件套预览」** 分栏：
     1. **命中字段分组（Aspect）**：展示触发的分组名（如 `风险指标`）及其自动拉起的字段标签。
     2. **命中业务口径规则**：展示触发的 `NAMED_FILTER` / `DEFAULT_SCOPE` / `TERM_CONVENTION` 及规则正文。
     3. **噪声隔离统计**：展示本次自动过滤掉的 `ai_visible=false / JOIN_ONLY` 噪声列数量徽章，让运维直观确认“无重名外键干扰”。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 0 报错通过并更新 `dist/`。