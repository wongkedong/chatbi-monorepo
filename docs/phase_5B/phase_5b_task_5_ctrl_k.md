# Phase 5B - Task 5：审计校正双视图、全局 `Ctrl+K` 命令面板与 Phase 5B 全栈回归验收

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行前端构建与全栈回归验收并输出报告。

## 1. 开发目标

升级审计日志在线校正抽屉为“可视化条件表单 + CodeMirror JSON + 差异对比”双视图，落地全后台 `Ctrl/Cmd + K` 全局命令面板，完成 Phase 5B 全栈回归验收与文档更新。

## 2. 具体开发内容

1. **审计校正双视图升级（`src/components/DslCorrectionDrawer.vue`）**：

   * 新增 **“可视化表单 / JSON 代码”** 切换 Tab：

     * 可视化表单：直观增删/修改 `select` 指标池、`filters` 筛选条件、`time_range`、`order_by` 与 `limit`，与底层 JSON 实时双向同步。

     * JSON 代码：使用 Task 4 封装的 `CodeEditor.vue`（`lang="json"`），并支持一键展开 **“修改前后 Diff 对比”** 高亮视图，清晰核对改动后再点“干跑试编译 SQL”与沉淀入库。

2. **全局快捷命令面板（`src/components/CommandPalette.vue` & 接入 `AppShell.vue`）**：

   * 监听全局快捷键 `Ctrl + K`（Mac 为 `Cmd + K`），弹出极简浅色居中搜索框（顶部导航栏同步提供搜索触发按钮）。

   * 支持模糊检索并一键直达：所有一级页面、快捷操作（如“新建对话”、“向导式新建专题”、“立即全量巡检”、“切换导航布局”），以及管理员权限下的具体数据对象与字段池，支持上下方向键与回车执行。

3. **全栈回归验收与文档更新**：

   * 在 `ChatbiPlatform/cokeweb` 执行 `npm run type-check` 与 `npm run build` 更新 `dist/`。

   * 启动全栈 `docker compose up --build -d`，运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase5b_relation_batch.py ChatbiPlatform/cokecatalog/tests/test_phase5a_sse_suggest.py tests/e2e/test_phase3b_1_e2e.py tests/e2e/test_phase3b_2_e2e.py -v` 验证全链路零退化。

   * 更新根目录 `README.md`，补充 Phase 5B 的 Vue Flow 双模式关系网图、结构化 JOIN 编排、CodeMirror、向导式建专题与 `Ctrl+K` 命令面板使用说明。

## 3. 验收标准（DoD）

1. `ChatbiPlatform/cokeweb` 下 `npm run type-check` 与 `npm run build` 均 0 报错通过。

2. 全栈容器健康运行，Phase 5B 后端单测与前序核心 E2E 回归测试 **100% 通过，零 Failure**。