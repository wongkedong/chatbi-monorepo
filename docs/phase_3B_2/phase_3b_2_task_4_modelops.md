# Phase 3B-2 - Task 4：`cokeweb` 审计在线标注与 ModelOps 灰度评测中心（`cokeweb`）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
升级审计日志页支持管理员在线校正 Bad Case 并一键沉淀，同时构建管理员专属的“标注与模型提效中心（`ModelOpsView.vue`）”，覆盖黄金集导出、离线评测对比与多版本灰度 AB 监控。

## 2. 具体开发内容
1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **在线校正抽屉与审计页升级（`src/components/DslCorrectionDrawer.vue` & `src/views/AuditLogView.vue`）**：
   - 审计列表新增筛选“仅看点踩 / 异常 / 未审核”，展示 `model_version` 徽章、`prompt_tokens` 与 `annotation_status`。
   - 点击“在线校正”打开抽屉：左侧展示原问句与 SQL/错误详情，右侧提供 JSON DSL 编辑器 + “干跑试编译 SQL”按钮（调 `/validate-dsl` 展示编译预览）；下方可勾选沉淀至黄金集（选 `TRAIN`/`EVAL` 与标签）和/或同步为 Few-Shot。
3. **新增 ModelOps 中心（`src/views/ModelOpsView.vue`，导航栏新增“标注与模型提效”入口，仅 `ADMIN` 可见）**：
   - **Tab 1（黄金标注集与语料导出）**：支持按业务域、`TRAIN`/`EVAL`、标签筛选与 CRUD；提供“导出脱敏微调 JSONL”弹窗（选 `OpenAI`/`ShareGPT`、`COMPACT_LORA`/`FULL`、`TRAIN`），一键下载 `.jsonl`。
   - **Tab 2（离线回归评测与对比）**：发起回归评测表单、评测批次列表、勾选两批次通过 ECharts 柱状图并排对比（语义等价率、SQL 编译通过率、平均延迟、平均 Prompt Token），支持展开逐题 Diff。
   - **Tab 3（模型路由与线上 AB 监控）**：卡片化管理 `ai_model_route`（Adapter 名称、`FULL`/`COMPACT_LORA`、滑动条调灰度权重、业务域绑定、启停开关），保存即时热生效；下方用 ECharts 展示 `/ab-metrics` 分布、P95 延迟与 Token 节省率。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并正常更新 `dist/` 目录。