-- ============================================================================
-- Phase 2.5 Task 1：ClickHouse 模拟高频交易流水数仓初始化脚本
--
-- 由 clickhouse/clickhouse-server:24.8-alpine 官方镜像在数据卷首次初始化时执行：
--   1. 创建 trade_ck 数据库（严禁写入任何业务元数据/指标名，
--      元数据由 Task 4 验收时通过外部 API 动态灌入零代码扩域包）；
--   2. 建表 1 trade_ck.dwd_trade_execution：逐笔成交明细（MergeTree 按月分区）；
--   3. 建表 2 trade_ck.dws_trade_flow_daily：每日资金流汇总（MergeTree 按月分区）；
--   4. 灌入 2026-12-07 ~ 2026-12-18（10 个交易日）确定性模拟数据；
--   5. dws 含 1 条 inflow_amount = 0 边界记录，用于后续衍生公式防除零与
--      NaN/Inf 清洗验证。
--
-- 通过 count() 守卫实现幂等：重复执行不会产生重复数据。
-- ============================================================================

CREATE DATABASE IF NOT EXISTS trade_ck;

-- ----------------------------------------------------------------------------
-- 1. 逐笔成交明细表 dwd_trade_execution
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trade_ck.dwd_trade_execution
(
    exec_id      String COMMENT '成交编号',
    prod_code    String COMMENT '产品代码',
    trade_date   Date COMMENT '交易日期',
    side         String COMMENT '买卖方向',
    trade_amount Float64 COMMENT '成交金额',
    fee_amount   Float64 COMMENT '手续费',
    desk_id      String COMMENT '交易台编码',
    trader_name  String COMMENT '交易员姓名',
    trader_phone String COMMENT '交易员手机号'
)
ENGINE = MergeTree()
PARTITION BY toYYYYMM(trade_date)
ORDER BY (trade_date, desk_id, prod_code, exec_id);

-- 10 个交易日 × 3 产品 × 2 台桌 × 2 笔盘中成交 = 120 条
-- 同一产品同一天存在多笔成交明细（验证聚合与 N:M 防膨胀）；
-- trader_phone 为真实格式的模拟手机号（供后续脱敏验证，非真实个人信息）。
INSERT INTO trade_ck.dwd_trade_execution
SELECT
    concat(
        'EX', formatDateTime(d, '%Y%m%d'), '_',
        multiIf(p = '600519.SH', 'PGT', p = '000001.SZ', 'PAB', 'PING'),
        '_', ds, '_', toString(k + 1)
    ) AS exec_id,
    p AS prod_code,
    d AS trade_date,
    multiIf((toDayOfWeek(d) + k) % 2 = 0, 'BUY', 'SELL') AS side,
    round(
        multiIf(p = '600519.SH', 2500000.0, p = '000001.SZ', 800000.0, 1200000.0)
        * (1 + 0.08 * k) * (1 + 0.02 * toDayOfWeek(d)),
        2
    ) AS trade_amount,
    round(trade_amount * 0.0003, 2) AS fee_amount,
    ds AS desk_id,
    multiIf(
        ds = 'DESK_A',
        multiIf(p = '600519.SH', '张伟', p = '000001.SZ', '李娜', '王强'),
        multiIf(p = '600519.SH', '赵敏', p = '000001.SZ', '孙悦', '周杰')
    ) AS trader_name,
    multiIf(
        ds = 'DESK_A',
        multiIf(p = '600519.SH', '13800138001', p = '000001.SZ', '13900139002', '13700137003'),
        multiIf(p = '600519.SH', '13600136004', p = '000001.SZ', '13500135005', '13400134006')
    ) AS trader_phone
FROM
(
    SELECT arrayJoin(
        [toDate('2026-12-07'), toDate('2026-12-08'), toDate('2026-12-09'),
         toDate('2026-12-10'), toDate('2026-12-11'), toDate('2026-12-14'),
         toDate('2026-12-15'), toDate('2026-12-16'), toDate('2026-12-17'),
         toDate('2026-12-18')]
    ) AS d
) AS days
CROSS JOIN (SELECT arrayJoin(['600519.SH', '000001.SZ', '601318.SH']) AS p) AS prods
CROSS JOIN (SELECT arrayJoin(['DESK_A', 'DESK_B']) AS ds) AS desks
CROSS JOIN (SELECT number AS k FROM numbers(2)) AS ticks
WHERE (SELECT count() FROM trade_ck.dwd_trade_execution) = 0;

-- ----------------------------------------------------------------------------
-- 2. 每日资金流汇总表 dws_trade_flow_daily
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trade_ck.dws_trade_flow_daily
(
    prod_code     String COMMENT '产品代码',
    trade_date    Date COMMENT '交易日期',
    inflow_amount Float64 COMMENT '资金流入',
    outflow_amount Float64 COMMENT '资金流出',
    net_flow      Float64 COMMENT '净流入',
    desk_id       String COMMENT '交易台编码'
)
ENGINE = MergeTree()
PARTITION BY toYYYYMM(trade_date)
ORDER BY (trade_date, desk_id, prod_code);

-- 10 个交易日 × 3 产品 × 2 台桌 = 60 条
-- 边界记录：2026-12-16 / 000001.SZ / DESK_B 的 inflow_amount = 0（防除零验证）。
INSERT INTO trade_ck.dws_trade_flow_daily
SELECT
    p AS prod_code,
    d AS trade_date,
    multiIf(
        d = toDate('2026-12-16') AND p = '000001.SZ' AND ds = 'DESK_B',
        0.0,
        round(
            multiIf(p = '600519.SH', 3000000.0, p = '000001.SZ', 900000.0, 1500000.0)
            * (1 + 0.02 * toDayOfWeek(d)),
            2
        )
    ) AS inflow_amount,
    round(
        multiIf(p = '600519.SH', 2200000.0, p = '000001.SZ', 700000.0, 1100000.0)
        * (1 + 0.04 * toDayOfWeek(d)),
        2
    ) AS outflow_amount,
    round(inflow_amount - outflow_amount, 2) AS net_flow,
    ds AS desk_id
FROM
(
    SELECT arrayJoin(
        [toDate('2026-12-07'), toDate('2026-12-08'), toDate('2026-12-09'),
         toDate('2026-12-10'), toDate('2026-12-11'), toDate('2026-12-14'),
         toDate('2026-12-15'), toDate('2026-12-16'), toDate('2026-12-17'),
         toDate('2026-12-18')]
    ) AS d
) AS days
CROSS JOIN (SELECT arrayJoin(['600519.SH', '000001.SZ', '601318.SH']) AS p) AS prods
CROSS JOIN (SELECT arrayJoin(['DESK_A', 'DESK_B']) AS ds) AS desks
WHERE (SELECT count() FROM trade_ck.dws_trade_flow_daily) = 0;

-- ----------------------------------------------------------------------------
-- Phase 3A：补充上月同期（2026-11-18）每日资金流，用于 MOM 环比验证
-- 刻意留空 601318.SH 的上月记录，验证 join_use_nulls=1 下缺失上期返回 NULL 而非 0。
-- 通过 count() 守卫实现幂等。
-- ----------------------------------------------------------------------------
INSERT INTO trade_ck.dws_trade_flow_daily
SELECT * FROM (
    SELECT '600519.SH' AS prod_code, toDate('2026-11-18') AS trade_date,
           3240000.0 AS inflow_amount, 2552000.0 AS outflow_amount,
           688000.0 AS net_flow, 'DESK_A' AS desk_id
    UNION ALL
    SELECT '600519.SH', toDate('2026-11-18'), 3240000.0, 2552000.0, 688000.0, 'DESK_B'
    UNION ALL
    SELECT '000001.SZ', toDate('2026-11-18'), 972000.0, 812000.0, 160000.0, 'DESK_A'
    UNION ALL
    SELECT '000001.SZ', toDate('2026-11-18'), 972000.0, 812000.0, 160000.0, 'DESK_B'
) AS prev_month
WHERE (
    SELECT count() FROM trade_ck.dws_trade_flow_daily
    WHERE trade_date = toDate('2026-11-18')
) = 0;
