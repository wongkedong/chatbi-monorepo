# Phase 7A - Task 3：标准字典（含分源物理值覆盖）与主数据别名 API（`cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中实现标准字典管理（支持同义词、分数据源/对象物理值差异化覆盖与正反向翻译预览）及主数据值索引/企业别名管理 API，并将全量资产本体同步至 `/internal/v1/meta/snapshot`（严守 `cokeai` 零 DB 直连）。

## 2. 具体开发内容
1. **标准字典服务（`ChatbiPlatform/cokecatalog/app/services/dictionary_service.py`）**：
   - 实现 `meta_dictionary`、`meta_dictionary_item` 与 `meta_dict_physical_override` 的完整 CRUD。
   - 实现核心翻译辅助方法（同步复用于 Phase 7B）：
     - `to_physical_value(dict_id, logical_code, datasource_id=None, object_id=None) -> str`：优先匹配 `object_id` 覆盖值 > `datasource_id` 覆盖值 > `default_physical_value`。
     - `to_display_label(dict_id, physical_value, datasource_id=None, object_id=None) -> str`：将底层查出的物理码反向翻译为业务标准中文（如 `'1'` 或 `'BUY'` → `'买入'`），未命中时安全原样返回。
   - 提供翻译预览方法 `preview_translation(dict_id, text_or_code, datasource_id)`，供前端字典台实时验证。
2. **主数据值索引与别名服务（`ChatbiPlatform/cokecatalog/app/services/master_value_service.py`）**：
   - 实现 `meta_master_value_source`（指定实体、物理对象、值列及绑定的角色字段 `role_pool_ids`）与 `meta_master_alias`（支持批量导入 `alias_text -> canonical_value`）的 CRUD。
   - 提供 `sync_master_source_to_es(source_id)`：通过 `ds_manager` 只读拉取目标列去重值，合并 `meta_master_alias` 别名列表写入 ES 实体值索引，更新 `last_synced_at`。
3. **路由与内部快照扩展（`app/api/asset_routes.py` & `app/services/meta_service.py`）**：
   - 在 `asset_routes.py` 暴露 `/api/v1/assets/dictionaries/*`（含 `POST /{dict_id}/preview`）与 `/api/v1/assets/master-values/*`（含 `POST /{source_id}/sync`、`POST /aliases/batch`），全部强制 `ADMIN` 角色。
   - 升级 `meta_service.py` 的 `GET /internal/v1/meta/snapshot`：新增 `entities`、`entity_relations`、`dictionaries`（含同义词与逻辑码）、`master_value_sources` 与 `master_aliases` 字段，变更时自动触发 `cokeai` `/internal/v1/index/reload`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase7a_dict_master.py` 100% 通过：
1. 为 `dict_trade_side` 的 `BUY` 配置默认物理值 `'BUY'`，并为 `ds_mysql_risk` 配置覆盖值 `'1'`：验证 `to_physical_value` 在 CK 返回 `'BUY'`、在 MySQL 返回 `'1'`；`to_display_label` 对 `'BUY'` 与 `'1'` 均反向回译为 `'买入'`。
2. 批量导入机构别名并触发主数据 ES 同步成功，且 `/internal/v1/meta/snapshot` 完整包含实体、实体关系、字典与主数据别名配置。