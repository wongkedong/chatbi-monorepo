# Phase 7A - Task 5：`cokeweb` 数据资产管理五大视图与 Phase 7A 全栈 E2E 验收

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行前端构建与全栈 E2E 验收并输出报告。

## 1. 开发目标

在「数据资产管理」下交付直观易用的 5 大子视图（业务实体、Vue Flow 实体关系网图、语义字段与公式、标准字典、主数据值索引），完成 Phase 7A 全栈黑盒 E2E 验收并确保前序回归零退化。

## 2. 具体开发内容

1. **业务实体管理（`src/views/assets/EntityView.vue` & `src/components/EntityBindingModal.vue`）**：

   * 卡片/列表展示全部业务实体（实体类型徽章 `主数据`/`事件`、唯一业务键、所属业务域）。

   * 展开/右侧详情按 **PostgreSQL / MySQL / ClickHouse 分桶**直观展示该实体下 1:N 挂载的物理对象（清晰标出唯一 `ANCHOR 主表` 与 `SNAPSHOT 快照`）。

   * `EntityBindingModal.vue`：支持选择物理对象、指定角色与业务键列，前端即时提示 1:N 防呆规则，提交由后端强校验。

2. **业务实体关系网图（`src/views/assets/EntityRelationView.vue` & `src/components/EntityRelationCanvas.vue`）**：

   * 复用 Vue Flow 以 **「业务实体」** 为节点卡片，支持拖拽连线创建关系；侧边抽屉配置：基数（`1:1`/`1:N`/`N:1`/`N:M`）、连接方式、关系角色简述（如 `托管于`）、**角色触发词标签输入**（如 `托管`, `托管行`）、逻辑关联键配对与时间对齐方式。

   * 支持同一对实体间渲染多条不同角色的平行连线并清晰显示胶囊标签。

3. **语义字段与公式（`src/views/assets/SemanticFieldView.vue`）**：

   * 承接并升级 Phase 6A 的语义字段配置台与衍生公式管理，归入「数据资产管理」，新增 **所属业务实体** 下拉与 **绑定标准字典** 下拉。

4. **标准字典管理（`src/views/assets/DictionaryView.vue`）**：

   * 左右分栏：左侧字典列表，右侧维护字典项（逻辑码、标准中文名、业务同义词标签、默认物理值）及 **分数据源/对象物理值覆盖矩阵**，内置“正反向翻译实时测试条”。

5. **主数据值索引与别名管理（`src/views/assets/MasterValueView.vue`）**：

   * 管理高基数 ES 同步源（绑定实体、物理列与多角色字段）及企业简称别名表（支持批量粘贴导入与一键同步 ES）。

6. **全栈黑盒 E2E 验收（`tests/e2e/test_phase7a_e2e.py`，针对 `http://localhost:8080`）**：

   * **场景 1（RBAC 守卫）**：`mgr_a` 访问 `/api/v1/assets/*` 与 `/api/v1/mapping/overview` 返回 `403`。

   * **场景 2～3（1:N 防呆强校验）**：同实体同库挂双 `ANCHOR` 返回 `400`；挂缺业务键对象返回 `400`；同实体分库（PG/CK）各自挂 `ANCHOR` 成功。

   * **场景 4（多角色实体关系）**：在同一对实体间成功创建 `托管于` 与 `发行于` 两条带触发词的关系并验证读写。

   * **场景 5～6（标准字典分源覆盖与主数据别名）**：配置 `BUY` 的 MySQL 覆盖值 `'1'` 并验证正反向预览；批量导入机构别名并验证快照同步。

   * **场景 7（物理映射反查与隔离回归）**：验证 `/api/v1/mapping/overview` 返回准确反查结果；复核 `cokeai` / `cokesandbox` 依然零数据库直连。

7. **更新根目录 `README.md`**：补充 Phase 7A 五大模块重构、1:N 实体本体、标准字典与主数据别名说明。

## 3. 验收标准（DoD）

1. `ChatbiPlatform/cokeweb` 下 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 均 0 报错通过。

2. 全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase7a_e2e.py tests/e2e/test_phase6a_e2e.py -v`，**100% 通过，零 Failure**。