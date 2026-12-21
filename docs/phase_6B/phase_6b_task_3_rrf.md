# Phase 6B - Task 3：三路混合检索 + RRF 融合 + 关系网图拓扑补全（`cokeai` + `cokecatalog`）

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
将 `cokeai` 的召回引擎全面升级为“BM25 词法 + ES 8.x `dense_vector` KNN + 实体值反查”三路混合检索 + RRF 融合 + Reranker 精排，并结合 Phase 5B 的对象 JOIN 关系网图实现自动拓扑结构补全。

## 2. 具体开发内容
1. **快照携带对象关系图（`ChatbiPlatform/cokecatalog/app/services/meta_service.py`）**：
   - 确认 `/internal/v1/meta/snapshot` 与 `/internal/v1/index/reload` 下发全部活跃 `meta_object_relation`（含 `source_object_id`、`target_object_id`、`join_keys`、`cardinality`、`relation_label`、`time_align_mode`）及各对象的主键/时间列/RLS 列元信息，供 `cokeai` 内存构图。
2. **关系网图拓扑补全器（`ChatbiPlatform/cokeai/app/services/graph_completion.py`）**：
   - 基于快照下发的 `meta_object_relation` 构建内存无向/有向加权图（`PREFERRED` 边权重更低）。
   - 输入精排命中的 Top K 语义字段及其所属数据对象集合：
     - 若命中字段分布在多个同源数据对象上，计算它们之间的最小连通路径，**自动补齐路径上的桥接关联键字段、公共时间水位列与主键字段**。
     - 自动提取连通路径上每条边的 `relation_label` 与 `cardinality`，拼装为简明结构化关系提示注入后续 `prompt_builder.py`。
     - 严格跳过任何已熔断（`BROKEN`）的对象与字段池。
3. **三路混合召回重构（`ChatbiPlatform/cokeai/app/services/recall_service.py`）**：
   - 面向 ES 活跃别名 `coke_semantic_active`（支持调试时通过 `es_index_name` 指定任意历史版本）并发执行三路检索：
     1. **路 1（BM25 词法）**：匹配 `pool_name^3`、`synonyms^2.5`、`card_text`。
     2. **路 2（Dense Vector KNN）**：用 `embedding_service.encode([question])` 发起 ES 8.x `knn` 向量检索。
     3. **路 3（实体值反查 Value-to-Column）**：调用现有 ES 实体索引，若问句命中具体产品名/证券名/枚举值，反查归属语义字段并给予高权提分。
   - **RRF 倒数排名融合**：按 `score = w_bm25/(k + r_bm25) + w_vec/(k + r_vec) + w_val/(k + r_val)` 融合取 Top 40，再送入 `reranker_service` 精排截断至 Top 12～15，最后经 `graph_completion` 补齐拓扑必需列。
   - 保留完整分路诊断信息，挂载 `POST /internal/v1/rag/debug-recall` 供管理端调试与离线评测消费。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokeai/tests/test_phase6b_hybrid_rag.py` 100% 通过：
1. 口语化问句（如“哪只产品最抗跌”）通过向量路 + RRF 精准召回 `最大回撤` / `波动率` 语义字段。
2. 包含实体值的问句（如“稳健双债的持仓”）通过值反查路为 `产品名称` 提权命中。
3. 跨表问句命中两个对象时，`graph_completion` 自动补齐未在问句中明说的 `prod_code` 关联键与 `trade_date` 时间列，且不引入已熔断对象。