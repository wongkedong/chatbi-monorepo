# Phase 9 总纲与全局契约：零幻觉异步流式数据总结引擎、截断伴随聚合与 RLS 强制声明

> **使用方式**：将本文件放于 `docs/phase_9/` 作为全局上下文，按顺序依次配合 `phase9_01_TASK1` ~ `phase9_04_TASK4` 投喂给 AI 编程工具。  
> **核心目标**：为所有复杂问数结果默认提供**首屏零阻塞、数值零差错、截断不失真、权限口径零越界**的异步流式 AI 数据总结；核心原则是**剥夺大模型的计算权**，由 `cokecatalog` 通过确定性统计与伴随全局聚合生成 `Fact Pack`，`cokeai` 仅负责受控播报，再经逐句数值核验器把关后流式下发前端。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 4 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokesandbox` 保持原有网络隔离。
3. **Phase 9 架构与安全铁律（严禁违背）**：
   - **剥夺 LLM 计算权**：所有求和、均值、极值、占比及“万/亿”单位换算必须由 `cokecatalog` 确定性代码完成并预格式化，严禁交由大模型自行计算或小数点移位。
   - **语义可加性红线**：`ADDITIVE` 允许全局 `SUM`；`SEMI_ADDITIVE`（半可加时点指标）仅允许在单一交易日截面求和，跨多日严禁累加；`RATIO / FORMULA` 严禁直接 `SUM` 或简单算术平均。
   - **RLS 权限范围强制声明（三道保险）**：伴随全局聚合必须包裹已注入 RLS 的主查询 CTE；`Fact Pack` 强制注入 `rls_scope_text` 且 Prompt 强制声明；前端卡片头部强制渲染不可篡改的独立 RLS 范围角标。
   - **脱敏与回译前置**：严格执行 `只读 SQL 执行 → masking_service 脱敏 → dict_translator 中文回译 → 生成 Fact Pack → LLM 流式播报 → 逐句数值核验`。
   - **AI 服务零直连红线不变**：`cokeai` 的 `/internal/v1/summary/stream` 仅接收脱敏回译后的 `Fact Pack` 与样例行，严禁直连任何业务库或 Redis。
   - **向后零退化**：同时兼容 Route A（DSL）与 Phase 8（S2SQL）双引擎，Phase 1.5 ～ Phase 8 全部回归测试必须 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── db\migrations\phase9.sql           # 扩展 query_audit_log 与 query_snapshot 总结/截断/RLS 声明列
│   │       ├── models\summary.py                  # 【新增】FactPack、CompanionAggResult、SummaryStreamEvent 模型
│   │       ├── services\
│   │       │   ├── companion_agg_service.py       # 【Task 1】LIMIT N+1 截断探测 + 同源 CTE 伴随全局聚合（含 3.5s 超时降级）
│   │       │   ├── result_profiler.py             # 【Task 1】确定性 Fact Pack 统计器（按可加性规则 + 预格式化 + RLS 声明）
│   │       │   ├── summary_verifier.py            # 【Task 3】中文分句缓冲 + 数值正则核验器 + 100% 确定性模板降级
│   │       │   └── query_orchestrator.py          # 升级 SSE 管线：先推 event: result，再异步流式推 summary_* 事件
│   │       └── api\modelops_routes.py             # 支持为 SUMMARY 阶段绑定独立轻快小模型（如 7B/14B）
│   ├── cokeai\
│   │   └── app\
│   │       ├── services\summary_service.py        # 【Task 2】受控 NLG 流式总结服务（含确定性 Mock 流式模式）
│   │       └── api\internal_routes.py             # 新增 POST /internal/v1/summary/stream
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts, queryStream.ts}
│           ├── components\DataSummaryCard.vue     # 【Task 4】异步流式解读卡片（骨架屏/RLS 角标/范围徽章/已核验绿标）
│           └── views\{ChatView.vue, SnapshotView.vue}
└── tests\e2e\
    └── test_phase9_e2e.py                         # 【Task 4】Phase 9 全栈黑盒验收测试
```

---

## 2. 核心协议与数据结构契约（开发前锁定）

### 2.1 `Fact Pack` 确定性事实包契约（`cokecatalog` → `cokeai`）
```json
{
  "question": "查一下最近权益类产品的持仓情况，帮我总结一下",
  "rls_scope_text": "当前数据仅包含您的权限范围（管辖基金经理：张伟）",
  "aggregation_scope": "FULL_COMPANION_AGG",
  "is_truncated": true,
  "displayed_rows": 1000,
  "total_rows": 4250,
  "time_basis": "截至 2026-12-18（单一最新交易日截面）",
  "metrics_profile": [
    {
      "field_name": "持仓份额",
      "additive_type": "SEMI_ADDITIVE",
      "sum_display": "1.23亿份（精确值 123,456,789.45份）",
      "avg_display": "2.90万份",
      "max_item": { "entity": "稳健成长1号", "value_display": "1,850.00万份" },
      "min_item": { "entity": "价值优选3号", "value_display": "12.50万份" },
      "top3_concentration_display": "38.42%"
    }
  ],
  "valid_number_pool": ["1.23", "123456789.45", "2.90", "1850.00", "12.50", "38.42", "4250", "1000"],
  "sample_rows": [ "...脱敏且中文回译后的前 10 行样例..." ]
}
```

### 2.2 异步流式 SSE 事件契约（追加在 `event: result` 之后）
1. `event: result`：立即下发完整表格、ECharts 配置与《取数说明书》，**零阻塞首屏**。
2. `event: summary_start`：`{"trace_id": "...", "aggregation_scope": "FULL_MEMORY | FULL_COMPANION_AGG | SAMPLE_TOP_N", "total_rows": 4250, "rls_scope_text": "..."}`
3. `event: summary_chunk`：`{"sentence": "在您的权限范围（管辖基金经理：张伟）内，本次共命中 4,250 条记录...", "verified": true}`
4. `event: summary_done`：`{"summary_mode": "LLM_VERIFIED | TEMPLATE_FALLBACK | SKIPPED", "verified": true, "latency_ms": 620, "rls_scope_text": "...", "aggregation_scope": "..."}`