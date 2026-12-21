# Phase 3B-2 总纲与全局契约：标注回流、黄金集回归评测与 27B LoRA 领域提效

> **使用方式**：将本文件放于 `docs/phase_3B_2/` 作为全局上下文，按顺序依次配合 `phase3b_2_01_TASK1` ~ `phase3b_2_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：打通“线上 Bad Case 在线校正 → 脱敏 JSONL 语料导出 → 黄金集离线回归评测 → 27B LoRA 多版本灰度切流与 AB 对比”的完整数据飞轮。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有开发必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 目录内增量演进，训练模板放于 `infra/finetune/`，**严禁另建 `services/` 或 `apps/` 目录**；`cokesandbox` 保持原隔离状态不动。
3. **Phase 3B-2 架构与安全铁律（严禁违背）**：
   - **AI 服务零直连红线不变**：`cokeai` 严禁直连任何数据库或 Redis；模型路由策略与 Adapter 配置只能由 `cokecatalog` 通过 `/internal/v1/meta/snapshot` 与 `/internal/v1/index/reload` 推送同步。
   - **语料脱敏红线**：导出 LoRA 训练用 JSONL 样本前，必须自动清洗问句和 DSL 过滤值中的 PII（手机号、身份证号、邮箱），严禁将明文敏感信息写入训练语料。
   - **确定性边界红线**：启用 LoRA 与 `COMPACT_LORA` 精简 Prompt 仅优化语义解析准确率与推理耗时，严禁跳过动态 JSON Schema 校验、熔断池拦截、RLS 行级注入与脱敏前置。
   - **严格 RBAC 权限**：全部 `/api/v1/modelops/*` 接口强制要求 `ADMIN` 角色，非管理员返回 `403 Forbidden`。
   - **向后零退化**：Phase 1.5 ～ Phase 3B-1 的核心功能与 E2E 验收测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke
├── infra/
│   ├── finetune/                                  # 【新增】27B LoRA 微调与 vLLM 多 Adapter 部署模板
│   │   ├── llamafactory_lora_27b.yaml
│   │   ├── vllm_multi_lora.env.example
│   │   └── README_FINETUNE.md
│   └── prometheus/alert_rules.yml                 # 补充模型版本延迟劣化与失败率告警规则
├── ChatbiPlatform/
│   ├── cokecatalog/app/
│   │   ├── db/migrations/phase3b_2.sql            # 新增黄金集、离线评测、模型路由表 + 扩展审计表
│   │   ├── models/modelops.py
│   │   ├── services/
│   │   │   ├── annotation_service.py              # Bad Case 在线修正、干跑校验、沉淀黄金集与脱敏 JSONL 导出
│   │   │   ├── evaluation_service.py              # 黄金集批量回归评测、DSL 等价比对与 SQL 编译验证
│   │   │   ├── model_routing_service.py           # 多版本/LoRA 路由配置 CRUD、快照下发与 AB 指标聚合
│   │   │   ├── meta_service.py                    # 扩展 /internal/v1/meta/snapshot 携带 model_routes
│   │   │   └── query_orchestrator.py              # 落库 model_version / prompt_mode / tokens
│   │   └── api/modelops_routes.py                 # /api/v1/modelops/* 全量管理接口（ADMIN 专属）
│   ├── cokeai/app/
│   │   ├── models/dsl.py                          # 扩展 force_model_version 与模型/Token 遥测字段
│   │   ├── services/{model_router.py, prompt_builder.py, llm_service.py}
│   │   └── api/internal_routes.py                 # /index/reload 接收 model_routes；新增 /prompt/preview
│   └── cokeweb/src/
│       ├── api/{schema.d.ts, types.ts}
│       ├── components/DslCorrectionDrawer.vue
│       └── views/{AuditLogView.vue, ModelOpsView.vue}
└── tests/e2e/test_phase3b_2_e2e.py                # Phase 3B-2 10 项全栈黑盒验收测试
```

---

## 2. 核心数据模型与接口契约

### 2.1 新增与扩展元数据表（`chatbi_meta` — `phase3b_2.sql`）
1. **扩展 `query_audit_log`**：`model_version` (默认 `'base-27b'`)、`prompt_mode` (`FULL|COMPACT_LORA`)、`prompt_tokens`、`completion_tokens`、`annotation_status` (`UNREVIEWED|APPROVED|CORRECTED|IGNORED`)、`corrected_dsl_json`、`annotated_by`、`annotated_at`。
2. **新增 `ai_golden_dataset`**：`case_id` (UUID PK)、`domain_id`、`question`、`previous_dsl_json`、`expected_dsl_json`、`source_audit_id`、`tags TEXT[]`、`split` (`TRAIN|EVAL`)、`status` (`DRAFT|VERIFIED|ARCHIVED`)、`created_by`、`created_at`、`updated_at`。
3. **新增 `ai_eval_run` & `ai_eval_item`**：记录评测批次（`eval_id`、`run_name`、`model_version`、`prompt_mode`、`total_cases`、`dsl_equiv_count`、`sql_compile_pass_count`、`avg_latency_ms`、`avg_prompt_tokens`）及逐题明细（`dsl_exact_match`、`dsl_semantic_equiv`、`sql_compile_ok`、`diff_summary`）。
4. **新增 `ai_model_route`**：`route_id` (PK)、`display_name`、`adapter_model_name`、`prompt_mode` (`FULL|COMPACT_LORA`)、`traffic_weight` (0~100)、`domain_pinning TEXT[]`、`is_fallback`、`is_enabled`、`description`、`updated_at`。

### 2.2 内部接口扩展（`cokecatalog` ↔ `cokeai`）
* **`/internal/v1/meta/snapshot` & `/internal/v1/index/reload`**：新增 `model_routes` 列表。
* **`POST /internal/v1/semantic/parse-dsl`**：新增可选入参 `force_model_version`、`routing_key`；新增出参 `model_version`、`adapter_model_name`、`prompt_mode`、`prompt_tokens`、`completion_tokens`、`llm_latency_ms`。
* **`POST /internal/v1/prompt/preview`**：入参 `{question, previous_dsl, prompt_mode, top_k}`，返回 `{system_prompt, user_prompt, estimated_tokens}`，确保微调导出 JSONL 与线上推理 Prompt 字节级一致。

### 2.3 核心 ModelOps API（`cokecatalog` — 仅限 `ADMIN` 角色）
* `POST /api/v1/modelops/audit/{audit_id}/validate-dsl`：修正 DSL 干跑校验与编译预览。
* `POST /api/v1/modelops/audit/{audit_id}/annotate`：保存标注并可选沉淀至黄金集 / Few-Shot。
* `/api/v1/modelops/golden`：黄金标注集 CRUD + `GET /export-jsonl`（脱敏导出 `openai` / `sharegpt`）。
* `/api/v1/modelops/eval/run`、`GET /eval/runs`、`GET /eval/runs/{eval_id}`：离线回归评测与详情。
* `/api/v1/modelops/routes`：模型路由 CRUD（变更自动热同步 `cokeai`）。
* `GET /api/v1/modelops/ab-metrics`：分版本请求量、成功率、点赞率、P50/P95 延迟与 Token 节省率聚合。