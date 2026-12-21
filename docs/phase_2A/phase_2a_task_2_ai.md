# Phase 2A - Task 2：`ai-service` 升级（业务域加权召回、动态 Few-Shot、ES 实体值对齐）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
让 `ai-service` 彻底摆脱硬编码业务 Prompt，实现“配置下发即生效”的多域加权召回与动态 Few-Shot 注入，并基于 Elasticsearch 建立高基数实体值对齐与消歧能力。

## 2. 具体开发内容
1. **依赖更新（`services/ai-service/requirements.txt`）**：增加异步 `elasticsearch` 客户端（严禁引入任何 PostgreSQL 驱动）。
2. **新增实体值对齐服务（`app/services/entity_service.py`）**：
   - 接收快照中的 `entities`，在 ES 自动建索引（支持中文子串模糊匹配与编码精确匹配）并批量写入。
   - 实现 `ground_entity(entity_index_key, raw_value, top_k)`，严格按总纲 3.1 节阈值规则返回 `EXACT_MATCH` / `AMBIGUOUS` / `NOT_FOUND` 及打分候选列表。
3. **升级召回服务（`app/services/recall_service.py`）**：
   - **业务域加权召回**：先匹配 `domains` 识别 Top 1~2 相关 `domain_id`，再对命中业务域内的字段池施加 1.5x 加权，防多实体同名字段串台。
   - **动态 Few-Shot 检索**：按问句相似度优先从命中业务域的 `few_shots` 中检索 Top 3 样例。
4. **升级语义服务（`app/services/llm_service.py`）**：
   - 删除代码中所有硬编码的静态业务 Few-Shot 与固定产品黑话；改为每次请求动态拼接 `命中业务域的 prompt_hints` + `召回字段池（含公式说明与枚举）` + `动态 Top 3 Few-Shot`。
   - 扩展 `LLM_MODE=mock`：支持通用解析新灌入的限额字段池（如限额名称、上限、占用敞口、限额使用率）及模糊实体名（如“Y产品”、“稳健”），确保无 GPU 也能跑通全套 Phase 2A 验收。
5. **内部路由更新**：新增 `POST /internal/v1/entity/ground`，升级 `POST /internal/v1/index/reload` 支持全量快照（`domains` + `pools` + `few_shots` + `entities`）。

## 3. 验收标准（DoD）
运行 `pytest services/ai-service/tests/test_phase2a_ai.py`（连接 ES 容器）100% 通过：
1. 推送含“产品域 + 限额域”双域快照后，问限额问题 Top 15 召回优先命中限额域池子并拉出限额域 Few-Shot。
2. 实体对齐测试：查 `"Y产品"` 返回 `EXACT_MATCH -> Y001`；查 `"稳健"` 返回 `AMBIGUOUS` 及 2 个候选；查 `"不存在基金XYZ"` 返回 `NOT_FOUND`。