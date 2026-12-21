# Phase 5B - Task 1：关系结构化字段迁移、自动解释拼装与批量建池接口（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_5B/phase5b_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中扩展 `meta_object_relation` 结构化属性，强化跨物理库连线后端校验，实现多表 JOIN 业务人话解释的自动拼装并透传至 `caliber_card`，同时提供 Dry-Run 物理列一键批量建池与映射的原子接口。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase5b.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`，为 `meta_object_relation` 新增 `relation_label`（`VARCHAR(64) DEFAULT ''`）、`time_align_mode`（`VARCHAR(32) DEFAULT 'NONE'`）与 `route_priority`（`VARCHAR(16) DEFAULT 'NORMAL'`）。
   - 为现有内置种子关系补充清晰的 `relation_label` 示例值（幂等更新，仅填充空值）。
2. **模型与跨库红线校验（`app/models/meta.py` & `app/api/meta_routes.py` & `app/services/meta_service.py`）**：
   - 扩展关系创建/更新模型支持 `relation_label`、`time_align_mode`、`route_priority`，严格校验 `cardinality` 属于 `1:1 | 1:N | N:1 | N:M`、`join_type` 属于 `LEFT | INNER`。
   - 保存关系前校验两端对象的 `datasource_id` 必须一致，否则返回 `400`（明确提示“不支持跨物理数据源建立 JOIN 关系”）；保存成功后自动触发 `lineage_service` 增量刷新。
   - 新增 `POST /api/v1/meta/objects/batch-create-pools`（强制 `require_roles(["ADMIN"])`）：在单个数据库事务内批量创建 `meta_field_pool` 与 `meta_field_mapping`，已存在的 `pool_id` 仅补充映射或跳过并返回 `skipped` 明细；提交后触发血缘刷新与 `cokeai` 索引同步。
3. **自动拼装业务关联解释（`app/services/sql_compiler.py`）**：
   - 多表 JOIN 编译命中 `meta_object_relation` 边时，按总纲 2.2 节契约自动生成 `join_explanations` 列表（包含 `anti_fanout_enabled = (cardinality == 'N:M')` 与可读 `human_text`），写入 `caliber_card.join_explanations`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase5b_relation_batch.py` 100% 通过：
1. 尝试在 PG 对象与 CK 对象间创建关系返回 `400` 跨库拦截错误。
2. 同库两对象配置 `N:M` + `COMMON_WATERMARK` + `relation_label="同日申赎流水"` 后，编译跨表查询断言 `caliber_card.join_explanations` 自动产出含“多对多 · 左连接”、“明细先聚合防重复计算”与“公共交易日水位线对齐”的 `human_text`。
3. 调用 `/api/v1/meta/objects/batch-create-pools` 一次性批量创建 5 个字段池与映射成功落库，非管理员调用返回 `403`。