# Phase 10A - Task 2：业务口径与规则 API、防重名物理列导入与快照扩展（`cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `cokecatalog` 中实现第 7 个资产模块「业务口径与规则」的完整 CRUD API；升级“数据对象物理列一键导入语义字段”接口，增加防重名智能识别（自动建议复用为已有语义字段的副映射或标为 `JOIN_ONLY`）；并将字段分组、业务规则与 `ai_visible` 同步至 `/internal/v1/meta/snapshot`。

## 2. 具体开发内容
1. **业务口径与规则服务与 API（`app/services/business_rule_service.py` & `app/api/asset_routes.py`）**：
   - 实现 `meta_business_rule` 完整 CRUD：`/api/v1/assets/business-rules`（GET 支持按 `rule_type` / `domain_id` / `entity_id` 过滤，POST/PUT/DELETE 强制 `ADMIN` 角色）。
   - 保存校验：`NAMED_FILTER` 必须包含非空 `trigger_keywords` 与 `rule_prompt_text`；`DEFAULT_SCOPE` 必须绑定 `entity_id`；若填写 `filter_expr_json`，校验其中引用的 `pool_id` 均存在。
2. **物理列一键导入防重名智能预检（`app/services/meta_service.py` & `app/api/meta_routes.py`）**：
   - 新增/升级预检接口 `POST /api/v1/meta/objects/{object_id}/import-preview`：
     - 扫描该物理对象的全部列，结合该对象所挂载的业务实体及全局实体业务键，为每一列返回智能推荐动作：
       1. **`BIND_SECONDARY`（关联为已有语义字段副映射）**：当该对象与已有语义字段同属一个实体，且列名/业务键匹配（如 `持仓快照.prod_code` 命中 `资管产品.产品代码`）时推荐。
       2. **`MARK_JOIN_ONLY`（标为仅关联外键，不进 AI 召回）**：当该列是跨实体外键（如 `逐笔成交.prod_code`）或技术主键（`id`/`updated_at`）时推荐。
       3. **`CREATE_NEW`（新建独立语义字段）**：真正全新的业务属性或指标列。
   - 升级批量导入执行接口，支持按前端确认的动作（`BIND_SECONDARY` / `MARK_JOIN_ONLY` / `CREATE_NEW`）一次性落地，并支持在语义字段上切换 `ai_visible` 与 `is_join_only`。
3. **统一 Few-Shot 与待审记忆接口整合（`app/api/modelops_routes.py`）**：
   - 确保 `/api/v1/modelops/memories` 与 `/api/v1/meta/few-shots`（兼容别名）能被新页「问答样例与记忆库」顺畅调用。
4. **内部快照扩展（`app/services/meta_service.py`）**：
   - 升级 `GET /internal/v1/meta/snapshot`：新增 `field_groups`、`business_rules`，并在 `fields` 中附带 `group_id`、`ai_visible`、`is_join_only`；规则或分组变更后自动触发 `cokeai` `/internal/v1/index/reload`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase10a_rules_dedup.py` 100% 通过：
1. 三类业务口径规则（`NAMED_FILTER` / `DEFAULT_SCOPE` / `TERM_CONVENTION`）CRUD 与非法 `pool_id` 拦截全部通过。
2. 对挂载在 `ent_product` 下的快照表执行 `import-preview`，`prod_code` 自动推荐 `BIND_SECONDARY` 而非新建重名字段；对 `ent_trade_exec` 下的 `prod_code` 自动推荐 `MARK_JOIN_ONLY`。
3. `/internal/v1/meta/snapshot` 完整包含 `field_groups`、`business_rules` 及字段的 `group_id / ai_visible / is_join_only`。