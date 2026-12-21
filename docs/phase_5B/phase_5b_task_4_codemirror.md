# Phase 5B - Task 4：CodeMirror 6 编辑器、5 步向导式建专题与保存前爆炸半径预警（`cokeweb`）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
引入 CodeMirror 6 彻底告别原始 `<textarea>`，补齐“Dry-Run 物理列勾选一键批量建池”、“5 步向导式新建业务专题”与“高风险变更保存前爆炸半径预警”，显著降低运维配置门槛与误操作风险。

## 2. 具体开发内容
1. **CodeMirror 6 通用编辑器（`src/components/CodeEditor.vue`）**：
   - 安装 `codemirror`、`@codemirror/lang-sql`、`@codemirror/lang-json`、`@codemirror/view`、`@codemirror/state`。
   - 封装清爽浅色主题的 `<CodeEditor v-model="..." lang="sql|json" :readonly="false" />`，支持行号、语法高亮、括号匹配、自动换行与顶部工具栏“一键格式化 / 复制”。
   - 在 `MetaAdminView.vue` 的数据对象 SQL 定义、公式表达式与 Few-Shot JSON 中全部替换原有纯文本框。
2. **Dry-Run 物理列勾选一键批量建池（`MetaAdminView.vue`）**：
   - 数据对象编辑器点击 Dry-Run 成功后，右侧并排展示底库真实抽出的物理列名 + 推断类型清单。
   - 支持运维勾选多列、行内微调中文名与聚合规则，点击 **“一键批量生成字段池与映射”** 调用 `POST /api/v1/meta/objects/batch-create-pools`，杜绝手敲 `physical_col` 拼写错误。
3. **5 步向导式新建业务专题（`src/components/DomainWizardModal.vue`）**：
   - 在 `MetaAdminView.vue` 顶部提供醒目按钮 **“+ 向导式新建专题”**，分 5 步引导完成：
     1. 选择/测试数据源与新建业务域；
     2. 用 `CodeEditor` 编写数据对象 SQL 并 Dry-Run 抽列；
     3. 勾选物理列一键批量建字段池与映射；
     4. 配置对象间关系（嵌入精简连线或选配 RLS/脱敏规则）；
     5. 嵌入式迷你试问盒立即发一条问句验收出数结果。
4. **保存前爆炸半径内联预警（`src/components/ImpactConfirmModal.vue`）**：
   - 在 `MetaAdminView.vue` 中，当运维修改或停用已有的数据对象、字段池或关联边点击“保存/删除”时，先静默调用 `/api/v1/governance/lineage/impact`。
   - 若返回 `risk_level` 为 `MEDIUM` 或 `HIGH`（如波及衍生公式或启用中的定时订阅），弹出预警确认卡列出受影响清单，需二次确认方可提交。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过。