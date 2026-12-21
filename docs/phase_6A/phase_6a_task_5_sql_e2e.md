# Phase 6A - Task 5：`cokeweb` SQL 注释展开弹窗、语义字段配置台与 Phase 6A 全栈 E2E 验收

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行前端构建与全栈 E2E 验收并输出报告。

## 1. 开发目标

在元数据管理后台落地 `SELECT *` 交互式带 `/*字段注释*/` 展开确认弹窗，打造“SQL 保存 → 一键导入语义字段 → 一站式配置台”的丝滑建模体验，并完成 Phase 6A 10 项全栈黑盒 E2E 验收。

## 2. 具体开发内容

1. **`SELECT *` 展开确认弹窗（`src/components/SqlExpandConfirmModal.vue`）**：

   * 在 `MetaAdminView.vue` 的数据对象 CodeMirror 编辑器点击“校验 SQL”或“保存”时，先调用 `/api/v1/meta/objects/inspect-and-expand-sql`。

   * 若 `has_star === true`，弹出清晰浅色确认弹窗询问：**“检测到 SQL 包含 `SELECT *`，是否自动转化为带 `/*字段注释*/` 的显式 SELECT 语句？”**，下方用只读 `CodeEditor` 展示转换后的 `SELECT PROD_ID /*产品代码*/, ...` 预览；点击“确认转化并填充”直接写回编辑器。

2. **语义字段一站式配置台（`src/components/SemanticFieldStudio.vue` & 集成至 `MetaAdminView.vue`）**：

   * 显式 SQL 保存成功后，在结果提示条与对象卡片操作栏提供醒目按钮 **“一键导入语义字段并开始配置”**，点击调用 `/import-semantic-fields` 并无缝切入 `SemanticFieldStudio.vue`。

   * 配置台附 12px 灰色功能导语，以紧凑表格 + 行内编辑展示当前数据对象下的全部语义字段：

     * **业务语义区**：中文业务名（默认带入 `/*注释*/`）、同义词标签输入、业务口径说明、字段角色（维度/度量/时间/主键）、默认聚合。

     * **物理与安全区**：只读物理列名（强绑定防错）、脱敏规则下拉。

     * **跨表公共池区**：默认标注为“单表语义字段”，提供 **“关联为跨表公共字段池”** 开关/选择器，仅在多表共享同一概念时显式绑定。

3. **全栈黑盒 E2E 验收（`tests/e2e/test_phase6a_e2e.py`，针对 `http://localhost:8080`）**：

   * **场景 1～2（多轮上下文改写与软歧义轻切换）**：第 1 轮问“查一下目前各产品的产品代码和持仓份额？”，第 2 轮追问“按产品类型分组查看环比变化” → 断言 SSE `stage` 透出完整 `rewritten_question`、直接返回 `READY` 数据（不误触 `NEED_CLARIFICATION`）且附带 `alternative_interpretations`；点击备选口径走 `/rerun-dsl` 成功出数。

   * **场景 3（换话题自动截断）**：同一会话追问无关业务域问题 → 断言判定 `NEW_QUERY`。

   * **场景 4～6（会话管理器批量归档/恢复/删除与数据卫生）**：批量归档 2 条会话验证活跃列表隐藏且 Redis 清理 → 取消归档恢复 → 批量删除验证对应 `query_snapshot` 仍可访问且 `query_audit_log` 保留；验证越权删他人会话返回 `403`。

   * **场景 7～8（禁 `SELECT *` 强拦截与三方言 `/*注释*/` 自动展开）**：提交 `SELECT *` 保存被 `400` 拦截；调用 `/inspect-and-expand-sql` 验证 PG / MySQL / CK 均产出带 `/*注释*/` 的显式 SQL。

   * **场景 9（一键导入语义字段与公共池绑定）**：保存展开后的显式 SQL → 调用 `/import-semantic-fields` 验证自动生成 `LOCAL_FIELD` 语义字段与物理映射，且支持升级绑定为 `SHARED_POOL`。

   * **场景 10（隔离边界与前序回归复核）**：复核 `cokeai` / `cokesandbox` 依然零数据库直连。

4. **更新根目录 `README.md`**：补充 Phase 6A 多轮改写、会话管理器与语义字段配置台说明。

## 3. 验收标准（DoD）

1. `ChatbiPlatform/cokeweb` 下 `npm run type-check` 与 `npm run build` 均 0 报错通过。

2. 全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase6a_e2e.py tests/e2e/test_phase3b_2_e2e.py -v`，**100% 通过，零 Failure**。