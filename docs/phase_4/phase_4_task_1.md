# Phase 4 - Task 1：11.2 万行确定性离线造数引擎开发

> **前置依赖**：请先阅读 `docs/phase_4/phase4_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行校验脚本并停止等待确认。

---

## 1. 开发目标
开发固定种子的离线造数引擎，按“交易日历 → 维表 → 事实表 → 派生汇总表”顺序生成 11.2 万行级 Parquet/CSV 离线数据集，确保 100% 参照完整性、账实相符与 6 类测试边界埋点全部命中。

## 2. 具体开发内容
1. **编写造数引擎（`scripts/phase4_datagen/generate_offline_data.py`）**：
   - 使用 `numpy.random.default_rng(20261220)` 与 `Faker('zh_CN')`（固定 `Faker.seed(20261220)`），输出至 `datasets/phase4_offline/`（每表一份 `.parquet` 与一份 `.csv` 便于人工抽检）。
   - **交易日历（`dim_trade_calendar`）**：覆盖 `2024-01-01` 至 `2026-12-31`，剔除周末与法定节假日（约 730 交易日），确保 `2026-12-18`、`2026-12-17`、`2026-11-18`、`2025-12-18` 均为交易日，`2026-12-19` 为非交易日。
   - **PostgreSQL 6 张业务表（约 6.0 万行）**：
     - `dwd_org_hierarchy`（60 行）：涵盖现有演示账号属性（`MGR_A`/`MGR_B`、`DESK_A`/`DESK_B`、`DEPT_CREDIT`/`DEPT_MARKET`）及扩展组织。
     - `dwd_prod_info`（120 行）：外键关联 `manager_id`；刻意埋入 3 组高相似名称（如“稳健成长1号 / 稳健双债A / 稳健量化B”、“蓝筹精选A / 蓝筹价值B”）；生成真实格式模拟手机号。
     - `dws_prod_val_daily`（14,400 行）：120 产品 × 120 交易日（含 `2025-12-18`、`2026-11-18` 及最近 118 个连续交易日至 `2026-12-18`），满足 `aum = round(nav * holding_share, 2)`。
     - `dws_prod_perf_daily`（14,280 行）：截止至 `2026-12-17`（故意比估值表晚 1 个交易日）。
     - `dwd_prod_flow_detail`（18,000 行）：同产品同日随机 1～3 笔申购/赎回/分红流水，与估值表形成 `N:M`。
     - `dwd_limit_rule`（80 行）与 `dws_limit_usage_daily`（12,000 行）：覆盖正常/预警(≥80%)/超限(≥100%)三态，刻意埋入 2 条 `limit_cap = 0` 的规则用于防除零测试。
   - **ClickHouse 4 张业务表（约 5.2 万行）**：
     - `dim_security_info`（200 行）：含相似标的简称与多行业/评级分布。
     - `dim_trader_broker`（40 行）：含姓名、手机号、邮箱全套 PII，归属 `DESK_A`/`DESK_B` 等。
     - `dwd_trade_execution`（40,000 行）：复用 PG 的 `prod_code`，按帕累托倾斜分布（前 10 核心产品占 50% 成交笔数），覆盖 `2026-11-18` 及 `2026-12-01`～`2026-12-18`。
     - `dws_trade_flow_daily`（12,000 行）：由 `dwd_trade_execution` 严格按 `(prod_code, trade_date, desk_id, dept_code)` 汇总派生，确保 `net_inflow = buy_amount - sell_amount` 账实误差为 0；刻意让部分产品在 `2026-11-18` 无成交。
   - 生成 `datasets/phase4_offline/manifest.json`：记录生成时间、随机种子、各表精确行数、SHA256 校验和及 6 类埋点样本明细。
2. **编写离线数据校验脚本（`scripts/phase4_datagen/verify_offline_data.py`）**：
   - 自动校验：所有外键悬空率为 0；`dws_trade_flow_daily` 与 `dwd_trade_execution` 汇总误差 `< 1e-6`；`aum` 与 `nav * holding_share` 误差 `< 1e-2`；6 类埋点全部存在。

## 3. 验收标准（DoD）
1. 运行 `python scripts/phase4_datagen/generate_offline_data.py`，顺利产出全部 11 张表（含日历）离线文件及 `manifest.json`，总行数 >= 110,000 行。
2. 运行 `python scripts/phase4_datagen/verify_offline_data.py`，全部完整性与埋点断言 **100% 通过，Exit Code 0**。