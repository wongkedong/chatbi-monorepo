# Phase 2A - Task 4：编排层升级（实体消歧、免 LLM 重查、0 结果自诊断与配置 API）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
打通全配置化元数据管理 API、实体值对齐消歧流转、免大模型极速重查（`/rerun-dsl`）以及带 RLS 保护的 0 结果自动归因诊断。

## 2. 具体开发内容
1. **配置化元数据 API（`meta_service.py` & `meta_routes.py`）**：
   - 新增 `/api/v1/meta/domains`、`/api/v1/meta/few-shots`、`/api/v1/meta/entities` 的完整 CRUD。
   - 字段池保存支持 `domain_id`、`pool_kind`、`formula_expr`、`formula_deps`、`additivity`、`entity_index_key`，保存 `FORMULA` 池时校验依赖存在且无循环依赖。
   - 实现 `GET /internal/v1/meta/snapshot`（含 `domains`、`pools`、`few_shots` 以及经 `wh_readonly` 提取的 `entities.records`）；任何元数据变更后异步推送至 `ai-service` `/internal/v1/index/reload`。
2. **0 结果自动归因诊断（`app/services/diagnosis_service.py`）**：
   - 仅在主查询成功且 `row_count == 0` 时触发，**所有探测 SQL 必须强制注入当前用户 RLS**：
     - 诊断非交易日：查 `dim_trade_calendar`，若非交易日则给出切换至上一交易日的 `patched_dsl`。
     - 诊断未对齐实体：标记值对齐阶段 `NOT_FOUND`。
     - 诊断过严筛选：逐一剥离非 RLS 用户条件做 `COUNT(*)` 探测，指出导致 0 行的具体条件并给出 `patched_dsl`。
3. **编排器与重查接口（`query_orchestrator.py` & `query_routes.py`）**：
   - 拿到 DSL 后、路由编译前插入**实体值对齐拦截步**：对绑定 `entity_index_key` 的过滤条件调 `ai-service` `/internal/v1/entity/ground`：
     - `EXACT_MATCH` → 自动改写为 `target_code_pool_id` 与规范编码，记录 `grounding_notes`。
     - `AMBIGUOUS` → 中断执行，推送 SSE `event: disambiguate` + `done`。
   - 新增 `POST /api/v1/query/rerun-dsl`（SSE）：跳过 LLM 解析，直接走路由 → 编译（强注入 RLS）→ 执行 → `result` / `summary_delta` / `done`。

## 3. 验收标准（DoD）
运行 `pytest services/core-service/tests/test_phase2a_orchestrator.py` 100% 通过：
1. 精确实体自动改写并出数；多候选正确推送 `disambiguate` 事件。
2. `/rerun-dsl` 0-LLM 耗时出数且强制执行 RLS 隔离。
3. 查周六 `2026-12-19` 返回 0 行时，准确给出切换至 `2026-12-18` 的 `patched_dsl`。