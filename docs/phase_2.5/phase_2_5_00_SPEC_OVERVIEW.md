# Phase 2.5 总纲与全局契约：ClickHouse 列式 OLAP 数据源支持

> **使用方式**：将本文件放于 `docs/phase_2.5/` 作为全局上下文，按顺序依次配合 `phase2_5_01_TASK1` ~ `phase2_5_04_TASK4` 投喂给 AI 编程工具。  
> **核心目标**：在已有的多数据源与 `sqlglot` 架构上完整接入 ClickHouse（HTTP 协议只读驱动 + 方言转译 + `NaN/Inf` 清洗 + Dry-Run 校验），实现“零代码挂接 ClickHouse 高频交易流水专题”，完成 PG / MySQL / ClickHouse 三大主流引擎的统一抽象。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 4 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务名严格对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 目录内增量演进，Docker 服务名对齐 `cokecatalog`、`cokeai`、`cokeweb`，**严禁新建 `services/` 或 `apps/` 目录**；Compose 变更需同步维护 `docker-compose.yml` 与 `docker-compose.dev.yml`。
3. **Phase 2.5 架构与安全铁律（严禁违背）**：
   - **只读与资源双保险**：ClickHouse 必须使用严格只读账号 `ck_ro`（`readonly = 1`），且每次查询必须在 HTTP `settings` 中显式下发 `readonly=1`、`max_execution_time=15`、`max_result_rows=10000`、`result_overflow_mode='break'` 及 `max_bytes_to_read` 内存防爆限制。
   - **零代码扩域红线**：Task 1 仅在 `clickhouse-trade` 中建物理表与测试数据，**严禁在 `init_seed.py` 或后端代码中硬编码任何交易流水元数据或指标名**；直到 Task 4 验收时通过外部 API 动态灌入 `configs/datasource_ck_trade_bundle.json`。
   - **网络隔离与脱敏红线不变**：新增的 `clickhouse-trade` 仅挂载到 `db_net`；`cokeai` 继续保持零数据库直连；敏感列脱敏必须在结果返回前端及发往 `cokeai` 生成 NLG 摘要之前执行。
   - **向后零退化**：Phase 2B 的 12 项 E2E 验收测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── docker-compose.yml                                 # 新增 clickhouse-trade (仅挂 db_net)
├── docker-compose.dev.yml                             # 同步暴露 clickhouse-trade HTTP 端口 8123
├── configs/
│   └── datasource_ck_trade_bundle.json                # 【零代码扩域包】动态注册 CK 数据源 + 交易流水专题
├── infra/
│   └── clickhouse/
│       ├── init_trade.sql                             # 初始化 trade_ck 库、MergeTree 分区表与模拟数据
│       └── users.d/
│           └── readonly_user.xml                      # 定义严格只读账号 ck_ro (readonly=1)
├── ChatbiPlatform/
│   ├── cokecatalog/
│   │   ├── requirements.txt                           # 新增 clickhouse-connect
│   │   ├── app/
│   │   │   ├── db/ds_manager.py                       # 补全 ClickHouse 只读执行、探活与 NaN/Inf 结果清洗
│   │   │   ├── services/meta_service.py               # 适配 CK Dry-Run (EXPLAIN AST + LIMIT 0 提取列名)
│   │   │   └── services/sql_compiler.py               # 校准 sqlglot (postgres -> clickhouse) 方言转译
│   │   └── tests/
│   │       └── test_phase2_5_ck.py                    # Task 2 单元测试（真实在 CK 上执行校验）
│   ├── cokeai/
│   │   └── app/services/llm_service.py                # 确认零硬编码泛化，扩展 Mock 模式支持交易流水问句
│   └── cokeweb/
│       └── src/
│           ├── components/CaliberCapsule.vue          # 适配 ClickHouse 方言徽章展示
│           └── views/MetaAdminView.vue                # 选择 clickhouse 时自动填充默认端口 8123 与提示
└── tests/e2e/
    └── test_phase2_5_ck_e2e.py                        # Phase 2.5 全栈黑盒 E2E 验收测试（8 项）
```

---

## 2. ClickHouse 适配核心技术规范

1. **驱动选型**：统一使用官方 HTTP 协议驱动 `clickhouse-connect`（默认端口 `8123`），避免原生 TCP 协议在容器代理与异步环境中的连接池兼容问题。
2. **结果安全归一化（防 JSON 崩溃）**：CK 浮点除零可能返回 `Inf` / `-Inf` / `NaN`，`ds_manager.py` 出口必须统一清洗：`math.isnan(v) or math.isinf(v)` 转为 `None`；`Decimal` 转 `float`；`date`/`datetime`/`UUID` 转 `str`。
3. **Dry-Run 校验策略**：当目标数据源 `dialect == "clickhouse"` 时，先执行 `EXPLAIN AST <sql>` 验证语法，再执行 `SELECT * FROM (<sql>) LIMIT 0` 通过 `result.column_names` 提取物理列名列表。
4. **模拟业务场景（高频交易成交与资金流水）**：
   - `dwd_trade_execution`（逐笔成交明细，`MergeTree PARTITION BY toYYYYMM(trade_date)`）：`exec_id`, `prod_code`, `trade_date`, `side` (`'BUY'`/`'SELL'`), `trade_amount`, `fee_amount`, `desk_id` (`DESK_A`/`DESK_B`), `trader_name`, `trader_phone`（手机号敏感列）。
   - `dws_trade_flow_daily`（每日资金流汇总，`MergeTree PARTITION BY toYYYYMM(trade_date)`）：`prod_code`, `trade_date`, `inflow_amount`, `outflow_amount`, `net_flow`, `desk_id`。
   - 数据覆盖 `2026-12-07` 至 `2026-12-18`，其中同一产品同一天存在多笔成交明细（便于验证聚合与 `N:M` 防膨胀）。