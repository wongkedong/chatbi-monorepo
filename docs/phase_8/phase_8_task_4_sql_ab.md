# Phase 8 - Task 4：`cokeweb` 引擎切换开关、三段 SQL 演化白盒与 AB 对比视图

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeweb` 中为管理员提供直观的 `DSL / S2SQL` 实时切换调试能力、三段 SQL 演化白盒对比，并在 `ModelOpsView.vue` 中补齐多引擎路由配置、AB 指标对比图与 `PENDING` 记忆审核收件箱（严格延续极简浅色设计与 12px 灰色微文案）。

## 2. 具体开发内容
1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **问数页管理员调试开关与三段演化白盒（`src/views/ChatView.vue` & `src/components/CaliberCapsule.vue`）**：
   - `ChatView.vue` 输入框工具栏为 `ADMIN` 角色新增紧凑下拉开关：`引擎: 默认路由 / DSL / S2SQL` 及 `投票: 1x / 3x`，方便现场对比同一问句在双引擎下的表现（普通业务用户不可见，保持界面纯净）。
   - `CaliberCapsule.vue` 的“专家技术白盒”区域新增 **「SQL 演化链路」** 切换 Tab：当命中 `S2SQL` 模式时，清晰展示 `1. 原始 S2SQL` → `2. 规则修正 S2SQL`（附 `rule_corrections` 徽章）→ `3. 最终物理执行 SQL`（带内层本体 CTE），并显示 `OnePassSC 共识度` 徽章（如 `3/3 共识`）。
3. **升级 `src/views/ModelOpsView.vue`（归属「AI 与召回中心」）**：
   - **路由配置卡片**：新增 `engine_mode`（`DSL | S2SQL | AUTO`）与 `sc_votes`（`1 | 3 | 5`）配置项。
   - **离线评测与线上 AB 对比**：ECharts 对比图支持按 `model_version × engine_mode` 维度并排对比准确率、SQL 编译通过率、P95 延迟与平均 Token 消耗。
   - **新增 Tab「自动记忆审核箱（PENDING）」**：展示从线上成功问答自动脱敏沉淀的 `PENDING` 候选记忆列表，支持查看脱敏后问句与 S2SQL/DSL，点击 **“转正为 Few-Shot”** 或 **“忽略”**。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并更新 `dist/`。