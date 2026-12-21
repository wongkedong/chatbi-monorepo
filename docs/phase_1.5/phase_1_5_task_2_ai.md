# Phase 1.5 - Task 2：独立抽离 `services/ai-service`

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
将召回、动态 JSON Schema、27B/Mock 推理与流式 NLG 解读剥离为完全独立的 FastAPI 微服务，**严禁直连任何数据库**。

## 2. 具体开发内容
1. **独立工程骨架（`services/ai-service/`）**：
   - 编写 `requirements.txt`（仅含 `fastapi`, `uvicorn`, `pydantic`, `httpx`, `openai`, `rank-bm25`, `jieba`, `pytest`，**严禁包含任何数据库驱动**）。
2. **核心服务迁入与升级**：
   - `app/models/dsl.py`：标准 `QueryDSL` 模型与 `build_dynamic_dsl_schema(recalled_pool_ids)`。
   - `app/services/recall_service.py`：基于内存字段池快照构建 `jieba` + `BM25` + 精确同义词保底索引，支持线程安全的 `reload(pools)` 热刷新。
   - `app/services/llm_service.py`：
     - 支持 `LLM_MODE=openai`（对接 27B vLLM，含 `guided_json` 与 `stream=True` 流式 NLG）。
     - 支持 `LLM_MODE=mock`（完整覆盖 8 大黄金场景的确定性 Mock DSL，以及分段推送的模拟流式 NLG）。
3. **内部接口实现（`app/api/internal_routes.py`）**：
   - 校验 `X-Internal-Token` 请求头。
   - 实现 `POST /internal/v1/index/reload`、`POST /internal/v1/semantic/parse-dsl`、`POST /internal/v1/semantic/nlg-stream` 及 `GET /health`。
   - `lifespan` 启动时若配置了 `CORE_SERVICE_URL`，尝试异步拉取快照（失败不阻塞启动）。

## 3. 验收标准（DoD）
脱离数据库独立运行 `pytest services/ai-service/tests/` 100% 通过：
1. 验证热加载快照与同义词召回（如搜“头寸”命中 `pool_holding_share`）。
2. 验证动态 JSON Schema 严格拒绝非法 `pool_id`。
3. 验证 Mock 模式下 6+ 类问句均输出合法 DSL，且 `/nlg-stream` 正确产出分段 SSE 事件与 `[DONE]`。