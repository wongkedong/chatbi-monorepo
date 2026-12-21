# Phase 6B - Task 1：ES 8.x 向量多版本索引与 Alias 留优底座（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_6B/phase6b_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中完成 Phase 6B 治理表迁移，基于 Phase 6A 的语义字段生成“富语义卡片”，利用现有 Elasticsearch 8.x 的 `dense_vector` 与 Index Alias 机制，实现多版本向量索引构建、原子零停机切换、最佳版本留存与安全回滚。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase6b.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`，创建总纲 2.1 节定义的 `rag_index_version`、`rag_eval_run` 与 `rag_eval_item`。
2. **模型定义（`ChatbiPlatform/cokecatalog/app/models/rag.py`）**：
   - 定义索引版本构建请求、版本详情、评测报告、三元组导出与召回调试 Pydantic 模型。
3. **多版本向量索引编排服务（`ChatbiPlatform/cokecatalog/app/services/rag_index_service.py`）**：
   - **富语义字段卡片构建（`build_semantic_cards`）**：
     - 读取全部活跃且非熔断的语义字段（含 `LOCAL_FIELD` 与 `SHARED_POOL`）、所属数据对象名、业务域名、`column_comment`、同义词、字段角色/单位及典型枚举值，拼装结构化 `card_text`（供 BM25 与向量双路编码）。
   - **ES 8.x 混合索引 Mapping**：
     - 新建独立物理索引 `coke_semantic_{version_id}`：包含 `pool_id`（keyword）、`domain_id`（keyword）、`object_ids`（keyword）、`pool_name` / `synonyms` / `card_text`（中文/标准分词）以及 `embedding`（`type: "dense_vector"`, `dims: embedding_dim`, `index: true`, `similarity: "cosine"`）。
   - **版本构建与原子切换**：
     - `build_new_version(embedding_model, bm25_weight, vector_weight, notes, admin_user)`：批量调用 `cokeai` `/internal/v1/rag/encode`（Task 2 未就绪时支持内部轻量确定性回退或 Mock 注入测试），写入 ES 物理索引并记录 `rag_index_version`（状态置为 `READY`）。
     - `activate_version(version_id)`：使用 ES `_aliases` 单次原子操作将 `coke_semantic_active` 从旧索引切换至新索引，并更新数据库 `is_active` 标记（零中断、可秒级回滚至任意历史 `READY` 版本）。
     - `mark_best_version(version_id)`：将指定版本标记为 `is_best=TRUE`（清除旧 `is_best`），保留历史最佳效果记录。
     - `delete_version(version_id)`：禁止删除 `is_active=TRUE` 的线上版本；删除历史废弃版本时同步清理对应 ES 物理索引。
4. **管理路由（`ChatbiPlatform/cokecatalog/app/api/rag_routes.py`）**：
   - 暴露 `/api/v1/rag/versions` 列表、`/build`、`/{version_id}/activate`、`/{version_id}/mark-best` 与 `DELETE /{version_id}`（全部强制 `require_roles(["ADMIN"])`），并挂载至 `app/main.py`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase6b_index_version.py` 100% 通过：
1. 连续构建 `v1`、`v2` 两个物理索引，验证 ES 中同时存在两个独立 `dense_vector` 索引且文档数与活跃健康语义字段一致。
2. 激活 `v1` 后再原子切换至 `v2`，验证 ES Alias `coke_semantic_active` 严格仅指向 `v2`，旧索引 `v1` 仍完好保留并可一键切回。
3. 尝试删除当前 `is_active` 版本返回 `400` 拦截；非管理员调用返回 `403`。