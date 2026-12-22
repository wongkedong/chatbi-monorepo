# Phase 10A - Task 1：数据库迁移、实体完整 CRUD、字段分组与单轨关系派生（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_10A/phase10a_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
完成 Phase 10A 数据库表迁移，在 `cokecatalog` 中补齐业务实体新建/编辑/删除（含引用防呆）、实体下「字段分组（Field Group）」CRUD，以及“保存实体关系时自动向下派生同步同库物理对象关联”的单轨机制。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase10a.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`，创建总纲 2.1 节定义的 `meta_field_group`、`meta_business_rule` 表，并扩展 `meta_field_pool`（`group_id`、`ai_visible`、`is_join_only`）与 `meta_entity_relation`（`physical_override_json`）。
   - **存量种子平滑初始化**（幂等写入）：
     - 为默认实体 `ent_product`（资管产品）初始化 3 个标准字段分组：`grp_prod_basic`（基本信息）、`grp_prod_val`（估值与持仓，触发词 `['估值', '净值', '持仓']`）、`grp_prod_risk`（风险指标，触发词 `['风险', '风控', '回撤']`），并将现有产品语义字段自动归入对应分组。
     - 初始化 3 条示范业务口径规则：`rule_active_prod`（`NAMED_FILTER`：存续产品）、`rule_latest_trade_date`（`DEFAULT_SCOPE`：查询产品估值/持仓未指定日期时默认锁定最新交易日）、`rule_ytd_convention`（`TERM_CONVENTION`：今年以来 YTD 统计口径）。
2. **实体完整生命周期与字段分组服务（`app/services/entity_service.py` & `app/api/asset_routes.py`）**：
   - 补齐/完善实体 `POST /api/v1/assets/entities`（新建，校验 `entity_id` 唯一、`domain_id` 存在、`business_key_name` 非空）、`PUT /{entity_id}`（编辑）、`DELETE /{entity_id}`（若仍存在关联的实体关系或语义字段，返回 `409` 明确拦截并列出引用项）。
   - 新增字段分组 CRUD：`/api/v1/assets/entities/{entity_id}/groups`（GET/POST/PUT/DELETE），删除分组时将其下字段的 `group_id` 安全置空而非级联删字段。
3. **单轨关系自动派生同步机制（`app/services/entity_service.py`）**：
   - 当创建/更新/删除 `meta_entity_relation`（支持传入可选 `physical_override_json`）时，自动调用 `sync_derived_object_relations(relation_id)`：
     - 遍历两端实体在**同一物理数据源**下挂载的物理对象（优先 `ANCHOR` 主表，其次按需覆盖已挂载对象），根据 `physical_override_json`（若有）或逻辑关联键自动推导物理列，幂等写入/更新 `meta_object_relation`（标记 `derived_from_entity_relation_id`）。
     - 严禁派生跨物理数据源的 `meta_object_relation`；保证旧 `sql_router.py` 与历史测试零退化。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase10a_entity_derive.py` 100% 通过：
1. 重复执行 `phase10a.sql` 幂等无报错，默认字段分组与 3 条示范业务规则成功入库。
2. 成功新建、编辑业务实体；删除仍被实体关系或字段引用的实体返回 `409`；新建/编辑/删除实体下字段分组正常。
3. 创建一条带 `physical_override_json` 或默认业务键的实体关系后，同库 `meta_object_relation` 自动同步生成且绝不产生跨库边。