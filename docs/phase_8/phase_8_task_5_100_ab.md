# Phase 8 - Task 5：100 题 AB 基准压测套件与量化决策报告

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行 100 题 4 组对照评测并输出决策报告。

## 1. 开发目标

在 Phase 4 的 80 题标准真值集基础上，补充 20 题超出原 DSL 固定算子的“高阶即席加难题”，构建 100 题一键 4 组 AB 对照评测套件（`A1` / `A2` / `B1` / `B2`），自动生成量化决策报告，用真实数据决定分支合入策略。

## 2. 具体开发内容

1. **编写 20 题高阶即席加难题与绝对真值（`tests/phase8_ab/`）**：

   * `complex_adhoc_20.json`：基于 11.2 万行 PG + CK 离线测试库，设计 20 题覆盖：

     * `HAVING` 复合聚合阈值过滤（5 题，如“总申购金额大于 5000 万且平均单笔大于 50 万的渠道”）

     * `CASE WHEN` 条件计数与条件占比（5 题，如“各产品类型中超限次数占总监控次数的比例”）

     * 多层聚合 / 与全局均值比较（5 题，如“持仓份额高于同类型产品平均水平的产品清单”）

     * 复杂多条件组合与 ClickHouse 滑点分档统计（5 题）

   * `build_adhoc_ground_truth.py`：直连 PG 与 CK 执行每题参考 SQL，生成 `adhoc_ground_truth_20.json`。

2. **编写一键 4 组 AB 对照评测引擎（`tests/phase8_ab/run_ab_benchmark.py`）**：

   * 合并 Phase 4 的 80 题与新增 20 题（共 100 题），依次跑完 4 组对照：

     * **A1**：`DSL` + `sc_votes=1`

     * **A2**：`DSL` + `sc_votes=3` + 规则修正

     * **B1**：`S2SQL` + `sc_votes=1` + 规则修正

     * **B2**：`S2SQL` + `sc_votes=3` + 规则修正

   * 对每组自动统计并比对：

     * 80 题标准集数值对账准确率 & 20 题高阶加难题数值对账准确率

     * SQL 编译通过率、P50 / P95 端到端耗时、平均 Prompt/Completion Token

     * **安全红线核查**：RLS 越权数、`N:M` 膨胀误差数、跨物理库非法 SQL 数（必须全部为 0）

   * 自动渲染输出 **`docs/phase_8/AB_DECISION_REPORT.md`**，内含 4 组汇总对比表、分题型胜负分析、典型 Diff 案例以及基于硬判据的合入建议（合入 `AUTO` 双引擎 vs 仅合入投票与规则修正层）。

3. **编写 Phase 8 E2E 回归测试（`tests/e2e/test_phase8_e2e.py`）**：

   * 覆盖两段式 `parse/execute`、S2SQL 嵌套查询编译、内层 CTE RLS 防绕过、跨库与无关系实体拦截、`PENDING` 记忆脱敏审核转正及前序 Phase 7B 零退化。

4. **更新分支 `README.md`**：补充 `feat/s2sql-ab-engine` 双引擎开关、两段式 API 与 100 题 AB 压测运行命令。

## 3. 验收标准（DoD）

1. 运行 `python tests/phase8_ab/build_adhoc_ground_truth.py` 成功生成 20 题绝对真值。

2. 全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase8_e2e.py tests/e2e/test_phase7b_e2e.py -v` **100% 通过**。

3. 运行 `python tests/phase8_ab/run_ab_benchmark.py` 成功产出 `docs/phase_8/AB_DECISION_REPORT.md`，且 `B1`/`B2` 安全红线（RLS 越权 / `N:M` 膨胀 / 跨库非法 SQL）全部为 **0**。