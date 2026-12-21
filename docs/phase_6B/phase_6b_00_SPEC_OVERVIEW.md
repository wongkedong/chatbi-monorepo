# Phase 6B 总纲与全局契约：轻量可微调混合 RAG、多版本索引留优与拓扑补全

> **使用方式**：将本文件放于 `docs/phase_6B/` 作为全局上下文，按顺序依次配合 `phase6b_01_TASK1` ~ `phase6b_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：在 Phase 6A 语义字段底座上，构建工业级**三路混合召回（BM25 词法 + 稠密向量 + 实体值反查）+ RRF 融合 + Reranker 精排 + 关系网图拓扑补全**管线；引入轻量可微调向量模型（默认 `BAAI/bge-small-zh-v1.5`）与 ES 8.x `dense_vector` + Index Alias 多版本索引管理，实现“离线 Recall@K 评测 → 留存历史最佳版本 → 零停机切换上线”闭环。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有开发必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 内增量演进，微调脚本放于 `infra/finetune/embedding/`，**严禁新建 `services/` 或 `apps/` 目录**；`cokesandbox` 保持原隔离状态不动。
3. **Phase 6B 架构与安全铁律（严禁违背）**：
   - **服务边界红线不变**：`cokeai` 依然**零业务数据库、零 Redis 直连**。ES 多版本物理索引创建、文档写入与 Alias 原子切换由 `cokecatalog` 编排；`cokeai` 负责提供向量编码接口 `/internal/v1/rag/encode` 及面向 ES 活跃别名 `coke_semantic_active` 的只读混合检索。
   - **三轨运行保障**：Embedding 与 Reranker 必须支持 `local`（本地轻量模型如 `BAAI/bge-small-zh-v1.5`）、`openai_api`（外部兼容接口）与 `mock`（离线确定性向量/打分）三模式切换，确保无 GPU/无外网 CI 环境 100% 可测。
   - **微调语料脱敏红线**：导出向量模型对比学习三元组 JSONL 前，必须清洗问句中的手机号、身份证号、邮箱等 PII 信息，严禁明文敏感数据进入训练语料。
   - **严格 RBAC 权限**：全部 `/api/v1/rag/*` 管理接口强制要求 `ADMIN` 角色，非管理员返回 `403 Forbidden`。
   - **向后零退化**：Phase 1.5 ～ Phase 6A 的核心功能与 E2E 测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── infra\
│   └── finetune\
│       └── embedding\                             # 【Task 4】轻量向量模型微调模板
│           ├── train_bge_small.py                 # sentence-transformers MultipleNegativesRankingLoss 微调脚本
│           └── README_EMBEDDING_FINETUNE.md       # 三元组导出 → CPU/单卡微调 → 构建新版索引 → 留优上线 SOP
├── ChatbiPlatform\
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── db\migrations\phase6b.sql          # 新增 rag_index_version、rag_eval_run、rag_eval_item 表
│   │       ├── models\rag.py                      # 【新增】索引版本、评测报告、三元组导出、召回调试 Pydantic 模型
│   │       ├── services\
│   │       │   ├── rag_index_service.py           # 【Task 1】富语义卡片生成、ES 8.x dense_vector 多版本构建与 Alias 切换
│   │       │   ├── rag_eval_service.py            # 【Task 4】Recall@5/10、MRR、NDCG@10 离线评测、留优标记与三元组挖掘
│   │       │   └── meta_service.py                # 快照下发补充对象 JOIN 关系图与当前活跃 ES 别名配置
│   │       └── api\
│   │           └── rag_routes.py                  # 【新增】/api/v1/rag/* 索引版本、评测、导出与在线调试路由（ADMIN）
│   ├── cokeai\
│   │   └── app\
│   │       ├── services\
│   │       │   ├── embedding_service.py           # 【Task 2】三轨 Embedding 服务（local bge-small / openai_api / mock）
│   │       │   ├── reranker_service.py            # 【Task 2】三轨 Reranker 服务（local cross-encoder / api / mock）
│   │       │   ├── graph_completion.py            # 【Task 3】基于 Phase 5B 关系网图的最小连通子图拓扑补全
│   │       │   └── recall_service.py              # 【Task 3】重构为三路混合检索（BM25+KNN+值反查）+ RRF + Rerank + 图补全
│   │       └── api\
│   │           └── internal_routes.py             # 新增 /internal/v1/rag/encode 与 /internal/v1/rag/debug-recall
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts}
│           ├── components\
│           │   └── RecallDebugSandbox.vue         # 【Task 5】在线召回调试沙盒（可视化各路得分与图补全路径）
│           └── views\
│               └── RagOpsView.vue                 # 【Task 5】管理员专属「RAG 索引版本与召回评测中心」
└── tests\e2e\
    └── test_phase6b_e2e.py                        # 【Task 5】Phase 6B 10 项全栈黑盒验收测试
```

---

## 2. 核心数据模型与接口契约（开发前锁定）

### 2.1 新增治理表（`chatbi_meta` — `phase6b.sql`）

1. **向量索引版本表 `rag_index_version`**：
   - `version_id VARCHAR(64) PK`（如 `v1_20261220_1900`）
   - `es_index_name VARCHAR(128) UNIQUE NOT NULL`（如 `coke_semantic_v1_20261220_1900`）
   - `embedding_model VARCHAR(256) NOT NULL`（如 `BAAI/bge-small-zh-v1.5` 或微调后本地权重路径）
   - `embedding_dim INT NOT NULL DEFAULT 512`
   - `bm25_weight FLOAT DEFAULT 0.4`、`vector_weight FLOAT DEFAULT 0.6`、`rrf_k INT DEFAULT 60`
   - `doc_count INT DEFAULT 0`
   - `status VARCHAR(24) DEFAULT 'BUILDING'`（`BUILDING` | `READY` | `FAILED` | `ARCHIVED`）
   - `is_active BOOLEAN DEFAULT FALSE`（当前 `coke_semantic_active` Alias 指向的线上版本）
   - `is_best BOOLEAN DEFAULT FALSE`（历史离线评测综合得分最高的最佳留存版本）
   - `metrics_json JSONB DEFAULT '{}'`（最近一次评测的 `recall_at_5`、`recall_at_10`、`mrr`、`ndcg_at_10`）
   - `notes TEXT`、`created_by VARCHAR(64)`、`created_at TIMESTAMP DEFAULT NOW()`
2. **召回离线评测表 `rag_eval_run` & `rag_eval_item`**：
   - `rag_eval_run`：`eval_id UUID PK`、`version_id VARCHAR(64) REFERENCES rag_index_version(version_id)`、`dataset_tag VARCHAR(64)`（默认 `ALL` 或 `phase4_110k`）、`total_queries INT`、`recall_at_5 FLOAT`、`recall_at_10 FLOAT`、`mrr FLOAT`、`ndcg_at_10 FLOAT`、`avg_latency_ms FLOAT`、`triggered_by VARCHAR(64)`、`created_at TIMESTAMP`
   - `rag_eval_item`：`item_id BIGSERIAL PK`、`eval_id UUID`、`case_id UUID`、`question TEXT`、`expected_pool_ids TEXT[]`、`recalled_pool_ids TEXT[]`、`hit_at_5 BOOLEAN`、`hit_at_10 BOOLEAN`、`reciprocal_rank FLOAT`、`channel_breakdown_json JSONB`

### 2.2 内部与管理 API 契约

* **内部接口（`cokeai`）**：
  - `POST /internal/v1/rag/encode`：入参 `{"texts": [...], "model_name?": "..."}` → 出参 `{"vectors": [[...]], "dim": 512, "model_name": "..."}`。
  - `POST /internal/v1/rag/debug-recall`：入参 `{"question": "...", "es_index_name?": "...", "top_k": 15}` → 出参包含 `bm25_hits`、`vector_hits`、`value_hits`、`rrf_fused`、`reranked`、`graph_completed`（自动补齐的关联键/水位列/RLS 列）与最终推荐列表。
* **管理接口（`cokecatalog` — 仅限 `ADMIN` 角色）**：
  - `GET /api/v1/rag/versions`、`POST /api/v1/rag/versions/build`（构建新版本索引）、`POST /api/v1/rag/versions/{version_id}/activate`（原子切 ES Alias）、`POST /api/v1/rag/versions/{version_id}/mark-best`、`DELETE /api/v1/rag/versions/{version_id}`（禁止删除当前 `is_active` 版本）。
  - `POST /api/v1/rag/eval/run`、`GET /api/v1/rag/eval/runs`、`GET /api/v1/rag/eval/runs/{eval_id}`。
  - `GET /api/v1/rag/export-triplets`（导出脱敏对比学习三元组 JSONL）。
  - `POST /api/v1/rag/debug-recall`（代理转发至 `cokeai` 供前端沙盒调试）。