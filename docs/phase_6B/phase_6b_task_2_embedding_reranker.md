# Phase 6B - Task 2：轻量可微调 Embedding 与 Reranker 服务层（`cokeai`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokeai` 中构建支持 `local`（轻量 `BAAI/bge-small-zh-v1.5` 及微调后权重目录）、`openai_api` 与 `mock` 三模式切换的 Embedding 和 Reranker 服务，并暴露内部编码接口供 `cokecatalog` 建索引调用（严格保持 `cokeai` 零数据库直连）。

## 2. 具体开发内容
1. **配置扩展（`ChatbiPlatform/cokeai/app/config.py` & `.env.example`）**：
   - 新增环境变量：
     - `EMBEDDING_MODE=mock`（可选 `local | openai_api | mock`）
     - `EMBEDDING_MODEL_NAME=BAAI/bge-small-zh-v1.5`（`local` 模式下也支持填微调后的本地权重路径如 `/models/bge-small-finance-v2`）
     - `EMBEDDING_DIM=512`、`EMBEDDING_API_BASE`、`EMBEDDING_API_KEY`
     - `RERANKER_MODE=mock`（可选 `local | api | mock`）、`RERANKER_MODEL_NAME=BAAI/bge-reranker-base`
2. **轻量 Embedding 服务（`ChatbiPlatform/cokeai/app/services/embedding_service.py`）**：
   - `local` 模式：惰性加载 `sentence_transformers.SentenceTransformer(model_name)`（支持按 `model_name` 缓存多版本本地权重，开启 `normalize_embeddings=True` 保证余弦相似度精准）。
   - `openai_api` 模式：调用标准 `/v1/embeddings` 接口并做 L2 归一化。
   - `mock` 模式：基于字符 n-gram + 金融核心词根哈希投影生成确定性 512 维单位向量（同一语义/同义词具有高余弦相似度，确保无 GPU/无外网环境下三路混合检索与评测逻辑可真实区分优劣）。
   - 提供 `encode(texts: List[str], model_name: Optional[str] = None) -> Tuple[List[List[float]], int, str]`。
3. **轻量 Reranker 服务（`ChatbiPlatform/cokeai/app/services/reranker_service.py`）**：
   - `local` 模式：惰性加载 `CrossEncoder` 对 `(query, card_text)` 打分重排。
   - `api` 模式：调用外部 `/v1/rerank` 接口。
   - `mock` 模式：基于精确词覆盖率 + 同义词加权 + RRF 先验分计算确定性精排分。
4. **内部路由挂载（`ChatbiPlatform/cokeai/app/api/internal_routes.py`）**：
   - 新增 `POST /internal/v1/rag/encode`，接收文本列表与可选 `model_name`，返回归一化向量列表、维度与实际模型名。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase6b_embedding_rerank.py` 100% 通过：
1. `mock` 模式下 `encode` 返回严格 512 维单位向量（L2 范数误差 `< 1e-5`），且“抗跌/最大回撤”等相近文本的余弦相似度显著高于无关文本。
2. `POST /internal/v1/rag/encode` 接口响应格式严格符合契约；`reranker_service.rerank` 正确按相关度降序截断 Top K。
3. 确认 `ChatbiPlatform/cokeai/requirements.txt` 依然零数据库/零 Redis 驱动依赖。