# Phase 4 - Task 4：80 题全能力黄金题库与绝对真值对账引擎

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行全量 80 题对账测试并停止等待确认。

---

## 1. 开发目标
构建覆盖平台全部核心能力的 80 题黄金评测集，通过底库参考 SQL 直算“绝对真值（Ground Truth）”，在 11.2 万行真实数据规模下完成**确定性引擎层 + 端到端语义层**的逐行逐列自动数值对账。

## 2. 具体开发内容
1. **编写 80 题黄金题库（`tests/phase4/golden_questions_80.json`）**：
   - 每题包含：`qid`、`category`、`domain_id`、`dialect`（`postgres`/`clickhouse`）、`user_role`（`admin`/`mgr_a`/`mgr_b`/`compliance_01`）、`question`、`expected_dsl`、`reference_sql`（直接针对底库的绝对真值参考 SQL）、`expect_behavior`（`DATA_MATCH` | `DISAMBIGUATE` | `ZERO_RESULT_DIAG` | `CROSS_DS_BLOCKED` | `MASKED_CHECK`）。
   - **80 题分布配比**：
     1. 单表 0-JOIN 降级（10 题，覆盖 PG/CK）
     2. 多表 Steiner 寻路与公共水位线对齐（10 题，验证估值/业绩 1 日错位对齐）
     3. `N:M` 先聚合防膨胀（10 题，估值表 × 1.8 万行申赎流水表）
     4. 衍生公式池与防除零（10 题，覆盖 8 个公式及 `limit_cap = 0`）
     5. 高阶分析算子（12 题：PG/CK 的 YoY/MoM 同比环比、分组 TopN、近 5 日滚动均值，含 CK `join_use_nulls=1` 空基期）
     6. 多轮连续追问与条件继承（8 题，2 组 × 4 轮）
     7. ES 高基数消歧与 0 结果自动归因（8 题，含周六 `2026-12-19`）
     8. RLS 越权隔离与 PII 脱敏前置（6 题，验证 `mgr_a`/`mgr_b` 隔离、`compliance_01` 明文放行、NLG 绝无明文手机号）
     9. ClickHouse 4 万行高频聚合与 CK↔PG 跨库拦截（6 题）
2. **编写真值计算器（`tests/phase4/build_ground_truth.py`）**：
   - 读取 `golden_questions_80.json`，直连 PG 与 CK 执行每题的 `reference_sql`，将精确行数与数值矩阵固化保存至 `tests/phase4/ground_truth_80.json`。
3. **编写双层自动化对账测试（`tests/phase4/test_phase4_accuracy.py`）**：
   - **Layer 1（确定性引擎 100% 数值对账）**：将 `expected_dsl` 直接发往 `POST /api/v1/query/rerun-dsl`，将返回结果与 `ground_truth_80.json` 逐行逐列比对（浮点数容差 `abs(a - b) <= 1e-4`），同时校验 RLS 越权数为 0、PII 脱敏与 NLG 防泄密为 0 漏洞。
   - **Layer 2（端到端自然语言问数校验）**：通过 `POST /api/v1/query/ask/stream` 跑通自然语言解析 → 路由 → 执行全链路，输出分维度准确率统计。

## 3. 验收标准（DoD）
1. 运行 `python tests/phase4/build_ground_truth.py` 成功生成全部 80 题绝对真值。
2. 运行 `pytest tests/phase4/test_phase4_accuracy.py -v`：
   - **Layer 1（确定性引擎真值对账）**：80 题 **100% 通过**，数值误差为 0，RLS 越权数为 0，PII 泄露数为 0。
   - 若测试中暴露任何 SQL 编译或路由 Bug，先定点修复并复测至 100% 通过。