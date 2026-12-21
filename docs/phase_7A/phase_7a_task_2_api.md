# Phase 7A - Task 2：业务实体、实体关系与物理映射反查 API（`cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中实现业务实体（含 1:N 物理对象分桶绑定）、业务实体关系白名单（支持同对实体多角色边与触发词）以及物理映射反查总览 API。

## 2. 具体开发内容
1. **业务实体与关系服务（`ChatbiPlatform/cokecatalog/app/services/entity_service.py`）**：
   - **实体 CRUD 与分桶视图**：查询实体列表与详情时，按 `datasource_id` 分组返回其下挂载的 `ANCHOR` / `SNAPSHOT` / `WIDE_COPY` 物理对象清单及健康状态。
   - **实体绑定管理**：支持绑定、修改角色与解绑物理对象（每次变更均执行 Task 1 的 1:N 防呆校验）。
   - **实体关系白名单 CRUD**：
     - 支持在相同一对实体间配置**多条不同业务角色的关系**（如 `资管产品 → 机构主体` 同时配置 `托管于` 与 `发行于`，通过 `relation_label` 与 `trigger_keywords` 区分）。
     - 保存关系前校验 `source_entity_id`、`target_entity_id` 存在、`cardinality` 合法（`1:1|1:N|N:1|N:M`）、`join_keys_json` 非空。
     - 关系变更后自动刷新血缘并触发 `cokeai` 快照热同步。
   - **物理映射反查服务（`get_mapping_overview`）**：
     - 按数据源 → 物理数据对象维度，汇总反查每个对象绑定了哪些业务实体（及角色）、暴露了多少语义字段、关联了哪些标准字典，并自动标出 **“未绑定任何业务实体的孤立物理对象”** 供运维治理。
2. **挂载路由（`app/api/asset_routes.py` & `app/api/mapping_routes.py` & `app/main.py`）**：
   - `/api/v1/assets/entities`（CRUD）与 `/api/v1/assets/entities/{entity_id}/bindings`（POST/DELETE）。
   - `/api/v1/assets/entity-relations`（CRUD）。
   - `/api/v1/mapping/overview`（GET，支持按 `datasource_id` 过滤）。
   - 以上全部接口强制挂载 `require_roles(["ADMIN"])`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase7a_entity_api.py` 100% 通过：
1. 非管理员调用 `/api/v1/assets/*` 与 `/api/v1/mapping/overview` 均返回 `403`。
2. 成功在同一对实体（`资管产品 → 机构主体`）间创建 `托管于`（触发词 `['托管', '托管行']`）与 `发行于`（触发词 `['发行', '发行人']`）两条独立角色关系。
3. `/api/v1/mapping/overview` 准确返回按数据源分组的物理对象映射汇总，并精准识别出未绑定实体的孤立物理对象。