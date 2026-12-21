# Phase 2.5 - Task 1：ClickHouse 模拟数仓与容器编排

> **前置依赖**：请先阅读 `docs/phase_2.5/phase2_5_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行验证测试并停止等待确认。

---

## 1. 开发目标
在现有 Docker 编排中引入严格隔离的 ClickHouse 24.8 模拟库，配置 `readonly=1` 只读账号与 `MergeTree` 按月分区模拟交易表（**严禁在元数据库预写任何 CK 业务元数据**）。

## 2. 具体开发内容
1. **编写 ClickHouse 只读账号配置（`infra/clickhouse/users.d/readonly_user.xml`）**：
   - 定义账号 `ck_ro`（密码从配置读取或固定演示密码如 `ck_ro_pass`），挂载 `readonly` profile（`<readonly>1</readonly>`），限定仅可访问 `trade_ck` 库。
2. **编写模拟数仓初始化脚本（`infra/clickhouse/init_trade.sql`）**：
   - 创建数据库 `trade_ck`。
   - 建表 1 `trade_ck.dwd_trade_execution`（`ENGINE = MergeTree() PARTITION BY toYYYYMM(trade_date) ORDER BY (trade_date, desk_id, prod_code, exec_id)`）：
     - 字段：`exec_id String`, `prod_code String`, `trade_date Date`, `side String`, `trade_amount Float64`, `fee_amount Float64`, `desk_id String`, `trader_name String`, `trader_phone String`。
     - 写入 `2026-12-07` 至 `2026-12-18` 的模拟成交数据（至少 30 条，覆盖 `DESK_A` 与 `DESK_B`，且同一产品同日存在多笔成交，包含真实格式的模拟手机号用于后续脱敏测试）。
   - 建表 2 `trade_ck.dws_trade_flow_daily`（`ENGINE = MergeTree() PARTITION BY toYYYYMM(trade_date) ORDER BY (trade_date, desk_id, prod_code)`）：
     - 字段：`prod_code String`, `trade_date Date`, `inflow_amount Float64`, `outflow_amount Float64`, `net_flow Float64`, `desk_id String`。
     - 写入 `2026-12-07` 至 `2026-12-18` 的每日资金流汇总数据（包含 1 条 `inflow_amount = 0` 的边界记录，用于后续验证衍生公式防除零与 `NaN/Inf` 清洗）。
3. **更新 `docker-compose.yml` 与 `docker-compose.dev.yml`**：
   - 新增 `clickhouse-trade` 服务（镜像 `clickhouse/clickhouse-server:24.8-alpine`），挂载 `init_trade.sql` 至 `/docker-entrypoint-initdb.d/` 与 `readonly_user.xml` 至 `/etc/clickhouse-server/users.d/`。
   - 配置健康检查：`wget --no-verbose --tries=1 --spider http://localhost:8123/ping || exit 1`。
   - **网络隔离红线**：`clickhouse-trade` 仅挂 `db_net`；在 `docker-compose.dev.yml` 中暴露 `8123:8123` 供本地调试。

## 3. 验收标准（DoD）
1. 执行 `docker compose up -d clickhouse-trade`，容器在 30 秒内进入 `healthy` 状态。
2. 编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase2_5_ck_infra.py` 100% 通过：
   - 验证 `ck_ro` 账号可正常 `SELECT` 两张表且行数符合预期。
   - 验证 `ck_ro` 执行 `INSERT INTO trade_ck.dwd_trade_execution ...` 或 `DROP TABLE` 均抛出 ClickHouse `READONLY` 权限异常。