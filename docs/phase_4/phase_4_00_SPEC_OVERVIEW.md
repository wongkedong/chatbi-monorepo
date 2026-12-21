# Phase 4 总纲与全局契约：万级离线数据集全链路测试与基线验收

> **使用方式**：将本文件放于 `docs/phase_4/` 作为全局上下文，按顺序依次配合 `phase4_01_TASK1` ~ `phase4_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：构建外键闭环、账实相符、刻意埋点的 **11.2 万行级离线测试数据集**（PostgreSQL 6.0 万行 + ClickHouse 5.2 万行），零代码挂载 60+ 业务字段池与 8+ 衍生公式，完成 80 题绝对真值对账、ModelOps 双版本回归与并发性能压测验收。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录隔离与命名对齐**：Phase 4 所有造数脚本、离线数据、配置包与测试套件统一放在 `scripts/phase4_datagen/`、`datasets/phase4_offline/`、`configs/phase4/`、`tests/phase4/` 与 `docs/phase_4/`，**严禁污染 `ChatbiPlatform/cokecatalog`、`cokeai`、`cokeweb`、`cokesandbox` 的核心业务代码**（仅在发现真实引擎 Bug 时允许定点修复并补充单测）。
3. **Phase 4 测试铁律（严禁违背）**：
   - **可逆切换原则**：灌库脚本必须支持 `--reset`（灌入 11.2 万行大数据集）与 `--restore-lite`（一键还原 Phase 1～3B 轻量种子数据），确保前序 `test_phase2a_e2e.py` ～ `test_phase3b_2_e2e.py` 回归测试零破坏。
   - **固定随机种子**：造数脚本必须固定种子（`seed = 20261220`），保证任意机器多次运行生成的 Parquet/CSV 文件、外键关系与埋点数值 100% 可复现。
   - **零代码扩域原则**：所有 60+ 扩展字段池、8+ 衍生公式、ES 实体索引与 RLS/脱敏规则必须通过 `cokecatalog` 外部 `/api/v1/meta/*` API 动态灌入，严禁硬编码进 `init_seed.py`。
   - **安全红线不变**：大数据集灌入后，`wh_readonly` 与 `ck_ro` 仍保持严格只读；RLS 越权行数与 PII 明文泄露数必须为 **0**。

---

## 1. 新增目录结构（基于 `F:\datacoke`）

```text
F:\datacoke
├── scripts/
│   └── phase4_datagen/
│       ├── generate_offline_data.py             # 【Task 1】11.2 万行确定性离线造数引擎
│       ├── verify_offline_data.py               # 【Task 1】外键闭环、账实相符与埋点校验脚本
│       ├── load_pg_ck.py                        # 【Task 2】PG COPY + CK insert_df 高速灌库与还原工具
│       └── apply_meta_bundle.py                 # 【Task 3】通过网关 API 零代码灌入元数据并触发巡检
├── datasets/
│   └── phase4_offline/                          # 【Task 1 产物】Parquet/CSV 离线包 + manifest.json (建议 .gitignore 忽略大文件)
├── configs/
│   └── phase4/
│       └── phase4_full_meta_bundle.json         # 【Task 3】PG + CK 4 业务域 / 60+ 字段池 / 8+ 公式配置包
├── tests/
│   └── phase4/
│       ├── golden_questions_80.json             # 【Task 4】80 题全能力黄金评测题库（含标准 DSL 与参考 SQL）
│       ├── build_ground_truth.py                # 【Task 4】直连底库计算 80 题绝对真值
│       ├── test_phase4_accuracy.py              # 【Task 4】双层自动化真值对账测试（确定性引擎 + E2E）
│       └── test_phase4_perf.py                  # 【Task 5】ModelOps 回归 + 单/20 并发性能压测
└── docs/
    └── phase_4/
        └── PHASE4_TEST_REPORT.md                # 【Task 5 产物】自动生成的 Phase 4 验收与性能基线报告
```

---

## 2. 万级离线数据集 Schema 与 6 类埋点总览

共享交易日历 `dim_trade_calendar` 覆盖 `2024-01-01` ～ `2026-12-31`（约 730 交易日），支撑 YoY/MoM 与滚动窗口：

1. **PostgreSQL (`chatbi_warehouse`, 共约 6.0 万行)**：
   - `dwd_org_hierarchy` (60 行)：3 部门 × 6 交易台 × 20 基金经理，多级 RLS 权限源。
   - `dwd_prod_info` (120 行)：FK `manager_id`，含 16 个业务属性及 `contact_name`/`contact_phone`（PII）。
   - `dws_prod_val_daily` (14,400 行)：120 产品 × 120 交易日（含上月/去年同期），满足 `aum ≈ nav * holding_share`。
   - `dws_prod_perf_daily` (14,280 行)：120 产品 × 119 交易日，**故意比估值表晚 1 个交易日**（水位错位）。
   - `dwd_prod_flow_detail` (18,000 行)：同产品同日 1～3 笔申赎流水，与估值表形成 **`N:M` 防膨胀**场景。
   - `dwd_limit_rule` (80 行) & `dws_limit_usage_daily` (12,000 行)：含正常/预警/超限三态、`owner_phone`（PII）及少量 `limit_cap = 0` 行。
2. **ClickHouse (`trade_ck`, 共约 5.2 万行)**：
   - `dim_security_info` (200 行)：证券代码/简称/资产大类/一二级行业/交易所/信用评级/发行人。
   - `dim_trader_broker` (40 行)：含 `trader_name`/`trader_phone`/`trader_email`（全套 PII）、`desk_id`/`dept_code`/`broker_name`。
   - `dwd_trade_execution` (40,000 行，按月分区 `MergeTree`)：FK `sec_code`/`trader_id`/`prod_code`（复用 PG 产品编码，专测 CK↔PG 跨库拦截），前 10 核心产品倾斜占 50% 笔数。
   - `dws_trade_flow_daily` (12,000 行，按月分区 `MergeTree`)：由 `dwd_trade_execution` 严格汇总派生（`net_inflow = buy - sell`），部分产品上月基期无成交（专测 `join_use_nulls=1`）。
3. **6 类刻意埋点**：① 相似名称实体消歧（如“稳健成长1号 / 稳健双债A / 稳健量化B”）；② 估值/业绩 1 日水位错位；③ 估值/流水 `N:M` 多对多关联；④ `limit_cap = 0` 除零边界；⑤ CK 上月基期空成交；⑥ 6+ 处 PII 敏感字段与多级 RLS 归属。