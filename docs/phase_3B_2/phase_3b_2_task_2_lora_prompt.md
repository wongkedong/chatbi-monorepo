# Phase 3B-2 - Task 2：`cokeai` 多 LoRA 灰度分流器、`COMPACT_LORA` 精简 Prompt 与 Token 遥测

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `cokeai` 中抽离训推一致的双模式 Prompt 构造器（`FULL` 与 `COMPACT_LORA`），实现按业务域绑定与全局权重灰度的多 LoRA Adapter 确定性分流器，并在 `cokecatalog` 中打通路由热下发与审计遥测落库。

## 2. 具体开发内容
1. **双模式 Prompt 构造器（`ChatbiPlatform/cokeai/app/services/prompt_builder.py`）**：
   - `FULL` 模式：完整系统说明 + 业务域 `prompt_hints` + 召回字段池详述 + 动态 Top 3 Few-Shot。
   - `COMPACT_LORA` 模式：移除冗长教学与 Few-Shot，采用紧凑签名格式（`pool_id|名称|类型|枚举`），**较 `FULL` 模式压缩 45%～60% Prompt Token**，保持与动态 JSON Schema 对齐。
   - 在 `app/api/internal_routes.py` 暴露 `POST /internal/v1/prompt/preview`。
2. **多 LoRA 灰度分流器（`ChatbiPlatform/cokeai/app/services/model_router.py`，零 DB 直连）**：
   - 从 `reload` 快照缓存 `model_routes`。
   - 选路优先级：`force_model_version` > `domain_pinning`（命中主业务域）> 全局 `traffic_weight` 确定性分流（`sha256(routing_key) % total_weight`）> `is_fallback` 兜底版本。
3. **升级语义服务与遥测（`ChatbiPlatform/cokeai/app/services/llm_service.py`）**：
   - OpenAI/vLLM 模式：使用选中路由的 `adapter_model_name` 作为 OpenAI SDK `model` 参数，读取真实 `prompt_tokens`/`completion_tokens`；若 Adapter 超时或 404，自动无缝回退 `is_fallback` 基座重试一次。
   - Mock 模式：真实估算 `prompt_builder` 生成文本的 Token 数（直观体现 `COMPACT_LORA` 节省约 50% Token），并模拟 `lora-finance-v1` 的低延迟与高准确率特征。
   - 暴露 Prometheus 指标：`cokeai_llm_requests_total{model_version, prompt_mode, status}`、`cokeai_llm_tokens_total{model_version, prompt_mode, token_type}`、`cokeai_llm_latency_seconds{model_version, prompt_mode}`。
4. **路由管理与编排透传（`ChatbiPlatform/cokecatalog/`）**：
   - 新增 `app/services/model_routing_service.py` 并在 `modelops_routes.py` 暴露 `/api/v1/modelops/routes` CRUD（校验至少保留 1 个兜底路由，保存后自动热同步 `cokeai`）；在 `meta_service.py` 的 `/internal/v1/meta/snapshot` 中携带 `model_routes`。
   - 升级 `query_orchestrator.py`：透传 `routing_key` 与可选 `force_model_version`，将 `model_version`、`prompt_mode`、`prompt_tokens`、`completion_tokens` 落库 `query_audit_log` 并在 SSE `event: done` 中返回。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokeai/tests/test_phase3b_2_router.py ChatbiPlatform/cokecatalog/tests/test_phase3b_2_routing.py` 100% 通过：
1. 同一问题 `COMPACT_LORA` 模式的 `prompt_tokens` 较 `FULL` 减少 >= 40%。
2. `dom_limit` 绑定至 `lora-finance-v1`（全局权重为 0）时，限额题 100% 路由至 `lora-finance-v1`，产品题走 `base-27b`。
3. 50/50 全局权重下 100 个不同 `routing_key` 分流比例落在 35%～65%，相同 `routing_key` 100% 稳定命中同一版本。
4. `cokeai` 的 `/metrics` 包含 `cokeai_llm_tokens_total` 与 `cokeai_llm_latency_seconds`。