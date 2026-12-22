# Phase 10B 总纲与全局契约：“干净四件套”分组召回、业务口径规则注入与智能 0-JOIN 编译

> **前置依赖**：Phase 10A 全部 5 个 Task 已验收通过。  
> **使用方式**：将本文件放于 `docs/phase_10B/` 作为全局上下文，按顺序依次配合 `phase10b_01_TASK1` ~ `phase10b_04_TASK4` 投喂给 AI 编程工具。  
> **核心目标**：让 Phase 10A 落地的 **「字段分组（Aspect）」「业务口径与规则（第 7 资产模块）」「主/副物理列映射与 `JOIN_ONLY` 噪声隔离」** 在运行期问数链路中真正发挥威力——在 `cokeai` 侧落地“干净四件套（实体 + 关系 + 分组去重语义字段 + 业务规则）”精准召回，在 `cokecatalog` 侧落地 **智能 0-JOIN 编译**，并在《取数说明书》与召回调试沙箱中实现全链路白盒透明。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 4 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokeai`、`ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokeai` 依然严守零数据库、零 Redis 直连红线。
3. **Phase 10B 架构与编译铁律（严禁违背）**：
   - **噪声绝对隔离**：凡标记 `ai_visible = False` 或 `is_join_only = True` 的语义字段，**严禁进入 RAG 召回结果与 LLM Prompt**，确保大模型永远只看到唯一的业务主键（如全库唯一的 `产品代码`）。
   - **智能 0-JOIN 安全红线**：仅当目标单表（如快照表）能 **100% 满足所有查询列 + 当前用户 RLS 隔离条件 + 命中的 `DEFAULT_SCOPE` 默认规则** 时，才允许跳过主表（Anchor）执行 0-JOIN；只要任意一项需要主表列，必须强制拉入主表并以主表业务键为准。
   - **双引擎同享升级**：干净四件套 Prompt 与智能 0-JOIN 编译必须同时兼容 **Route A（DSL）** 与 **Phase 8（S2SQL）** 双引擎。
   - **向后零退化**：Phase 1.5 ～ Phase 10A 全部回归测试以及 Phase 4（80 题）/ Phase 8（20 题）基准对账准确率不得下降。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokeai\
│   │   └── app\
│   │       ├── services\
│   │       │   ├── recall_service.py              # 【Task 1】过滤 ai_visible/is_join_only + 字段分组主题召回 + 业务规则匹配
│   │       │   ├── rule_matcher.py                # 【Task 1 新增】NAMED_FILTER / DEFAULT_SCOPE / TERM_CONVENTION 规则匹配器
│   │       │   ├── prompt_builder.py              # 【Task 1】DSL 侧升级为“实体→字段分组”结构的干净四件套 Prompt
│   │       │   └── s2sql_prompt_builder.py        # 【Task 1】S2SQL 侧同步升级为分组结构的干净四件套 Prompt
│   │       └── models\dsl.py                      # 透出 triggered_rules、matched_field_groups、filtered_noise_count
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── services\
│   │       │   ├── sql_router.py                  # 【Task 2】落地智能 0-JOIN 决策器（单表满足列+RLS+默认规则免连主表）
│   │       │   ├── sql_compiler.py                # 【Task 2】支持 NAMED_FILTER / DEFAULT_SCOPE 规则编译与 CaliberCard 透出
│   │       │   ├── s2sql_translator.py            # 【Task 2】S2SQL 内层本体 CTE 同步支持智能 0-JOIN 与默认规则注入
│   │       │   └── query_orchestrator.py          # 将 triggered_rules 与 join_strategy 写入取数说明书与审计日志
│   │       └── models\query.py                    # CaliberCard 扩展 triggered_rules、join_strategy 字段
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts}
│           ├── components\
│           │   ├── CaliberCapsule.vue             # 【Task 3】《取数说明书》展示命中的业务口径规则与智能 0-JOIN 徽章
│           │   └── RecallDebugSandbox.vue         # 【Task 3】召回调试沙箱新增“干净四件套”分栏（命中分组/业务规则/噪声过滤数）
└── tests\e2e\
    └── test_phase10b_e2e.py                       # 【Task 4】Phase 10B 全栈黑盒验收测试
```

---

## 2. 核心运行期契约（开发前锁定）

### 2.1 “干净四件套”结构化 Prompt 视图
```text
[实体: 资管产品 (ent_product)]（业务主键: 产品代码）
  ├─ 基本信息: 产品代码, 产品名称, 产品类型, 托管行, 成立日期
  ├─ 估值与持仓: 单位净值, 累计净值, 持仓份额, 资产净值
  └─ 风险指标: 近1月最大回撤, 年化波动率, 夏普比率

[实体关系白名单]
  - 资管产品 (1) <--[管理]--> (N) 逐笔成交 (关联键: 产品代码)

[命中的业务口径与规则]
  - [命名筛选] 存续产品: 产品状态 IN ('运作中', '开放期')
  - [默认防坑] 资管产品(估值与持仓): 未指定日期时默认锁定最新有数交易日
```

### 2.2 智能 0-JOIN 决策与透出枚举
- `SMART_0_JOIN`：目标单表（如快照表）已完整覆盖查询列、RLS 隔离列与默认规则列，免去主表 JOIN，提升查询性能。
- `ANCHOR_JOIN`：因查询涉及主表属性（如 `产品名称`）、或 RLS / `DEFAULT_SCOPE` 规则依赖主表列，自动锚定主表（Anchor）关联并以主表业务键为准。