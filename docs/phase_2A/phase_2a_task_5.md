# Phase 2A - Task 5：`apps/web` 前端升级（可配置后台增强 + 交互式信任闭环）

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
升级前端工程，将白盒口径胶囊从“只读展示”升级为“可点选微调重查”，补齐实体消歧与 0 结果修复交互卡片，并在元数据后台开放多实体全配置化管理界面。

## 2. 具体开发内容
1. **刷新契约与 SSE 扩展**：
   - 运行 `npm run gen:api` 更新 `src/api/schema.d.ts`。
   - 扩展 `src/api/sse.ts` 支持解析 `disambiguate` 事件及请求 `POST /api/v1/query/rerun-dsl`。
2. **升级 `CaliberCapsule.vue`（可微调白盒口径胶囊）**：
   - 新增展示：业务域标签、实体自动对齐提示（如 `Y产品 → Y001`）、半可加时点保护徽章、防膨胀保护徽章。
   - 支持点击筛选条件胶囊或时间胶囊行内/弹窗修改值，点击“应用并重查”调用 `/rerun-dsl` 极速刷新表格。
3. **新增交互卡片组件**：
   - `DisambiguateCard.vue`：收到 `disambiguate` 事件后渲染候选实体点选卡片，用户点选后自动改写 DSL 并调 `/rerun-dsl` 继续出数。
   - `ZeroResultCard.vue`：当 `row_count == 0` 且含 `zero_result_diagnosis` 时，展示归因列表及“一键按建议重查”按钮。
4. **升级 `MetaAdminView.vue`（全配置化管理后台）**：
   - 新增“业务域管理”Tab（名称、核心实体、领域 `prompt_hints`）与顶部业务域筛选器。
   - 字段池表单支持切换 `基础池 / 衍生公式池`（输入公式表达式与勾选依赖池）、配置可加性（完全可加/时点半可加/不可加）及绑定实体索引键。
   - 新增“Few-Shot 样例管理”Tab 与“实体对齐配置”Tab，提供“手动触发 AI 索引全量同步”按钮。

## 3. 验收标准（DoD）
在 `apps/web` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过并产出 `dist/` 目录。