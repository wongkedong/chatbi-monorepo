# Phase 7B 总纲与全局契约：值级锚定消歧、严格单库实体图下降编译与双向枚举翻译

> **使用方式**：将本文件放于 `docs/phase_7B/` 作为全局上下文，按顺序依次配合 `phase7b_01_TASK1` ~ `phase7b_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：打通“低基数标准字典精确命中 + 高基数主数据别名/角色消歧 → 逻辑实体关系图连通性校验（杜绝非法 JOIN）→ 严格单数据源 1:N 锚点下降编译 → 物理值落译与结果集反向中文回译”的完整闭环，让数据资产层真正驱动在线问数。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokesandbox` 本阶段无需改动且保持原有网络隔离。
3. **Phase 7B 架构与安全铁律（严禁违背）**：
   - **路线 A 确定性不变**：LLM 仅输出引用逻辑资产 ID 与标准逻辑码的受控 DSL，绝不直接拼写物理表名、物理列名或物理枚举码。
   - **严格单物理库约束**：本阶段**严禁跨物理数据源路由或跨库 JOIN**；若逻辑上连通的实体在物理上分属不同数据源且无同源冗余映射，必须在编译前置阶段硬拦截并返回清晰业务/运维提示。
   - **AI 服务零直连红线不变**：`cokeai` 的字典精确匹配、主数据别名反查与角色消歧仅消费 `cokecatalog` 快照下发的内存数据与 ES 只读检索，**严禁直连任何业务库或 Redis**。
   - **脱敏前置不可绕过**：查询结果返回后必须先执行 `masking_service` 敏感列脱敏，再执行 `dict_translator` 枚举物理码反向中文回译，确保 NLG 与前端绝不接触明文 PII。
   - **向后零退化**：Phase 1.5 ～ Phase 7A 的核心功能、E2E 测试以及 Phase 4 的 80 题离线真值对账必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokeai\
│   │   └── app\
│   │       ├── models\dsl.py                      # 新增 NEED_ROLE_CLARIFICATION 状态、value_grounding 与 role_options
│   │       ├── services\
│   │       │   ├── value_grounding_service.py     # 【Task 1】标准字典精确匹配 + 主数据别名反查 + 关系触发词角色消歧
│   │       │   ├── recall_service.py              # 接入值级锚定高置信度线索，对命中字段强制提权
│   │       │   └── llm_service.py                 # 透出值级锚定结果；仅在角色真正模糊时返回 NEED_ROLE_CLARIFICATION
│   │       └── api\internal_routes.py             # 扩展 /internal/v1/rag/debug-recall 附带值级锚定与实体连通诊断
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── services\
│   │       │   ├── sql_router.py                  # 【Task 2】升级为双层下降路由器（实体图白名单 + 严格单库 + 1:N 锚点）
│   │       │   ├── sql_compiler.py                # 【Task 3】WHERE 条件按目标库/对象落译标准字典物理值
│   │       │   ├── dict_translator.py             # 【Task 3】结果集枚举物理码 → 业务标准中文反向回译器
│   │       │   └── query_orchestrator.py          # 编排角色澄清事件、字典回译与 caliber_card 资产白盒透出
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts, queryStream.ts}
│           ├── components\
│           │   ├── CaliberCapsule.vue             # 【Task 4】升级展示实体关联路径、字典归一化与主数据锚定标签
│           │   ├── RoleClarifyCard.vue            # 【Task 4】主体角色消歧一键点选澄清卡
│           │   └── RecallDebugSandbox.vue         # 【Task 4】新增「值级锚定与实体连通诊断」视图
│           └── views\ChatView.vue                 # 接入 RoleClarifyCard 与枚举中文展示
└── tests\
    └── e2e\test_phase7b_e2e.py                    # 【Task 5】Phase 7B 10 项全栈黑盒验收测试
```

---

## 2. 核心协议与数据结构契约（开发前锁定）

### 2.1 值级锚定与角色消歧契约（`cokeai` → `cokecatalog` → `cokeweb`）

* **`value_grounding` 结构（附着于 `parse-dsl` 出参及 `caliber_card`）**：
  ```json
  {
    "dict_matches": [
      {
        "matched_text": "做多",
        "dict_id": "dict_trade_side",
        "pool_id": "pool_trade_side",
        "logical_code": "BUY",
        "display_label": "买入"
      }
    ],
    "master_matches": [
      {
        "matched_text": "招行",
        "entity_id": "ent_org",
        "canonical_value": "招商银行股份有限公司",
        "resolved_pool_id": "pool_custodian_bank",
        "resolved_role_label": "托管行",
        "trigger_keyword": "托管"
      }
    ]
  }
  ```
* **角色消歧澄清事件（SSE `event: role_clarification`）**：
  - 仅当主数据命中多角色实体且问句无任何角色触发词时触发：
  ```json
  {
    "trace_id": "...",
    "status": "NEED_ROLE_CLARIFICATION",
    "entity_value": "招商银行股份有限公司",
    "message": "识别到机构主体「招商银行股份有限公司」，请确认您想查询的角色：",
    "role_options": [
      { "pool_id": "pool_custodian_bank", "label": "作为托管行（托管的产品）" },
      { "pool_id": "pool_issuer_name", "label": "作为发行主体（发行的证券）" }
    ]
  }
  ```

### 2.2 实体路径与拦截错误契约（`cokecatalog`）

* **新增标准业务拦截异常**：
  - `UnrelatedEntitiesError`：逻辑层两个实体在 `meta_entity_relation` 中无连通路径，返回业务人话说明（如“【基金经理】与【债券发行主体】之间未配置业务关联，无法合并查询”）。
  - `CrossDatasourceNotSupportedError`：物理层无单一数据源可覆盖全部所需字段，返回清晰单库提示。
* **`caliber_card` 新增白盒字段**：
  - `entity_paths`: `[{"source_entity": "机构主体", "relation_label": "托管于", "target_entity": "资管产品", "cardinality": "1:N"}]`
  - `value_grounding`: 同 2.1 节结构。