# Phase 6B - Task 4：微调三元组挖掘、轻量微调模板与 Recall@K 离线评测（`cokecatalog` + `infra/finetune/`）

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
构建针对指定索引版本的 Recall@5 / Recall@10 / MRR / NDCG@10 离线评测与最佳版本自动/手动留优能力，实现从黄金集与审计日志自动挖掘 PII 脱敏对比学习三元组，并提供开箱即用的 `BAAI/bge-small-zh-v1.5` 轻量微调脚本。

## 2. 具体开发内容
1. **RAG 离线评测与三元组挖掘服务（`ChatbiPlatform/cokecatalog/app/services/rag_eval_service.py`）**：
   - **离线召回评测（`run_rag_evaluation(version_id, dataset_tag, admin_user)`）**：
     - 拉取 `ai_golden_dataset`（支持按 `tag` 过滤，如 `phase4_110k` 或 `ALL`），从每条 `expected_dsl_json` 自动提取标准答案集合 `expected_pool_ids`（涵盖 `select`、`filters`、`order_by`、`comparisons`、`window_rank`、`rolling`）。
     - 逐题调用 `cokeai` `/internal/v1/rag/debug-recall`（指定该版本的 `es_index_name`），计算并汇总 **Recall@5、Recall@10、MRR、NDCG@10** 与平均召回耗时，写入 `rag_eval_run` 与 `rag_eval_item`，并更新 `rag_index_version.metrics_json`。
     - 若本次评测的综合指标（优先 `recall_at_10`，其次 `mrr`）超过历史所有版本，支持按参数 `auto_mark_best=True` 自动标记为 `is_best=TRUE`。
   - **对比学习三元组挖掘与脱敏导出（`export_embedding_triplets`）**：
     - 遍历 `VERIFIED` 黄金集与已校正审计日志：以问句为 `query`（复用 PII 清洗器脱敏手机号/身份证/邮箱），以 `expected_pool_ids` 对应的富语义卡片为 `positives`，以召回排序靠前但不在 `expected_pool_ids` 中的误召回字段为 `hard_negatives`（难负样本），流式导出 `.jsonl` 文件。
2. **补全管理路由（`ChatbiPlatform/cokecatalog/app/api/rag_routes.py`）**：
   - 暴露 `POST /api/v1/rag/eval/run`、`GET /api/v1/rag/eval/runs`、`GET /api/v1/rag/eval/runs/{eval_id}`、`GET /api/v1/rag/export-triplets` 与 `POST /api/v1/rag/debug-recall`（均强制 `ADMIN` 权限）。
3. **编写轻量向量模型微调模板（`infra/finetune/embedding/`）**：
   - `train_bge_small.py`：基于 `sentence-transformers` 的 `MultipleNegativesRankingLoss` 读取平台导出的三元组 JSONL，支持 CPU 或单卡在数分钟内完成 `BAAI/bge-small-zh-v1.5` 微调并保存权重目录。
   - `README_EMBEDDING_FINETUNE.md`：完整记录“导出三元组 → 运行微调 → 在后台填入微调权重路径构建新版索引 → 跑 Recall@K 评测 → 一键设为最佳并切线上 Alias”的操作指南。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase6b_eval_triplets.py` 100% 通过：
1. 针对两个不同权重的索引版本（如纯 BM25 `vector_weight=0` vs 混合检索 `bm25=0.4, vector=0.6`）分别运行离线评测，准确产出 `Recall@5/10`、`MRR`、`NDCG@10` 并落库。
2. 导出的对比学习三元组 JSONL 逐行结构合法（含 `query`、`positive`、`hard_negatives`），且绝不含明文手机号、身份证号或邮箱。