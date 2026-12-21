# ChatbiPlatform 操作手册（Phase 1 ~ Phase 6B）

> 本手册基于 `docs/phase_*/` 各阶段总纲与任务文档提炼，配合根目录 `README.md` 使用。
> 目标：用最短路径找到“某阶段加了什么、从哪个页面/接口用、按什么顺序操作”。

---

## 1. 环境与通用约定

### 1.1 启动与入口

```bash
# 全量启动（Nginx 网关 + cokecatalog + cokeai + cokesandbox + PG/MySQL/CK/ES/Redis）
docker compose up --build -d

# 健康检查
curl -I http://localhost:8080
```

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| 业务网关 | <http://localhost:8080> | 前端页面与 `/api/v1/*` 统一入口 |
| Prometheus | <http://localhost:9090> | 监控控制台 |
| 本地前端开发 | <http://127.0.0.1:5173> | Vite 开发服务器 |

演示账号：`admin`（ADMIN）、`mgr_a`、`mgr_b`、`compliance_01`。

```bash
# 获取 JWT（后续请求均带 Authorization: Bearer $TOKEN）
TOKEN=$(curl -s -X POST http://localhost:8080/api/v1/auth/sso/mock-login \
  -H "Content-Type: application/json" \
  -d '{"user_id":"admin"}' | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
```

### 1.2 通用规则

- 所有 `/api/v1/*` 经网关访问；`/internal/v1/*` 仅服务间调用，需 `X-Internal-Token`。
- 标注 ADMIN 的接口仅 `admin` 可访问，其他账号返回 `403`。
- `cokeai`、`cokesandbox` 严禁直连业务数据库或 Redis，元数据通过快照/HTTP 下发。
- 数据源一律只读；敏感列在 `cokecatalog` 返回前端及发送 `rows_preview` 给 `cokeai` 之前完成脱敏。
- 前端改动后执行：

```bash
npm run gen:api
npm run type-check
npm run build
```

---

## 2. 阶段总览

| 阶段 | 一句话定位 | 新增能力关键词 |
| --- | --- | --- |
| Phase 1 | 单体 MVP，打通“DSL → SQL → 结果” | 双库、BM25 召回、CTE 编译、RLS、FastAPI、Vue 工作台 |
| Phase 1.5 | 单体拆微服务，生产化底座 | Monorepo、PostgreSQL、core/ai 拆分、SSE、Nginx/Docker |
| Phase 2A | 配置化跨实体扩展 | 业务域/Few-Shot/实体/公式、ES 消歧、Steiner 寻路、免 LLM 重查 |
| Phase 2B | 多数据源 + 安全 + 多轮 | PG/MySQL/CK、JWT/SSO、动态 RLS、脱敏前置、Redis 会话、Prometheus |
| Phase 2.5 | ClickHouse 列式 OLAP 接入 | CK 只读账号、Dry-Run、方言转译、零代码配置包 |
| Phase 3A | 高阶分析 + 图表 + 订阅 + IM | 同环比/TopN/窗口、ECharts、Python 沙箱、收藏快照订阅、IM 网关 |
| Phase 3B-1 | 血缘图谱与巡检治理 | 五级血缘、列级影响、三方言巡检、熔断、IM 告警 |
| Phase 3B-2 | 标注回流与模型提效 | Bad Case 校正、脱敏 JSONL、双 Prompt、LoRA 分流、AB 评测、ModelOps |
| Phase 4 | 万级数据集压测与验收 | 11.2 万行确定性数据、80 题真值对账、双版本回归、并发压测 |
| Phase 5A | 浅色 UI 与实时流程图 | 三种导航、SSE 5 步富负载、流程可视化、口径胶囊、金融表格 |
| Phase 5B | 可视化建模与运维防呆 | Vue Flow 关系画布/血缘网图、CodeMirror、向导建专题、批量建池、Ctrl+K |
| Phase 6A | 多轮上下文与语义字段 | 上下文改写、软/硬歧义分级、会话治理、`SELECT *` 展开、语义字段导入 |
| Phase 6B | 混合 RAG 与索引留优 | 三路召回 + RRF + Rerank + 图补全、多版本 Alias、Recall@K 评测、微调三元组 |

---

## 3. 各阶段功能与使用

### 3.1 Phase 1 — 单体 MVP

**新增功能**：SQLite 双库隔离与幂等种子；BM25 + jieba 混合召回；受控 DSL（Mock / 27B）；0-JOIN 降级与 BFS 寻路；CTE 编译器（枚举翻译、公共水位线、RLS 注入、防爆闸门）；FastAPI 元数据 CRUD 与审计；零构建 Vue 三 Tab 工作台。

**如何使用**：

```bash
python -m app.db.init_seed
uvicorn main:app --reload
# 浏览器打开 http://127.0.0.1:8000
```

- API：`POST /api/v1/query/ask`、`POST /api/v1/query/feedback`、`GET /api/v1/users`、`GET /api/v1/audit/logs`、`GET /api/v1/meta/{pools,objects,mappings,edges}`。
- 切换身份：Header `X-User-Id: admin|mgr_a|mgr_b`。
- 配置：`.env` 中 `LLM_MODE=mock|openai`、`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`METADATA_DB_PATH`、`WAREHOUSE_DB_PATH`。
- 验收：`pytest -v`。

### 3.2 Phase 1.5 — 工程解耦与生产底座

**新增功能**：前后端物理分离；PostgreSQL 迁移与只读账号 `wh_readonly`；`cokecatalog`/`cokeai` 双服务及 `X-Internal-Token`；字段池快照同步；SSE 流式问数；Nginx 网关与 Docker 三网隔离；E2E 黑盒验收。

**如何使用**：

```bash
docker compose up --build -d
pytest tests/e2e/test_docker_e2e.py -v
```

- 流式问数：`POST /api/v1/query/ask/stream`。
- 内部接口：`GET /internal/v1/meta/pools/snapshot`、`POST /internal/v1/index/reload`、`/semantic/parse-dsl`、`/semantic/nlg-stream`。
- 切 27B vLLM：`.env` 配 `guided_json` 相关参数后重建服务。

### 3.3 Phase 2A — 配置化跨实体扩展

**新增功能**：业务域 / Few-Shot / 实体 / 衍生公式元数据；ES 实体对齐与消歧；Steiner Tree 代价寻路；公式展开；N:M 先聚合防膨胀；半可加时点保护；0 结果自诊断；免 LLM `/rerun-dsl`；零代码限额域配置包。

**如何使用**：

- 灌入配置包 `configs/domain_limit_bundle.json`：`POST /api/v1/meta/*`。
- 新增 API：`GET/POST /api/v1/meta/{domains,few-shots,entities}`、`POST /api/v1/query/rerun-dsl`、内部 `POST /internal/v1/entity/ground`。
- 页面：`DisambiguateCard.vue`（消歧）、`ZeroResultCard.vue`（0 结果）、`CaliberCapsule.vue`（口径点选）、`MetaAdminView` 新页签。
- 启动依赖：`docker compose up -d postgres elasticsearch`。
- 配置示例：`pool_kind=FORMULA`、`formula_expr`、`additivity=SEMI_ADDITIVE_LAST`。
- 验收：`pytest tests/e2e/test_phase2a_e2e.py -v`。

### 3.4 Phase 2B — 多数据源、安全与多轮

**新增功能**：PG/MySQL/CK 只读连接池；`sqlglot` 跨方言转译与跨库 JOIN 拦截；JWT/SSO + RBAC；通用多维 RLS + Fail-Closed；脱敏前置（PHONE / ID_CARD / NAME / EMAIL / HASH）；Redis 多轮状态机、回溯与缓存；Prometheus 监控；MySQL 风险域零代码接入。

**如何使用**：

```bash
# 登录（见 1.1 获取 TOKEN）
curl http://localhost:8080/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

- 会话：`POST/GET /api/v1/sessions`、`/{id}/turns`、`/reset`、`/rollback/{turn_index}`。
- 数据源：`POST /api/v1/meta/datasources`、`POST /api/v1/meta/datasources/{ds_id}/test`、`POST /api/v1/meta/rls-rules`。
- 配置包：`configs/datasource_mysql_risk_bundle.json`；环境变量 `AUTH_MODE=mock_sso|oidc`、`JWT_SECRET_KEY`、`MASTER_ENCRYPTION_KEY`、`REDIS_URL`。
- 页面：`LoginView.vue`（4 演示身份）、`ChatView.vue` 会话边栏、`MetaAdminView.vue` 多数据源 / RLS 页签。
- 验收：`pytest tests/e2e/test_phase2b_e2e.py -v`。

### 3.5 Phase 2.5 — ClickHouse 接入

**新增功能**：`clickhouse-connect` HTTP 驱动与只读账号 `ck_ro`；NaN/Inf/Decimal/date 结果清洗；CK Dry-Run（`EXPLAIN AST` + `LIMIT 0`）；`postgres → clickhouse` 转译；零代码配置包；前端方言徽章与默认端口 8123。

**如何使用**：

```bash
docker compose up -d clickhouse-trade
curl -X POST http://localhost:8080/api/v1/meta/datasources/ds_ck_trade/test -H "Authorization: Bearer $TOKEN"
pytest ChatbiPlatform/cokecatalog/tests/test_phase2_5_ck.py
pytest tests/e2e/test_phase2_5_ck_e2e.py tests/e2e/test_phase2b_e2e.py -v
```

- 配置包：`configs/datasource_ck_trade_bundle.json`（`ds_ck_trade` → `clickhouse-trade:8123`，`username=ck_ro`）。
- 页面：`MetaAdminView.vue` 方言选 `clickhouse` 自动填 8123。
- 只读约束：`readonly=1,max_result_rows=10000`。

### 3.6 Phase 3A — 高阶分析、图表、订阅与 IM

**新增功能**：DSL 扩展 `comparisons/window_rank/rolling`；三方言高阶 SQL 编译（CK 加 `join_use_nulls=1`）；`ChartSpec` 图表推荐；隔离 `cokesandbox`（AST 白名单 + 5s 硬杀）；收藏 / 快照 / 定时订阅（APScheduler + Redis 锁）；IM 四渠道网关（企微 / 钉钉 / 飞书 / mock）；前端 ECharts 与订阅中心。

**如何使用**：

- 内部 API：`POST /internal/v1/chart/recommend`、`POST /internal/v1/semantic/generate-analysis-code`、`cokesandbox POST /execute`。
- 业务 API：`/api/v1/favorites`、`/api/v1/snapshots/{id}`、`/api/v1/subscriptions`、`/api/v1/im/callback/{channel}`、`/api/v1/im/mock-sink`。
- 页面：`ChatView.vue`（图表切换 / 收藏 / 订阅）、`SubscriptionView.vue`（“收藏与订阅”）、`SnapshotView.vue`（`/snapshots/:snapshotId`）。
- 配置：`SANDBOX_URL=http://cokesandbox:8002`、`PUBLIC_WEB_URL`、`IM_MOCK_ENABLED=true`、`IM_CALLBACK_SECRET=dev-im-secret`。
- 验收：`pytest tests/e2e/test_phase3a_e2e.py ... -v`。

### 3.7 Phase 3B-1 — 血缘图谱与巡检治理

**新增功能**：五级血缘解析与列级影响评估 BFS；三方言只读探针 `inspect_object_schema()`；巡检熔断（列缺失 / 类型变更）+ Prometheus 指标；状态跃迁才告警（防刷屏）；Fernet 密钥加密；熔断故障转移与快照 `broken_pools`；SSE `maintenance_degraded`；前端血缘 / 治理看板。

**如何使用**（以下均需 ADMIN）：

```bash
curl -X POST http://localhost:8080/api/v1/governance/lineage/rebuild -H "Authorization: Bearer $TOKEN"
curl "http://localhost:8080/api/v1/governance/lineage/graph?datasource_id=ds_ck_trade" -H "Authorization: Bearer $TOKEN"
curl -X POST http://localhost:8080/api/v1/governance/lineage/impact -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '<body>'
curl -X POST http://localhost:8080/api/v1/governance/inspection/run -H "Authorization: Bearer $TOKEN"
curl http://localhost:8080/api/v1/governance/inspection/summary -H "Authorization: Bearer $TOKEN"
```

- 页面：`GovernanceView.vue`（“血缘与巡检”，三 Tab）、`LineageGraph.vue`、`DegradedNoticeCard.vue`。
- 配置：`INSPECTION_CRON`（默认 `0 7 * * *`）、`infra/prometheus/alert_rules.yml`。
- 验收：`pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_1_lineage.py`、`pytest tests/e2e/test_phase3b_1_e2e.py ... -v`。

### 3.8 Phase 3B-2 — 标注回流与模型提效

**新增功能**：Bad Case 在线 DSL 干跑与一键沉淀黄金集 / Few-Shot；PII 清洗 JSONL 导出；双模式 Prompt（`FULL` / `COMPACT_LORA`）；多 LoRA 确定性分流（domain_pinning / 权重 / fallback）；离线回归评测（DSL 语义等价 + SQL 编译）；线上 AB 指标；ModelOps 中心。

**如何使用**（ADMIN）：

- API：`/api/v1/modelops/audit/{id}/validate-dsl`、`/annotate`、`/golden`、`/golden/export-jsonl`、`/eval/run`、`/eval/runs`、`/routes`、`GET /ab-metrics`；内部 `POST /internal/v1/prompt/preview`。
- 页面：`ModelOpsView.vue`（“标注与模型提效”，三 Tab）、`DslCorrectionDrawer.vue`、`AuditLogView.vue`。
- 配置：`infra/finetune/llamafactory_lora_27b.yaml`（`lora_rank:16`、`lora_alpha:32`、`cutoff_len:4096`）；`vllm_multi_lora.env.example`（`--enable-lora`、`OPENAI_BASE_URL`）；预置路由 `base-27b`、`lora-finance-v1`。
- 验收：`pytest tests/e2e/test_phase3b_2_e2e.py tests/e2e/test_phase3b_1_e2e.py -v`。

### 3.9 Phase 4 — 万级数据集压测与验收

**新增功能**：固定种子造数（12 表 / 112,276 行 / 6 类埋点）；PG COPY + CK `insert_df` 高速灌库与可逆还原；零代码元数据配置包；80 题黄金题库 + 绝对真值双层对账；ModelOps 双版本回归；单 / 20 并发压测报告。

**如何使用**（按规定顺序执行）：

```bash
python scripts/phase4_datagen/load_pg_ck.py --reset
python scripts/phase4_datagen/apply_meta_bundle.py
python tests/phase4/build_ground_truth.py
pytest tests/phase4/test_phase4_accuracy.py -v
pytest tests/phase4/test_phase4_perf.py -v
```

- 辅助命令：`python scripts/phase4_datagen/generate_offline_data.py`、`verify_offline_data.py`；`--restore-lite` 还原轻量种子；`--verify-only` 仅比对行数。
- 固定种子：`20261220`；网关 `<http://localhost:8080>`（admin JWT）；只读账号 `wh_readonly` / `ck_ro`。
- 关联接口：`POST /api/v1/query/rerun-dsl`、`/api/v1/query/ask/stream`、`/api/v1/meta/*`、`/api/v1/governance/lineage/rebuild`、`/api/v1/governance/inspection/run`、`/api/v1/modelops/golden`、`/api/v1/modelops/eval/run`。
- 详细结果见 `docs/phase_4/PHASE4_TEST_REPORT.md`。

### 3.10 Phase 5A — 浅色 UI 与实时流程图

**新增功能**：SSE `event: stage` 升级为 5 步富负载（摘要 / 分支徽章 / 耗时）；三种可热切导航布局；5 步实时问数流程图；`/` 快捷指标联想；人话版《取数说明书》与口径胶囊所见即改；金融级表格（红涨绿跌 / 吸顶冻结 / 导出）；0 结果急救与追问胶囊。

**如何使用**：

- 页面：问数工作台 `ChatView.vue`；各视图顶部 `PageHeader.vue`；顶部 / 侧栏的布局切换器（3 图标）。
- API：`GET /api/v1/query/suggest-terms?q=持仓&limit=15`（需登录）、`POST /api/v1/query/rerun-dsl`。
- 布局状态存于 `localStorage` 的 `navMode`（`left|drawer|top`）。
- 依赖与命令：`npm install lucide-vue-next`、`npm run gen:api && npm run type-check && npm run build`。
- 验收：`pytest ChatbiPlatform/cokecatalog/tests/test_phase5a_sse_suggest.py`。

### 3.11 Phase 5B — 可视化建模与运维防呆

**新增功能**：`meta_object_relation` 结构化扩展与跨库连线硬拦截；多表 JOIN `join_explanations`；Vue Flow JOIN 关系编排画布与连线抽屉；Vue Flow 血缘影响网图（Focus / 爆炸半径）；CodeMirror 6 编辑器；5 步向导建专题 + Dry-Run 批量建池；全局 `Ctrl/Cmd+K` 命令面板。

**如何使用**：

- 页面：`MetaAdminView.vue` → “对象关联关系” Tab（可视化 / 列表切换、“+ 向导式新建专题”、“一键批量生成字段池与映射”）；`GovernanceView.vue` → 血缘网图；审计视图 → 校正抽屉；全站 `Ctrl+K`。
- API：`POST /api/v1/meta/objects/batch-create-pools`（ADMIN）、`POST /api/v1/governance/lineage/impact`。
- 迁移：`phase5b.sql`；验收：`pytest ChatbiPlatform/cokecatalog/tests/test_phase5b_relation_batch.py`。

### 3.12 Phase 6A — 多轮上下文与语义字段

**新增功能**：多轮前置上下文独立改写（`rewritten_question`）；软 / 硬歧义分级（软歧义默认出数 + 备选口径）；会话归档 / 置顶 / 软删与批量治理；三方言 `SELECT *` AST 拦截 + `/*字段注释*/` 展开；语义字段一键导入与 LOCAL_FIELD ↔ SHARED_POOL 管理。

**如何使用**：

- 页面：`ChatView.vue`（“已结合上轮理解为”、`AlternativeBar`、侧栏“管理全部会话”）；`MetaAdminView.vue`（SQL 校验 / 保存触发展开弹窗、“一键导入语义字段并开始配置”）。
- API：`POST /internal/v1/semantic/parse-dsl`、`GET/PATCH /api/v1/sessions`、`POST /api/v1/sessions/batch`、`POST /api/v1/meta/objects/inspect-and-expand-sql`、`POST /api/v1/meta/objects/{object_id}/import-semantic-fields`（后两者 ADMIN）、`POST /api/v1/query/rerun-dsl`。
- 配置：`.env` 的 `REWRITE_MODEL_NAME`（未配则复用主模型）；迁移 `phase6a.sql`。
- 验收：`pytest tests/e2e/test_phase6a_e2e.py`、`test_phase6a_rewrite.py`。

### 3.13 Phase 6B — RAG 索引与召回评测中心

**新增功能**：ES 8.x `dense_vector` 多版本索引与 Alias 原子切换；三轨 Embedding / Reranker（`local|openai_api|mock`）；BM25 + KNN + 实体值反查三路召回 + RRF + Rerank + 图补全；脱敏三元组挖掘与 `bge-small-zh-v1.5` 微调模板；Recall@5/10、MRR、NDCG@10 离线评测与留优；管理员「RAG 索引与召回评测中心」与召回调试沙盒。

**如何使用（页面）**：

1. 以 `admin` 登录 → 导航进入「RAG 索引与召回评测中心」（`RagOpsView.vue`，仅 ADMIN 可见）。
2. Tab「索引版本」→ `+ 构建新索引版本`：填写 `embedding_model`（如 `BAAI/bge-small-zh-v1.5`）、`embedding_dim=512`、`bm25_weight=0.4`、`vector_weight=0.6`、`rrf_k=60` → 构建后状态为 `READY`。
3. 同 Tab 点击“运行评测”；或在 Tab「评测对比」选择两个批次查看 Recall@5/10、MRR、NDCG@10 曲线与未命中题目。
4. 确认效果后点“设为最佳”，再点“切换线上”；Alias `coke_semantic_active` 原子切换，旧版本可一键回切。
5. Tab「调试沙盒」（`RecallDebugSandbox.vue`）输入问句与 topK，查看三路分路得分、RRF、Rerank 与图补全路径。
6. “导出微调三元组” → 按 `infra/finetune/embedding/README_EMBEDDING_FINETUNE.md` 微调 → 用微调权重路径构建新版 → 评测 → 留优上线。

**如何使用（API，均 ADMIN）**：

```bash
curl -X POST http://localhost:8080/api/v1/rag/versions/build -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"embedding_model":"BAAI/bge-small-zh-v1.5","embedding_dim":512,"bm25_weight":0.4,"vector_weight":0.6,"rrf_k":60,"notes":"baseline"}'

curl -X POST http://localhost:8080/api/v1/rag/eval/run -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"version_id":"<version_id>","dataset_tag":"ALL","auto_mark_best":false}'

curl -X POST http://localhost:8080/api/v1/rag/versions/<version_id>/mark-best -H "Authorization: Bearer $TOKEN"
curl -X POST http://localhost:8080/api/v1/rag/versions/<version_id>/activate -H "Authorization: Bearer $TOKEN"
```

- 其他接口：`GET /api/v1/rag/versions`、`GET /api/v1/rag/eval/runs`、`GET /api/v1/rag/eval/runs/{eval_id}`、`GET /api/v1/rag/export-triplets`、`POST /api/v1/rag/debug-recall`；内部 `POST /internal/v1/rag/encode`、`/internal/v1/rag/debug-recall`。
- 环境变量：`EMBEDDING_MODE=mock|local|openai_api`、`EMBEDDING_MODEL_NAME=BAAI/bge-small-zh-v1.5`、`EMBEDDING_DIM=512`、`RERANKER_MODE=mock|local|api`。
- 迁移：`phase6b.sql`；验收：`pytest tests/e2e/test_phase6b_e2e.py`。
- 提效要点：默认 `mock` 模式仅适合离线可复现；追求回答质量应切 `local/openai_api` + 真实 Reranker，再通过同一 `dataset_tag` 做多版本 A/B；页面评测固定 `dataset_tag=ALL`、`auto_mark_best=false`，分组对比需走 API。

---

## 4. 高频端到端流程

### 4.1 从零开始一次问数

1. `docker compose up --build -d` → 打开 <http://localhost:8080>。
2. 用 `admin / mgr_a / mgr_b / compliance_01` 任一身份登录。
3. 在问数工作台输入自然语言问题，观察 5 步实时流程图与 SSE 阶段负载。
4. 若口径有歧义，点击备选口径胶囊，或点“重新执行”走 `POST /api/v1/query/rerun-dsl`。
5. 需要图表/收藏/订阅时，使用 `ChatView.vue` 的图表切换、收藏与订阅入口。

### 4.2 零代码接入一个新业务域或数据源

1. 准备配置包（参考 `configs/domain_limit_bundle.json`、`configs/datasource_mysql_risk_bundle.json`、`configs/datasource_ck_trade_bundle.json`）。
2. 用 ADMIN Token 调 `POST /api/v1/meta/*` 灌入业务域 / 字段池 / 映射 / 数据源 / RLS 规则。
3. 调数据源连通性测试：`POST /api/v1/meta/datasources/{ds_id}/test`。
4. 调 `POST /api/v1/meta/sync-ai` 同步快照至 `cokeai`，再提问验证。
5. 前端可在 `MetaAdminView.vue` 中查看和维护。

### 4.3 语义字段导入与 SQL 展开

1. 在 `MetaAdminView.vue` 保存含 `SELECT *` 的 SQL，触发 AST 拦截弹窗。
2. 查看带 `/*字段注释*/` 的展开结果 → 点“一键导入语义字段并开始配置”。
3. 在语义字段配置台设置 `LOCAL_FIELD` / `SHARED_POOL` 与同义词、枚举值。
4. 重新构建 RAG 索引版本（见 4.6）使新卡片进入向量库。

### 4.4 血缘巡检与故障熔断

1. `POST /api/v1/governance/lineage/rebuild` 重建血缘。
2. `POST /api/v1/governance/inspection/run` 或等待 `INSPECTION_CRON` 定时巡检。
3. 在「血缘与巡检」页查看影响范围、巡检历史与告警通道。
4. 列缺失 / 类型变更触发熔断后，快照下发 `broken_pools`，`cokeai` 自动跳过熔断对象。

### 4.5 标注回流与模型提效

1. 在审计日志中打开 Bad Case → 在线干跑校验 DSL → 一键沉淀黄金集 / Few-Shot。
2. `GET /api/v1/modelops/golden/export-jsonl` 导出脱敏训练语料。
3. 按 `infra/finetune/llamafactory_lora_27b.yaml` 训练 LoRA，配置 vLLM `--enable-lora`。
4. 在 ModelOps 中心设置路由并运行 `/eval/run`，查看 `/ab-metrics` 决定灰度比例。

### 4.6 RAG 索引构建 → 评测 → 上线

1. 确认 `cokeai` 的 `EMBEDDING_MODE` 不是仅供 CI 的 `mock`（生产用 `local` 或 `openai_api`）。
2. 构建新版本（`POST /api/v1/rag/versions/build` 或页面按钮）。
3. 用同一 `dataset_tag` 评测基线与候选版本：`POST /api/v1/rag/eval/run`。
4. 在「评测对比」看 Recall@10 / MRR / NDCG@10，展开未命中题目判断是 BM25、向量还是值反查漏召回。
5. 需要提效时：补同义词/枚举值 → 重新构建；或导出三元组微调 embedding → 构建新版；或切换真实 Reranker。
6. 评测胜出 → `mark-best` → `activate` 切换 Alias；异常时用旧版本 `activate` 回滚。

### 4.7 万级数据集压测

按 3.9 的命令顺序执行；默认不破坏轻量种子，用 `--restore-lite` 可还原。结果见 `PHASE4_TEST_REPORT.md`。

---

## 5. 排障与回滚速查

| 现象 | 排查方向 |
| --- | --- |
| 401 / 跳登录页 | Token 过期或缺失，重新 `/auth/sso/mock-login` |
| 403 | 非 ADMIN 访问了管理接口（元数据写、治理、RAG、ModelOps） |
| 跨库 JOIN 被拦 | 数据源不同，属预期行为；改写为同库查询 |
| 查询结果无数据 | 检查 `ZeroResultCard` 自诊断、RLS 属性、口径胶囊 |
| 敏感列明文 | 检查脱敏规则与 `unmask_roles`，确认未绕过 `cokecatalog` 出口 |
| 熔断后字段消失 | 巡检标记 BROKEN，修复源表后重建血缘并重新巡检 |
| RAG 评测无变化 | 检查 `cokeai` 是否加载正确 `EMBEDDING_MODEL_NAME`、`version_id` 是否正确 |
| Alias 切换异常 | 用历史 READY 版本执行 `POST /api/v1/rag/versions/{id}/activate` 回滚 |
| 前端类型/构建失败 | 依次 `npm run gen:api`、`npm run type-check`、`npm run build` |

---

## 6. 文档索引

- 总览与快速开始：根目录 `README.md`
- 各阶段规格：`docs/phase_1/`、`docs/phase_1.5/`、`docs/phase_2A/`、`docs/phase_2B/`、`docs/phase_2.5/`、`docs/phase_3A/`、`docs/phase_3B_1/`、`docs/phase_3B_2/`、`docs/phase_4/`、`docs/phase_5A/`、`docs/phase_5B/`、`docs/phase_6A/`、`docs/phase_6B/`
- RAG 微调 SOP：`infra/finetune/embedding/README_EMBEDDING_FINETUNE.md`
- Phase 4 验收报告：`docs/phase_4/PHASE4_TEST_REPORT.md`
