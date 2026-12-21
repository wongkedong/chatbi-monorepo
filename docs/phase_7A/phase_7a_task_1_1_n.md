# Phase 7A - Task 1：资产本体数据库迁移与 1:N 防呆后端模型（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_7A/phase7a_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
完成 Phase 7A 元数据表迁移与存量数据平滑初始化，在数据库约束与后端模型层严格落地 1:N 实体-物理对象绑定的 4 条防呆规则，确保历史 Phase 1～6B 种子数据无缝纳入新本体结构。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase7a.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`（幂等执行），创建总纲 2.1 节定义的 7 张新表并扩展 `meta_field_pool`。
   - 为 `meta_entity_object_binding` 建立部分唯一索引：`CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_ds_anchor ON meta_entity_object_binding (entity_id, datasource_id) WHERE binding_role = 'ANCHOR'`，从数据库层根绝同实体同源双主表。
   - **存量平滑种子初始化**（幂等写入）：
     - 初始化核心业务实体：`ent_product`（资管产品，业务键 `产品代码`）、`ent_manager`（基金经理）、`ent_limit`（合规限额）、`ent_org`（机构主体/公司）、`ent_security`（证券标的）、`ent_trade_exec`（逐笔成交，EVENT 实体）。
     - 自动建立现有 PG/MySQL/CK 数据对象的 1:N 合法绑定（如 `ent_product` 在 PG 挂 `obj_prod_val` 为 `SNAPSHOT`，主信息表为 `ANCHOR`）。
     - 初始化 3 套标准字典：`dict_trade_side`（买入 `BUY` / 卖出 `SELL` 含同义词 `做多/买进/做空/抛出`）、`dict_prod_type`（权益/固收/混合/货币）、`dict_risk_level`（R1–R5）。
     - 初始化常用机构别名（如 `招行 → 招商银行`、`中金 → 中国国际金融股份有限公司`）。
2. **本体 Pydantic 模型与防呆校验器（`ChatbiPlatform/cokecatalog/app/models/assets.py` & `app/services/entity_service.py`）**：
   - 实现 `validate_entity_binding(entity_id, object_id, binding_role, business_key_col)`：
     1. 校验目标 `object_id` 存在且未删除，读取其实际输出列清单。
     2. 校验 `business_key_col` 必须存在于该对象的输出列中，且类型与 `entity.business_key_type` 兼容；否则抛出 `400` 明确错误。
     3. 当 `binding_role == 'ANCHOR'` 时，校验同一 `(entity_id, object.datasource_id)` 下不存在其他 `ANCHOR` 绑定；否则抛出 `400` 明确错误。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase7a_ontology_migration.py` 100% 通过：
1. 重复执行 `phase7a.sql` 幂等无报错，6 个默认实体、3 套标准字典与常用别名均完整入库。
2. 尝试给同一实体在同一数据源下挂载第 2 个 `ANCHOR` 对象返回 `400` 拦截错误。
3. 尝试挂载不包含业务键列（或类型不兼容）的物理对象返回 `400` 拦截错误。
4. 同一实体在不同数据源（PG 与 CK）各自挂载 1 个 `ANCHOR` 允许通过且按 `datasource_id` 独立分桶。