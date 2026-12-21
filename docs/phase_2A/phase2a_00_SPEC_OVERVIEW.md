# Phase 2A 总纲与全局契约：全配置化跨实体扩展与精度加固

> **使用方式**：将本文件作为全局上下文，按顺序依次配合 `phase2a_01_TASK1` ~ `phase2a_06_TASK6` 投喂给 AI 编程工具。  
> **核心目标**：实现“代码零修改、靠后台配置接入限额/风险等新实体”，并补齐高基数实体值对齐、`N:M` 防膨胀编译、衍生公式、半可加约束与 0 结果自诊断。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 6 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **Phase 2A 架构铁律（严禁违背）**：
   - **配置驱动红线（严禁业务硬编码）**：`sql_router.py`、`sql_compiler.py` 与 `ai-service` 中**严禁出现任何特定业务指标或表名硬编码**（如 `holding_share`、`limit_usage`、`dws_prod_val_daily`）。所有业务域路由、衍生公式展开、半可加时点约束、实体归一化必须从元数据动态读取。
   - **网络隔离红线不变**：新增的 Elasticsearch 仅加入 `internal_ai_net` 供 `ai-service` 使用；`ai-service` 依然严禁加入 `db_net` 或引入 PostgreSQL 驱动。
   - **安全与权限红线不变**：RLS 行级权限必须继续在 CTE 最内层强制注入，包括新增的 **免 LLM 确定性重查（`/rerun-dsl`）** 和 **0 结果自动归因探测查询**，绝不允许绕过权限泄露越权行数。
   - **向后零退化**：Phase 1.5 的全部 11 项 E2E 验收场景必须继续 100% 通过。

---

## 1. 新增与变更目录结构

```text
chatbi-platform/
├── docker-compose.yml                         # 新增单节点轻量 elasticsearch (仅挂 internal_ai_net)
├── configs/
│   └── domain_limit_bundle.json               # 【零代码扩域测试包】合规限额专题的纯 API 配置 JSON
├── services/
│   ├── core-service/app/
│   │   ├── db/migrations/phase2a.sql          # 元数据扩展 DDL + 限额域模拟数仓物理表
│   │   ├── services/
│   │   │   ├── meta_service.py                # 扩展 domain / formula / few_shot / entity_config 管理
│   │   │   ├── sql_router.py                  # 四层漏斗 + Steiner Tree 代价寻路 + 公式依赖展开
│   │   │   ├── sql_compiler.py                # N:M 先聚合防膨胀 + 衍生公式展开 + 半可加时点约束
│   │   │   ├── diagnosis_service.py           # 【新增】0 结果自动归因诊断与一键修正建议
│   │   │   └── query_orchestrator.py          # 实体对齐/消歧流转、0结果诊断、/rerun-dsl 重查
│   │   └── api/                               # 新增 /domains, /few-shots, /entities 与 /rerun-dsl
│   └── ai-service/app/services/
│       ├── recall_service.py                  # 业务域识别加权召回 + 动态 Few-Shot Top 3 检索
│       ├── entity_service.py                  # 【新增】Elasticsearch 实体索引同步、模糊检索与消歧
│       └── llm_service.py                     # 动态组装 Prompt（业务域提示 + 动态 Few-Shot）
└── apps/web/src/
    ├── components/
    │   ├── CaliberCapsule.vue                 # 升级为可点选微调筛选条件/日期并免 LLM 重查
    │   ├── DisambiguateCard.vue               # 【新增】高基数实体多候选消歧点选卡片
    │   └── ZeroResultCard.vue                 # 【新增】0 结果归因分析与一键应用修正按钮
    └── views/MetaAdminView.vue                # 新增业务域、衍生公式、Few-Shot、实体配置管理页签
```

---

## 2. 核心元数据扩展规范（`chatbi_meta`）

1. **新增业务域表 `meta_domain`**：`domain_id` (PK)、`domain_name`、`entity_name`、`description`、`prompt_hints`（领域黑话与口径说明，动态注入 27B Prompt）、`status`。
2. **扩展字段池表 `meta_field_pool`**：
   - `domain_id VARCHAR(64)`（老池子默认归入 `dom_product`）
   - `pool_kind VARCHAR(16) DEFAULT 'BASE'`：`BASE` | `FORMULA`（衍生公式池）
   - `formula_expr TEXT`：使用 `${pool_id}` 占位符，如 `ROUND(SUM(${pool_used_exposure}) * 100.0 / NULLIF(SUM(${pool_limit_cap}), 0), 2)`
   - `formula_deps TEXT[]`：公式依赖的基础 `pool_id` 数组
   - `additivity VARCHAR(32) DEFAULT 'ADDITIVE'`：`ADDITIVE` | `SEMI_ADDITIVE_LAST`（跨多日聚合且输出不含日期列时自动取期末时点值）| `SEMI_ADDITIVE_AVG` | `NON_ADDITIVE`
   - `entity_index_key VARCHAR(64)`：绑定高基数实体索引键（如 `idx_product`）
3. **新增动态 Few-Shot 表 `meta_few_shot`**：`shot_id`、`domain_id`、`question`、`dsl_json`、`note`、`status`。
4. **新增实体索引配置表 `meta_entity_config`**：`entity_index_key` (PK)、`domain_id`、`display_name`、`source_object_id`、`code_col`、`name_col`、`alias_cols TEXT[]`、`target_code_pool_id`。
5. **扩展 `meta_data_object` 与 `meta_join_edge`**：`meta_data_object` 新增 `domain_id`；`meta_join_edge.cardinality` 正式支持 `N:M`。

---

## 3. 新增与升级接口契约

### 3.1 内部契约（`core-service` ↔ `ai-service`）
1. **全量快照同步**：
   - `core-service`：`GET /internal/v1/meta/snapshot` → 返回 `{ "domains": [...], "pools": [...], "few_shots": [...], "entities": [{"entity_index_key": "...", "records": [{"code": "...", "name": "...", "aliases": [...]}]}] }`。
   - `ai-service`：`POST /internal/v1/index/reload` → 同步刷新内存索引并将 `entities` 写入 ES。
2. **高基数实体值对齐**：
   - `ai-service`：`POST /internal/v1/entity/ground`
   - 入参：`{"entity_index_key": "idx_product", "raw_value": "稳健", "top_k": 5}`
   - 出参：`{"match_status": "EXACT_MATCH|AMBIGUOUS|NOT_FOUND", "resolved_code": "...", "resolved_name": "...", "candidates": [{"code": "...", "name": "...", "score": 8.6}]}`
   - 判定规则：精确命中 code/name，或 `score1 >= score2 * 1.35` 且 `score1 >= 3.0` 判为 `EXACT_MATCH`；命中多个接近候选判为 `AMBIGUOUS`；无命中判为 `NOT_FOUND`。

### 3.2 外部契约（`apps/web` ↔ `core-service`）
1. **SSE 新增 `event: disambiguate`**：返回 `trace_id`、`message`、`ambiguous_filters`（含 `filter_index`、`pool_id`、`target_code_pool_id`、`raw_value`、`candidates`）与 `pending_dsl`。
2. **SSE `event: result` 扩展**：
   - `caliber_card` 新增：`domain_name`、`grounding_notes`、`semi_additive_notes`、`fanout_protected`、`editable_filters`。
   - `row_count == 0` 时附带 `zero_result_diagnosis`（`reasons` 与带 `patched_dsl` 的 `suggested_actions`）。
3. **新增确定性重查接口 `POST /api/v1/query/rerun-dsl`（SSE）**：
   - 入参：`{"dsl": {...}, "source_trace_id": "uuid", "reason": "DISAMBIGUATE|CAPSULE_EDIT|ZERO_RESULT_FIX"}`
   - 跳过大模型解析，直接走路由 → 编译（强注入 RLS）→ 执行 → 推送 `result` / `summary_delta` / `done`。