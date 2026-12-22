# 智能问数平台 · ChatBI Platform

> 核心范式：**大模型管语义，规则引擎管确定性**。  
> 大模型只输出受控 JSON DSL，严禁生成 SQL；行级权限（RLS）不写入 Prompt，由 `cokecatalog` 的确定性 SQL 编译器在 CTE 子查询层强制注入。

---

## 1. 目标架构

Monorepo + 独立前端 + 双后端 + PostgreSQL（pgvector）+ Nginx / Docker Compose：

```text
.
├── .env.example                    # 全局环境变量模板
├── docker-compose.yml              # 一键编排：postgres + redis + mysql-risk + clickhouse-trade + elasticsearch + cokecatalog + cokeai + cokeweb + prometheus
├── docker-compose.dev.yml          # 本地开发可选覆盖：暴露 postgres:5432 / redis:6379 / mysql-risk:3306 / clickhouse-trade:8123 / elasticsearch:9200
├── configs/
│   ├── domain_limit_bundle.json    # 合规限额监控专题纯 API 配置包（零代码扩域示例）
│   ├── datasource_mysql_risk_bundle.json  # MySQL 信用风险专题零代码跨库配置包
│   └── datasource_ck_trade_bundle.json    # ClickHouse 高频交易流水专题零代码扩域配置包
├── README.md
├── ChatbiPlatform/
│   ├── cokeweb/                    # 独立前端：Vite + Vue 3 + TypeScript + Tailwind + Pinia
│   ├── cokecatalog/                # 核心后端：元数据、JWT/SSO、多数据源、通用 RLS、脱敏、会话、SSE 编排、审计、/metrics
│   └── cokeai/                     # AI 后端：字段池/业务域/Few-Shot 召回、受控 JSON Schema、ES 实体对齐、流式 NLG、/metrics
├── infra/
│   ├── postgres/init.sql           # 初始化 chatbi_meta(pgvector)、chatbi_warehouse 及只读角色 wh_readonly
│   ├── mysql/init_risk.sql         # MySQL 信用风险模拟库 risk_db 与只读账号 risk_ro
│   ├── clickhouse/
│   │   ├── init_trade.sql          # ClickHouse 交易流水模拟数仓 trade_ck（MergeTree 按月分区）与模拟数据
│   │   └── users.d/readonly_user.xml  # 严格只读账号 ck_ro（readonly=1 + 资源上限 profile）
│   ├── prometheus/prometheus.yml   # Prometheus 采集配置（cokecatalog:8000 / cokeai:8001）
│   ├── prometheus/alert_rules.yml  # 熔断治理告警 + Phase 3B-2 模型延迟劣化/失败率告警
│   ├── finetune/                   # 27B LoRA 微调与 vLLM 多 Adapter 部署模板 + 轻量向量模型微调模板
│   │   ├── llamafactory_lora_27b.yaml
│   │   ├── vllm_multi_lora.env.example
│   │   ├── README_FINETUNE.md
│   │   └── embedding/              # BGE-small 对比学习微调模板（Phase 6B）
│   │       ├── train_bge_small.py
│   │       └── README_EMBEDDING_FINETUNE.md
│   └── nginx/nginx.conf            # 托管前端 dist + /api 反向代理 + SSE 禁缓冲
└── tests/
    └── e2e/
        ├── test_docker_e2e.py      # Phase 1.5 全栈黑盒回归测试（11 项）
        ├── test_phase2a_e2e.py     # Phase 2A 零代码扩域与精度加固全栈黑盒测试（12 项）
        ├── test_phase2b_e2e.py     # Phase 2B 可观测性、MySQL 跨库接入与安全全栈验收（12 项）
        ├── test_phase2_5_ck_e2e.py # Phase 2.5 ClickHouse 零代码扩域与全栈验收（8 项）
        ├── test_phase6b_e2e.py     # Phase 6B 混合 RAG、多版本 Alias 留优与评测全栈验收（10 项）
        ├── test_phase10a_e2e.py    # Phase 10A 业务实体/字段分组/单轨派生/防重名导入/业务规则全栈验收（6 场景）
        ├── test_phase10b_e2e.py    # Phase 10B 干净四件套分组召回/规则注入/智能 0-JOIN/噪声隔离全栈验收（5 场景）
        └── test_phase10c_e2e.py    # Phase 10C 召回白盒理由/全链路去旧术语/架构隔离与前端静态产物全栈验收（3 场景）
```

### 关键边界
- **物理前后端分离**：`ChatbiPlatform/cokeweb` 为纯静态工程；`cokecatalog` 不挂载任何 HTML 文件。
- **AI 服务零数仓直连**：`ChatbiPlatform/cokeai` 不依赖数据库驱动，不持有数据库/Redis 连接串；字段池快照只通过 `cokecatalog` 内部 HTTP 接口同步。
- **安全与确定性**：Prompt 不包含 RLS 策略；模型只输出 `QueryDSL`；SQL 由 `cokecatalog` 编译并在 CTE 内强制注入行级权限；敏感列脱敏在返回前端与发送 NLG `rows_preview` 之前执行。
- **网络隔离（Docker Compose）**：
  - `edge_net`：`cokeweb` ↔ `cokecatalog`
  - `internal_ai_net`：`cokecatalog` ↔ `cokeai` ↔ `elasticsearch` ↔ `prometheus`（`elasticsearch` 仅挂载该内网；Prometheus 仅抓取内网 /metrics）
  - `db_net`：`cokecatalog` ↔ `postgres` / `redis` / `mysql-risk` / `clickhouse-trade`（`cokeai` / `elasticsearch` 不加入该网络，`cokeai` 无任何数据库或 Redis 环境变量与驱动）

---

## 2. Docker 一键启动与验收

### 2.1 启动全栈

```bash
# 1. 准备环境变量（首次使用；已有 .env 可跳过）
cp .env.example .env

# 2. 构建并按健康依赖顺序启动全栈服务（含 redis / mysql-risk / prometheus）
docker compose up --build -d

# 3. 确认全部容器均为 healthy
docker compose ps
```

预期容器（10 个均为 healthy）：
```text
chatbi-postgres        Up (healthy)
chatbi-redis           Up (healthy)
chatbi-mysql-risk      Up (healthy)
chatbi-clickhouse-trade Up (healthy)
chatbi-elasticsearch   Up (healthy)
cokesandbox            Up (healthy)
cokecatalog            Up (healthy)
cokeai                 Up (healthy)
chatbi-prometheus      Up (healthy)   0.0.0.0:9090->9090/tcp
cokeweb                Up (healthy)   0.0.0.0:8080->80/tcp
```

对外暴露 `8080:80`（业务入口 <http://localhost:8080>）与 `9090:9090`（Prometheus 控制台 <http://localhost:9090>）。

**Elasticsearch 启动内存要求**
- 单节点 ES 通过 `ES_JAVA_OPTS=-Xms512m -Xmx512m` 限制堆内存，仅用于高基数实体值索引与对齐。
- 建议为 Docker Desktop（Windows/macOS）分配至少 **4 GB** 内存（最低 2.5 GB），否则 ES 可能启动缓慢或健康检查超时。
- Linux 宿主机若 ES 日志提示 `max virtual memory areas vm.max_map_count` 过低，请临时设置：
  `sudo sysctl -w vm.max_map_count=262144`。
- 本地联调可用 `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres elasticsearch`
  将 PostgreSQL 5432 与 Elasticsearch 9200 映射到宿主机；生产编排默认不向宿主机暴露这两个端口。

### 2.2 快速验收命令

```bash
# 首页静态资源（应返回 HTTP/1.1 200 OK）
curl -I http://localhost:8080

# 1) Mock-SSO 登录获取 JWT（演示账号：admin / mgr_a / mgr_b / compliance_01）
TOKEN=$(curl -s -X POST http://localhost:8080/api/v1/auth/sso/mock-login \
  -H "Content-Type: application/json" \
  -d '{"user_id":"admin"}' | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# 2) 角色列表（带 Bearer JWT；无 Token 访问受保护接口返回 401）
curl http://localhost:8080/api/v1/users -H "Authorization: Bearer $TOKEN"

# 3) SSE 流式问数（N 表示不缓冲，逐段输出 event: stage / result / summary_delta / done）
curl -N -X POST http://localhost:8080/api/v1/query/ask/stream \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查一下目前各产品的产品代码和持仓份额"}'
```

`cokecatalog` 启动入口会自动执行幂等 `python -m app.db.init_seed`，无需手工建表或灌入种子数据。

### 2.3 企业 SSO 演示账号与 OIDC 切换指南

内置 4 个企业演示身份（`GET /api/v1/auth/sso/users` 可查看，登录页 `LoginView.vue` 点击卡片调用 `POST /api/v1/auth/sso/mock-login`）：

| 账号 `user_id` | 角色 | JWT attributes / 数据范围 | 权限说明 |
|---|---|---|---|
| `admin` | `ADMIN` | 空属性，绕过 RLS 与脱敏 | 全量数据、明文可见、元数据后台写权限、审计日志 |
| `mgr_a` | `FUND_MANAGER` | `manager=MGR_A`, `desk=DESK_A`, `dept=DEPT_CREDIT`；`allowed_manager_ids/allowed_desk_ids/allowed_dept_codes` | 仅本经理/本交易台/本部门数据，敏感列脱敏，无元数据写权限 |
| `mgr_b` | `FUND_MANAGER` | `manager=MGR_B`, `desk=DESK_B`, `dept=DEPT_MARKET`；对应 `allowed_*` | 同上，仅 `MGR_B / DESK_B / DEPT_MARKET` |
| `compliance_01` | `COMPLIANCE_OFFICER` | `dept=[DEPT_CREDIT, DEPT_MARKET]`, `allowed_dept_codes` 同上 | 受部门 RLS 约束，但命中 `unmask_roles`，敏感列明文可见 |

**OIDC 切换步骤**（生产环境）：

```env
AUTH_MODE=oidc
OIDC_JWKS_URL=https://<idp>/.../.well-known/jwks.json
OIDC_ISSUER=https://<idp>
OIDC_AUDIENCE=chatbi
```

1. 在 `.env` 中配置以上变量，并替换 `JWT_SECRET_KEY`、`MASTER_ENCRYPTION_KEY` 等演示密钥；
2. 重新创建 `cokecatalog`：`docker compose up -d --force-recreate cokecatalog`；
3. 在 IdP 签发的 JWT 中提供 `sub`（用户标识）、`roles`（或 `groups` / `realm_access.roles`）以及 `attributes`（如 `allowed_dept_codes`、`allowed_manager_ids`、`allowed_desk_ids`）；也兼容顶层平铺的 `allowed_*` claims；
4. `AUTH_MODE=oidc` 时 Mock-SSO `/auth/sso/mock-login` 会拒绝签发，前端由企业身份提供方获取 Bearer JWT，后端 `/api/v1/*` 统一使用 JWKS 公钥验签。

### 2.4 全栈黑盒验收测试（Phase 1.5：11 项）

```bash
pytest tests/e2e/test_docker_e2e.py -v
```

覆盖场景：
1. 单表 0-JOIN 降级
2. 跨表 + 枚举翻译 + 排序截断
3. 公共水位线对齐 `2026-12-17`
4. RLS 隔离（`mgr_a` 4 只 / `mgr_b` 2 只）
5. `mgr_b` Prompt 注入越权防御
6. 模糊反问澄清
7. 超范围拒答
8. 点赞反馈落库与审计日志
9. SSE 流式契约（`stage` → `result` → 至少 2 个 `summary_delta` → `done`）
10. 跨服务热同步（新增字段池同义词后无需重启立即命中）
11. 网络隔离（`cokeai` 无数据库环境变量且无法解析 `postgres`）

停止编排：
```bash
docker compose down        # 保留数据卷
# docker compose down -v   # 同时清理数据库/Redis/ES 数据卷（谨慎）
```

### 2.5 Prometheus 监控与指标访问

- 配置文件：`infra/prometheus/prometheus.yml`，采集目标为 `cokecatalog:8000/metrics` 与 `cokeai:8001/metrics`，`scrape_interval=15s`。
- 启动后访问 Prometheus 控制台：<http://localhost:9090>；Targets 页面可查看 `cokecatalog` 与 `cokeai` 两个 job 的健康状态。
- 自定义业务指标：
  - `chatbi_query_total{status, dialect, cache_hit}`：查询总数（状态、目标方言、缓存命中）；
  - `chatbi_llm_latency_seconds`：语义解析 / NLG 模型调用耗时直方图；
  - `chatbi_sql_exec_seconds`：只读 SQL 执行耗时直方图。
- 服务 `/metrics` 位于内网容器端口，可直接查看：

```bash
docker compose exec -T cokecatalog python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())"
docker compose exec -T cokeai     python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8001/metrics').read().decode())"
```

Prometheus 查询示例：打开 <http://localhost:9090/graph> 查询 `chatbi_query_total`、`chatbi_sql_exec_seconds_bucket` 或 `chatbi_llm_latency_seconds_count`。

---

## 3. 前后端独立本地开发联调

### 3.1 启动 PostgreSQL（带宿主端口映射）

```bash
# 生产编排默认不向宿主机暴露 5432/6379/3306；本地联调使用 dev override 映射端口
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis mysql-risk
```

`.env` 中 PostgreSQL 配置保持 `POSTGRES_HOST=127.0.0.1`、`POSTGRES_PORT=5432` 即可；MySQL 模拟库默认映射 `127.0.0.1:3306`（只读账号 `risk_ro` / `risk_ro_pwd`，数据库 `risk_db`）。

### 3.2 启动 `cokeai`（8001）

```bash
cd ChatbiPlatform/cokeai
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8001 --reload
```

- 不依赖数据库，本地启动会读取仓库根目录 `.env`（`LLM_MODE` / `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `INTERNAL_TOKEN`）。
- 启动时若配置了 `CORE_SERVICE_URL`，会尝试异步回拉字段池快照；失败不阻塞启动。

### 3.3 启动 `cokecatalog`（8000）

```bash
cd ChatbiPlatform/cokecatalog
pip install -r requirements.txt
python -m app.db.init_seed
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

- 核心服务默认调用 `AI_SERVICE_URL=http://127.0.0.1:8001`，通过 `X-Internal-Token` 内网鉴权。
- 字段池新增/修改/删除后，会自动通知 `cokeai` 的 `/internal/v1/index/reload` 热刷新索引。

### 3.4 启动独立前端 `ChatbiPlatform/cokeweb`（5173）

```bash
cd ChatbiPlatform/cokeweb
npm install
npm run gen:api          # 从 http://127.0.0.1:8000/openapi.json 生成 src/api/schema.d.ts
npm run dev              # Vite 将 /api 代理至 http://127.0.0.1:8000，SSE 不缓冲
```

打开 <http://127.0.0.1:5173>，在 SSO 登录页选择 4 个企业演示身份卡片之一（`admin / mgr_a / mgr_b / compliance_01`）获取真实 JWT；登录后顶栏展示当前身份与角色，仅 `ADMIN` 角色可见「数据映射管理 / 数据资产管理 / 治理与安全中心 / AI 与召回中心」管理菜单与「审计与在线标注」。未登录或任意请求遇 `401` 会清理 Token 并自动回到登录页。

前端检查与构建：
```bash
npm run type-check       # vue-tsc --noEmit
npm run build            # 产出 dist/
```

---

## 4. 将 `cokeai` 从 Mock 切换至私有化 27B vLLM

### 4.1 修改 `.env`

```env
LLM_MODE=openai
LLM_BASE_URL=http://<vllm-host>:8000/v1
LLM_API_KEY=EMPTY
LLM_MODEL=qwen4-35b-a3b
```

也兼容 OpenAI 协议的其他模型服务（如阿里云百炼兼容端点等），只需替换 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`。

### 4.2 重启 `cokeai`

```bash
# Docker 全栈环境（环境变量变更后需要重建容器）
docker compose up -d --force-recreate cokeai

# 或本地开发直接重启 uvicorn
cd ChatbiPlatform/cokeai && uvicorn app.main:app --host 127.0.0.1 --port 8001
```

### 4.3 `guided_json` 与受控解码说明

- 语义解析以 `temperature=0.0` 调用 OpenAI 兼容的 `/chat/completions`。
- 优先通过 `extra_body={"guided_json": build_dynamic_dsl_schema(recalled_pool_ids)}` 进行受控解码：
  - 动态 Schema 将所有 `pool_id` / `time_pool_id` 的枚举范围限定为当前召回的字段池；
  - 物理杜绝模型编造不存在的字段池。
- 若推理服务不支持 `guided_json`，自动回退到标准 `response_format={"type": "json_schema", ...}`。
- 模型输出强制经过 Pydantic `QueryDSL` 校验，并再次校验字段池白名单。
- vLLM 侧可开启 Guided Decoding（示例）：

```bash
vllm serve qwen4-35b-a3b \
  --host 0.0.0.0 --port 8000 \
  --guided-decoding-backend xgrammar
```

- 流式 NLG 解读使用 `stream=True` 逐片转发，最终通过 SSE 以 `summary_delta` 推送给前端。
- 若希望零 API Key / 零显卡运行演示，将 `LLM_MODE=mock` 即可。

---

## 5. 零代码动态扩域（合规限额 + MySQL 信用风险专题）

`configs/domain_limit_bundle.json` 是一个**纯 JSON 外部配置包**，包含：
- 1 个业务域 `dom_limit`（`domain_name=合规限额监控`，含领域黑话 `prompt_hints`：“超限指使用率>=100%，预警指使用率>=80%”）；
- 2 个数据对象 `obj_limit_rule` / `obj_limit_usage`（均绑定 `rls_desk`，按 `desk_id` 做跨实体行级隔离）；
- 7 个基础字段池 + 1 个衍生公式池 `pool_limit_usage_rate`（`ROUND(SUM(${pool_used_exposure}) * 100.0 / NULLIF(SUM(${pool_limit_cap}), 0), 2)`）；
- 字段池映射、关联拓扑边、实体索引配置 `idx_limit_rule` 与 2 条限额域动态 Few-Shot。

### 5.1 通过配置 API 在线接入（无需重启任何容器、无需修改代码）

按“业务域 → 数据对象 → 字段池 → 映射 → 关联边 → 实体配置 → Few-Shot”的顺序调用网关 `/api/v1/meta/*` 即可（元数据写接口需携带 `ADMIN` 的 `Authorization: Bearer <JWT>`）：

```bash
# 先通过 /api/v1/auth/sso/mock-login 获取 admin JWT（见 2.2 节）
TOKEN="<admin-jwt>"

# 可选：手动触发一次全量快照 + ES 实体索引同步
curl -X POST http://localhost:8080/api/v1/meta/sync-ai -H "Authorization: Bearer $TOKEN"

# 示例：创建业务域（其余对象/字段池/映射/边/实体/Few-Shot 同样通过对应 CRUD 接口灌入）
curl -X POST http://localhost:8080/api/v1/meta/domains \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"domain_id":"dom_limit","domain_name":"合规限额监控","entity_name":"限额规则","description":"合规限额规则与每日占用敞口监控","prompt_hints":"超限指使用率>=100%，预警指使用率>=80%；限额使用率=占用敞口/限额上限*100","status":"ACTIVE"}'

# 示例：创建衍生公式字段池（保存时自动校验依赖存在与循环依赖）
curl -X POST http://localhost:8080/api/v1/meta/pools \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"pool_id":"pool_limit_usage_rate","pool_name":"限额使用率","data_type":"NUMBER","unit":"%","lock_level":"HARD","domain_id":"dom_limit","pool_kind":"FORMULA","formula_expr":"ROUND(SUM(${pool_used_exposure}) * 100.0 / NULLIF(SUM(${pool_limit_cap}), 0), 2)","formula_deps":["pool_used_exposure","pool_limit_cap"],"additivity":"NON_ADDITIVE","synonyms":["使用率","限额占用率"]}'
```

也可以直接参考并复用 `tests/e2e/test_phase2a_e2e.py` 中的 `ensure_limit_bundle()`（自动按依赖顺序幂等 POST 整个 JSON 包，并自动触发 cokeai 全量快照与 ES 实体索引热同步）。

接入后立即问数（无需重启服务）：

```bash
curl -X POST http://localhost:8080/api/v1/query/ask \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率"}'
```

预期返回 4 条记录：2026-12-18 使用率 ≥80% 的预警（90%、88%）与超限（110%、104%）记录；以 `mgr_a`（`DESK_A`）和 `mgr_b`（`DESK_B`）查询时只返回各自交易台数据，`desk_id IN ('DESK_A'|'DESK_B')` 谓词由编译器在 CTE 内强制注入，`/api/v1/query/rerun-dsl` 重查同样强制注入 RLS。

### 5.2 安全与权限要点

- 所有行级权限规则由 `meta_rls_rule` 配置（`rls_fund_manager` 使用 `manager_id IN (:allowed_values)`、`rls_desk` 使用 `desk_id IN (:allowed_values)`、`rls_dept` 使用 `dept_code IN (:allowed_values)`），编译器按 `user_attr_key` 从 JWT `attributes` 读取允许值并在 CTE 最内层强制注入；属性缺失或为空时 Fail-Closed 注入 `1 = 0`。
- 实体值对齐结果 `EXACT_MATCH` 自动改写为目标编码字段池；多候选 `AMBIGUOUS` 中断并推送 `event: disambiguate`；`/rerun-dsl` 完全跳过 LLM 解析。
- 0 结果自动诊断的所有探测 SQL 均复用 `compile_sql(..., user_id)`，强制注入当前用户 RLS，不会泄露越权行数。

### 5.3 MySQL 信用风险专题零代码配置包（跨库接入）

`configs/datasource_mysql_risk_bundle.json` 是外部 JSON 配置包，无需改代码、无需重启容器即可接入 MySQL 信用风险库：

- 数据源 `ds_mysql_risk`（`dialect=mysql`，`host=mysql-risk`，`port=3306`，`database_name=risk_db`，只读账号 `risk_ro`）：密码通过 `POST /api/v1/meta/datasources` 注册时由 `MASTER_ENCRYPTION_KEY`（Fernet）加密落库，所有 GET 仅返回 `******`；
- 通用 RLS 规则 `rls_dept`：`dept_code IN (:allowed_values)`，绑定 JWT 属性 `allowed_dept_codes`，`ADMIN` 角色放行；
- 业务域 `dom_credit_risk`、2 个 MySQL 数据对象 `obj_credit_issuer` / `obj_credit_exposure`（均绑定 `ds_mysql_risk` 与 `rls_dept`）；
- 7 个字段池（发行人名称、外部评级、联系人姓名、联系人手机号、法定代表人身份证号、信用敞口、风险交易日），其中 `联系人姓名` / `联系人手机号` / `法定代表人身份证号` 分别配置 `NAME / PHONE / ID_CARD` 脱敏规则与 `unmask_roles=["ADMIN","COMPLIANCE_OFFICER"]`；
- 字段池映射、`1:N` 关联边（按 `issuer_id` 关联）与 3 条动态 Few-Shot。

通过网关 API 幂等灌入后（可参考 `tests/e2e/test_phase2b_e2e.py::_provision_risk_bundle`），先做连通性测试再立即问数：

```bash
# 连通性测试（成功返回 success/ok=true 与 mysql 延迟）
curl -X POST http://localhost:8080/api/v1/meta/datasources/ds_mysql_risk/test \
  -H "Authorization: Bearer $TOKEN"

# 自然语言问数：sqlglot 自动将确定性 PG 语法转译为 MySQL 方言执行
curl -X POST http://localhost:8080/api/v1/query/ask \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <admin-or-user-jwt>" \
  -d '{"question":"查信用风险敞口前3的发行人名称、外部评级、联系人手机号和信用敞口"}'
```

- 跨 PostgreSQL 与 MySQL 的联合查询会被 `sql_router` 的 `CrossDatasourceJoinError` 拦截（SSE 返回 `error.code=SQL_BLOCKED`，不执行任何 SQL）；
- `mgr_a` / `mgr_b` 查询仅返回各自部门 `DEPT_CREDIT` / `DEPT_MARKET` 的发行人，`compliance_01` 因具备两部门属性且命中 `unmask_roles` 可见全量部门明文；
- `mgr_a` 等未命中 `unmask_roles` 的角色，手机号 / 身份证号 / 姓名在 `cokecatalog` 返回表格以及发送给 `cokeai` 的 `rows_preview` 之前已完成确定性脱敏，NLG 解读中不会出现明文。

### 5.4 ClickHouse 高频交易流水专题零代码配置包（HTTP 8123 接入）

ClickHouse 统一使用官方 HTTP 协议驱动 `clickhouse-connect`（默认端口 `8123`），`clickhouse-trade` 容器仅挂载 `db_net`（`docker-compose.dev.yml` 本地调试可映射 `8123:8123`）。只读账号 `ck_ro` 通过 `infra/clickhouse/users.d/readonly_user.xml` 定义：`readonly=1`、仅 `SELECT ON trade_ck.*`，并在 profile 层强制 `max_execution_time=15` / `max_result_rows=10000` / `result_overflow_mode=break` / `max_bytes_to_read=500000000`。模拟数仓由 `infra/clickhouse/init_trade.sql` 初始化：`trade_ck.dwd_trade_execution`（逐笔成交明细，含交易员手机号敏感列）与 `trade_ck.dws_trade_flow_daily`（每日资金流入流出汇总），两张表均为 `MergeTree PARTITION BY toYYYYMM(trade_date)`，数据覆盖 `2026-12-07` ~ `2026-12-18`。

在元数据管理界面（`cokeweb`）新增数据源时，方言选择 `ClickHouse` 会自动填充默认端口 `8123` 并提示“使用 ClickHouse HTTP 接口端口（默认 8123），请配置只读账号”；列表中以高亮方言徽章展示。`ds_manager` 出口统一将 CK 浮点 `NaN / Inf / -Inf` 清洗为 `null`、`Decimal` 转 `float`、`date / datetime / UUID` 转 `str`，对象 Dry-Run 采用 `EXPLAIN AST` 语法预检 + `LIMIT 0` 提取物理列名。

`configs/datasource_ck_trade_bundle.json` 是外部 JSON 配置包，无需修改代码、无需重启任何容器即可动态接入：

- 数据源 `ds_ck_trade`（`dialect=clickhouse`，`host=clickhouse-trade`，`port=8123`，`database_name=trade_ck`，只读账号 `ck_ro`，密码 Fernet 加密落库）；
- 复用通用 RLS 规则 `rls_desk`（`desk_id IN (:allowed_values)`，JWT 属性 `allowed_desk_ids`，`ADMIN` 与 `COMPLIANCE_OFFICER` 旁路）；
- 业务域 `dom_trade_flow`、2 个数据对象 `obj_trade_execution` / `obj_trade_flow_daily`（均绑定 `ds_ck_trade` 与 `rls_desk`），`N:M` 关联边按 `prod_code + trade_date + desk_id` 关联（编译器先按局部键预聚合防膨胀）；
- 12 个字段池（产品代码、台桌、交易日期、买卖方向[买入/卖出枚举]、交易员、交易员手机号、成交金额、手续费、资金流入、资金流出、净流入、手续费率），其中 `pool_trader_phone` 配置 `masking_rule=PHONE` 与 `unmask_roles=["ADMIN","COMPLIANCE_OFFICER"]`，`pool_fee_rate` 为衍生公式池：`ROUND(SUM(${pool_fee_amount}) * 10000.0 / NULLIF(SUM(${pool_trade_amount}), 0), 2)`（单位 bps，含 NULLIF 除零保护）。

通过网关 API 幂等灌入后（可参考 `tests/e2e/test_phase2_5_ck_e2e.py::_provision_ck_bundle`），先做连通性测试再立即问数：

```bash
# 连通性测试（SELECT 1 探活，返回 success/ok=true 与 clickhouse 延迟）
curl -X POST http://localhost:8080/api/v1/meta/datasources/ds_ck_trade/test \
  -H "Authorization: Bearer $TOKEN"

# 自然语言问数：sqlglot 将确定性 PG 语法转译为 ClickHouse 方言执行（衍生公式含 NULLIF 防除零）
curl -X POST http://localhost:8080/api/v1/query/ask \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <admin-or-user-jwt>" \
  -d '{"question":"查目前各产品的总成交金额、手续费和手续费率"}'
```

- 多轮追问（如“只看买入方向且排前 2 名”）返回 `intent_type=MODIFY_PREVIOUS` 并完整继承前序字段与条件；
- `mgr_a` / `mgr_b` 查询仅返回各自台桌 `DESK_A` / `DESK_B` 数据；`compliance_01` 命中 RLS 旁路与 `unmask_roles` 可见全台桌明文；
- 跨 PostgreSQL 与 ClickHouse 的联合提问被 `CrossDatasourceJoinError` 拦截（SSE 返回 `error.code=SQL_BLOCKED`）。

### 5.5 Phase 3A：三方言高阶算子、ECharts 交互、Python 沙箱与企业 IM 接入

#### 1) 三方言高阶分析算子（PG / MySQL 8.0 / ClickHouse 24.8）

`QueryDSL` 在完全向后兼容基础上新增 `comparisons`、`window_rank`、`rolling` 三个可选块与 `COMPLEX_ANALYSIS` 状态，确定性编译器基于 `dim_trade_calendar` 生成上期 CTE（当期/上期均强制注入 RLS），再经 `sqlglot` 转译为 PG / MySQL / ClickHouse 方言执行：

```bash
# 同比/环比（MOM/YOY/DOD）：输出上期值、变动额、防除零增长率与对比基准日
curl -X POST http://localhost:8080/api/v1/query/ask -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查目前权益类产品的产品名称、持仓份额及环比、同比变化"}'

# 分组 TopN（每个产品类型持仓份额前 2 名，组内 ROW_NUMBER() 排名）
curl -X POST http://localhost:8080/api/v1/query/ask -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查每个产品类型持仓份额前 2 名的产品名称和持仓份额"}'

# 滚动 5 交易日移动均值（底层 CTE 自动向前扩展 window_size-1 个交易日，外层裁切回展示区间）
curl -X POST http://localhost:8080/api/v1/query/ask -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查Y产品近 5 个交易日每日持仓份额及近 5 交易日均值"}'

# MySQL 8.0 零代码扩域：各部门信用敞口前 2 名及环比
curl -X POST http://localhost:8080/api/v1/query/ask -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查各部门信用敞口前 2 名及环比变化"}'

# ClickHouse 24.8：各交易台净流入前 2 名产品及环比（缺失上期产品因 join_use_nulls=1 返回 NULL 而非 0）
curl -X POST http://localhost:8080/api/v1/query/ask -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查各交易台净流入前 2 名的产品及环比变化"}'
```

- `comparisons` 示例：`[{"type":"MOM","pool_id":"pool_holding_share","agg":"SUM","output_mode":"RATE_AND_DIFF","alias_prefix":"持仓份额"}]`；`caliber_card.comparison_baseline_dates` 记录各类型对比基准日（如 MOM=`2026-11-18`、YOY=`2025-12-18`）；上期为 0 时增长率通过 `NULLIF(ABS(prev),0)` 安全返回 `null`。
- `window_rank` 示例：`{"partition_by":["pool_prod_type"],"order_by_pool_id":"pool_holding_share","agg":"SUM","direction":"DESC","top_n":2,"rank_alias":"类内排名"}`；与 `comparisons` 可组合（TopN + 环比）。
- `rolling` 示例：`[{"pool_id":"pool_holding_share","agg":"AVG","window_size":5,"unit":"TRADING_DAY","alias":"近5交易日均值"}]`。
- ClickHouse 只读查询在 `ds_manager` 逐查询强制下发 `join_use_nulls=1`，并在只读 profile 固定同值，确保 `LEFT JOIN` 缺失上期记录时返回 `NULL`。

#### 2) 智能图表推荐与 ECharts 交互（`cokeweb`）

- `cokeai` `POST /internal/v1/chart/recommend` 按确定性规则推荐 `line / bar / pie / combo / kpi / table_only`，返回 `ChartSpec`（`chart_type/title/x_axis/series/y_axes/reason`），并通过 SSE `result.chart_spec` 下发；
- 前端 `ChartRenderer.vue` 支持 `line/bar/pie/combo`（双 Y 轴）与 `kpi` 指标卡、`ResizeObserver` 自适应、折线/柱状/饼图一键切换与导出 PNG；
- `ChatView.vue` 新增“图表 / 表格 / 图表+表格”三态切换器、`PYTHON_SANDBOX` 紫色徽章、收藏问数与设为定时订阅快捷按钮；
- `SubscriptionView.vue` 提供我的收藏（立即重跑/删除）与定时推数订阅（快捷 Cron、多渠道、Webhook、启停、立即测试推送、历史日志与快照跳转）；
- `SnapshotView.vue` 对应哈希路由 `/#/snapshots/{snapshot_id}`：未登录访问自动跳转登录并记录 `redirect`，登录后回跳；展示冻结口径胶囊、ECharts 图表、表格、摘要、沙箱代码抽屉与“加载此口径继续追问”。

#### 3) Python 归因沙箱安全边界（`cokesandbox`）

- 容器在 `docker-compose.yml` 中仅挂载 `sandbox_net`（`internal: true`），不接入 `db_net` 或公网，无法解析 `postgres / mysql-risk / clickhouse-trade / redis`；
- 容器以非 root 用户 `sandboxuser` 运行，`read_only: true`、`tmpfs: ["/tmp"]`、`mem_limit: 256m`、`cpus: "0.5"`、`security_opt: ["no-new-privileges:true"]`；
- 执行前进行 AST 静态安全审计：仅允许 `pandas / numpy / math / statistics` 白名单导入，禁止相对/星号导入、双下划线属性访问及 `open / eval / exec / compile / __import__` 等危险名称；
- 独立子进程加载受限 `__builtins__`，强制 5 秒硬超时并终止进程；仅接收 `cokecatalog` 已过 RLS 且完成脱敏的 `rows_preview` / 数据快照；
- `cokeai` `POST /internal/v1/semantic/generate-analysis-code` 基于脱敏预览与归因目标生成 `def analyze(df: pd.DataFrame) -> dict`；`POST /api/v1/query/ask` 遇到 `COMPLEX_ANALYSIS` 时返回 `analysis_mode="PYTHON_SANDBOX"`、`sandbox_code`、`insights` 与图表推荐结果。

```bash
# 复杂净值波动率归因（近 10 交易日净值标准差前 2 名）
curl -X POST http://localhost:8080/api/v1/query/ask -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"查近 10 交易日净值波动率前 2 名"}'
```

#### 4) 企业 IM 接入指南（企微 / 钉钉 / 飞书 / Mock Webhook）

- `im_adapter.py` 统一封装四种渠道：`wecom`（Markdown 卡片）、`dingtalk`（ActionCard + HMAC-SHA256 加签）、`feishu`（Interactive Card）、`mock_webhook`（通用 JSON 卡片，本地 Mock Sink 接收）；
- 推卡固定包含：标题、白盒口径摘要（数据截止日 / 数据源 / RLS 权限范围）、Top 5 数据预览、核心解读与深链接 `{PUBLIC_WEB_URL}/#/snapshots/{snapshot_id}`；
- 回调 `POST /api/v1/im/callback/{channel}` 校验 `X-IM-Signature = hex(HMAC_SHA256(IM_CALLBACK_SECRET, raw_body))`（非法返回 `401`），按 `(channel, im_open_id)` 查 `im_user_binding` 映射平台用户；未绑定直接返回引导提示，绝不匿名放行；合法绑定后完整执行 RLS + 脱敏 + 图表 + 快照；
- 绑定管理 `GET/POST/DELETE /api/v1/im/bindings` 仅 `ADMIN` 可用，初始种子绑定：`mock_webhook/im_admin -> admin`、`im_mgr_a -> mgr_a`、`im_mgr_b -> mgr_b`；
- Mock Sink（`IM_MOCK_ENABLED=true` 开启）：`POST /api/v1/im/mock-sink`、`GET /api/v1/im/mock-sink/messages`、`DELETE /api/v1/im/mock-sink/messages`；
- 相关环境变量：`PUBLIC_WEB_URL=http://localhost:8080`、`IM_MOCK_ENABLED=true`、`IM_CALLBACK_SECRET=dev-im-secret`、`SANDBOX_URL=http://cokesandbox:8002`。

```bash
# 查看定时订阅推送到 Mock Sink 的完整卡片 JSON
curl http://localhost:8080/api/v1/im/mock-sink/messages
```

### 5.6 Phase 3B-1：血缘图谱、三方言自动巡检与熔断治理闭环

#### 1) 五级全链路血缘图谱与列级影响评估

- `lineage_service.py` 使用 `sqlglot` 解析 PostgreSQL / MySQL / ClickHouse 三方言数据对象 SQL（支持 CTE、子查询、别名、表达式与 `SELECT *` 传播），自动构建五级有向血缘：
  `PHYSICAL_TABLE -> DATA_OBJECT -> FIELD_POOL -> FORMULA_POOL -> SUBSCRIPTION / FAVORITE`；
- 对象、字段池、映射、关联边、订阅或收藏变更后自动刷新血缘，也可调用 `POST /api/v1/governance/lineage/rebuild` 强制全量重建；
- `GET /api/v1/governance/lineage/graph` 返回 `nodes/edges/node_count/edge_count`，支持 `domain_id` 与 `datasource_id` 过滤；每条边带 `relation_type`（`EXTRACTS_FROM / MAPS_TO / DERIVES_FROM / USED_BY`）与 `meta_json`；
- `POST /api/v1/governance/lineage/impact` 支持从物理表（可精确到 `column_name`）、数据对象或字段池出发评估变更影响，返回 `risk_level`（`LOW/MEDIUM/HIGH`）、命中对象/基础池/衍生公式池/订阅/收藏明细及 `affected_*_ids`；例如评估 `dws_prod_val_daily.holding_share` 会精准命中 `pool_holding_share -> pool_calc_nav` 及依赖订阅，不误报无关指标；
- `cokeweb` 管理员可见“血缘与巡检”标签页（`#/governance`，对应 `GovernanceView.vue` 与 `LineageGraph.vue`）可视图谱过滤、影响评估、巡检历史与告警通道管理；全部 `/api/v1/governance/*` 接口仅 `ADMIN` 可访问，`mgr_a` 等非管理员返回 `403`。

#### 2) 三方言只读自动巡检、熔断与 Prometheus 指标

- `inspection_service.py` 通过 `ds_manager.py` 的只读连接池对 PG / MySQL 8.0 / ClickHouse 24.8 执行结构干跑（单对象超时 `timeout_sec <= 10`，严禁写操作或全表扫描），校验物理表存在性、映射列缺失与列类型一致性，输出 `OK / DS_UNREACHABLE / SQL_SYNTAX_ERROR / TABLE_OR_COL_NOT_FOUND / MAPPED_COLUMN_MISSING / TYPE_MISMATCH / TIMEOUT`；
- 巡检任务由 `APScheduler` 按 `INSPECTION_CRON`（UTC cron，默认 `0 7 * * *`，即每日 07:00）调度，并通过 Redis `SETNX` 分布式锁避免多副本重复执行；可在 `.env` 覆盖后重建 `cokecatalog`：
  ```bash
  # .env 示例：每天 UTC 02:30 巡检
  INSPECTION_CRON=30 2 * * *
  docker compose up -d --force-recreate cokecatalog
  ```
  非法的 `INSPECTION_CRON` 会记录警告并回退默认值 `0 7 * * *`；
- 巡检将对象健康状态落库为 `HEALTHY / WARNING / BROKEN`，并记录到 `meta_inspection_run` 与 `meta_inspection_item`（含列快照、缺失列、类型差异及受影响池/订阅）；`POST /api/v1/governance/inspection/run` 支持全量、单对象（`object_id`）或单数据源（`datasource_id`）手动触发；`GET /api/v1/governance/inspection/summary` 按 `postgres / mysql / clickhouse` 聚合健康概览，`GET /api/v1/governance/inspection/runs` 分页查询历史批次；
- `/metrics` 暴露 `chatbi_object_health_status{ds_id,dialect,object_id}`（`1=HEALTHY / 0=WARNING / -1=BROKEN`）、`chatbi_broken_objects_count{dialect}` 与 `chatbi_inspection_runs_total`；`infra/prometheus/alert_rules.yml` 内置 `ChatbiObjectBroken`、`ChatbiObjectUnhealthy`、`ChatbiInspectionRunFailed` 三条告警规则。

#### 3) 治理告警通道接入（防风暴 + Fernet 加密）

- 告警通道 CRUD：`GET/POST /api/v1/governance/alert-channels`、`GET/PUT/DELETE /api/v1/governance/alert-channels/{channel_id}` 与 `POST /api/v1/governance/alert-channels/{channel_id}/test`；支持 `wecom / dingtalk / feishu / mock_webhook`；
- `webhook_url` 与 `sign_secret` 复用 `app/security/crypto.py`（Fernet）加密落库，GET 接口恒返回掩码 `******` 并附带 `has_webhook_url / has_sign_secret` 标志，明文永不出库；
- 仅当对象健康状态发生跃迁时触发 IM 告警：`HEALTHY/WARNING -> BROKEN` 推送【紧急熔断告警卡】，`BROKEN -> HEALTHY` 推送【恢复自愈通知卡】，重复巡检不会重复刷屏；`notify_on_broken / notify_on_recovery / is_enabled` 可按通道控制；
- `IM_MOCK_ENABLED=true` 时启动自动幂等写入默认 `mock_webhook` 通道“本地 Mock Sink 告警通道”，可直接在 `GET /api/v1/im/mock-sink/messages` 查看治理告警卡片 JSON。

#### 4) 自动熔断、备选映射故障转移与前台优雅降级

- 巡检判定 `BROKEN` 后，内部快照 `/internal/v1/meta/snapshot` 仅保留健康可用字段池，并附带 `broken_pools` 推送至 `cokeai` 的 `/internal/v1/index/reload`（`cokeai` 仍不直连任何数据库或 Redis）；
- 问数命中失效字段池时，SSE 返回 `event: maintenance_degraded`（含 `trace_id / status: MAINTENANCE_DEGRADED / message / degraded_pools`）并随后发送 `event: done`（`exec_status: DEGRADED`），前端 `DegradedNoticeCard.vue` 展示维护提示；
- `sql_router.py` Layer 1 过滤 `BROKEN` 对象；若字段池存在健康备选映射，自动故障转移至备选对象正常出数，并在 `caliber_card.failover_notes` 记录 `pool_id / from_obj_id / to_obj_id`；
- 定时订阅执行前检查依赖对象健康态，命中熔断时阻断执行并记录 `push_status=FAILED`、`error_msg="依赖指标已熔断维护"`、`row_count=0`、`snapshot_id=null` 的治理失败日志，不发送脏数据卡片；
- 上游列名还原后再次巡检，对象自动恢复 `HEALTHY` 并推送恢复通知，问数与订阅恢复正常。

```bash
# 重建全量血缘并查看图谱（仅 ADMIN）
curl -X POST http://localhost:8080/api/v1/governance/lineage/rebuild -H "Authorization: Bearer $TOKEN"
curl "http://localhost:8080/api/v1/governance/lineage/graph?datasource_id=ds_ck_trade" -H "Authorization: Bearer $TOKEN"

# 列级变更影响评估：模拟 dws_prod_val_daily.holding_share 变更
curl -X POST http://localhost:8080/api/v1/governance/lineage/impact \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"node_type":"PHYSICAL_TABLE","node_id":"dws_prod_val_daily","column_name":"holding_share"}'

# 手动触发三方言全量巡检并查看概览
curl -X POST http://localhost:8080/api/v1/governance/inspection/run \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"trigger_type":"MANUAL"}'
curl http://localhost:8080/api/v1/governance/inspection/summary -H "Authorization: Bearer $TOKEN"
curl "http://localhost:8080/api/v1/governance/inspection/runs?page=1&page_size=5" -H "Authorization: Bearer $TOKEN"

# 查看/创建治理告警通道并发送测试卡片
curl http://localhost:8080/api/v1/governance/alert-channels -H "Authorization: Bearer $TOKEN"
curl -X POST http://localhost:8080/api/v1/governance/alert-channels \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"channel_name":"值班群","channel_type":"mock_webhook","webhook_url":"https://example.com/alert-hook","sign_secret":"change-me","notify_on_broken":true,"notify_on_recovery":true,"is_enabled":true}'

# 查看 Prometheus 治理指标与告警规则
docker exec cokecatalog python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())" | grep chatbi_
```

### 5.7 Phase 3B-2：标注回流、黄金集回归评测与 27B LoRA 域提效

- **数据飞轮**：线上问数审计（含 `model_version / prompt_mode / prompt_tokens / completion_tokens / annotation_status`）→ 审计日志在线校正 Bad Case → 一键沉淀 `ai_golden_dataset` 与 `meta_few_shot` → 按业务域/`TRAIN`/`EVAL` 导出带 PII 清洗且与线上 Prompt 字节级一致的微调 JSONL → 27B LoRA SFT → vLLM 多 Adapter 挂载 → `EVAL` 黄金集离线双版本回归评测 → `ai_model_route` 业务域定向/全局权重灰度热切流 → 线上 AB 指标聚合与一键回滚；
- **元数据迁移（`phase3b_2.sql`）**：扩展 `query_audit_log` 遥测与标注列，新增 `ai_golden_dataset`、`ai_eval_run`、`ai_eval_item`、`ai_model_route`；预置 `base-27b`（`FULL`/兜底）与 `lora-finance-v1`（`COMPACT_LORA`/权重 0）两条路由，以及 8 条跨业务域（产品持仓、合规限额公式、MySQL 信用风险、ClickHouse 交易流水与多轮追问）种子黄金用例（4 `TRAIN` + 4 `EVAL`）；
- **在线校正与脱敏导出（`annotation_service.py`）**：`/api/v1/modelops/audit/{audit_id}/validate-dsl` 执行 Pydantic → `sql_router` → `sql_compiler` 干跑编译（不执行、不改业务数仓）；`/annotate` 保存标注并可同时沉淀黄金集与 Few-Shot 并异步热刷新 cokeai；`/golden` 支持 CRUD 与筛选；`GET /api/v1/modelops/golden/export-jsonl` 支持 `openai` / `sharegpt`、`FULL` / `COMPACT_LORA`、`TRAIN` / `EVAL` 流式导出，自动将手机号/身份证号/邮箱替换为 `[PHONE_REDACTED]` / `[ID_REDACTED]` / `[EMAIL_REDACTED]`（同步清洗 `question` 与 `expected_dsl_json` 字面量）；
- **双模式 Prompt 与多 LoRA 分流（`cokeai`）**：`prompt_builder.py` 统一 `FULL` 与紧凑签名 `COMPACT_LORA`（`pool_id|名称|类型|枚举`，移除冗长教学与 Few-Shot）；`POST /internal/v1/prompt/preview` 返回与线上推理一致的 `system_prompt / user_prompt / estimated_tokens`；`model_router.py` 按 `force_model_version > domain_pinning > 全局 traffic_weight 确定性分流（sha256(routing_key) % total_weight） > is_fallback` 选路；OpenAI/vLLM 模式以路由的 `adapter_model_name` 请求模型并透传真实 Token，Adapter 异常自动回退兜底基座重试一次；`/metrics` 暴露 `cokeai_llm_requests_total`、`cokeai_llm_tokens_total`、`cokeai_llm_latency_seconds`（带 `model_version / prompt_mode` 标签）；
- **离线回归评测与 AB 指标（`evaluation_service.py` / `model_routing_service.py`）**：`compare_dsl_equivalence` 忽略展示别名与同级 `AND` 条件顺序，严格比对 `status / select(pool_id,agg) / filters / time_range / order_by / limit / comparisons / window_rank / rolling` 并输出可读 `diff_summary`；`POST /api/v1/modelops/eval/run` 拉取 `VERIFIED` 黄金用例逐题调用模型、语义等价比对与 SQL 试编译，结果落库 `ai_eval_run / ai_eval_item`；`/api/v1/modelops/routes` CRUD 校验至少保留一个启用兜底路由并在保存后自动热同步 cokeai；`GET /api/v1/modelops/ab-metrics` 按 `model_version + prompt_mode` 聚合请求量、成功率、点赞率、P50/P95 延迟、平均 Token 与相对 `base-27b` 的 Token 节省率；
- **前端（`cokeweb`）**：审计日志页支持“仅看点踩 / 异常 / 未审核”筛选与 `DslCorrectionDrawer.vue` 在线校正抽屉；管理员专属“标注与模型提效”页（`ModelOpsView.vue`）包含黄金集与 JSONL 导出、离线评测双批次 ECharts 对比与逐题 Diff、模型路由卡片与 AB 指标看板；
- **27B LoRA 微调与部署模板（`infra/finetune/`）**：`llamafactory_lora_27b.yaml`（`lora_rank: 16 / lora_alpha: 32 / bf16: true / cutoff_len: 4096`，消费导出的 OpenAI JSONL）、`vllm_multi_lora.env.example`（`--enable-lora --max-lora-rank 32 --lora-modules base-27b=... lora-finance-v1=...` 与 cokeai 对接）、`README_FINETUNE.md`（导出 → 训练 → 挂载 → EVAL 评测 → 灰度放量 SOP）；`infra/prometheus/alert_rules.yml` 新增 `CokeAIHighLatency` 与 `CokeAIAdapterErrorRate` 告警；
- **安全红线**：启用 LoRA 与 `COMPACT_LORA` 绝不跳过动态 JSON Schema 校验、熔断池拦截、RLS 行级注入与脱敏前置；`cokeai` 始终零数据库/零 Redis 直连；全部 `/api/v1/modelops/*` 仅 `ADMIN` 可访问（非管理员 `403`）。

```bash
# 管理员登录
TOKEN=$(curl -s -X POST http://localhost:8080/api/v1/auth/sso/mock-login \
  -H "Content-Type: application/json" -d '{"user_id":"admin"}' | jq -r .access_token)

# 导出 TRAIN 脱敏微调 JSONL（COMPACT_LORA）
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8080/api/v1/modelops/golden/export-jsonl?split=TRAIN&fmt=openai&prompt_mode=COMPACT_LORA" \
  -o golden_train.jsonl

# 离线双版本回归评测
curl -X POST http://localhost:8080/api/v1/modelops/eval/run \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"run_name":"eval-base","model_version":"base-27b","split":"EVAL"}'
curl -X POST http://localhost:8080/api/v1/modelops/eval/run \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"run_name":"eval-lora","model_version":"lora-finance-v1","split":"EVAL"}'

# 热切换路由权重（无需重启）与 AB 指标
curl -X PUT http://localhost:8080/api/v1/modelops/routes/lora-finance-v1 \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"traffic_weight":50,"domain_pinning":["dom_limit"]}'
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8080/api/v1/modelops/ab-metrics?days=7"
```

更多微调与灰度 SOP 见 `infra/finetune/README_FINETUNE.md`。

### 5.8 Phase 4：万级离线数据集全链路测试与基线验收

- **确定性离线造数（`scripts/phase4_datagen/generate_offline_data.py`）**：固定种子 `20261220`（`numpy.random.default_rng` + `Faker('zh_CN')`），按「交易日历 → 维表 → 事实表 → 派生表」生成 12 张表 / 112,276 行（业务表 111,180 行：PG 60,036 + CK 52,240），每表输出 `.parquet` 与 `.csv`，并生成 `datasets/phase4_offline/manifest.json`（行数、SHA256、6 类埋点样本）；`verify_offline_data.py` 校验外键闭环、账实相符（`aum = round(nav * holding_share, 2)`、CK 汇总误差 `< 1e-6`）与 6 类埋点；
- **高速批量灌库与可逆还原（`scripts/phase4_datagen/load_pg_ck.py`）**：
  - `--reset`：应用 `ddl_phase4_pg.sql`（外键/复合索引/只读授权）与 `ddl_phase4_ck.sql`（MergeTree 按月分区），PG 使用 `COPY ... FROM STDIN`、CK 使用 `clickhouse-connect insert_df` 灌入 11.2 万行（总耗时约 1.2s），并写入 `datasets/phase4_offline/load_timings.json`；
  - `--verify-only`：使用 `wh_readonly` / `ck_ro` 比对两库实时行数与 `manifest.json` 100% 一致；
  - `--restore-lite`：清理 Phase 4 表后调用 `init_seed.py` 与 `infra/clickhouse/init_trade.sql` 一键还原 Phase 1～3B 轻量种子；
  - 安全隔离：`wh_readonly` 与 `ck_ro` 保持严格只读（SELECT 正常，INSERT/DELETE/DROP/DDL 全部拒绝）；ClickHouse 另设仅灌库使用的 `ck_admin`（`infra/clickhouse/users.d/admin_user.xml`）；本地直连需使用 `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres clickhouse-trade` 暴露 5432/8123；
- **零代码元数据配置包（`configs/phase4/phase4_full_meta_bundle.json` + `scripts/phase4_datagen/apply_meta_bundle.py`）**：通过网关 `/api/v1/meta/*` 幂等导入 4 业务域（`dom_product / dom_limit / dom_trade_flow / dom_org_security`）、12 数据对象、113 基础字段池 + 11 衍生公式池、132 映射、12 关联边、3 条 RLS（`rls_manager / rls_desk / rls_dept`）、7 处 PII 脱敏列、3 个高基数 ES 实体索引（`idx_product=120 / idx_security=200 / idx_limit_rule=80`）与多域 Few-Shot；完成后自动重建血缘、触发三方言巡检（12/12 HEALTHY）并同步 cokeai/ES；
- **80 题黄金题库与双层真值对账（`tests/phase4/golden_questions_80.json`、`build_ground_truth.py`、`test_phase4_accuracy.py`）**：覆盖单表 0-JOIN、多表 Steiner 公共水位线、N:M 预聚合防膨胀、衍生公式与 `limit_cap=0`、YoY/MoM/分组 TopN/滚动窗口（含 CK `join_use_nulls=1` 空基期）、多轮条件继承、ES 消歧与 0 结果归因、RLS/PII 脱敏、CK 高频聚合与跨库拦截 9 大维度；Layer 1 将 `expected_dsl` 发往 `POST /api/v1/query/rerun-dsl` 与直连底库真值逐行逐列对账（浮点容差 `1e-4`），Layer 2 走 `POST /api/v1/query/ask/stream` 输出分维度自然语言准确率；
- **ModelOps 回归与性能基线（`tests/phase4/test_phase4_perf.py`）**：批量导入 80 题至 `ai_golden_dataset`（`split=EVAL`、`tags=['phase4_110k']`），对比 `base-27b`（FULL）与 `lora-finance-v1`（COMPACT_LORA）语义等价率/SQL 编译通过率/Token 节省率；单并发冷/热查询覆盖 PG N:M、公式聚合、分组 TopN、CK 4 万行行业/台桌聚合、CK 1.2 万行环比+滚动均值（冷查询底库 P95 < 500ms、热查询命中缓存端到端 P95 < 50ms）；20 并发 100 次混合请求验证成功率 100%、0 缓存串台/0 RLS 越权、容器无重启/OOM；自动生成 `docs/phase_4/PHASE4_TEST_REPORT.md`。

```bash
# 1) 确定性离线造数 + 校验（产出 datasets/phase4_offline/ 12 表 + manifest.json）
python scripts/phase4_datagen/generate_offline_data.py
python scripts/phase4_datagen/verify_offline_data.py

# 2) 暴露本地端口（首次）并高速灌入 11.2 万行（或 --verify-only 行数比对）
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres clickhouse-trade
python scripts/phase4_datagen/load_pg_ck.py --reset
python scripts/phase4_datagen/load_pg_ck.py --verify-only
python -m pytest tests/phase4/test_phase4_load.py -v

# 3) 零代码导入全量元数据并触发血缘/巡检/ES 同步
python scripts/phase4_datagen/apply_meta_bundle.py
python -m pytest tests/phase4/test_phase4_meta_gov.py -v

# 4) 生成 80 题绝对真值并执行双层真值对账
python tests/phase4/build_ground_truth.py
python -m pytest tests/phase4/test_phase4_accuracy.py -v

# 5) ModelOps 双版本回归 + 单/20 并发性能压测 + 自动生成验收报告
python -m pytest tests/phase4/test_phase4_perf.py -v
# 报告：docs/phase_4/PHASE4_TEST_REPORT.md

# 6) 一键还原 Phase 1～3B 轻量种子（保障前序回归测试可随时执行）
python scripts/phase4_datagen/load_pg_ck.py --restore-lite
```

### 5.9 Phase 5A：极简浅色底座、可切导航布局、实时流程图与业务可解释性

- **极简浅色设计系统（`cokeweb/src/style.css`）**：统一 `#F8FAFC` 画布 / `#FFFFFF` 卡片 / `#E2E8F0` 细边框 / `#0F172A` 主文字 / `#64748B` 辅助灰 / `#2563EB` 品牌蓝 CSS 变量，细窄柔和滚动条与 `.tabular-nums` 等宽数字工具类；全站页面统一使用 `PageHeader` 展示标题与 12px 灰色功能导语。
- **3 种可热切导航布局（`src/stores/layout.ts` + `src/components/AppShell.vue`）**：`100vh` 锁定视口，仅主内容区独立滚动；支持 `left`（224px 常驻侧栏，可折叠为 64px 图标窄栏 + Tooltip）、`drawer`（极简顶栏 + 汉堡滑出遮罩抽屉，ESC/点击外部关闭）、`top`（顶部通栏一级导航 Tab）三种模式一键切换，状态持久化至 `localStorage`；保持 RBAC 菜单可见性（普通用户仅“智能问数 / 收藏与订阅”，ADMIN 额外可见治理与模型提效模块）。
- **SSE 5 步实时执行流程图（`ExecutionFlow.vue` + `queryStream.ts`）**：后端 `event: stage` 富负载按 `SEMANTIC_PARSE → ROUTE_AND_GUARD → CALIBER_AND_AUTH → DATA_EXECUTION → VISUAL_AND_EXPLAIN` 推送；前端实时展示蓝色脉冲节点、递增秒表、业务人话摘要与分支徽章（`多轮继承` / `N:M 防膨胀` / `水位线对齐` / `缓存命中` / `Python 沙箱` / `敏感列脱敏` 等），整轮完成后自动折叠为耗时摘要条，支持展开回看每步耗时与详情标签；同时保留旧 `step/stage/message` 字段向后兼容。
- **固定问数工作区与多轮透明化（`ChatView.vue` + `ActiveContextBar.vue` + `TermSuggestPopover.vue`）**：左侧会话列表固定、底部输入区固定、仅中间消息流独立滚动；空会话展示按业务域分组的浅色场景卡片；输入框上方常驻多轮生效口径条（支持单条件剔除与一键重置上下文）；键入 `/` 防抖调用 `GET /api/v1/query/suggest-terms` 联想健康字段池与衍生公式（支持 ↑↓ 选择、Enter 插入与灰色口径提示，自动过滤熔断指标）。
- **人话版《取数说明书》与可微调口径胶囊（`CaliberCapsule.vue`）**：默认展示数据来源与时效、计算防错说明（N:M 防膨胀 / 半可加保护 / 衍生公式中文算式）、安全与权限范围（RLS 范围 + 脱敏列）；时间区间、筛选条件与 TopN 渲染为可点击胶囊，轻量 Popover 修改后直接调用 `/api/v1/query/rerun-dsl` 免 LLM 重查；折叠区收纳带一键复制的 SQL / JSON DSL 与各阶段耗时分布。
- **金融级数据表格（`DataTable.vue`）**：表头吸顶与首列冻结、数值列右对齐 + `tabular-nums` 千分位、收益/环比/同比/涨跌/净流入类指标默认国内金融红涨绿跌并可开关切换；工具栏支持复制表格（TSV）与导出 Excel/CSV（UTF-8 BOM）。
- **0 结果急救与追问胶囊（`ZeroResultCard.vue` + `ChatView.vue`）**：基于 0 结果归因自动生成「放宽时间范围至近 30 天重查」「移除当前筛选条件重查」等一键急救按钮；每条成功回答底部生成「按类型看环比」「只看前 5 名」「切换图表视图」等上下文追问胶囊，点击直接驱动多轮对话或视图切换。
- **回归测试**：`pytest ChatbiPlatform/cokecatalog/tests/test_phase5a_sse_suggest.py tests/e2e/test_phase3b_2_e2e.py -v`；前端 `cd ChatbiPlatform/cokeweb && npm run type-check && npm run build`。

### 5.10 Phase 6A：多轮上下文改写、会话治理与语义字段建模配置台

- **多轮上下文独立改写（`cokeai`）**：新增 `app/services/rewrite_service.py`，第 2 轮起先将上一轮问题、上一轮 DSL 摘要与本轮追问改写为上下文独立问句再送入完整字段池召回；首轮零额外改写延迟。Mock 模式提供确定性规则改写（分组/同比环比、追加筛选、剔除、TopN、换时间、切换新话题等），OpenAI/vLLM 模式可通过 `REWRITE_MODEL_NAME` 指定轻量改写模型，异常自动回退规则。软歧义（如按类型分组时保留明细列 vs 仅按类型汇总）默认返回最高置信度 `READY` 口径，并在 `alternative_interpretations` 附带中文切换标签与备选 DSL；硬歧义仍返回 `NEED_CLARIFICATION`。
- **多轮透明化与软歧义轻切换（`cokeweb`）**：`ExecutionFlow.vue` 第 1 步展示“已结合上轮理解为：`<rewritten_question>`”；结果卡片顶部新增 `AlternativeBar.vue` 备选口径胶囊条，点击直接调用 `/api/v1/query/rerun-dsl` 秒级重算并支持恢复默认口径。
- **历史会话治理与独立会话管理器**：`phase6a.sql` 持久化 `chat_session`（归档/置顶/软删除/轮次数/首轮问题）并兼容回填存量 Redis 会话；`GET /api/v1/sessions` 支持 `status=active/archived/all`、标题与首轮问题搜索、分页及 `is_pinned DESC, updated_at DESC` 排序；新增 `PATCH /api/v1/sessions/{session_id}` 与 `POST /api/v1/sessions/batch`（`ARCHIVE/UNARCHIVE/DELETE`），归档/软删除同步清理 Redis 活跃上下文 Key，**绝不级联删除 `query_audit_log` 与 `query_snapshot`**。前端侧边栏按“置顶 / 今天 / 近 7 天 / 更早”分组并支持悬停置顶/重命名/归档/删除，底部“管理全部会话”打开 `SessionManagerModal.vue`（搜索、状态筛选、多选与批量归档/恢复/删除）。
- **禁 `SELECT *` 与三方言注释展开**：`ds_manager.get_table_column_comments()` 从 PostgreSQL `pg_description` / MySQL `COLUMN_COMMENT` / ClickHouse `system.columns` 提取原生列注释；`sql_expander.py` 通过 `sqlglot` 检测最外层与子查询 `SELECT * / t.*`（不误伤 `COUNT(*)`），`POST /api/v1/meta/objects/inspect-and-expand-sql` 返回带 `/*字段注释*/` 的显式投影与列元信息；新建/编辑 `meta_data_object` 若含 `SELECT *` 返回 `400` 强拦截。
- **语义字段一站式配置台**：`POST /api/v1/meta/objects/{object_id}/import-semantic-fields` 解析显式 SQL 输出列与注释，一键批量创建/同步 `LOCAL_FIELD` 语义字段与主映射（重复导入仅同步注释、不覆盖人工同义词）并自动刷新血缘与 `cokeai` 快照；`meta_field_pool` 扩展 `scope_type`、`owner_object_id`、`column_comment`，支持将单表语义字段升级/关联为 `SHARED_POOL` 跨表公共池。前端 `MetaAdminView.vue` 接入 `SqlExpandConfirmModal.vue`（`SELECT *` 展开确认预览）与 `SemanticFieldStudio.vue`（行内维护业务语义、角色/默认聚合、脱敏规则与公共池绑定）。
- **验收命令**：
  ```bash
  # 后端单元/集成验收
  pytest ChatbiPlatform/cokeai/tests/test_phase6a_rewrite.py -q
  pytest ChatbiPlatform/cokecatalog/tests/test_phase6a_orchestrator.py ChatbiPlatform/cokecatalog/tests/test_phase6a_session_mgmt.py ChatbiPlatform/cokecatalog/tests/test_phase6a_semantic_fields.py -q
  # 前端类型检查与生产构建
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 全栈 10 项黑盒 E2E 与前序回归
  docker compose up --build -d
  pytest tests/e2e/test_phase6a_e2e.py tests/e2e/test_phase3b_2_e2e.py -v
  ```

### 5.11 Phase 6B：三路混合 RAG、ES 8.x 多版本 Alias 留优、图拓扑补全与 `bge-small` 微调

- **ES 8.x 多版本向量索引与 Alias 留优（`cokecatalog`）**：`phase6b.sql` 新增 `rag_index_version` / `rag_eval_run` / `rag_eval_item` 治理表；`rag_index_service.py` 将活跃且未熔断语义字段（含 `LOCAL_FIELD` 与 `SHARED_POOL`）拼装为富语义卡片，写入独立物理索引 `coke_semantic_{version_id}`（`embedding` 为 `dense_vector` cosine 映射），通过单次 `_aliases` 请求原子切换线上别名 `coke_semantic_active`，支持历史 `READY` 版本秒级回滚、`is_best` 历史最佳留存、删除线上版本 `400` 保护及历史版本物理索引同步清理。全部 `/api/v1/rag/*` 管理接口仅 `ADMIN` 可访问。
- **三轨 Embedding / Reranker（`cokeai`）**：`embedding_service.py` 与 `reranker_service.py` 支持 `local`（惰性加载并按模型名缓存 `SentenceTransformer` / `CrossEncoder`，支持本地微调权重目录）、`openai_api` / `api`（外部兼容 `/v1/embeddings`、`/v1/rerank`）与 `mock`（确定性字符 n-gram + 金融词根投影 / 精确词覆盖 + 同义词 + RRF 先验分）三模式切换；`cokeai` 保持零数据库、零 Redis 驱动依赖。
- **三路混合召回 + RRF + Rerank + 关系网图拓扑补全**：`cokecatalog` 快照新增 `relations`（`meta_object_relation`）、`objects`（主键/关联键/时间水位列/RLS 列与字段映射）、字段池 `object_ids` 与当前活跃 ES 别名配置；`graph_completion.py` 基于 `PREFERRED` 权重更低的关系图计算多对象最小连通子图，自动补齐桥接关联键、公共时间水位列、主键与 RLS 列（紫色「图补全」徽章）并生成 Prompt 关系提示，严格跳过熔断对象/字段池；`recall_service.py` 并发执行 BM25（`pool_name^3 / synonyms^2.5 / card_text`）、ES 8.x KNN 与实体值/枚举值反查，RRF 融合后精排并图补全，保留 `/internal/v1/rag/debug-recall` 全分路诊断，ES 不可用时自动回退旧本地 BM25 召回。
- **离线 Recall@K 评测与脱敏三元组挖掘**：`rag_eval_service.py` 从黄金集 `expected_dsl_json` 自动提取 `select / filters / order_by / comparisons / window_rank / rolling` 标准字段池，逐题调用 `/internal/v1/rag/debug-recall` 产出 `Recall@5`、`Recall@10`、`MRR`、`NDCG@10` 与平均延迟并落库，回写版本 `metrics_json`，支持 `auto_mark_best` 严格优于历史所有版本自动留优；三元组导出遍历 VERIFIED 黄金集与 CORRECTED 审计日志，以富语义卡片为正样本、误召回卡片为难负样本，复用 PII 清洗器脱敏手机号/身份证号/邮箱后流式输出 JSONL。
- **前端「RAG 索引与召回评测中心」（`cokeweb`）**：管理员专属导航 `RagOpsView.vue` 提供三个页签：索引版本列表与构建弹窗/离线评测/设为最佳/线上切换二次确认/删除保护/导出三元组；离线评测历史批次勾选双版本 ECharts 柱状图对比（Recall@5、Recall@10、MRR、NDCG@10）与未命中题目逐题明细；`RecallDebugSandbox.vue` 可视化 BM25、向量 KNN、实体值反查、RRF + Rerank 最终 Top K 得分及紫色「图补全」关联键/水位列与关系提示。
- **`bge-small-zh-v1.5` 轻量微调模板与本地向量网关（`infra/finetune/embedding/`）**：`train_bge_small.py` 使用 `MultipleNegativesRankingLoss` 读取平台三元组 JSONL，支持 CPU 或单卡 GPU 微调并保存权重目录；`serve_embedding_api.py` 可使用宿主机 `F:\ai\st-env` 加载 `F:\models\bge-small-finance-v2` 提供 OpenAI 兼容 `/v1/embeddings` 网关；`redeploy.py` 已集成网关生命周期（`python redeploy.py gateway` 单独重启，`redeploy/start/restart/stop` 在涉及 `cokeai` 时自动联动）；`README_EMBEDDING_FINETUNE.md` 记录完整 SOP。
- **验收命令**：
  ```bash
  # 后端单元验收
  pytest ChatbiPlatform/cokecatalog/tests/test_phase6b_index_version.py -q
  pytest ChatbiPlatform/cokeai/tests/test_phase6b_embedding_rerank.py -q
  pytest ChatbiPlatform/cokeai/tests/test_phase6b_hybrid_rag.py -q
  pytest ChatbiPlatform/cokecatalog/tests/test_phase6b_eval_triplets.py -q
  # 前端契约刷新、类型检查与生产构建
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 全栈 10 项黑盒 E2E 与 Phase 6A 回归
  LLM_MODE=mock docker compose up --build -d
  pytest tests/e2e/test_phase6b_e2e.py tests/e2e/test_phase6a_e2e.py -v
  ```

### 5.12 Phase 7A：双层资产本体建模底座、标准字典/主数据别名与前端五大分组重构

- **资产本体数据库迁移（`cokecatalog/app/db/migrations/phase7a.sql`）**：幂等创建业务实体 `meta_entity`、1:N 实体-物理对象绑定 `meta_entity_object_binding`、业务实体关系白名单 `meta_entity_relation`、标准字典 `meta_dictionary` / `meta_dictionary_item` / `meta_dict_physical_override`、主数据值源 `meta_master_value_source` 与企业别名 `meta_master_alias`，扩展 `meta_field_pool.entity_id` / `dict_id`；并通过部分唯一索引 `uq_entity_ds_anchor` 从数据库层根绝同实体同数据源双 `ANCHOR`。
- **1:N 实体挂载四条防呆铁律**：同一实体在同一数据源最多 1 张 `ANCHOR` 主表（其余仅可 `SNAPSHOT` / `WIDE_COPY`）；挂载对象必须包含实体唯一业务键列且物理类型兼容，否则 `400` 拦截；粒度裂变表（逐笔成交 `exec_id`、申赎流水 `flow_id`）建为独立 `EVENT` 实体并通过实体关系连线；物理挂载按 `datasource_id` 严格分桶隔离。
- **后端资产服务与路由**：`entity_service.py` 实现实体/绑定/关系 CRUD、按数据源分桶详情与物理映射反查总览 `get_mapping_overview`（自动标记未绑定实体的孤立物理对象）；`dictionary_service.py` 支持字典项同义词与 `object_id > datasource_id > default_physical_value` 物理值覆盖优先级，以及正反向翻译预览 `preview_translation`；`master_value_service.py` 通过 `ds_manager` 只读拉取高基数主数据列并合并企业别名写入 ES 实体值索引（`chatbi_master_value_<entity_id>`）。`/api/v1/assets/*` 与 `/api/v1/mapping/overview` 全部强制 `ADMIN` 角色；`/internal/v1/meta/snapshot` 扩展下发 `entities`、`entity_relations`、`dictionaries`、`master_value_sources`、`master_aliases`，`cokeai` 与 `cokesandbox` 维持零数据库直连与网络隔离。
- **前端五大一级分组重构（`cokeweb`）**：`src/router/index.ts` 统一注册 **问数分析 / 数据资产管理 / 数据映射管理 / 治理与安全中心 / AI 与召回中心** 5 大分组并兼容旧 Hash 路由自动重定向（如 `#/meta → #/mapping/objects`、`#/meta/rls → #/governance/security-policy`）；`AppShell.vue` 适配左侧常驻折叠组、悬浮抽屉与顶部通栏悬浮下拉子菜单 3 种布局；`CommandPalette.vue` 支持 `Ctrl/Cmd + K` 快捷跳转。
- **治理安全归口与物理映射总览**：新增 `SecurityPolicyView.vue` 承接原元数据后台的 RLS 规则与敏感列脱敏策略，归入「治理与安全中心 → 安全与权限策略」；`MappingOverviewView.vue` 支持按 PG / MySQL / ClickHouse 筛选，展示对象绑定实体角色徽章、语义字段数、字典数、健康态及孤立表「去绑定实体」快捷跳转。
- **数据资产管理五大视图**：`EntityView.vue` + `EntityBindingModal.vue` 展示实体卡片与按数据源分桶的 ANCHOR/SNAPSHOT 挂载并实时提示 1:N 防呆规则；`EntityRelationView.vue` + `EntityRelationCanvas.vue` 基于 Vue Flow 以业务实体为节点、支持拖拽连线与同对实体多角色平行胶囊连线；`SemanticFieldView.vue` 承接语义字段配置台与衍生公式管理并新增所属业务实体与标准字典绑定；`DictionaryView.vue` 左右分栏维护字典项同义词、分数据源/对象覆盖矩阵与正反向翻译实时测试条；`MasterValueView.vue` 管理 ES 同步源、角色字段池及企业简称别名批量粘贴导入与一键同步 ES。
- **验收命令**：
  ```bash
  # 后端单元验收
  pytest ChatbiPlatform/cokecatalog/tests/test_phase7a_ontology_migration.py ChatbiPlatform/cokecatalog/tests/test_phase7a_entity_api.py ChatbiPlatform/cokecatalog/tests/test_phase7a_dict_master.py -q
  # 前端契约刷新、类型检查与生产构建
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 全栈黑盒 E2E 与前序回归
  docker compose up --build -d
  pytest tests/e2e/test_phase7a_e2e.py tests/e2e/test_phase6a_e2e.py -v
  ```

### 5.13 Phase 7B：值级锚定消歧、严格单库实体图下降编译与双向枚举翻译

- **值级锚定与角色消歧引擎（`cokeai`）**：新增 `app/services/value_grounding_service.py`，在 `/internal/v1/index/reload` 接收 `dictionaries / master_value_sources / master_aliases / entity_relations` 并用按词长降序的最长匹配倒排词典实现：低基数标准字典精确匹配（如 `做多/买进/建仓 → dict_trade_side:BUY 买入`）；高基数主数据别名反查与规范值识别（内存别名优先，ES 只读主数据索引兜底）及基于实体关系触发词（如 `托管/托管行 → pool_custodian_bank`、`发行/发行人 → pool_issuer_name`）的局部窗口角色消歧。零触发词且主体绑定多角色时返回 `status=NEED_ROLE_CLARIFICATION` 与 `role_options`，不猜测字段。
- **召回提权与调试诊断**：`recall_service.py` 在混合召回前运行值级锚定，将命中 `pool_id` 作为高优先级 value 分路注入 RRF 并在最终 Top K 强制置顶；`/internal/v1/rag/debug-recall` 新增 `value_grounding` 诊断明细（字典命中、主数据归一、角色触发词与候选角色）；`llm_service.py` 将 `(pool_id = logical_code / canonical_value)` 强提示写入 Prompt，并在角色真正模糊时透出澄清事件。
- **逻辑实体图白名单与严格单库 1:N 下降路由（`cokecatalog`）**：`sql_router.py` 升级为双层路由：Step 1 基于 `meta_entity_relation` 对涉及实体计算最小连通子树，无连通路径抛出 `UnrelatedEntitiesError` 业务人话拦截（严禁幻觉 JOIN），连通时产出 `entity_paths`；Step 2 过滤 `BROKEN` 对象并按 `datasource_id` 严格分桶，无单一数据源可覆盖全部字段抛出 `CrossDatasourceNotSupportedError`（仅支持同库查询）；Step 3 支持 0-JOIN 宽表优先、同实体 `ANCHOR + SNAPSHOT` 星型挂载与多日快照 `business_key_col + trade_date` 的 `1:1 COMMON_WATERMARK` 公共水位线对齐、跨实体按逻辑关联键落译物理列（优先本次已引用对象，其次回落 `ANCHOR`，等权多路径明确告警），未绑定 `entity_id` 的存量字段池平滑回退旧对象路由。
- **字典物理值落译与反向中文回译**：`sql_compiler.py` 编译过滤条件时对绑定 `dict_id` 的字段池按目标数据源/对象调用 `dictionary_service.to_physical_value` 落译物理值（支持 `=`、`!=`、`IN`、`NOT IN`），同一逻辑码 `BUY` 在 ClickHouse 落译为 `'BUY'`、配置了 `'1'` 覆盖值的 MySQL 落译为 `'1'`；新增 `dict_translator.py` 的 `translate_result_rows(rows, columns_meta, datasource_id)` 在结果返回前将物理枚举码（`'BUY'` / `'1'`）反向回译为业务标准中文（`买入`），未命中/`NULL` 安全原样保留；编排层严格保证 **只读查询 → `masking_service` 脱敏前置 → `dict_translator` 中文回译 → 图表/NLG** 顺序，并在 `caliber_card` 透出 `entity_paths` 与 `value_grounding`、SSE 推送 `event: role_clarification`。
- **前端《取数说明书》与角色消歧交互（`cokeweb`）**：`CaliberCapsule.vue` 新增实体关联路径横排胶囊、浅绿字典归一化标签（`枚举识别：「做多」→ 买入 (BUY)`）与浅蓝主数据锚定标签（`主体识别：「招行」→ 托管行：招商银行股份有限公司`）；新增 `RoleClarifyCard.vue` 并接入 `ChatView.vue`，点选候选角色后自动拼接明确角色追问并无缝出数；`RecallDebugSandbox.vue` 新增「值级锚定与实体连通诊断」面板（字典命中、主数据别名归一、角色触发词与参与连通实体集合）；`queryStream.ts`/`sse.ts` 支持 `role_clarification` 事件解析，`schema.d.ts` 已通过 `npm run gen:api` 刷新。
- **验收命令**：
  ```bash
  # 后端单元验收
  pytest ChatbiPlatform/cokeai/tests/test_phase7b_value_grounding.py -q
  pytest ChatbiPlatform/cokecatalog/tests/test_phase7b_entity_lowering.py -q
  pytest ChatbiPlatform/cokecatalog/tests/test_phase7b_dict_translation.py -q
  # 前端类型检查与生产构建
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 轻量种子基线：全栈 E2E（Phase 7B 10 项 + Phase 7A 回归）
  python scripts/phase4_datagen/load_pg_ck.py --restore-lite
  docker compose up --build -d
  pytest tests/e2e/test_phase7b_e2e.py tests/e2e/test_phase7a_e2e.py -v
  # Phase 4 全量离线基准回归（80 题真值对账 100% 通过）
  python scripts/phase4_datagen/load_pg_ck.py --reset
  python scripts/phase4_datagen/apply_meta_bundle.py
  pytest tests/phase4/test_phase4_accuracy.py -v
  ```

---

## 6. 核心接口速查

### 6.1 外部接口（经网关 `http://localhost:8080`）

除 `/healthz`、`/api/v1/auth/sso/users`、`/api/v1/auth/sso/mock-login` 外，以下接口统一要求 `Authorization: Bearer <JWT>`；`/api/v1/meta/*` 写接口与 `/api/v1/audit/*` 仅 `ADMIN` 可访问。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/auth/sso/users` | 4 个企业演示身份（公开） |
| POST | `/api/v1/auth/sso/mock-login` | Mock-SSO 登录：`{"user_id":"admin"}` → JWT + 用户信息 |
| GET | `/api/v1/auth/me` | 当前 JWT 用户信息、角色与权限属性 |
| POST | `/api/v1/query/ask` | 同步自然语言问数（支持 `session_id` 多轮追问） |
| POST | `/api/v1/query/ask/stream` | SSE 流式问数：`stage` / `clarify` / `role_clarification` / `disambiguate` / `result` / `maintenance_degraded` / `summary_start` / `summary_chunk` / `summary_done` / `summary_delta`（向后兼容）/ `done` / `error`；`result` 立即下发首屏表格与 ECharts（含 `is_truncated`），随后异步流式推送受控 AI 解读；`summary_chunk` 逐句经数值核验后下发，`summary_done` 返回 `LLM_VERIFIED | TEMPLATE_FALLBACK | SKIPPED`、核验状态、RLS 口径与统计范围 |
| GET | `/api/v1/query/suggest-terms` | 输入框 `/` 快捷联想：`q` 模糊匹配名称/同义词，`limit` 默认 15 最大 30；仅返回当前用户可见且未熔断的健康字段池（含 `FORMULA`）及业务域与口径提示 |
| POST | `/api/v1/query/rerun-dsl` | 免 LLM 确定性重查（SSE）：跳过解析直接路由 → 编译（强 RLS）→ 执行；携带 `session_id` 时写回会话 active DSL |
| POST | `/api/v1/query/feedback` | 审计日志反馈（`UP` / `DOWN`） |
| GET | `/api/v1/users` | 角色与权限说明 |
| GET | `/api/v1/audit/logs` | 最近审计日志（仅 ADMIN） |
| POST/GET | `/api/v1/sessions` | 新建 / 列出当前用户的 Redis 多轮会话 |
| GET | `/api/v1/sessions/{id}` / `/turns` | 会话详情与轮次历史（归属校验） |
| POST | `/api/v1/sessions/{id}/rollback/{turn_index}` | 回溯至指定轮次并截断其后历史、恢复 active DSL |
| POST | `/api/v1/sessions/{id}/reset` | 清空当前激活上下文（保留历史轮次记录） |
| CRUD | `/api/v1/meta/pools` | 语义字段管理（单表语义字段 / 跨表公共字段池、同义词、枚举字典、口径锁、业务域、`BASE/FORMULA` 公式池、可加性、实体索引键、`masking_rule/unmask_roles`） |
| CRUD | `/api/v1/meta/objects` | 数据对象管理（含业务域、所属 `datasource_id`、Dry-Run 预检） |
| CRUD | `/api/v1/meta/mappings` | 字段池-对象映射管理（同一字段池唯一主映射） |
| CRUD | `/api/v1/meta/edges` | 关联拓扑边管理（支持 `1:1 / 1:N / N:1 / N:M`） |
| CRUD | `/api/v1/meta/domains` | 业务域管理（领域名称、核心实体、`prompt_hints`） |
| CRUD | `/api/v1/meta/few-shots` | 动态 Few-Shot 样例管理 |
| CRUD | `/api/v1/meta/entities` | 高基数实体索引对齐配置管理 |
| CRUD | `/api/v1/meta/datasources` | 多数据源管理（PG / MySQL / ClickHouse）；POST `/datasources/{ds_id}/test` 连通性测试；密码永不明文返回 |
| CRUD | `/api/v1/meta/rls-rules` | 通用 RLS 规则管理（`filter_expr` 使用 `:allowed_values`，规则变更清空查询缓存） |
| POST | `/api/v1/meta/sync-ai` | 手动触发全量快照 + ES 实体索引同步 |
| CRUD | `/api/v1/assets/entities` | 业务实体 CRUD；详情按 `datasource_id` 分桶返回 ANCHOR/SNAPSHOT/WIDE_COPY 挂载（ADMIN） |
| POST/PUT/DELETE | `/api/v1/assets/entities/{id}/bindings` | 1:N 实体物理对象绑定、调整角色与解绑（强制 1:N 防呆校验，ADMIN） |
| CRUD | `/api/v1/assets/entity-relations` | 业务实体关系白名单（同对实体多角色边、触发词 `trigger_keywords`、`join_keys_json`，ADMIN） |
| CRUD | `/api/v1/assets/dictionaries` | 标准字典、字典项同义词、分数据源/对象物理值覆盖矩阵与 `POST /{dict_id}/preview` 正反向翻译预览（ADMIN） |
| CRUD | `/api/v1/assets/master-values` | 主数据 ES 同步源、企业别名 CRUD / 批量导入 `/aliases/batch` 与 `POST /{source_id}/sync` 同步 ES（ADMIN） |
| GET | `/api/v1/mapping/overview` | 按数据源分组的物理映射反查总览（实体绑定、语义字段数、字典数、健康态与孤立对象预警，ADMIN） |
| POST | `/api/v1/meta/objects/dry-run` | SQL 语法测试与返回列提取（按对象所属数据源方言执行） |
| POST/GET/DELETE | `/api/v1/favorites` | 常用问数收藏 CRUD（严格 `user_id` 归属隔离） |
| GET | `/api/v1/snapshots` / `/api/v1/snapshots/{snapshot_id}` | 结果快照列表与冻结详情（仅 owner 或 ADMIN，越权 403） |
| CRUD | `/api/v1/subscriptions` | 定时推数订阅（Webhook / 签名密钥 Fernet 加密落库，GET 掩码）；`POST /{sub_id}/toggle`、`POST /{sub_id}/run-now`（按订阅保存身份执行 RLS+脱敏）、`GET /{sub_id}/logs` |
| POST | `/api/v1/im/callback/{channel}` | 企业 IM 机器人签名回调问数（HMAC-SHA256 验签，非法 401） |
| GET/POST/DELETE | `/api/v1/im/bindings` | IM 用户绑定管理（仅 ADMIN） |
| POST/GET/DELETE | `/api/v1/im/mock-sink` / `/mock-sink/messages` | Mock Webhook 接收槽（受 `IM_MOCK_ENABLED` 开关控制） |
| GET | `/api/v1/governance/lineage/graph` | 五级全链路血缘节点与边（支持 `domain_id` / `datasource_id` 过滤，仅 ADMIN） |
| POST | `/api/v1/governance/lineage/rebuild` | 强制重建全量血缘图谱（仅 ADMIN） |
| POST | `/api/v1/governance/lineage/impact` | 变更前置影响评估：`{node_type, node_id, column_name?}`（仅 ADMIN） |
| POST | `/api/v1/governance/inspection/run` | 手动触发全量 / 单对象 / 单数据源只读巡检（仅 ADMIN） |
| GET | `/api/v1/governance/inspection/summary` | 按 `postgres / mysql / clickhouse` 聚合健康概览与对象状态（仅 ADMIN） |
| GET | `/api/v1/governance/inspection/runs` | 分页查询历史巡检批次与明细（仅 ADMIN） |
| CRUD | `/api/v1/governance/alert-channels` | 治理告警通道管理（URL / 密钥 Fernet 加密、GET 掩码）与 `POST /{channel_id}/test`（仅 ADMIN） |
| GET / POST | `/api/v1/rag/versions` / `/api/v1/rag/versions/build` | 历史索引版本列表 / 构建新版 ES 8.x 向量索引（仅 ADMIN） |
| POST | `/api/v1/rag/versions/{version_id}/activate` | 原子切换 `coke_semantic_active` Alias（可秒级回滚，仅 ADMIN） |
| POST | `/api/v1/rag/versions/{version_id}/mark-best` | 历史最佳版本留优标记（仅 ADMIN） |
| DELETE | `/api/v1/rag/versions/{version_id}` | 删除历史废弃版本并清理 ES 物理索引（禁止删除当前 `is_active` 版本，仅 ADMIN） |
| POST / GET | `/api/v1/rag/eval/run` / `/api/v1/rag/eval/runs` | 运行 Recall@5/10、MRR、NDCG@10 离线评测 / 查询历史评测批次（仅 ADMIN） |
| GET | `/api/v1/rag/eval/runs/{eval_id}` | 评测报告与逐题召回明细（仅 ADMIN） |
| GET | `/api/v1/rag/export-triplets` | 流式导出脱敏对比学习三元组 JSONL（仅 ADMIN） |
| POST | `/api/v1/rag/debug-recall` | 代理至 `cokeai` 三路混合召回与图补全在线调试，附带 `value_grounding`（字典命中、主数据别名归一、角色触发词与候选角色）诊断（仅 ADMIN） |

### 6.2 内部接口与监控（`X-Internal-Token` 鉴权 / 内网）

| 服务 | 方法 | 路径 | 说明 |
|---|---|---|---|
| cokecatalog | GET | `/internal/v1/meta/snapshot` | 全量快照：`domains + pools + few_shots + entities + model_routes + relations + objects + active_es_alias + rag_config`（`pools` 仅含健康字段池与 `broken_pools` 熔断池列表） |
| cokecatalog | GET | `/internal/v1/meta/pools/snapshot` | 兼容旧契约：返回所有 `ACTIVE` 字段池列表 |
| cokeai | POST | `/internal/v1/index/reload` | 接收全量快照（含 `broken_pools / relations / objects / active_es_alias / rag_config`）或仅 `{"pools":[...]}`；空快照时主动回拉全量快照；刷新内存/关系图索引并同步 ES 实体索引 |
| cokeai | POST | `/internal/v1/rag/encode` | 三轨向量编码：`{"texts":[...],"model_name?":"..."}` → `{vectors, dim, model_name}`（L2 归一化） |
| cokeai | POST | `/internal/v1/rag/debug-recall` | 三路混合召回 + RRF + Rerank + 图拓扑补全诊断（`bm25_hits / vector_hits / value_hits / rrf_fused / reranked / graph_completed / relation_hints / final_results`） |
| cokeai | POST | `/internal/v1/entity/ground` | `{"entity_index_key","raw_value","top_k"}` → `EXACT_MATCH / AMBIGUOUS / NOT_FOUND` 及候选分值 |
| cokeai | POST | `/internal/v1/semantic/parse-dsl` | `{"trace_id","question","top_k","previous_dsl","previous_question","history_brief"}` → 业务域识别、召回 + QueryDSL + `intent_type/change_notes` |
| cokeai | POST | `/internal/v1/semantic/nlg-stream` | 入参结果预览与口径胶囊，SSE 推送 `{"delta":"..."}` 直至 `[DONE]` |
| cokeai | POST | `/internal/v1/summary/stream` | Phase 9 受控 NLG 流式总结：仅接收 `{fact_pack, model_version?, correction_feedback?}`，强制声明 RLS 口径与统计范围、仅原样引用 Fact Pack 预格式化字段，SSE 推送 `{"delta":"..."}` 直至 `[DONE]` |
| cokeai | POST | `/internal/v1/chart/recommend` | 确定性图表推荐：`line / bar / pie / combo / kpi / table_only` 与 `ChartSpec` |
| cokeai | POST | `/internal/v1/semantic/generate-analysis-code` | 基于脱敏 `rows_preview` 与 `objective` 生成 `def analyze(df: pd.DataFrame) -> dict` 沙箱脚本 |
| cokesandbox | POST | `/execute` | 受限沙箱执行（AST 审计 + 子进程隔离 + 5 秒硬超时），返回 `status/columns/rows/insights/error` |
| cokecatalog / cokeai / cokesandbox | GET | `/metrics` 或 `/health` | 健康检查与 Prometheus 指标（内网容器端口 8000 / 8001 / 8002） |

---

## 7. 单元与集成测试

```bash
# Task 1：PostgreSQL 种子数据、原生类型与只读账号隔离（需 postgres 在 5432 可直连）
pytest ChatbiPlatform/cokecatalog/tests/test_pg_seed.py -v

# Task 2：cokeai 独立单元测试（强制 Mock，不消耗真实模型额度）
pytest ChatbiPlatform/cokeai/tests/ -v

# Task 3：cokecatalog PostgreSQL 引擎、API、SSE 与跨服务编排
pytest ChatbiPlatform/cokecatalog/tests/ -v

# Phase 2A Task 1～5：核心与 AI 单元/集成验收
pytest ChatbiPlatform/cokecatalog/tests/test_phase2a_migration.py -v
pytest ChatbiPlatform/cokeai/tests/test_phase2a_ai.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase2a_compiler.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase2a_orchestrator.py -v

# Phase 2A Task 5：前端类型检查与生产构建
cd ChatbiPlatform/cokeweb
npm run gen:api      # 需 cokecatalog 在 127.0.0.1:8000 可访问；Docker 环境可改用 openapi 文件
npm run type-check
npm run build

# Phase 2A Task 6：全栈容器黑盒验收（需先健康启动 8 个容器：postgres / redis / mysql-risk / elasticsearch / cokecatalog / cokeai / prometheus / cokeweb）
cd ../..
docker compose up --build -d
pytest tests/e2e/test_docker_e2e.py tests/e2e/test_phase2a_e2e.py -v

# Phase 2B Task 6：可观测性、MySQL 跨库零代码接入与安全全栈 12 项黑盒验收
pytest tests/e2e/test_phase2b_e2e.py -v

# Phase 2.5：ClickHouse 高频交易流水零代码扩域与全栈验收（8 项）+ Phase 2B 回归
pytest ChatbiPlatform/cokecatalog/tests/test_phase2_5_ck_infra.py -v   # Task 1 模拟数仓与只读账号
pytest ChatbiPlatform/cokecatalog/tests/test_phase2_5_ck.py -v         # Task 2 驱动、Dry-Run 与方言编译
pytest ChatbiPlatform/cokeai/tests/ -v                                 # Task 3 泛化 Mock 解析
pytest tests/e2e/test_phase2_5_ck_e2e.py tests/e2e/test_phase2b_e2e.py -v

# Phase 3A：高阶算子 / 图表推荐 / Python 沙箱 / 收藏快照订阅 / IM 接入
pytest ChatbiPlatform/cokecatalog/tests/test_phase3a_advanced_sql.py -v
pytest ChatbiPlatform/cokesandbox/tests/test_sandbox_security.py ChatbiPlatform/cokeai/tests/test_phase3a_chart.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase3a_sub_fav.py ChatbiPlatform/cokecatalog/tests/test_phase3a_im.py -v
cd ChatbiPlatform/cokeweb && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase3a_e2e.py tests/e2e/test_phase2_5_ck_e2e.py tests/e2e/test_phase2b_e2e.py -v

# Phase 3B-1：血缘图谱 / 三方言自动巡检 / 熔断治理闭环
pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_1_lineage.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_1_inspection.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_1_circuit_breaker.py -v
pytest ChatbiPlatform/cokeai/tests/test_phase3b_1_degradation.py -v
cd ChatbiPlatform/cokeweb && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase3b_1_e2e.py tests/e2e/test_phase3a_e2e.py tests/e2e/test_phase2_5_ck_e2e.py -v

# Phase 3B-2：标注回流 / 黄金集评测 / 27B LoRA 灰度切流
pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_2_annotation.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_2_routing.py -v
pytest ChatbiPlatform/cokeai/tests/test_phase3b_2_router.py -v
pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_2_eval.py -v
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase3b_2_e2e.py tests/e2e/test_phase3b_1_e2e.py -v

# Phase 4：万级离线数据集全链路验收（Task 1 造数 → Task 2 灌库 → Task 3 元数据治理 → Task 4 真值对账 → Task 5 回归/压测/报告）
python scripts/phase4_datagen/generate_offline_data.py
python scripts/phase4_datagen/verify_offline_data.py
python scripts/phase4_datagen/load_pg_ck.py --reset
pytest tests/phase4/test_phase4_load.py -v
python scripts/phase4_datagen/apply_meta_bundle.py
pytest tests/phase4/test_phase4_meta_gov.py -v
python tests/phase4/build_ground_truth.py
pytest tests/phase4/test_phase4_accuracy.py -v
pytest tests/phase4/test_phase4_perf.py -v          # 自动生成 docs/phase_4/PHASE4_TEST_REPORT.md
python scripts/phase4_datagen/load_pg_ck.py --restore-lite

# Phase 8（feat/s2sql-ab-engine）：DSL / S2SQL 双引擎、两段式 parse/execute、脱敏记忆回流与 100 题 AB 评测
pytest ChatbiPlatform/cokecatalog/tests/test_phase8_two_stage.py -q
pytest ChatbiPlatform/cokeai/tests/test_phase8_s2sql_parser.py -q
pytest ChatbiPlatform/cokecatalog/tests/test_phase8_s2sql_translator.py -q
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase8_e2e.py tests/e2e/test_phase7b_e2e.py -v

# Phase 10A：全站权责重构 / 业务实体全生命周期 / 字段分组 / 单轨关系派生 / 防重名物理列导入 / 业务口径与规则
pytest ChatbiPlatform/cokecatalog/tests/test_phase10a_entity_derive.py ChatbiPlatform/cokecatalog/tests/test_phase10a_rules_dedup.py -q
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase10a_e2e.py tests/e2e/test_phase7b_e2e.py tests/e2e/test_phase9_e2e.py -v

# Phase 10B：干净四件套分组召回 / 业务口径与规则注入 / 智能 0-JOIN 与主表 Anchor 切换 / 噪声列隔离
pytest ChatbiPlatform/cokeai/tests/test_phase10b_quad_set_rag.py -q
pytest ChatbiPlatform/cokecatalog/tests/test_phase10b_smart_0join.py -q
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase10b_e2e.py tests/e2e/test_phase10a_e2e.py tests/e2e/test_phase9_e2e.py -v
python tests/phase8_ab/run_ab_benchmark.py

# Phase 10C：执行轨迹召回白盒化 / 输出精简收纳 / 全链路去旧术语 / 内置建模指南
pytest ChatbiPlatform/cokeai/tests/test_phase10c_recall_trace.py ChatbiPlatform/cokecatalog/tests/test_phase10c_trace_cleanup.py -q
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase10c_e2e.py tests/e2e/test_phase10b_e2e.py tests/e2e/test_phase10a_e2e.py -v

# Phase 9：零幻觉异步流式总结 / 截断伴随全局聚合 / 逐句数值核验 / RLS 口径声明
pytest ChatbiPlatform/cokecatalog/tests/test_phase9_profiler_companion.py -q
pytest ChatbiPlatform/cokecatalog/tests/test_phase9_verifier_sse.py -q
pytest ChatbiPlatform/cokecatalog/tests/test_phase9_modelops_summary_route.py -q
pytest ChatbiPlatform/cokeai/tests/test_phase9_summary_service.py -q
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase9_e2e.py tests/e2e/test_phase7b_e2e.py -v

# Phase 8 Task 5：100 题 4 组 AB 对照（A1/A2/B1/B2），需先灌入 Phase 4 11.2 万行离线数据集与元数据包
python scripts/phase4_datagen/load_pg_ck.py --reset
python scripts/phase4_datagen/apply_meta_bundle.py
python tests/phase8_ab/build_adhoc_ground_truth.py
python tests/phase8_ab/run_ab_benchmark.py          # 自动产出 docs/phase_8/AB_DECISION_REPORT.md
python scripts/phase4_datagen/load_pg_ck.py --restore-lite

# Phase 6B：混合 RAG / ES 8.x 多版本 Alias 留优 / 图拓扑补全 / 离线评测与微调模板
pytest ChatbiPlatform/cokecatalog/tests/test_phase6b_index_version.py -q
pytest ChatbiPlatform/cokeai/tests/test_phase6b_embedding_rerank.py -q
pytest ChatbiPlatform/cokeai/tests/test_phase6b_hybrid_rag.py -q
pytest ChatbiPlatform/cokecatalog/tests/test_phase6b_eval_triplets.py -q
cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
LLM_MODE=mock docker compose up --build -d
pytest tests/e2e/test_phase6b_e2e.py tests/e2e/test_phase6a_e2e.py -v
```

### Phase 8 双引擎与 AB 能力说明（`feat/s2sql-ab-engine`）

- **两段式接口**：
  - `POST /api/v1/query/parse`：只做语义解析、S2SQL 翻译/确定性编译并持久化 `query_parse_artifact`，不执行数仓查询；
  - `POST /api/v1/query/execute`：校验 `query_id + parse_id` 与当前用户归属后执行持久化安全物理 SQL，完成脱敏前置、字典回译、图表与 NLG 总结；
  - 既有 `POST /api/v1/query/ask/stream` 保持兼容，支持可选 `force_engine_mode`（`DSL | S2SQL | AUTO`）与 `force_sc_votes`（`1 | 3 | 5`）。
- **前端管理员调试与审核**：
  - `ChatView.vue` 对 `ADMIN` 角色展示紧凑开关 `引擎: 默认路由 / DSL / S2SQL` 与 `投票: 1x / 3x`；`CaliberCapsule.vue` 的专家白盒新增「SQL 演化链路」Tab（原始 S2SQL → 规则修正 S2SQL → 最终物理执行 SQL，并显示 OnePassSC 共识度）。
  - `ModelOpsView.vue` 路由配置支持 `engine_mode` 与 `sc_votes`，离线评测/线上 AB 图表按 `model_version × engine_mode` 对比，并新增「自动记忆审核箱（PENDING）」Tab（`GET /api/v1/modelops/memories`、`POST /api/v1/modelops/memories/{memory_id}/approve|reject`）。
- **100 题 AB 报告**：`python tests/phase8_ab/run_ab_benchmark.py` 运行 A1（DSL+1路）、A2（DSL+3路+修正）、B1（S2SQL+1路+修正）、B2（S2SQL+3路+修正）4 组对照，输出 `docs/phase_8/AB_DECISION_REPORT.md`，包含 80 题标准集 + 20 题高阶加难题准确率、SQL 编译通过率、P50/P95 延迟、平均 Token 与安全红线核查。

### Phase 9：零幻觉异步数据总结、伴随全局聚合与 RLS 口径声明

- **首屏零阻塞 + 异步流式解读**：`/api/v1/query/ask/stream` 主查询以 `LIMIT (N+1)` 截断探测，完成脱敏与字典回译后立即下发 `event: result`（表格、ECharts、取数说明书）；随后异步追加 `summary_start → summary_chunk → summary_done`，前端 `DataSummaryCard.vue` 以浅蓝骨架屏、逐句淡入、RLS 权限口径徽章、统计范围徽章（全量精确汇总 / 仅基于前 N 条样本）与「数值已核验 ✓ / 确定性模板摘要」状态标呈现，支持折叠展开、复制及本地自动总结偏好开关。
- **剥夺 LLM 计算权**：`companion_agg_service.py` 通过 `sqlglot` 剥离主查询最外层 `ORDER BY / LIMIT`，在保留内层 RLS、防膨胀与公共水位线 CTE 的前提下构造单条同源伴随全局聚合（3.5 秒可配置短超时，超时降级 `SAMPLE_TOP_N`）；`result_profiler.py` 输出确定性 `Fact Pack`（亿/万/千分位/百分比预格式化、可加性红线、合法数字池、强制 `rls_scope_text`）。`SEMI_ADDITIVE` 仅单日截面求和，`RATIO / FORMULA` 严禁求和或简单平均。
- **受控 NLG 与逐句核验**：`cokeai` 的 `/internal/v1/summary/stream` 仅基于 `Fact Pack` 播报且零数据库/零 Redis 直连；`summary_verifier.py` 做中文分句缓冲、数字/千分位/百分比/万/亿提取归一化比对与 RLS 越界词拦截，发现幻觉数字或越界词时该句绝不下发，自动携带 `correction_feedback` 触发 1 次纠错重写；仍失败则无缝降级 `TEMPLATE_FALLBACK` 确定性模板摘要。
- **审计与快照沉淀**：`phase9.sql` 为 `query_audit_log` 与 `query_snapshot` 增加 `summary_text / summary_mode / is_truncated / aggregation_scope / rls_scope_text`；`SnapshotView.vue` 回跳页同步展示冻结总结与 RLS 口径；ModelOps 模型路由支持 `summary_model_version / summary_enabled` 独立绑定轻快小模型，不抢占主解析模型资源。
- **全栈 E2E 验收**：`tests/e2e/test_phase9_e2e.py` 覆盖未截断多行流式总结、截断伴随全局聚合真值对账、伴随聚合超时降级、跨日半可加防伪汇总、`mgr_a` RLS 隔离与声明、Mock 幻觉注入拦截模板降级、0 行/单标量跳过总结以及快照持久化/跨用户隔离/`cokeai` 隔离边界复核 8 项场景。

### Phase 10A：全站权责重构、巨石拆解与七大资产底座补齐

- **全站 5 大一级分组 × 17 菜单全景（权责单一独立页）**：
  1. **问数分析**：智能问数、订阅与收藏；
  2. **数据映射管理**：数据源管理、数据对象管理、物理映射总览；
  3. **数据资产管理**：业务域管理、业务实体管理、实体关系网图、语义字段与公式、标准字典管理、主数据值索引、业务口径与规则；
  4. **治理与安全中心**：安全与权限策略、血缘与自动巡检、审计与在线标注；
  5. **AI 与召回中心**：问答样例与记忆库、模型路由与评测、RAG 索引版本中心。
  - `MetaAdminView.vue` 巨石组件与独立对象关联页已彻底下线，旧 Hash 路由（如 `#/meta`、`#/meta/datasources`、`#/meta/few-shots`、`#/meta/rls`）统一自动重定向至对应新页面；`AppShell.vue` 与 `CommandPalette.vue` 同步适配左侧常驻折叠组、抽屉、顶部下拉 3 种布局与 `Ctrl/Cmd + K` 快捷跳转；全站旧过渡术语（字段池 / 公共池 / 实体对齐 / 对象关联）已清零。
- **数据资产管理 7 大模块职责边界（单向引用、严禁越界编辑）**：
  1. **业务域管理（`DomainView.vue`）**：独立维护业务域定义、提示词提示与域下实体/语义字段只读计数，复用向导式 `DomainWizardModal` 快速初始化新业务域；
  2. **业务实体管理（`EntityView.vue`）**：补齐业务实体新建/编辑/删除（引用校验 409 提示）与实体下「字段分组（业务主题面）」CRUD；字段分组仅用于业务分类与 AI 主题召回，不参与实体关系连线拓扑；
  3. **实体关系网图（`EntityRelationView.vue` / `EntityRelationCanvas.vue`）**：全站唯一关系配置入口，支持多角色平行连线、触发词与逻辑关联键；保存实体关系时由后端 `sync_derived_object_relations` 自动向下派生同步同库 `meta_object_relation`（绝不产生跨库边），边抽屉保留折叠式「高级：物理列覆盖（可选）」；
  4. **语义字段与公式（`SemanticFieldView.vue`）**：按「业务域 → 业务实体 → 字段分组（未分组兜底）」三级左树右表组织，支持主映射/同实体副映射、标准字典绑定、`ai_visible` 与 `is_join_only` 开关及默认「隐藏仅关联列」快捷过滤；
  5. **标准字典管理（`DictionaryView.vue`）**：逻辑码、业务同义词与分数据源/分对象物理值覆盖矩阵及正反向翻译预览；
  6. **主数据值索引（`MasterValueView.vue`）**：合并高基数 ES 同步源、角色语义字段绑定、企业简称别名库与原独立“实体值对齐配置（高基数实体索引）”；
  7. **业务口径与规则（`BusinessRuleView.vue`）**：第 7 个资产模块，按 `NAMED_FILTER`（命名筛选规则）/ `DEFAULT_SCOPE`（实体默认口径）/ `TERM_CONVENTION`（业务术语与时间约定）三类规则 Tab 管理，校验触发词、实体绑定与 `filter_expr_json` 中 `pool_id` 引用合法性。
- **物理层数据映射与 AI 召回独立交付**：
  - 数据映射管理新增纯物理层 `DatasourceView.vue`（PG/MySQL/ClickHouse 连接、Fernet 加密凭证与只读探针）与 `DataObjectView.vue`（物理表/SQL 编辑、`SELECT *` 自动注释展开、物理列与只读数据预览、挂载实体只读徽章跳转）；点击「同步物理列到语义字段」调用 `import-preview` 防重名智能预检并按 `BIND_SECONDARY`（关联为副映射）/ `MARK_JOIN_ONLY`（标为仅关联外键，不进 AI 召回）/ `CREATE_NEW`（新建语义字段）一次性落地。
  - AI 与召回中心新增 `FewShotMemoryView.vue`，以双 Tab 整合「精选 Few-Shot 样例」与「自动回流待审记忆（PENDING）」，支持一键审核转正与热刷新检索索引；`/internal/v1/meta/snapshot` 扩展下发 `field_groups`、`business_rules` 及字段 `group_id / ai_visible / is_join_only`。
- **Phase 10A 验收命令**：
  ```bash
  # 后端专项验收（迁移/实体生命周期/字段分组/单轨派生/防重名导入/业务规则/快照）
  pytest ChatbiPlatform/cokecatalog/tests/test_phase10a_entity_derive.py ChatbiPlatform/cokecatalog/tests/test_phase10a_rules_dedup.py -q
  # 契约刷新、类型检查与生产构建
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 全栈健康启动与黑盒 E2E（本阶段 6 场景 + Phase 7B / Phase 9 回归）
  LLM_MODE=mock docker compose up --build -d
  pytest tests/e2e/test_phase10a_e2e.py tests/e2e/test_phase7b_e2e.py tests/e2e/test_phase9_e2e.py -v
  ```

### Phase 10B：干净四件套分组召回、业务口径规则注入与智能 0-JOIN 编译

- **干净四件套（实体 + 关系 + 分组去重语义字段 + 业务规则）**：
  - `cokeai` 在 BM25 / 向量召回与候选组装阶段硬过滤 `ai_visible=false`、`is_join_only=true` 的噪声列，并记录 `filtered_noise_count`，确保模型只看到唯一业务主键；
  - `recall_service` 按快照 `field_groups` 的 `group_name` / `trigger_keywords` 进行字段分组（Aspect）主题召回，例如“风险情况”自动拉起 `grp_prod_risk` 下的风控指标；
  - 新增 `rule_matcher.py` 精准匹配 `NAMED_FILTER` / `DEFAULT_SCOPE` / `TERM_CONVENTION` 三类业务口径规则（仅 `is_active=true`），DSL 与 S2SQL 的 Prompt 同步升级为「实体 → 字段分组」分层缩进 + 独立业务口径与规则区块，且均支持 Mock 模式泛化主题问句与命名规则问句。
- **智能 0-JOIN 与主表 Anchor 安全切换**：
  - `cokecatalog/sql_router.py` 仅在查询列全部被快照单表覆盖、当前用户 RLS 不依赖主表且触发规则所需列均在快照表上存在时采用 `SMART_0_JOIN`；任一条件不满足即回退 `ANCHOR_JOIN` 并优先取主表业务键 `prod_code`；
  - `sql_compiler.py` / `s2sql_translator.py` 双引擎在确定性阶段自动补齐遗漏的命名筛选与默认口径强制条件，并在编译期对智能 0-JOIN 结果按当前用户进行安全复验；
  - 《取数说明书》与审计日志新增 `triggered_rules`、`join_strategy`、`join_strategy_reason`、`rule_enforcements` 透出；前端 `CaliberCapsule.vue` 展示「生效的业务口径与规则」与「关联优化策略」徽章，`RecallDebugSandbox.vue` 新增「干净四件套预览」分栏（命中分组 / 业务规则 / 噪声隔离统计）。
- **Phase 10B 验收命令**：
  ```bash
  # Task 1 / Task 2 单元验收
  pytest ChatbiPlatform/cokeai/tests/test_phase10b_quad_set_rag.py -q
  pytest ChatbiPlatform/cokecatalog/tests/test_phase10b_smart_0join.py -q
  # 契约刷新、类型检查与生产构建
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 全栈健康启动与黑盒 E2E（Phase 10B 5 场景 + Phase 10A / Phase 9 回归）
  LLM_MODE=mock docker compose up --build -d
  pytest tests/e2e/test_phase10b_e2e.py tests/e2e/test_phase10a_e2e.py tests/e2e/test_phase9_e2e.py -v
  # 双引擎 AB 基准回归（RLS 越权 / N:M 膨胀 / 跨库非法 SQL 安全红线须为 0）
  python tests/phase8_ab/run_ab_benchmark.py
  ```

### Phase 10C：执行轨迹召回白盒化、问数输出精简收纳与内置建模指南

- **确定性召回白盒 `recall_trace`（零额外 LLM 耗时）**：
  - `cokeai` 在召回汇总阶段确定性生成 `entities / field_groups / fields / value_groundings / business_rules / filtered_noise` 六段轨迹；
  - 每条召回语义字段均带 `source_channel`（`BM25_EXACT / VECTOR_RERANK / GROUP_EXPANSION / VALUE_GROUNDING / GRAPH_COMPLETION / BUSINESS_RULE`）、`field_role`、得分与中文人话版召回理由；被屏蔽的 `JOIN_ONLY` / AI 不可见噪声列记录数量与前 10 条样例；
  - `cokecatalog` 在 SSE `stage` 完成事件、`result.execution_trace.recall_trace`、`/api/v1/audit/logs` 与 `query_audit_log.execution_trace_json` 完整透传并持久化。
- **全链路清除“字段池 / 公共池”历史术语**：`cokeai` 与 `cokecatalog` 面向前端展示的阶段摘要、错误提示、取数说明书、Prompt 与 `cokeweb` 全站 UI 文案统一为“语义字段 / 语义资产”，内部 `meta_field_pool` / `pool_id` 保持向后兼容。
- **问数输出区默认极简收纳**：`ChatView.vue` 默认仅展开 AI 文字总结、图表、数据表格及澄清/异常卡片；`CaliberCapsule.vue` 与 `ExecutionFlow.vue` 默认收敛为单行浅灰摘要条，`StageProgress.vue` 在查询进行中显示单行实时进度；展开 `ExecutionFlow.vue` 可切换「召回详情 / 执行步骤与耗时 / SQL 与技术白盒」三栏，查看实体分组、召回语义字段与理由、值锚定、业务规则与噪声列清单。
- **内置「建模指南」抽屉**：新增 `ModelingGuideDrawer.vue` 并挂载至数据资产管理 7 个子页面右上角，内置标准 8 步配置 SOP（带快捷跳转）、5 组高频决策速查表与 3 分钟验收自检清单；完整文档见 `docs/DATA_ASSET_MODELING_GUIDE.md`。
- **Phase 10C 验收命令**：
  ```bash
  # Task 1 / Task 2 专项验收与前端类型检查/构建
  pytest ChatbiPlatform/cokeai/tests/test_phase10c_recall_trace.py ChatbiPlatform/cokecatalog/tests/test_phase10c_trace_cleanup.py -q
  cd ChatbiPlatform/cokeweb && npm run gen:api && npm run type-check && npm run build && cd ../..
  # 全栈健康启动与黑盒 E2E（Phase 10C 3 场景 + Phase 10B / Phase 10A 回归）
  LLM_MODE=mock docker compose up --build -d
  pytest tests/e2e/test_phase10c_e2e.py tests/e2e/test_phase10b_e2e.py tests/e2e/test_phase10a_e2e.py -v
  ```

> 说明：`tests/e2e/test_phase2a_e2e.py`、`tests/e2e/test_phase2b_e2e.py`、`tests/e2e/test_phase2_5_ck_e2e.py`、`tests/e2e/test_phase3b_1_e2e.py` 与 `tests/e2e/test_phase3b_2_e2e.py` 均通过外部配置 API 动态注入专题配置包并在模块结束时清理元数据，支持重复执行；Phase 3B-1 / 3B-2 的真实 `ALTER TABLE` 列名漂移均包裹在 `try ... finally` 中并在模块清理时兜底还原。所有 E2E 测试已适配 JWT/SSO 登录夹具（`Authorization: Bearer <JWT>`），`test_docker_e2e.py` 的 11 项 Phase 1.5 回归场景、`test_phase2a_e2e.py` 的 12 项 Phase 2A 场景、`test_phase2b_e2e.py` 的 12 项 Phase 2B 场景、`test_phase2_5_ck_e2e.py` 的 8 项 Phase 2.5 场景、`test_phase3b_1_e2e.py` 的 10 项 Phase 3B-1 场景与 `test_phase3b_2_e2e.py` 的 10 项 Phase 3B-2 场景保持 100% 通过。Phase 10A 新增 `test_phase10a_e2e.py` 6 项全栈黑盒场景（实体生命周期/字段分组防呆删除、单轨实体关系派生无跨库边、防重名物理列导入预检、业务口径规则与快照同步、RBAC 与隔离边界静态资源复核）；Phase 10B 新增 `test_phase10b_e2e.py` 5 项全栈黑盒场景（主题分组召回与 JOIN_ONLY 噪声隔离、命名筛选与默认口径生效、智能 0-JOIN 单表直查、主表属性 / RLS 强制 Anchor 回退、DSL / S2SQL 双引擎一致性与 `cokeai` 零 DB/Redis 直连）。Phase 10C 新增 `test_phase10c_e2e.py` 3 项全栈黑盒场景（SSE `result` 与审计日志完整 `recall_trace`、全链路 SSE 与 CaliberCard 零旧术语、`cokeai` 零直连与前端静态构建产物复核）。
