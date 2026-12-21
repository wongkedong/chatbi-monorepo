# Phase 2B 总纲与全局契约：多数据源配置、多轮对话与企业级安全脱敏

> **使用方式**：将本文件放于 `docs/phase_2B/` 作为全局上下文，按顺序依次配合 `phase2b_01_TASK1` ~ `phase2b_06_TASK6` 投喂给 AI 编程工具。  
> **核心目标**：打通异构多数据源零代码配置、基于 Redis 的多轮 DSL 状态机，以及企业级 JWT/SSO 鉴权、通用多维 RLS 与敏感列脱敏前置防泄密。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 6 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务名严格对齐**：项目真实代码位于 `ChatbiPlatform/cokecatalog`（核心后端）、`ChatbiPlatform/cokeai`（AI 服务）与 `ChatbiPlatform/cokeweb`（前端），Docker 内网服务名对应为 `cokecatalog`、`cokeai`、`cokeweb`。**严禁在根目录新建 `services/` 或 `apps/` 目录**。
3. **Phase 2B 架构铁律（严禁违背）**：
   - **脱敏前置红线**：敏感列脱敏必须在 `cokecatalog` 返回数据给前端 **以及发送 `rows_preview` 给 `cokeai` 生成 NLG 摘要之前** 执行，严禁将未脱敏 PII 数据送入大模型上下文。
   - **凭证安全与只读红线**：`meta_datasource` 的密码必须使用 `MASTER_ENCRYPTION_KEY`（Fernet）加密落库，任何 GET 接口严禁返回明文密码；所有外部数据源连接均强制只读模式。
   - **服务边界红线不变**：新增的 `redis` 与 `mysql-risk` 仅挂载到 `db_net`；`cokeai` 严禁直连 PostgreSQL、MySQL 或 Redis，多轮会话状态完全由 `cokecatalog` 托管并通过 HTTP 传入 `previous_dsl`。
   - **通用 RLS 零硬编码**：彻底移除代码中对 `manager_id`、`desk_id` 等特定权限字段的硬编码判断，RLS 引擎必须完全根据 `meta_rls_rule` 与 JWT 中的 `attributes` 动态绑定。
   - **向后零退化**：Phase 1.5（`test_docker_e2e.py`）与 Phase 2A（`test_phase2a_e2e.py`）在统一适配 JWT 鉴权夹具后必须继续 100% 通过。

---

## 1. 新增与变更目录结构（基于 `F:\datacoke`）

```text
F:\datacoke\
├── docker-compose.yml                                 # 新增 redis、mysql-risk (仅挂 db_net) 与 prometheus
├── docker-compose.dev.yml                             # 同步补充 redis 与 mysql-risk 本地开发端口映射
├── configs/
│   └── datasource_mysql_risk_bundle.json              # 【零代码跨库扩域包】动态注册 MySQL 数据源 + 信用风险专题
├── infra/
│   ├── mysql/init_risk.sql                            # MySQL 模拟信用风险库(含敏感列)及只读账号 risk_ro
│   └── prometheus/prometheus.yml                      # 采集 cokecatalog 与 cokeai 的 /metrics 指标
├── ChatbiPlatform/
│   ├── cokecatalog/                                   # 【核心后端】
│   │   ├── docker-entrypoint.sh                       # 集成幂等执行 phase2b.sql 迁移
│   │   ├── app/
│   │   │   ├── main.py                                # 挂载 auth_routes、session_routes 与 /metrics
│   │   │   ├── security/
│   │   │   │   ├── crypto.py                          # 【新增】Fernet 数据源凭证加解密工具
│   │   │   │   └── auth.py                            # 【新增】JWT/SSO 鉴权、角色校验与 Mock-SSO 签发
│   │   │   ├── db/
│   │   │   │   ├── migrations/phase2b.sql             # 新增 meta_datasource，扩展脱敏与通用 RLS 配置
│   │   │   │   ├── ds_manager.py                      # 【新增】多数据源动态只读连接池管理 (PG/MySQL/ClickHouse)
│   │   │   │   └── redis_client.py                    # 【新增】Redis 会话状态与热点查询结果缓存
│   │   │   ├── services/
│   │   │   │   ├── session_service.py                 # 【新增】基于 Redis 的多轮 DSL 状态机（历史/回溯/重置）
│   │   │   │   ├── masking_service.py                 # 【新增】确定性敏感列脱敏引擎（手机/身份证/姓名/邮箱/哈希）
│   │   │   │   ├── sql_router.py                      # 增加同数据源校验（拦截跨物理库 JOIN）
│   │   │   │   ├── sql_compiler.py                    # 接入 sqlglot 方言转译 + 通用动态 RLS 模板渲染
│   │   │   │   ├── ai_client.py                       # 透传 previous_dsl / previous_question
│   │   │   │   └── query_orchestrator.py              # 串联多轮状态机、缓存、多库执行、脱敏前置
│   │   │   └── api/
│   │   │       ├── auth_routes.py                     # 【新增】/api/v1/auth/sso/mock-login, /me, /sso/users
│   │   │       ├── session_routes.py                  # 【新增】/api/v1/sessions/* 多轮会话管理接口
│   │   │       └── meta_routes.py                     # 新增 /datasources (含连通性测试) 与 /rls-rules CRUD
│   │   └── tests/                                     # 复用并更新 conftest.py 支持 JWT 夹具
│   ├── cokeai/                                        # 【AI 服务，零数据库/零 Redis 直连】
│   │   └── app/services/llm_service.py                # 多轮意图路由 (NEW_QUERY / MODIFY_PREVIOUS) 与 DSL 增量修改
│   └── cokeweb/                                       # 【独立前端】
│       └── src/
│           ├── api/{client.ts, queryStream.ts, sse.ts, types.ts, schema.d.ts}
│           ├── stores/{user.ts, session.ts}           # 升级现有 user.ts 为 JWT/SSO 状态 + 新增 session.ts
│           └── views/{LoginView.vue, ChatView.vue, MetaAdminView.vue}
└── tests/e2e/
    └── test_phase2b_e2e.py                            # Phase 2B 全栈黑盒验收测试（12 项）
```

---

## 2. 核心元数据扩展规范（`chatbi_meta`）

1. **新增多数据源表 `meta_datasource`**：`ds_id` (PK, 默认 `ds_default_pg`)、`ds_name`、`dialect` (`postgres|mysql|clickhouse`)、`host`、`port`、`database_name`、`username`、`encrypted_password`（Fernet 密文）、`extra_params_json`、`is_default`、`status`。
2. **扩展 `meta_data_object`**：绑定 `datasource_id VARCHAR(64) DEFAULT 'ds_default_pg' REFERENCES meta_datasource(ds_id)`。
3. **扩展 `meta_field_pool`**：
   - `masking_rule VARCHAR(32) DEFAULT 'NONE'`：`NONE | PHONE | ID_CARD | NAME | EMAIL | HASH`
   - `unmask_roles TEXT[] DEFAULT '{}'`（允许查看明文的角色，如 `{'ADMIN', 'COMPLIANCE_OFFICER'}`）
4. **扩展 `meta_rls_rule`**：新增 `rule_name`、`description`、`value_type` (`STRING|NUMBER`)、`allow_bypass_roles TEXT[] DEFAULT '{ADMIN}'`、`status`；`filter_expr` 统一使用 `:allowed_values` 占位符。
5. **扩展 `query_audit_log`**：新增 `session_id`、`turn_index`、`intent_type`、`datasource_id`、`cache_hit`。

---

## 3. SSO / JWT 与多轮接口契约

### 3.1 SSO / JWT 鉴权契约
* 支持 `AUTH_MODE=mock_sso`（本地签发 HS256 JWT）与 `AUTH_MODE=oidc`（JWKS 验签）。
* **内置 4 个演示账号**：
  1. `admin` (`ADMIN`)：全量数据、明文可见、元数据后台与审计写权限。
  2. `mgr_a` (`FUND_MANAGER`)：`manager=MGR_A, desk=DESK_A, dept=DEPT_CREDIT`（受 RLS + 脱敏 + 无后台写权限）。
  3. `mgr_b` (`FUND_MANAGER`)：`manager=MGR_B, desk=DESK_B, dept=DEPT_MARKET`。
  4. `compliance_01` (`COMPLIANCE_OFFICER`)：`dept=DEPT_CREDIT, DEPT_MARKET`（受部门 RLS 约束，但具备明文查看权限）。
* 所有 `/api/v1/*` 校验 `Authorization: Bearer <token>`；`/api/v1/meta/*` 写接口与 `/api/v1/audit/*` 强制要求 `ADMIN` 角色（否则返回 `403`）。

### 3.2 多轮对话契约
* **内部 `POST /internal/v1/semantic/parse-dsl`（`cokecatalog` → `cokeai`）**：
  - 新增入参：`previous_dsl`、`previous_question`、`history_brief`。
  - 新增出参：`intent_type` (`NEW_QUERY | MODIFY_PREVIOUS | RESET_CONTEXT`)、`change_notes`。
* **外部会话接口（`cokecatalog`）**：
  - `POST /api/v1/sessions`、`GET /api/v1/sessions`、`GET /api/v1/sessions/{id}/turns`、`POST /api/v1/sessions/{id}/reset`、`POST /api/v1/sessions/{id}/rollback/{turn_index}`。
* **SSE `event: result` 新增**：`session_id`、`turn_index`、`intent_type`、`change_notes`、`masked_columns`、`cache_hit`，`caliber_card` 新增 `datasource_name` 与 `dialect`。