# Phase 3B-2 - Task 5：27B LoRA 微调部署模板与 Phase 3B-2 全栈黑盒 E2E 验收

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行全量 E2E 验收并输出报告。

---

## 1. 开发目标
沉淀面向生产 GPU 环境的 27B LoRA 训练与 vLLM 多 Adapter 部署模板，补充模型告警规则，并通过 10 项全栈黑盒 E2E 验收验证 Phase 3B-2 完整数据飞轮与安全边界。

## 2. 具体开发内容
1. **编写 27B LoRA 微调与部署模板（`infra/finetune/`）**：
   - `llamafactory_lora_27b.yaml`：适配 27B/32B 的 LoRA SFT 配置（`lora_rank: 16`, `lora_alpha: 32`, `bf16: true`, `cutoff_len: 4096`，直接消费本平台导出的 OpenAI JSONL）。
   - `vllm_multi_lora.env.example`：演示 vLLM `--enable-lora --max-lora-rank 32 --lora-modules ...` 与 `cokeai` 的 `OPENAI_BASE_URL` 对接。
   - `README_FINETUNE.md`：从 JSONL 导出 → 训练 → 挂载 Adapter → `EVAL` 回归验收 → 灰度放量 SOP。
2. **补充告警规则（`infra/prometheus/alert_rules.yml`）**：新增 `CokeAIHighLatency` 与 `CokeAIAdapterErrorRate` 规则示例。
3. **编写全栈黑盒验收测试（`tests/e2e/test_phase3b_2_e2e.py`，针对 `http://localhost:8080`）**：
   - **场景 1（RBAC 守卫）**：`mgr_a` 访问 `/api/v1/modelops/*` 返回 `403`；`admin` 正常访问。
   - **场景 2（Bad Case 在线校验与沉淀）**：制造一条问数审计并点踩 → `/validate-dsl` 验证非法被拒、合法返回 SQL → `/annotate` 一键沉淀进黄金集与 Few-Shot。
   - **场景 3（脱敏 JSONL 导出与训推一致）**：写入含明文手机号 `13900001234` 的 `TRAIN` 样本 → 导出 `openai` 格式 `COMPACT_LORA` JSONL → 断言合法 JSON、无明文手机号且 `system` 长度显著短于 `FULL`。
   - **场景 4（离线双版本回归评测）**：分别对 `base-27b` 和 `lora-finance-v1` 运行 `/eval/run` → 验证两批次完成且 `lora-finance-v1` 的 `avg_prompt_tokens` 下降 >= 40%。
   - **场景 5（业务域定向切流 — 零重启热生效）**：将 `dom_limit` 绑定 `lora-finance-v1`（全局权重为 0）→ 不重启容器分别问限额题与产品题 → 断言限额题命中 `lora-finance-v1`，产品题命中 `base-27b`。
   - **场景 6（全局 50/50 灰度与一键回滚）**：调权重为 50/50 发起 20 次不同 `session_id` 问数验证双版本均有命中；调回 0 后流量瞬间回切基座。
   - **场景 7（线上 AB 指标聚合）**：调用 `/api/v1/modelops/ab-metrics` 验证双版本请求数、P95 延迟与 Token 节省率。
   - **场景 8（LoRA 模式下安全红线不降级）**：命中 `lora-finance-v1`（`COMPACT_LORA`）时，`mgr_a` 的 RLS 隔离、脱敏前置与熔断池拦截依然 100% 生效。
   - **场景 9（Prometheus 分版本指标）**：验证 `cokeai` `/metrics` 暴露 `cokeai_llm_tokens_total` 与 `cokeai_llm_latency_seconds`。
   - **场景 10（隔离边界与回归复核）**：复核 `cokeai` 与 `cokesandbox` 依然零数据库/零 Redis 直连。
4. **更新根目录 `README.md`**：补充 Phase 3B-2 数据飞轮、LoRA 微调指引与 E2E 验收命令。

## 3. 验收标准（DoD）
全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase3b_2_e2e.py tests/e2e/test_phase3b_1_e2e.py -v`，**100% 通过，零 Failure**。