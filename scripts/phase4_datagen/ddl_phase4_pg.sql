-- ============================================================================
-- Phase 4 Task 2：PostgreSQL 万级离线数据集扩展 DDL（chatbi_warehouse）
--
-- 创建/重建 Task 1 定义的 8 张表（7 张业务表 + dim_trade_calendar）：
--   dim_trade_calendar / dwd_org_hierarchy / dwd_prod_info / dws_prod_val_daily /
--   dws_prod_perf_daily / dwd_prod_flow_detail / dwd_limit_rule / dws_limit_usage_daily
--
-- 说明：
--   1. 使用精确数值类型：NUMERIC / BIGINT / DOUBLE PRECISION / DATE / BOOLEAN；
--   2. 事实表与维表之间建立外键闭环（产品、经理、限额、交易日历）；
--   3. 建立复合查询索引，并向只读账号 wh_readonly 授予表级 SELECT 权限，
--      显式撤销任何写权限，遵循 Phase 4 安全红线。
-- ============================================================================

DROP TABLE IF EXISTS dws_limit_usage_daily CASCADE;
DROP TABLE IF EXISTS dwd_prod_flow_detail CASCADE;
DROP TABLE IF EXISTS dws_prod_val_daily CASCADE;
DROP TABLE IF EXISTS dws_prod_perf_daily CASCADE;
DROP TABLE IF EXISTS dwd_limit_rule CASCADE;
DROP TABLE IF EXISTS dwd_prod_info CASCADE;
DROP TABLE IF EXISTS dwd_org_hierarchy CASCADE;
DROP TABLE IF EXISTS dim_trade_calendar CASCADE;

-- 1. 共享交易日历 -------------------------------------------------------------
CREATE TABLE dim_trade_calendar (
    cal_date       DATE PRIMARY KEY,
    is_trading_day BOOLEAN NOT NULL
);

CREATE INDEX idx_p4_calendar_trading ON dim_trade_calendar (is_trading_day, cal_date);

-- 2. 组织层级（3 部门 × 6 交易台 × 60 基金经理，多级 RLS 权限源） -------------
CREATE TABLE dwd_org_hierarchy (
    manager_id   TEXT PRIMARY KEY,
    manager_name TEXT NOT NULL,
    dept_code    TEXT NOT NULL,
    dept_name    TEXT NOT NULL,
    desk_id      TEXT NOT NULL,
    desk_name    TEXT NOT NULL,
    role_code    TEXT NOT NULL,
    role_name    TEXT NOT NULL,
    org_path     TEXT NOT NULL,
    email        TEXT NOT NULL,
    hire_date    DATE NOT NULL,
    status       TEXT NOT NULL
);

CREATE INDEX idx_p4_org_dept_desk ON dwd_org_hierarchy (dept_code, desk_id);
CREATE INDEX idx_p4_org_desk ON dwd_org_hierarchy (desk_id, manager_id);

-- 3. 产品主数据（120 行，含 16+ 业务属性与 contact_name/contact_phone PII） ---
CREATE TABLE dwd_prod_info (
    prod_code           TEXT PRIMARY KEY,
    prod_name           TEXT NOT NULL,
    prod_type           TEXT NOT NULL CHECK (prod_type IN ('01', '02', '03')),
    risk_level          TEXT NOT NULL CHECK (risk_level IN ('R2', 'R3', 'R4')),
    manager_id          TEXT NOT NULL,
    manager_name        TEXT NOT NULL,
    setup_date          DATE NOT NULL,
    prod_status         TEXT NOT NULL,
    dept_code           TEXT NOT NULL,
    desk_id             TEXT NOT NULL,
    invest_style        TEXT NOT NULL,
    benchmark           TEXT NOT NULL,
    currency            TEXT NOT NULL,
    management_fee_rate DOUBLE PRECISION NOT NULL,
    custodian_fee_rate  DOUBLE PRECISION NOT NULL,
    min_purchase_amount NUMERIC(20, 2) NOT NULL,
    nav_frequency       TEXT NOT NULL,
    fund_size_limit     NUMERIC(20, 2) NOT NULL,
    contact_name        TEXT NOT NULL,
    contact_phone       TEXT NOT NULL,
    CONSTRAINT fk_p4_prod_manager FOREIGN KEY (manager_id)
        REFERENCES dwd_org_hierarchy (manager_id)
);

CREATE INDEX idx_p4_prod_manager ON dwd_prod_info (manager_id);
CREATE INDEX idx_p4_prod_dept_desk ON dwd_prod_info (dept_code, desk_id);
CREATE INDEX idx_p4_prod_type_risk ON dwd_prod_info (prod_type, risk_level);

-- 4. 产品每日估值（120 产品 × 120 交易日，aum = round(nav * holding_share, 2)） -
CREATE TABLE dws_prod_val_daily (
    prod_code              TEXT NOT NULL,
    trade_date             DATE NOT NULL,
    holding_share          BIGINT NOT NULL,
    nav                    DOUBLE PRECISION NOT NULL,
    accumulated_nav        DOUBLE PRECISION NOT NULL,
    aum                    DOUBLE PRECISION NOT NULL,
    leverage_ratio         DOUBLE PRECISION NOT NULL,
    cash_ratio             DOUBLE PRECISION NOT NULL,
    equity_position_ratio  DOUBLE PRECISION NOT NULL,
    manager_id             TEXT NOT NULL,
    dept_code              TEXT NOT NULL,
    desk_id                TEXT NOT NULL,
    PRIMARY KEY (prod_code, trade_date),
    CONSTRAINT fk_p4_val_prod FOREIGN KEY (prod_code)
        REFERENCES dwd_prod_info (prod_code),
    CONSTRAINT fk_p4_val_manager FOREIGN KEY (manager_id)
        REFERENCES dwd_org_hierarchy (manager_id),
    CONSTRAINT fk_p4_val_calendar FOREIGN KEY (trade_date)
        REFERENCES dim_trade_calendar (cal_date)
);

CREATE INDEX idx_p4_val_desk_date ON dws_prod_val_daily (desk_id, trade_date);
CREATE INDEX idx_p4_val_manager_date ON dws_prod_val_daily (manager_id, trade_date);
CREATE INDEX idx_p4_val_date ON dws_prod_val_daily (trade_date);

-- 5. 产品每日业绩（120 产品 × 119 交易日，故意比估值表晚 1 个交易日） ---------
CREATE TABLE dws_prod_perf_daily (
    prod_code             TEXT NOT NULL,
    trade_date            DATE NOT NULL,
    return_1m             DOUBLE PRECISION NOT NULL,
    return_ytd            DOUBLE PRECISION NOT NULL,
    max_drawdown          DOUBLE PRECISION NOT NULL,
    sharpe_ratio          DOUBLE PRECISION NOT NULL,
    annualized_volatility DOUBLE PRECISION NOT NULL,
    benchmark_return      DOUBLE PRECISION NOT NULL,
    excess_return         DOUBLE PRECISION NOT NULL,
    manager_id            TEXT NOT NULL,
    dept_code             TEXT NOT NULL,
    desk_id               TEXT NOT NULL,
    PRIMARY KEY (prod_code, trade_date),
    CONSTRAINT fk_p4_perf_prod FOREIGN KEY (prod_code)
        REFERENCES dwd_prod_info (prod_code),
    CONSTRAINT fk_p4_perf_manager FOREIGN KEY (manager_id)
        REFERENCES dwd_org_hierarchy (manager_id),
    CONSTRAINT fk_p4_perf_calendar FOREIGN KEY (trade_date)
        REFERENCES dim_trade_calendar (cal_date)
);

CREATE INDEX idx_p4_perf_desk_date ON dws_prod_perf_daily (desk_id, trade_date);
CREATE INDEX idx_p4_perf_manager_date ON dws_prod_perf_daily (manager_id, trade_date);
CREATE INDEX idx_p4_perf_date ON dws_prod_perf_daily (trade_date);

-- 6. 申赎流水明细（18,000 行，同产品同日 1~3 笔，与估值表构成 N:M） ------------
CREATE TABLE dwd_prod_flow_detail (
    flow_id       TEXT PRIMARY KEY,
    prod_code     TEXT NOT NULL,
    trade_date    DATE NOT NULL,
    flow_type     TEXT NOT NULL CHECK (flow_type IN ('SUBSCRIBE', 'REDEEM', 'DIVIDEND')),
    amount        NUMERIC(20, 2) NOT NULL,
    channel       TEXT NOT NULL,
    confirm_share NUMERIC(20, 2) NOT NULL,
    manager_id    TEXT NOT NULL,
    dept_code     TEXT NOT NULL,
    desk_id       TEXT NOT NULL,
    CONSTRAINT fk_p4_flow_prod FOREIGN KEY (prod_code)
        REFERENCES dwd_prod_info (prod_code),
    CONSTRAINT fk_p4_flow_manager FOREIGN KEY (manager_id)
        REFERENCES dwd_org_hierarchy (manager_id),
    CONSTRAINT fk_p4_flow_calendar FOREIGN KEY (trade_date)
        REFERENCES dim_trade_calendar (cal_date)
);

CREATE INDEX idx_p4_flow_prod_date ON dwd_prod_flow_detail (prod_code, trade_date);
CREATE INDEX idx_p4_flow_desk_date ON dwd_prod_flow_detail (desk_id, trade_date);
CREATE INDEX idx_p4_flow_manager_date ON dwd_prod_flow_detail (manager_id, trade_date);
CREATE INDEX idx_p4_flow_type_date ON dwd_prod_flow_detail (flow_type, trade_date);

-- 7. 合规限额规则（80 行，含 2 条 limit_cap = 0 与 owner_name/owner_phone PII） -
CREATE TABLE dwd_limit_rule (
    limit_id       TEXT PRIMARY KEY,
    limit_name     TEXT NOT NULL,
    portfolio_id   TEXT NOT NULL,
    desk_id        TEXT NOT NULL,
    dept_code      TEXT NOT NULL,
    manager_id     TEXT NOT NULL,
    limit_type     TEXT NOT NULL,
    limit_cap      NUMERIC(20, 2) NOT NULL,
    warn_ratio     DOUBLE PRECISION NOT NULL,
    owner_name     TEXT NOT NULL,
    owner_phone    TEXT NOT NULL,
    effective_date DATE NOT NULL,
    rule_status    TEXT NOT NULL,
    CONSTRAINT fk_p4_rule_portfolio FOREIGN KEY (portfolio_id)
        REFERENCES dwd_prod_info (prod_code),
    CONSTRAINT fk_p4_rule_manager FOREIGN KEY (manager_id)
        REFERENCES dwd_org_hierarchy (manager_id)
);

CREATE INDEX idx_p4_rule_desk ON dwd_limit_rule (desk_id, limit_type);
CREATE INDEX idx_p4_rule_dept ON dwd_limit_rule (dept_code);
CREATE INDEX idx_p4_rule_manager ON dwd_limit_rule (manager_id);
CREATE INDEX idx_p4_rule_portfolio ON dwd_limit_rule (portfolio_id);

-- 8. 限额每日占用（80 限额 × 150 交易日 = 12,000 行） -------------------------
CREATE TABLE dws_limit_usage_daily (
    limit_id      TEXT NOT NULL,
    trade_date    DATE NOT NULL,
    used_exposure NUMERIC(20, 2) NOT NULL,
    desk_id       TEXT NOT NULL,
    dept_code     TEXT NOT NULL,
    manager_id    TEXT NOT NULL,
    PRIMARY KEY (limit_id, trade_date),
    CONSTRAINT fk_p4_usage_rule FOREIGN KEY (limit_id)
        REFERENCES dwd_limit_rule (limit_id) ON DELETE CASCADE,
    CONSTRAINT fk_p4_usage_calendar FOREIGN KEY (trade_date)
        REFERENCES dim_trade_calendar (cal_date)
);

CREATE INDEX idx_p4_usage_desk_date ON dws_limit_usage_daily (desk_id, trade_date);
CREATE INDEX idx_p4_usage_manager_date ON dws_limit_usage_daily (manager_id, trade_date);
CREATE INDEX idx_p4_usage_date ON dws_limit_usage_daily (trade_date);

-- 9. 只读权限：仅表级 SELECT，显式撤销写权限 -----------------------------------
GRANT USAGE ON SCHEMA public TO wh_readonly;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON ALL TABLES IN SCHEMA public FROM wh_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO wh_readonly;
