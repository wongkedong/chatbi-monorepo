-- ============================================================================
-- Phase 4 Task 2：ClickHouse 万级离线数据集扩展 DDL（trade_ck）
--
-- 创建/重建 4 张 MergeTree 表：
--   dim_security_info（200）/ dim_trader_broker（40）/
--   dwd_trade_execution（40,000，按月分区）/ dws_trade_flow_daily（12,000，按月分区）
--
-- ck_ro 只读权限由 infra/clickhouse/users.d/readonly_user.xml 的只读 profile
-- 与 GRANT SELECT ON trade_ck.* 保障（readonly=1，禁止一切写/DDL）。
-- ============================================================================

CREATE DATABASE IF NOT EXISTS trade_ck;

DROP TABLE IF EXISTS trade_ck.dws_trade_flow_daily;
DROP TABLE IF EXISTS trade_ck.dwd_trade_execution;
DROP TABLE IF EXISTS trade_ck.dim_security_info;
DROP TABLE IF EXISTS trade_ck.dim_trader_broker;

-- 1. 证券信息维表（200 行，含相似简称与多行业/评级分布） -----------------------
CREATE TABLE trade_ck.dim_security_info
(
    sec_code       String,
    sec_name       String,
    asset_class    String,
    industry_l1    String,
    industry_l2    String,
    exchange       String,
    credit_rating  String,
    issuer         String,
    listing_date   Date,
    par_value      Float64,
    currency       String,
    coupon_rate    Float64,
    status         String
)
ENGINE = MergeTree()
ORDER BY sec_code;

-- 2. 交易员与经纪商维表（40 行，含全套 PII：trader_name/trader_phone/trader_email） -
CREATE TABLE trade_ck.dim_trader_broker
(
    trader_id      String,
    trader_name    String,
    trader_phone   String,
    trader_email   String,
    desk_id        String,
    dept_code      String,
    broker_code    String,
    broker_name    String,
    role           String,
    license_no     String,
    status         String,
    hire_date      Date
)
ENGINE = MergeTree()
ORDER BY trader_id;

-- 3. 逐笔成交明细（40,000 行，按月分区；prod_code 复用 PG 产品编码用于跨库拦截） --
CREATE TABLE trade_ck.dwd_trade_execution
(
    exec_id           String,
    sec_code          String,
    trader_id         String,
    prod_code         String,
    trade_date        Date,
    side              String,
    quantity          Int64,
    price             Float64,
    trade_amount      Float64,
    fee_amount        Float64,
    commission_amount Float64,
    slippage_bps      Float64,
    desk_id           String,
    dept_code         String,
    trader_name       String,
    trader_phone      String,
    trade_channel     String,
    settlement_date   Date
)
ENGINE = MergeTree()
PARTITION BY toYYYYMM(trade_date)
ORDER BY (trade_date, prod_code, desk_id, exec_id);

-- 4. 每日资金流汇总（12,000 行，按月分区；严格由 dwd_trade_execution 聚合派生） -
CREATE TABLE trade_ck.dws_trade_flow_daily
(
    prod_code           String,
    trade_date          Date,
    desk_id             String,
    dept_code           String,
    buy_amount          Float64,
    sell_amount         Float64,
    inflow_amount       Float64,
    outflow_amount      Float64,
    net_inflow          Float64,
    net_flow            Float64,
    trade_count         Int64,
    buy_count           Int64,
    sell_count          Int64,
    total_trade_amount  Float64,
    total_fee_amount    Float64,
    avg_slippage_bps    Float64
)
ENGINE = MergeTree()
PARTITION BY toYYYYMM(trade_date)
ORDER BY (trade_date, desk_id, prod_code, dept_code);
