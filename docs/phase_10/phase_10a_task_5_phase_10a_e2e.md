# Phase 10A - Task 5：Phase 10A 全栈黑盒 E2E 验收与历史回归

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行全栈 E2E 验收与历史回归并输出报告。

---

## 1. 开发目标
通过全栈黑盒 E2E 测试验证 Phase 10A 的实体新建/防呆、字段分组、单轨关系自动派生、防重名物理列导入与业务口径规则闭环，并确保 Phase 1 ～ Phase 9 全部核心功能零退化。

## 2. 具体开发内容
1. **编写全栈黑盒验收测试（`tests/e2e/test_phase10a_e2e.py`，针对 `http://localhost:8080`）**：
   - **场景 1（RBAC 权限守卫）**：`mgr_a` 访问 `/api/v1/assets/business-rules`、`/api/v1/assets/entities`（POST）均返回 `403`。
   - **场景 2（实体新建、编辑与引用防呆删除）**：管理员新建测试实体 `ent_test_bond` 并为其创建 2 个字段分组（`基本信息`、`信用风险`）；挂接语义字段后尝试删除实体返回 `409`；清理引用后成功删除。
   - **场景 3（单轨实体关系自动向下派生物理关联）**：创建一条同库实体关系，断言底层 `meta_object_relation` 自动同步生成对应物理关联边且未产生跨库边。
   - **场景 4（防重名物理列智能导入预检）**：对同实体快照对象调用 `import-preview`，断言 `prod_code` 被推荐为 `BIND_SECONDARY` 而非重复新建；对跨实体事件表调用 `import-preview`，断言外键被推荐为 `MARK_JOIN_ONLY`。
   - **场景 5（业务口径与规则 CRUD 及快照同步）**：创建 1 条 `NAMED_FILTER` 与 1 条 `DEFAULT_SCOPE` 规则，断言 `/internal/v1/meta/snapshot` 立即包含新增的 `field_groups` 与 `business_rules`。
   - **场景 6（旧路由与前序能力零退化）**：验证 `cokeai` 与 `cokesandbox` 依然零 DB/Redis 直连，前端静态资源正常加载。
2. **更新根目录 `README.md`**：更新最新 5 大分组 × 17 菜单全景说明、数据资产 7 大模块职责边界与 Phase 10A 验收命令。

## 3. 验收标准（DoD）
全栈 `docker compose up --build -d` 健康启动后，运行：
`pytest tests/e2e/test_phase10a_e2e.py tests/e2e/test_phase7b_e2e.py tests/e2e/test_phase9_e2e.py -v`
**100% 通过，零 Failure**。