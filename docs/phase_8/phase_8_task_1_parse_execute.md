# Phase 8 - Task 1：双引擎契约、两段式 `parse/execute` 接口与演化追踪底座（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_8/phase8_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
完成 Phase 8 数据库迁移，在 `cokecatalog` 中落地 `parse`（只理解与产出候选 SQL 并持久化）与 `execute`（凭 `query_id + parse_id` 查库与总结）两段式接口，同时兼容现有 SSE 单入口并透传 `engine_mode` 与 `sc_votes` 配置。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase8.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`，完成总纲 2.1 节定义的扩展列及 `query_parse_artifact`、`ai_memory_candidate` 新表创建。
   - 扩展 `ai_golden_dataset` 新增可选列 `expected_s2sql TEXT`（向后兼容）。
2. **两段式接口与持久化（`app/api/query_routes.py` & `app/services/query_orchestrator.py`）**：
   - 新增 `POST /api/v1/query/parse`：
     - 接收 `{question, session_id?, force_engine_mode?, force_model_version?, force_sc_votes?}`。
     - 调用 `cokeai` 完成解析，并在 `cokecatalog` 完成路由/翻译（产出 `physical_sql` 与 `caliber_card`），将候选结果持久化至 `query_parse_artifact`，返回 `{query_id, parse_id, engine_mode, status, dsl, parsed_s2sql, corrected_s2sql, physical_sql, sc_consensus_score, caliber_card}`（**不执行业务数仓查询**）。
   - 新增 `POST /api/v1/query/execute`：
     - 接收 `{query_id, parse_id}`，校验当前登录用户与 `artifact.user_id` 归属一致（越权返回 `403`），直接执行持久化好的安全 `physical_sql`，走只读查库 → 脱敏前置 → 字典回译 → 图表与 NLG 总结，并落库 `query_audit_log`（含 `engine_mode`、`sc_votes`、`parsed_s2sql`、`corrected_s2sql`）。
   - 现有 `POST /api/v1/query/ask/stream` 保持完全向后兼容，支持可选参数 `force_engine_mode`（`DSL | S2SQL | AUTO`）与 `force_sc_votes` 透传，默认走当前路由配置（默认 `DSL`）。
3. **模型路由同步扩展（`app/services/model_routing_service.py` & `meta_service.py`）**：
   - `ai_model_route` CRUD 支持读写 `engine_mode` 与 `sc_votes`，并随 `/internal/v1/meta/snapshot` 同步至 `cokeai`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase8_two_stage.py` 100% 通过：
1. 调用 `POST /api/v1/query/parse` 成功落库 `query_parse_artifact` 且不触发底层业务库查询；随后凭 `query_id + parse_id` 调用 `POST /api/v1/query/execute` 准确返回数据与总结。
2. `mgr_b` 尝试执行 `mgr_a` 的 `parse_id` 返回 `403`。
3. 默认 `ask/stream` 请求保持 `engine_mode = 'DSL'`，既有单测零退化。