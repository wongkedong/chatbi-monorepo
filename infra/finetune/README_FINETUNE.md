# ChatBI Phase 3B-2 27B LoRA 微调与多 Adapter 灰度 SOP

本目录沉淀 27B/32B LoRA 领域微调与 vLLM 多 Adapter 部署模板，完整数据飞轮为：

```text
线上 Bad Case 审计 → 在线校正/标注 → 黄金集（TRAIN/EVAL）→ 脱敏 JSONL 导出
→ LoRA SFT 训练 → vLLM 多 Adapter 挂载 → 离线回归评测 → 灰度路由放量 → AB 指标观测与回滚
```

## 1. 导出脱敏微调语料（OpenAI ChatML JSONL）

先在 cokeweb 的“审计日志 → 在线校正”中修正 Bad Case 并沉淀至黄金集，或直接在“标注与模型提效 → 黄金标注集”维护 `VERIFIED` 用例。

```bash
# 登录获取管理员 Token
TOKEN=$(curl -s -X POST http://localhost:8080/api/v1/auth/sso/mock-login \
  -H "Content-Type: application/json" -d '{"user_id":"admin"}' | jq -r .access_token)

# 导出 TRAIN 切分、COMPACT_LORA 精简 Prompt、OpenAI messages JSONL
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8080/api/v1/modelops/golden/export-jsonl?split=TRAIN&fmt=openai&prompt_mode=COMPACT_LORA" \
  -o /tmp/chatbi_golden_train.jsonl

# 如需 ShareGPT 格式（conversations）：
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8080/api/v1/modelops/golden/export-jsonl?split=TRAIN&fmt=sharegpt&prompt_mode=COMPACT_LORA" \
  -o /tmp/chatbi_golden_train_sharegpt.jsonl
```

要点：
- 导出前自动清洗手机号（`[PHONE_REDACTED]`）、身份证号（`[ID_REDACTED]`）与邮箱（`[EMAIL_REDACTED]`），问句与 DSL 字面量均会脱敏；
- `system_prompt` / `user_prompt` 由 `cokeai /internal/v1/prompt/preview` 生成，与线上推理 Prompt 保持一致；
- `COMPACT_LORA` 与 `FULL` 可分别导出，用于训练与推理同构。

## 2. LoRA SFT 训练（LLaMA-Factory）

```bash
pip install "llamafactory[torch,deepspeed]"   # 或使用官方镜像
mkdir -p data/chatbi_golden_train
cp /tmp/chatbi_golden_train.jsonl data/chatbi_golden_train/openai_train.jsonl
# 按实际基座权重路径修改 model_name_or_path
llamafactory-cli train infra/finetune/llamafactory_lora_27b.yaml
```

模板默认参数：`lora_rank: 16`、`lora_alpha: 32`、`bf16: true`、`cutoff_len: 4096`。训练产物在 `saves/chatbi-lora-27b`。

## 3. vLLM 多 Adapter 挂载

参考 `vllm_multi_lora.env.example`：

```bash
vllm serve /models/Qwen3-27B-Instruct \
  --served-model-name base-27b \
  --enable-lora \
  --max-lora-rank 32 \
  --lora-modules base-27b=/models/Qwen3-27B-Instruct \
                 lora-finance-v1=/models/lora-finance-v1
```

将 `LLM_MODE=openai`、`LLM_BASE_URL=http://gpu-vllm:8000/v1`、`LLM_API_KEY=EMPTY` 注入 `cokeai`（严禁注入任何数据库/Redis 连接串），`cokecatalog` 通过 `/internal/v1/meta/snapshot` 将 `ai_model_route` 热同步给 `cokeai`。

## 4. 离线回归评测（EVAL 黄金集）

```bash
# 基座版本批次
curl -X POST http://localhost:8080/api/v1/modelops/eval/run \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"run_name":"eval-base","model_version":"base-27b","split":"EVAL"}'

# Adapter 版本批次（自动识别 COMPACT_LORA）
curl -X POST http://localhost:8080/api/v1/modelops/eval/run \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"run_name":"eval-lora","model_version":"lora-finance-v1","split":"EVAL"}'

# 查看批次与逐题 Diff
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/v1/modelops/eval/runs
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/v1/modelops/eval/runs/<eval_id>
```

在 cokeweb “标注与模型提效 → 离线回归评测与对比”勾选两个批次可查看语义等价率、SQL 编译通过率、平均延迟与平均 Prompt Token 柱状图对比。

## 5. 灰度放量与一键回滚

```bash
# 业务域定向切流：dom_limit 绑定到 lora-finance-v1（全局权重仍为 0）
curl -X PUT http://localhost:8080/api/v1/modelops/routes/lora-finance-v1 \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"traffic_weight":0,"domain_pinning":["dom_limit"]}'

# 全局灰度 50/50（保存后立即热同步 cokeai，无需重启）
curl -X PUT http://localhost:8080/api/v1/modelops/routes/base-27b \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"traffic_weight":50,"domain_pinning":[]}'
curl -X PUT http://localhost:8080/api/v1/modelops/routes/lora-finance-v1 \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"traffic_weight":50,"domain_pinning":[]}'

# 线上 AB 指标观测（请求量 / 成功率 / 点赞率 / P50 / P95 / Token 节省率）
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8080/api/v1/modelops/ab-metrics?days=7"

# 一键回滚：lora 权重归 0，流量瞬间回切 base-27b 兜底
curl -X PUT http://localhost:8080/api/v1/modelops/routes/lora-finance-v1 \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"traffic_weight":0,"domain_pinning":[]}'
curl -X PUT http://localhost:8080/api/v1/modelops/routes/base-27b \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"traffic_weight":100,"domain_pinning":[]}'
```

## 6. 安全底线

- 启用 LoRA 与 `COMPACT_LORA` 精简 Prompt 只影响语义解析准确率与 Token/延迟，绝不跳过动态 JSON Schema 校验、熔断池拦截、RLS 行级注入与脱敏前置；
- `cokeai` 始终零数据库/零 Redis 直连，路由与 Adapter 配置只能由 `cokecatalog` 通过内部快照同步；
- 全部 `/api/v1/modelops/*` 接口仅 `ADMIN` 可访问，非管理员返回 `403`。
