# Phase 1.5 总纲与全局契约：工程解耦与生产底座迁移

> **使用方式**：将本文件作为全局上下文，按顺序依次配合 `phase1_5_01_TASK1` ~ `phase1_5_06_TASK6` 投喂给 AI 编程工具。  
> **目标架构**：Monorepo + 独立前端（Vite/Vue3/TS）+ 双后端（`core-service` & `ai-service`）+ PostgreSQL (`pgvector`) + Nginx/Docker Compose。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 6 个独立 Task。每次只执行用户指定的单个 Task；完成后必须运行该 Task 对应的测试/构建命令并展示真实输出结果，**停止等待用户确认**后再进入下一个 Task。
2. **解耦架构铁律（严禁破坏边界）**：
   - **物理前后端分离**：`apps/web` 为纯静态前端工程，`core-service` 严禁挂载或渲染任何前端 HTML 文件。
   - **AI 服务零数仓直连**：`services/ai-service` 严禁引入数据库驱动、严禁持有任何数据库连接串；其所需的字段池快照只能通过 `core-service` 内部 HTTP 接口同步。
   - **安全与确定性红线不变**：大模型严禁生成 SQL；行级权限（RLS）严禁写进 Prompt，必须由 `core-service` 的 SQL 编译器在 CTE 子查询层强制注入。
   - **零退化要求**：重构完成后，MVP 阶段定义的 8 大黄金验收场景必须 100% 通过。

---

## 1. 目标 Monorepo 目录结构

```text
chatbi-platform/
├── .env.example                      # 全局环境变量模板
├── docker-compose.yml                # 一键编排：postgres + ai-service + core-service + web-gateway
├── README.md                         # 启动、联调与 27B vLLM 切换指南
├── apps/
│   └── web/                          # 【独立前端】Vite + Vue 3 + TypeScript + Tailwind + Pinia
├── services/
│   ├── core-service/                 # 【独立后端 1】元数据、RLS、确定性 SQL 引擎、SSE 编排、审计
│   └── ai-service/                   # 【独立后端 2】字段池召回、动态 JSON Schema、27B/Mock、流式 NLG
├── infra/
│   ├── postgres/init.sql             # 初始化 chatbi_meta(pgvector)、chatbi_warehouse 及只读角色 wh_readonly
│   └── nginx/nginx.conf              # 托管前端静态产物 + /api 反向代理 + SSE 禁缓冲配置
└── tests/
    └── e2e/test_docker_e2e.py        # 针对网关 http://localhost:8080 的全栈黑盒验收测试
```

---

## 2. 核心接口契约（开发前锁定）

### 2.1 内部契约：`core-service` ↔ `ai-service`
请求头统一携带 `X-Internal-Token` 做内网鉴权。

1. **字段池快照同步**
   - `core-service` 暴露：`GET /internal/v1/meta/pools/snapshot` → 返回所有 `ACTIVE` 字段池精简列表。
   - `ai-service` 暴露：`POST /internal/v1/index/reload` → 接收 `{"pools": [...]}`（空则主动回拉），刷新内存索引，返回 `{"status": "ok", "indexed_count": N}`。
2. **受控 JSON DSL 解析**
   - `ai-service` 暴露：`POST /internal/v1/semantic/parse-dsl`
   - 入参：`{"trace_id": "...", "question": "...", "top_k": 15}`
   - 出参：`{"trace_id": "...", "recalled_pools": [...], "dsl": {...}, "llm_latency_ms": 120}`
3. **流式 NLG 解读**
   - `ai-service` 暴露：`POST /internal/v1/semantic/nlg-stream`
   - 入参：`{"trace_id": "...", "question": "...", "caliber_card": {...}, "columns": [...], "rows_preview": [...]}`
   - 出参：`Content-Type: text/event-stream`，推送 `data: {"delta": "..."}` 直至 `data: [DONE]`。

### 2.2 外部契约：`apps/web` ↔ `core-service`（SSE 流式）
保留同步接口 `POST /api/v1/query/ask`，新增前端主用流式接口 `POST /api/v1/query/ask/stream`：
* **请求头**：`X-User-Id: admin | mgr_a | mgr_b`
* **响应头**：`Content-Type: text/event-stream`、`Cache-Control: no-cache`、`X-Accel-Buffering: no`
* **标准 SSE 事件序列**：
  1. `event: stage` — `{"step": "PARSING_DSL|COMPILING_SQL|EXECUTING_SQL|GENERATING_SUMMARY", "message": "..."}`
  2. `event: clarify` — `{"trace_id": "...", "status": "NEED_CLARIFICATION|OUT_OF_SCOPE", "message": "..."}`
  3. `event: result` — `{"trace_id": "...", "caliber_card": {...}, "columns": [...], "rows": [...], "row_count": N, "debug_sql": "...", "dsl_json": {...}}`
  4. `event: summary_delta` — `{"delta": "..."}`
  5. `event: done` — `{"trace_id": "...", "latency_ms": N, "exec_status": "SUCCESS"}`
  6. `event: error` — `{"trace_id": "...", "code": "SQL_BLOCKED|AI_TIMEOUT|INTERNAL_ERROR", "message": "..."}`