# Phase 5A 总纲与全局契约：极简浅色底座、可切导航布局、实时流程图与业务可解释性

> **使用方式**：将本文件放于 `docs/phase_5A/` 作为全局上下文，按顺序依次配合 `phase5a_01_TASK1` ~ `phase5a_04_TASK4` 投喂给 AI 编程工具。  
> **核心目标**：以极简清爽的金融科技浅色视觉为基调，重构全站 `100vh` 锁定视口与 3 种可热切导航布局，统一 12px 灰色功能微文案；扩展后端 SSE 阶段负载，在问数工作台落地 5 步实时执行流程图、多轮上下文状态条、人话版《取数说明书》与金融级表格体验。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 4 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog` 与 `ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokeai` 与 `cokesandbox` 本阶段无需改动且保持原有网络隔离。
3. **Phase 5A 架构与体验铁律（严禁违背）**：
   - **纯浅色极致打磨**：本阶段专注浅色模式（白底 `#FFFFFF` / 画布灰 `#F8FAFC` / 细边框 `#E2E8F0` / 品牌主色 `#2563EB`），不做深浅主题切换，避免分散视觉打磨精力。
   - **SSE 向后兼容**：扩展 `event: stage` 负载时必须保留原有基础字段（如 `stage`、`message`），仅增量附加结构化摘要与耗时字段，确保前序 E2E 与流解析测试零破坏。
   - **权限与脱敏红线不变**：`/api/v1/query/suggest-terms` 仅返回当前用户可见且未熔断的健康指标，严禁泄露管理员专属元数据或未脱敏敏感信息。
   - **向后零退化**：Phase 1.5 ～ Phase 4 的核心接口与 E2E 测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\ChatbiPlatform\
├── cokecatalog\
│   ├── app\
│   │   ├── api\
│   │   │   └── query_routes.py                    # 新增 GET /api/v1/query/suggest-terms
│   │   └── services\
│   │       └── query_orchestrator.py              # 升级 SSE event: stage 为 5 步富负载结构
│   └── tests\
│       └── test_phase5a_sse_suggest.py            # 【Task 1】SSE 富阶段与联想接口单测
└── cokeweb\
    ├── package.json                               # 新增 lucide-vue-next（统一极简线性图标）
    └── src\
        ├── style.css                              # 极简浅色 Design Tokens、等宽数字与滚动条样式
        ├── stores\
        │   └── layout.ts                          # 【新增】3 种导航布局状态（left|drawer|top）持久化
        ├── api\
        │   ├── schema.d.ts                        # npm run gen:api 刷新
        │   ├── types.ts                           # 扩展 StageEventPayload 与 SuggestTerm 类型
        │   └── queryStream.ts                     # 解析 5 步富阶段事件并驱动流程图状态
        ├── components\
        │   ├── AppShell.vue                       # 【新增】100vh 锁定视口 + 3 种可切导航引擎
        │   ├── PageHeader.vue                     # 【新增】全站统一页面标题 + 12px 灰色功能导语组件
        │   ├── ExecutionFlow.vue                  # 【新增】5 步实时问数流程图（脉冲/秒表/分支/折叠条）
        │   ├── ActiveContextBar.vue               # 【新增】固定输入框上方的多轮生效口径条
        │   ├── TermSuggestPopover.vue             # 【新增】输入框 `/` 快捷联想指标与实体浮层
        │   ├── CaliberCapsule.vue                 # 升级：人话版《取数说明书》+ 点击微调 + 专家白盒
        │   ├── DataTable.vue                      # 升级：红涨绿跌、tabular-nums、吸顶冻结、复制/导出
        │   └── ZeroResultCard.vue                 # 升级：一键放宽条件/去筛选重查急救按钮
        └── views\
            ├── ChatView.vue                       # 重构为固定视口工作区 + 流程图 + 追问胶囊
            └── {MetaAdminView, GovernanceView, AuditLogView, ModelOpsView, SubscriptionView}.vue
                                                   # 统一接入 PageHeader 浅灰微文案与浅色卡片规范
```

---

## 2. 核心接口与 SSE 契约（开发前锁定）

### 2.1 后端 SSE `event: stage` 富负载契约（5 个标准业务阶段）

每次问数过程中，`cokecatalog` 按顺序推送 `event: stage`（同一 `step_key` 先推 `running`，完成后推 `done` 或 `branch`）：

```json
{
  "step_key": "ROUTE_AND_GUARD",
  "step_index": 2,
  "title": "锁定数据表与防错路由",
  "status": "done",
  "summary": "锁定 PG 估值+流水表 · 启用 N:M 防重复计算",
  "latency_ms": 42,
  "branch_badge": "N:M 防膨胀",
  "detail_tags": ["PostgreSQL", "2张表关联", "先聚合防膨胀"]
}
```
5 个固定 `step_key` 与业务标题：
1. `SEMANTIC_PARSE`：`理解问题与上下文`（分支徽章示例：`多轮继承` / `实体消歧` / `维护降级`）
2. `ROUTE_AND_GUARD`：`锁定数据表与防错路由`（分支徽章示例：`N:M 防膨胀` / `故障转移` / `跨库拦截`）
3. `CALIBER_AND_AUTH`：`校验时间基准与数据权限`（分支徽章示例：`水位线对齐` / `RLS 隔离`）
4. `DATA_EXECUTION`：`安全执行数仓查询`（分支徽章示例：`缓存命中` / `Python 沙箱`）
5. `VISUAL_AND_EXPLAIN`：`生成图表与白盒解读`（分支徽章示例：`双轴组合图` / `敏感列脱敏`）

### 2.2 快捷指标联想接口契约（`GET /api/v1/query/suggest-terms`）

* **入参**：`q?: string`（模糊搜索关键词）、`limit?: int`（默认 15，最大 30）。
* **出参**：
  ```json
  {
    "items": [
      {
        "term_type": "METRIC",
        "label": "持仓份额",
        "pool_id": "pool_holding_share",
        "domain_name": "资管产品与业绩",
        "hint": "半可加时点指标 · 默认取最新交易日"
      },
      {
        "term_type": "FORMULA",
        "label": "限额使用率",
        "pool_id": "pool_limit_usage_rate",
        "domain_name": "合规限额监控",
        "hint": "衍生公式 · 已用敞口 ÷ 限额上限"
      }
    ]
  }
  ```
* **安全约束**：仅返回活跃且未熔断的健康字段池与公式池，自动过滤已 `BROKEN` 的指标。