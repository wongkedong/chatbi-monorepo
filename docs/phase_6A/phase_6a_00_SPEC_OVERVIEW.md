# Phase 6A 总纲与全局契约：多轮上下文改写、会话治理与语义字段配置台

> **使用方式**：将本文件放于 `docs/phase_6A/` 作为全局上下文，按顺序依次配合 `phase6a_01_TASK1` ~ `phase6a_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：解决多轮追问误触 `NEED_CLARIFICATION`、历史会话膨胀，并落地“禁 `SELECT *` 自动带 `/*字段注释*/` 展开 → 一键导入语义字段配置台”的企业级语义层建模闭环（为 Phase 6B 混合 RAG 召回打好字段语义底座）。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokesandbox` 本阶段无需改动且保持原有网络隔离。
3. **Phase 6A 架构与安全铁律（严禁违背）**：
   - **路线 A 确定性不变**：Text-to-SQL 主链路坚持“语义字段召回 → 受控 DSL → 物理映射确定性编译”，100% 保留 RLS 强制注入、脱敏前置、`N:M` 防膨胀与三方言转译。
   - **AI 服务零直连红线不变**：`cokeai` 严禁直连任何数据库或 Redis；上下文改写所需的历史摘要与生效 DSL 仍由 `cokecatalog` 通过 HTTP 传入。
   - **会话删除数据卫生红线**：归档或软删除历史会话时必须同步清理 Redis 中的多轮缓存 Key，**严禁级联删除 `query_audit_log`（合规审计）或 `query_snapshot`（IM 卡片回跳快照）**。
   - **存量对象平滑兼容**：新建与编辑数据对象时强制拦截 `SELECT *` / `t.*`，但提供一键带 `/*字段注释*/` 展开能力；存量历史对象不强制中断旧回归测试，仅在编辑保存时触发合规校验。
   - **纯浅色视觉一致**：前端新增的会话管理器、语义字段配置台与展开确认弹窗严格延续 Phase 5A/5B 的浅色 Design Tokens 与 12px 灰色功能微文案规范。
   - **向后零退化**：Phase 1.5 ～ Phase 5B 的核心功能与 E2E 测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokeai\
│   │   └── app\
│   │       ├── models\dsl.py                      # 扩展 rewritten_question 与 alternative_interpretations 字段
│   │       ├── services\
│   │       │   ├── rewrite_service.py             # 【新增】多轮前置上下文独立改写（仅第 2 轮+ 触发）
│   │       │   └── llm_service.py                 # 接入前置改写 + 软/硬歧义分级（软歧义默认出数+备选口径）
│   │       └── api\internal_routes.py             # /internal/v1/semantic/parse-dsl 透出改写句与备选口径
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── db\
│   │       │   ├── migrations\phase6a.sql         # 扩展 chat_session（归档/置顶/软删）与语义字段归属/注释列
│   │       │   └── ds_manager.py                  # 新增三方言原生列注释提取 get_table_column_comments()
│   │       ├── models\{meta.py, session.py}       # 新增会话批量治理、SQL 展开、语义字段导入 Pydantic 模型
│   │       ├── services\
│   │       │   ├── session_service.py             # 支持搜索、筛选、置顶、归档、批量归档/恢复/软删与 Redis 清理
│   │       │   ├── sql_expander.py                # 【新增】sqlglot 禁 SELECT * 拦截 + 自动带 /*字段注释*/ 展开
│   │       │   ├── meta_service.py                # 支持 LOCAL_FIELD / SHARED_POOL 语义字段一键导入与合并
│   │       │   └── query_orchestrator.py          # SSE stage_1 透出 rewritten_question；result 透出 alternative_interpretations
│   │       └── api\
│   │           ├── session_routes.py              # 新增 PATCH 置顶/归档/重命名与 POST /api/v1/sessions/batch
│   │           └── meta_routes.py                 # 新增 /objects/inspect-and-expand-sql 与 /{obj_id}/import-semantic-fields
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts, queryStream.ts}
│           ├── components\
│           │   ├── ExecutionFlow.vue              # 升级：第 1 步透出“已结合上轮理解为：<rewritten_question>”
│           │   ├── AlternativeBar.vue             # 【新增】软歧义结果顶部一键切换口径胶囊条
│           │   ├── SessionManagerModal.vue        # 【新增】独立会话管理器（搜索/筛选/多选批量归档与删除）
│           │   ├── SqlExpandConfirmModal.vue      # 【新增】SELECT * 转 /*字段注释*/ 显式语句预览确认弹窗
│           │   └── SemanticFieldStudio.vue        # 【新增】数据对象语义字段一站式配置台（同义词/注释/映射/公共池）
│           └── views\
│               ├── ChatView.vue                   # 侧边栏收束仅显活跃会话 + 接入 AlternativeBar 与 SessionManager
│               └── MetaAdminView.vue              # 对象 SQL 接入展开确认弹窗 + 保存后一键导入语义字段入口
└── tests\e2e\
    └── test_phase6a_e2e.py                        # 【Task 5】Phase 6A 10 项全栈黑盒验收测试
```

---

## 2. 核心协议与数据结构契约（开发前锁定）

### 2.1 多轮改写与软歧义契约（`cokeai` ↔ `cokecatalog` ↔ `cokeweb`）

* **`POST /internal/v1/semantic/parse-dsl` 新增出参**：
  ```json
  {
    "status": "READY",
    "intent_type": "MODIFY_PREVIOUS",
    "rewritten_question": "按产品类型分组，查询目前各产品的产品代码、持仓份额及其环比变化",
    "dsl": { "...默认最高置信度 DSL..." },
    "alternative_interpretations": [
      {
        "label": "切换为按「产品类型」汇总看环比",
        "description": "移除产品代码明细列，按产品类型汇总持仓份额并计算环比",
        "dsl": { "...备选口径 DSL..." }
      }
    ]
  }
  ```
* **SSE 透出**：
  - `event: stage`（`step_key == "SEMANTIC_PARSE"`）的 `summary` 与 `rewritten_question` 字段携带改写后的完整问句。
  - `event: result` 新增 `alternative_interpretations: [...]`（无软歧义时为空数组 `[]`）。

### 2.2 会话治理与批量操作契约（`cokecatalog`）

* **扩展 `chat_session` 表（`phase6a.sql`）**：新增 `is_archived BOOLEAN DEFAULT FALSE`、`archived_at TIMESTAMP`、`is_pinned BOOLEAN DEFAULT FALSE`、`deleted_at TIMESTAMP`、`turn_count INT DEFAULT 0`、`first_question TEXT`。
* **批量操作接口 `POST /api/v1/sessions/batch`**：
  - 入参：`{"session_ids": ["uuid1", "uuid2"], "action": "ARCHIVE" | "UNARCHIVE" | "DELETE"}`
  - 权限校验：仅允许操作归属当前登录用户的 `session_ids`，越权返回 `403`。

### 2.3 禁 `SELECT *` 带注释展开与语义字段导入契约（`cokecatalog`）

1. **`POST /api/v1/meta/objects/inspect-and-expand-sql`（仅 `ADMIN`）**：
   - 入参：`{"datasource_id": "ds_default_pg", "sql_definition": "SELECT * FROM dws_prod_val_daily"}`
   - 出参：
     ```json
     {
       "has_star": true,
       "expanded_sql": "SELECT prod_code /*产品代码*/, trade_date /*交易日期*/, holding_share /*持仓份额*/ FROM dws_prod_val_daily",
       "columns": [
         { "physical_col": "prod_code", "comment": "产品代码", "inferred_type": "STRING", "suggested_role": "DIMENSION" },
         { "physical_col": "holding_share", "comment": "持仓份额", "inferred_type": "NUMERIC", "suggested_role": "METRIC" }
       ]
     }
     ```
2. **扩展 `meta_field_pool`（`phase6a.sql`）**：
   - `scope_type VARCHAR(16) DEFAULT 'SHARED_POOL'`：`LOCAL_FIELD`（单表独有语义字段）| `SHARED_POOL`（跨表公共一致性字段池）
   - `owner_object_id VARCHAR(64)`（当 `scope_type == 'LOCAL_FIELD'` 时指向所属数据对象）
   - `column_comment TEXT`（来自 SQL `/*注释*/` 或底库原生注释）
3. **`POST /api/v1/meta/objects/{object_id}/import-semantic-fields`（仅 `ADMIN`）**：
   - 自动解析对象显式 SQL 中的输出列、`/*块注释*/`（及 `-- 行注释`）与 Dry-Run 类型，一键批量创建或同步 `LOCAL_FIELD` 语义字段与物理映射，支持后续在界面上勾选“关联/合并为跨表公共池”。