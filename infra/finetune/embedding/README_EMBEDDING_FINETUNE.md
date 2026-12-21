# BGE-Small 轻量向量模型微调 SOP

本目录提供 `BAAI/bge-small-zh-v1.5` 的轻量对比学习微调模板：从平台导出**已脱敏**三元组 JSONL，按需在 CPU 或单卡 GPU 上微调，再将微调权重目录填入平台构建新版 ES 向量索引，经过离线 Recall@K 评测留优后原子切换线上 Alias。

## 1. 前置条件

- 平台 `cokeai` 支持 `EMBEDDING_MODE=local`，并已安装 `sentence-transformers` 与 PyTorch；
- 已完成至少一个可用索引版本，且后台 `cokeai` 可访问当前索引；
- 准备一个可写的模型输出目录，例如 `./models/bge-small-finance-v2`。

## 2. 导出 PII 脱敏三元组 JSONL

使用管理员 JWT 调用导出接口（导出前会清洗问句中的手机号、身份证号与邮箱；微调语料严禁包含明文 PII）：

```bash
curl -N \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/export-triplets?version_id=<可选版本ID>&dataset_tag=ALL&max_cases=5000" \
  -o triplets.jsonl
```

每行结构示例：

```json
{"query":"哪只产品最抗跌","positive":"字段名称：最大回撤 ...","hard_negatives":["字段名称：产品类型 ...","字段名称：单位净值 ..."],"positive_pool_ids":["pool_max_drawdown"],"negative_pool_ids":["pool_prod_type","pool_nav"]}
```

确认敏感信息已替换为 `[PHONE_REDACTED]` / `[ID_REDACTED]` / `[EMAIL_REDACTED]`：

```bash
grep -E "1[3-9][0-9]{9}|[0-9]{17}[0-9Xx]|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}" triplets.jsonl && echo "发现明文 PII" || echo "脱敏检查通过"
```

> 若 `version_id` 留空，平台优先使用当前活跃版本，其次历史最佳版本，否则最近一个 READY 版本。

## 3. 安装依赖与运行微调

```bash
pip install "sentence-transformers>=2.7" torch
```

CPU 微调（例如 500 条三元组、2 epoch，通常数分钟内完成）：

```bash
python infra/finetune/embedding/train_bge_small.py \
  --train-file ./triplets.jsonl \
  --base-model BAAI/bge-small-zh-v1.5 \
  --output-dir ./models/bge-small-finance-v2 \
  --epochs 2 \
  --batch-size 16 \
  --learning-rate 2e-5 \
  --device cpu
```

单卡 GPU 微调（自动选择 cuda，显存不足时降低 `--batch-size`）：

```bash
python infra/finetune/embedding/train_bge_small.py \
  --train-file ./triplets.jsonl \
  --base-model BAAI/bge-small-zh-v1.5 \
  --output-dir ./models/bge-small-finance-v2 \
  --epochs 2 \
  --batch-size 32 \
  --learning-rate 2e-5 \
  --device cuda
```

可用参数：`--max-seq-length`、`--warmup-steps`、`--max-hard-negatives`、`--seed`。脚本使用 `MultipleNegativesRankingLoss`，将 `query` 与 `positive` 配对，并把 `hard_negatives` 作为难负样本参与训练。

## 4. 切换 `cokeai` 到本地微调权重

在 `.env` 中配置（容器部署时将 `./models` 挂载到容器内，例如 `/models`）：

```dotenv
EMBEDDING_MODE=local
EMBEDDING_MODEL_NAME=/models/bge-small-finance-v2
EMBEDDING_DIM=512
```

重启 `cokeai` 后确认加载成功：

```bash
curl -s -X POST http://localhost:8000/internal/v1/rag/encode \
  -H "Content-Type: application/json" \
  -H "X-Internal-Token: ${INTERNAL_TOKEN}" \
  -d '{"texts":["最大回撤"],"model_name":"/models/bge-small-finance-v2"}'
```

> 若通过宿主机直连 `cokeai(8001)`，将地址替换为 `http://localhost:8001`。

### 方式 B：宿主机 OpenAI 兼容本地网关（推荐当前 Windows 开发环境）

若 `cokeai` 运行在 Docker 容器中，而 `sentence-transformers` 已安装于宿主机虚拟环境（例如 `F:\ai\st-env`），可启动仓库自带的 OpenAI 兼容网关，避免在容器内重复安装 PyTorch：

```powershell
# 启动本地 Embedding 网关（加载 F:\models\bge-small-finance-v2，监听 0.0.0.0:8100）
F:\ai\st-env\Scripts\python.exe infra/finetune/embedding/serve_embedding_api.py `
  --model-dir F:\models\bge-small-finance-v2 --host 0.0.0.0 --port 8100

# 验证网关
curl http://127.0.0.1:8100/health
```

`docker-compose.yml` 中 `cokeai` 默认已配置为：

```dotenv
EMBEDDING_MODE=openai_api
EMBEDDING_MODEL_NAME=/models/bge-small-finance-v2
EMBEDDING_DIM=512
EMBEDDING_API_BASE=http://host.docker.internal:8100/v1
RERANKER_MODE=mock
```

重启 `cokeai` 使配置生效：

```bash
docker compose up -d --force-recreate cokeai
```

`redeploy.py` 已集成网关生命周期管理：`python redeploy.py gateway` 可单独重启网关；当目标服务包含 `cokeai` 时，`redeploy / start / restart` 会自动重启或确保网关在线并等待健康检查，`stop` 会同步停止本地网关。网关 PID 与日志位于 `logs/embedding_gateway.pid`、`logs/embedding_gateway.log`。

> 如需在当前宿主机直接以 `local` 模式运行 `cokeai`（非容器），可将 `EMBEDDING_MODE` 改为 `local`、`EMBEDDING_MODEL_NAME` 改为 `F:\models\bge-small-finance-v2`。

## 5. 构建新版向量索引

管理员调用构建接口，将 `embedding_model` 填为微调权重路径（需与 `EMBEDDING_MODEL_NAME` 一致）：

```bash
curl -s -X POST http://localhost:8000/api/v1/rag/versions/build \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "embedding_model": "/models/bge-small-finance-v2",
    "bm25_weight": 0.4,
    "vector_weight": 0.6,
    "rrf_k": 60,
    "notes": "bge-small-finance-v2 微调版"
  }'
```

返回中的 `version_id` 与 `es_index_name` 将用于后续评测；新版本初始不切换线上 Alias。

## 6. 运行 Recall@K 离线评测

```bash
curl -s -X POST http://localhost:8000/api/v1/rag/eval/run \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "version_id": "<新版本 version_id>",
    "dataset_tag": "ALL",
    "auto_mark_best": false
  }'
```

响应及 `GET /api/v1/rag/eval/runs/{eval_id}` 包含：

- `recall_at_5`、`recall_at_10`：平均标准答案字段召回率；
- `mrr`：首个命中标准答案字段的倒数排名均值；
- `ndcg_at_10`：二值相关性 NDCG@10；
- `avg_latency_ms` 与逐题 `items[].channel_breakdown_json`（BM25 / Vector / Value 分路诊断）。

评测指标会自动回写至 `rag_index_version.metrics_json`。设置 `auto_mark_best=true` 时，若本次综合指标（优先 `recall_at_10`，其次 `mrr`）严格超过历史所有版本，将自动标记 `is_best=TRUE`。

查看历史评测：

```bash
curl -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/eval/runs?version_id=<version_id>&page=1&page_size=20"
```

## 7. 留优与零停机上线

对比评测结果后，用最佳版本覆盖历史 `is_best` 标记：

```bash
curl -s -X POST \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/versions/<最佳 version_id>/mark-best"
```

原子切换 `coke_semantic_active` Alias 至新版本（零中断，旧物理索引保留）：

```bash
curl -s -X POST \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/versions/<最佳 version_id>/activate"
```

验证与回滚：

```bash
# 查看版本列表与 is_active / is_best
curl -s -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/versions"

# 如需回滚，重新激活任一历史 READY 版本
curl -s -X POST \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/versions/<旧 version_id>/activate"
```

> 当前 `is_active=TRUE` 的线上版本禁止删除（接口返回 `400` 拦截）；确认回滚完成后，可安全删除历史废弃版本，平台会同步清理对应 ES 物理索引：

```bash
curl -s -X DELETE \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://localhost:8000/api/v1/rag/versions/<废弃 version_id>"
```

## 8. 排查建议

- 训练前先确认导出文件无明文 PII 且 `hard_negatives` 为非空数组；
- 若 `local` 模式编码失败，检查 `sentence-transformers` 是否安装、权重目录是否已挂载到 `cokeai` 容器；
- 新版本构建失败时查看 `rag_index_version.status`（`FAILED`）与 `cokeai` 编码接口返回；
- 评测无变化时检查 `cokeai` 日志是否加载了正确的 `EMBEDDING_MODEL_NAME`，以及评测是否选用了正确的 `version_id`。
