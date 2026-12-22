# Phase 10C 总纲与全局契约：执行轨迹召回白盒化、问数输出精简收纳与内置建模指南

> **前置依赖**：Phase 10A 与 Phase 10B 已验收通过。  
> **使用方式**：将本文件放于 `docs/phase_10C/` 作为全局上下文，按顺序依次配合 `phase10c_01_TASK1` ~ `phase10c_03_TASK3` 投喂给 AI 编程工具。  
> **核心目标**：
> 1. **执行轨迹召回白盒化**：在智能问数执行轨迹中清晰透出“召回了哪些实体/分组/语义字段/字典值/业务规则”以及**确定性人话版召回理由**（零额外 LLM 耗时），并附带噪声列过滤记录。
> 2. **全链路清除“字段池”历史术语**：统一清理 `cokeai`、`cokecatalog`、`cokeweb` 中的“字段池 / 公共池 / 锁定字段池”字样，替换为规范的“语义资产 / 语义字段”。
> 3. **问数输出区极简收纳**：默认仅展开 **AI 文字总结 + 图表 + 表格/文字输出**（及需用户决策的异常澄清卡），将「取数说明书/口径胶囊」「执行轨迹/召回详情」「SQL 技术白盒」默认收纳为紧凑单行摘要条，按需展开。
> 4. **内置「建模指南」抽屉**：将《数据资产与实体配置说明书》核心 8 步 SOP 与决策速查表内嵌至数据资产管理页右上角抽屉，降低配置门槛。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 3 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokeai`、`ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokeai` 依然严守零数据库、零 Redis 直连红线。
3. **Phase 10C 体验与性能铁律（严禁违背）**：
   - **召回理由零额外 LLM 耗时**：每条召回理由必须由 `cokeai` 根据实际命中的检索通道（BM25 / 向量重排 / 分组主题 / 值锚定 / 拓扑补全 / 业务规则）确定性拼接生成，严禁再额外调用大模型解释。
   - **异常与澄清卡片严禁折叠**：`DisambiguateCard`、`RoleClarifyCard`、`ZeroResultCard`、`DegradedNoticeCard` 属于强交互或告警节点，任何情况下必须保持默认展开。
   - **向后零退化**：不破坏既有 SSE 事件名称与 `query_audit_log` 兼容结构，Phase 1.5 ～ Phase 10B 核心回归测试 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokeai\
│   │   └── app\
│   │       ├── models\dsl.py                      # 【Task 1】新增 RecallTraceItem、RecallTracePayload 模型
│   │       └── services\
│   │           ├── recall_service.py              # 【Task 1】生成带确定性召回理由的 recall_trace 与噪声过滤清单
│   │           └── llm_service.py                 # 透出 recall_trace，清理残留“字段池”提示文案
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── models\query.py                    # 【Task 1】扩展 ExecutionTrace / QueryResponse 携带 recall_trace
│   │       └── services\
│   │           ├── query_orchestrator.py          # 【Task 1】SSE stage_label 去“字段池”化，透传 recall_trace 并落审计
│   │           └── sql_router.py                  # 清理日志/说明书中的“字段池”旧文案
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts, queryStream.ts}
│           ├── components\
│           │   ├── ExecutionFlow.vue              # 【Task 2】默认收纳单行状态条；展开展示召回四件套、召回理由与噪声过滤
│           │   ├── CaliberCapsule.vue             # 【Task 2】默认收纳单行口径摘要条；展开查看取数说明书与胶囊微调
│           │   ├── StageProgress.vue              # 【Task 2】执行中单行极简进度条，完成后自动收敛
│           │   └── ModelingGuideDrawer.vue        # 【Task 2 新增】数据资产页内置「建模指南」抽屉（8 步 SOP + 速查表）
│           └── views\
│               ├── ChatView.vue                   # 【Task 2】输出区精简排版（默认只展总结+图表+表格）
│               └── assets\*.vue                   # 【Task 2】右上角挂载「建模指南」抽屉入口
└── tests\e2e\
    └── test_phase10c_e2e.py                       # 【Task 3】Phase 10C 全栈黑盒验收测试
```

---

## 2. 核心契约：`recall_trace` 召回白盒结构（开发前锁定）

```json
{
  "entities": [
    { "entity_id": "ent_product", "entity_name": "资管产品", "reason": "命中语义字段所属主体" }
  ],
  "field_groups": [
    { "group_id": "grp_prod_risk", "group_name": "风险指标", "entity_name": "资管产品", "reason": "问句命中分组触发词「风险」" }
  ],
  "fields": [
    {
      "pool_id": "f_holding_share",
      "field_name": "持仓份额",
      "entity_name": "资管产品",
      "group_name": "估值与持仓",
      "field_role": "METRIC",
      "source_channel": "BM25_EXACT | VECTOR_RERANK | GROUP_EXPANSION | VALUE_GROUNDING | GRAPH_COMPLETION | BUSINESS_RULE",
      "score": 0.92,
      "reason": "问句直接命中字段名/同义词「持仓份额」（BM25 得分 0.92）"
    }
  ],
  "value_groundings": [
    { "raw_text": "招行", "matched_value": "招商银行股份有限公司", "field_name": "托管行", "source": "MASTER_VALUE", "reason": "命中主数据简称别名" }
  ],
  "business_rules": [
    { "rule_id": "rule_latest_trade_date", "rule_name": "默认最新交易日", "rule_type": "DEFAULT_SCOPE", "reason": "命中实体「资管产品」默认防坑口径（问句未指定日期）" }
  ],
  "filtered_noise": {
    "count": 3,
    "samples": ["逐笔成交.prod_code (JOIN_ONLY)", "dim_prod_info.etl_updated_at (AI 不可见)"]
  }
}
```