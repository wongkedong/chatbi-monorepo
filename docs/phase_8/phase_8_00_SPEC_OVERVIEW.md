# Phase 8 总纲与全局契约：S2SQL 双引擎实验分支与 100 题 AB 评测体系

> **分支建议**：`git checkout -b feat/s2sql-ab-engine`  
> **使用方式**：将本文件放于 `docs/phase_8/` 作为全局上下文，按顺序依次配合 `phase8_01_TASK1` ~ `phase8_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：在不破坏现有 Route A（受控 JSON DSL）主干的前提下，吸收 SuperSonic 的核心工程范式——**两段式 `parse/execute`、两轮解析、`OnePassSC` 自洽投票（默认 3 路）、规则修正链、`S2SQL` 中间语义 SQL 与“内层本体 CTE + 外层 S2SQL”翻译器、脱敏 `PENDING` 记忆回流**——并通过 100 题（80 题标准集 + 20 题复杂即席加难题）4 组 AB 评测产出量化合入决策报告。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 内增量演进，AB 基准测试放于 `tests/phase8_ab/`，**严禁新建 `services/` 或 `apps/` 目录**；`cokesandbox` 保持原隔离状态不动。
3. **Phase 8 架构与安全铁律（严禁违背）**：
   - **明确摒弃 `LLMPhysicalSqlCorrector`**：物理 SQL 编译完成后，**严禁交回 LLM 做任何二次改写或性能优化**，确保内层 CTE 焊死的 RLS 行级隔离、`N:M` 防膨胀与防除零逻辑 100% 不可绕过。
   - **严格单物理库与实体白名单**：S2SQL 翻译器必须复用 Phase 7B 的实体连通校验与单数据源分桶守卫，严禁拼装跨物理库 JOIN 或无关系实体的幻觉 JOIN。
   - **AI 服务零直连红线不变**：`cokeai` 依然零业务数据库、零 Redis 直连；两轮解析、S2SQL 生成、`OnePassSC` 投票与规则修正全部基于快照内存数据与 ES 只读检索完成。
   - **默认路由零侵入**：默认 `engine_mode = 'DSL'`，确保主干行为与 Phase 1.5 ～ Phase 7B 的全部回归测试 100% 零退化。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── db\migrations\phase8.sql           # 扩展路由/评测/审计表 engine_mode/sc_votes/s2sql 列；新增 parse_artifact 与 memory 表
│   │       ├── models\query.py                    # 新增 ParseRequest/ParseArtifact/ExecuteRequest 与三段 SQL 追踪模型
│   │       ├── services\
│   │       │   ├── s2sql_translator.py            # 【Task 3】内层本体 CTE + 外层 S2SQL 改写、字典落译与三方言编译
│   │       │   ├── memory_feedback_service.py     # 【Task 3】成功问答 PII 脱敏清洗与 PENDING 记忆库审核转正
│   │       │   └── query_orchestrator.py          # 支持两段式 parse/execute 落库与 engine_mode 路由分流
│   │       └── api\
│   │           ├── query_routes.py                # 新增 POST /api/v1/query/parse 与 POST /api/v1/query/execute
│   │           └── modelops_routes.py             # 新增 /api/v1/modelops/memories/*（PENDING 记忆审核收件箱）
│   ├── cokeai\
│   │   └── app\
│   │       ├── models\dsl.py                      # 扩展 engine_mode、sc_votes、parsed_s2sql、corrected_s2sql、sc_consensus_score
│   │       ├── services\
│   │       │   ├── s2sql_prompt_builder.py        # 【Task 2】紧凑业务 Schema 文本 + 锁定相似度 >0.989 的 Few-Shot 抽样
│   │       │   ├── s2sql_parser.py                # 【Task 2】两轮解析 + OnePassSC 并发自洽投票 + 温度 0→0.5 重试
│   │       │   ├── rule_corrector.py              # 【Task 2】sqlglot 确定性修正链（别名/时间/语法/默认聚合补全）
│   │       │   └── llm_service.py                 # 按 engine_mode 分发 DSL / S2SQL 策略并支持 DSL 侧复用投票与修正
│   │       └── api\internal_routes.py             # /internal/v1/semantic/parse-dsl 兼容透出 S2SQL 演化字段
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts}
│           ├── components\CaliberCapsule.vue      # 专家白盒新增三段 SQL 演化对比（原始 S2SQL → 修正 S2SQL → 物理 SQL）
│           └── views\{ChatView.vue, ModelOpsView.vue}
│                                                  # 管理员引擎切换开关、路由 engine_mode/sc_votes、AB 对比图与记忆审核箱
├── tests\
│   └── phase8_ab\
│       ├── complex_adhoc_20.json                  # 【Task 5】20 题高阶即席加难题（HAVING/CASE WHEN/多层聚合/子查询）
│       ├── build_adhoc_ground_truth.py            # 【Task 5】直连底库计算 20 题绝对真值
│       └── run_ab_benchmark.py                    # 【Task 5】100 题 4 组对照（A1/A2/B1/B2）一键评测脚本
└── docs\
    └── phase_8\
        └── AB_DECISION_REPORT.md                  # 【Task 5 产物】自动生成的 AB 量化决策报告
```

---

## 2. 核心数据模型与 AB 对照矩阵（开发前锁定）

### 2.1 新增与扩展元数据表（`chatbi_meta` — `phase8.sql`）
1. **扩展 `ai_model_route`、`ai_eval_run`、`query_audit_log`**：
   - `engine_mode VARCHAR(16) DEFAULT 'DSL'`（`DSL` | `S2SQL` | `AUTO`）
   - `sc_votes INT DEFAULT 1`（默认 1 关闭；开启自洽投票建议设为 `3`）
   - `parsed_s2sql TEXT`、`corrected_s2sql TEXT`、`sc_consensus_score FLOAT`（共识投票得票率，0.0～1.0）
2. **新增 `query_parse_artifact`（两段式解析持久化）**：
   - `parse_id UUID PK`、`query_id UUID NOT NULL`、`user_id VARCHAR(64)`、`session_id VARCHAR(64)`、`engine_mode VARCHAR(16)`、`question TEXT`、`dsl_json JSONB`、`parsed_s2sql TEXT`、`corrected_s2sql TEXT`、`physical_sql TEXT`、`caliber_card_json JSONB`、`status VARCHAR(24)`、`created_at TIMESTAMP`
3. **新增 `ai_memory_candidate`（自动记忆回流收件箱）**：
   - `memory_id UUID PK`、`domain_id VARCHAR(64)`、`engine_mode VARCHAR(16)`、`question TEXT`（已 PII 脱敏）、`schema_summary TEXT`、`dsl_json JSONB`、`s2sql TEXT`、`status VARCHAR(16) DEFAULT 'PENDING'`（`PENDING` | `APPROVED` | `REJECTED`）、`source_audit_id BIGINT`、`reviewed_by VARCHAR(64)`、`created_at TIMESTAMP`

### 2.2 100 题 4 组 AB 对照矩阵
| 对照组 | `engine_mode` | `sc_votes` | 规则修正 | 核心评估目标 |
| :--- | :--- | :--- | :--- | :--- |
| **A1（当前基线）** | `DSL` | `1` | 否 | 确立现有 Route A 在 80 题标准集 + 20 题加难题的基准线 |
| **A2（DSL 增强）** | `DSL` | `3` | 是 | 验证纯吸收自洽投票 + 规则修正对原 DSL 路线的增益 |
| **B1（S2SQL 单路）** | `S2SQL` | `1` | 是 | 验证无投票开销下 S2SQL 对小模型的原生亲和度与加难题突破 |
| **B2（S2SQL 满血）** | `S2SQL` | `3` | 是 | 验证 SuperSonic 完整形态的准确率天花板与 P95 延迟代价 |