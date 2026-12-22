"""幂等初始化脚本：重建并灌入 PostgreSQL 模拟数仓与元数据库。

- chatbi_meta（meta_app 读写）：9 张元数据表（Phase 2A 新增业务域/动态 Few-Shot/实体索引配置），
  使用 JSONB / TEXT[] / BOOLEAN / VECTOR(1024)，并执行 phase2a.sql / phase2b.sql 幂等迁移
  （Phase 2B 新增 meta_datasource 并写入 Fernet 加密的默认数据源）
- chatbi_warehouse（管理员灌数，wh_readonly 只读）：7 张金融数仓表
  （含 Phase 2A 合规限额与申赎流水模拟底表）

运行方式（在 ChatbiPlatform/cokecatalog 目录下）：
    python -m app.db.init_seed
或直接运行：
    python ChatbiPlatform/cokecatalog/app/db/init_seed.py
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

# 支持直接以脚本路径运行（不依赖 -m）
_SERVICE_ROOT = Path(__file__).resolve().parents[2]
if str(_SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SERVICE_ROOT))

logger = logging.getLogger(__name__)

PHASE2A_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase2a.sql"
PHASE2B_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase2b.sql"
PHASE3A_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase3a.sql"
PHASE3B_1_MIGRATION_SQL = (
    Path(__file__).resolve().parent / "migrations" / "phase3b_1.sql"
)
PHASE3B_2_MIGRATION_SQL = (
    Path(__file__).resolve().parent / "migrations" / "phase3b_2.sql"
)
PHASE5B_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase5b.sql"
PHASE6A_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase6a.sql"
PHASE6B_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase6b.sql"
PHASE7A_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase7a.sql"
PHASE8_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase8.sql"
PHASE9_MIGRATION_SQL = Path(__file__).resolve().parent / "migrations" / "phase9.sql"
PHASE10A_MIGRATION_SQL = (
    Path(__file__).resolve().parent / "migrations" / "phase10a.sql"
)

# Phase 3B-1 默认本地 Mock Webhook 告警通道（固定 UUID 保证幂等）
DEFAULT_ALERT_CHANNEL_ID = "3b100000-0000-4000-8000-000000000001"
DEFAULT_MOCK_SINK_URL = "http://127.0.0.1:8000/api/v1/im/mock-sink"

import psycopg
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db.database import (
    get_meta_conn,
    get_warehouse_admin_conn,
)
from app.security.crypto import encrypt_secret

# ---------------------------------------------------------------------------
# 一、模拟数仓 DDL（chatbi_warehouse）
# ---------------------------------------------------------------------------

WAREHOUSE_DDL_STATEMENTS: list[str] = [
    "DROP TABLE IF EXISTS dws_prod_flow_daily CASCADE",
    "DROP TABLE IF EXISTS dws_limit_usage_daily CASCADE",
    "DROP TABLE IF EXISTS dwd_limit_rule CASCADE",
    "DROP TABLE IF EXISTS dwd_prod_info CASCADE",
    "DROP TABLE IF EXISTS dws_prod_val_daily CASCADE",
    "DROP TABLE IF EXISTS dws_prod_perf_daily CASCADE",
    "DROP TABLE IF EXISTS dim_trade_calendar CASCADE",
    """
    CREATE TABLE dwd_prod_info (
        prod_code    TEXT PRIMARY KEY,
        prod_name    TEXT NOT NULL,
        prod_type    TEXT NOT NULL CHECK (prod_type IN ('01', '02', '03')),
        risk_level   TEXT NOT NULL CHECK (risk_level IN ('R2', 'R3', 'R4')),
        manager_id   TEXT NOT NULL,
        manager_name TEXT NOT NULL,
        setup_date   DATE NOT NULL
    )
    """,
    """
    CREATE TABLE dws_prod_val_daily (
        prod_code     TEXT NOT NULL,
        trade_date    DATE NOT NULL,
        holding_share BIGINT NOT NULL,
        nav           DOUBLE PRECISION NOT NULL,
        aum           DOUBLE PRECISION NOT NULL,
        manager_id    TEXT NOT NULL,
        PRIMARY KEY (prod_code, trade_date)
    )
    """,
    """
    CREATE TABLE dws_prod_perf_daily (
        prod_code    TEXT NOT NULL,
        trade_date   DATE NOT NULL,
        return_1m    DOUBLE PRECISION NOT NULL,
        return_ytd   DOUBLE PRECISION NOT NULL,
        max_drawdown DOUBLE PRECISION NOT NULL,
        manager_id   TEXT NOT NULL,
        PRIMARY KEY (prod_code, trade_date)
    )
    """,
    """
    CREATE TABLE dim_trade_calendar (
        cal_date       DATE PRIMARY KEY,
        is_trading_day BOOLEAN NOT NULL
    )
    """,
    """
    CREATE TABLE dwd_limit_rule (
        limit_id     TEXT PRIMARY KEY,
        limit_name   TEXT NOT NULL,
        portfolio_id TEXT NOT NULL,
        desk_id      TEXT NOT NULL,
        limit_type   TEXT NOT NULL,
        limit_cap    NUMERIC NOT NULL,
        warn_ratio   DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE dws_limit_usage_daily (
        limit_id      TEXT NOT NULL,
        trade_date    DATE NOT NULL,
        used_exposure NUMERIC NOT NULL,
        desk_id       TEXT NOT NULL,
        PRIMARY KEY (limit_id, trade_date),
        FOREIGN KEY (limit_id) REFERENCES dwd_limit_rule (limit_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE dws_prod_flow_daily (
        flow_id    TEXT PRIMARY KEY,
        prod_code  TEXT NOT NULL,
        trade_date DATE NOT NULL,
        flow_type  TEXT NOT NULL CHECK (flow_type IN ('SUBSCRIBE', 'REDEEM')),
        amount     NUMERIC NOT NULL,
        manager_id TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_prod_flow_daily_prod_date ON dws_prod_flow_daily (prod_code, trade_date)",
    "CREATE INDEX idx_limit_usage_daily_desk_date ON dws_limit_usage_daily (desk_id, trade_date)",
    # Phase 6A：业务表原生列注释（供 SELECT * 自动展开为 /*字段注释*/）
    "COMMENT ON COLUMN dwd_prod_info.prod_code IS '产品代码'",
    "COMMENT ON COLUMN dwd_prod_info.prod_name IS '产品名称'",
    "COMMENT ON COLUMN dwd_prod_info.prod_type IS '产品类型'",
    "COMMENT ON COLUMN dwd_prod_info.risk_level IS '风险等级'",
    "COMMENT ON COLUMN dwd_prod_info.manager_id IS '基金经理编码'",
    "COMMENT ON COLUMN dwd_prod_info.manager_name IS '基金经理'",
    "COMMENT ON COLUMN dwd_prod_info.setup_date IS '成立日期'",
    "COMMENT ON COLUMN dws_prod_val_daily.prod_code IS '产品代码'",
    "COMMENT ON COLUMN dws_prod_val_daily.trade_date IS '交易日期'",
    "COMMENT ON COLUMN dws_prod_val_daily.holding_share IS '持仓份额'",
    "COMMENT ON COLUMN dws_prod_val_daily.nav IS '单位净值'",
    "COMMENT ON COLUMN dws_prod_val_daily.aum IS '资产规模'",
    "COMMENT ON COLUMN dws_prod_val_daily.manager_id IS '基金经理编码'",
    "COMMENT ON COLUMN dws_prod_perf_daily.prod_code IS '产品代码'",
    "COMMENT ON COLUMN dws_prod_perf_daily.trade_date IS '交易日期'",
    "COMMENT ON COLUMN dws_prod_perf_daily.return_1m IS '近1月收益率'",
    "COMMENT ON COLUMN dws_prod_perf_daily.return_ytd IS '今年以来收益率'",
    "COMMENT ON COLUMN dws_prod_perf_daily.max_drawdown IS '最大回撤'",
    "COMMENT ON COLUMN dws_prod_perf_daily.manager_id IS '基金经理编码'",
    "COMMENT ON COLUMN dim_trade_calendar.cal_date IS '日历日期'",
    "COMMENT ON COLUMN dim_trade_calendar.is_trading_day IS '是否交易日'",
    "COMMENT ON COLUMN dwd_limit_rule.limit_id IS '限额编号'",
    "COMMENT ON COLUMN dwd_limit_rule.limit_name IS '限额名称'",
    "COMMENT ON COLUMN dwd_limit_rule.portfolio_id IS '投资组合代码'",
    "COMMENT ON COLUMN dwd_limit_rule.desk_id IS '交易台编码'",
    "COMMENT ON COLUMN dwd_limit_rule.limit_type IS '限额类型'",
    "COMMENT ON COLUMN dwd_limit_rule.limit_cap IS '限额上限'",
    "COMMENT ON COLUMN dwd_limit_rule.warn_ratio IS '预警比例'",
    "COMMENT ON COLUMN dws_limit_usage_daily.limit_id IS '限额编号'",
    "COMMENT ON COLUMN dws_limit_usage_daily.trade_date IS '交易日期'",
    "COMMENT ON COLUMN dws_limit_usage_daily.used_exposure IS '占用敞口'",
    "COMMENT ON COLUMN dws_limit_usage_daily.desk_id IS '交易台编码'",
    "COMMENT ON COLUMN dws_prod_flow_daily.flow_id IS '流水编号'",
    "COMMENT ON COLUMN dws_prod_flow_daily.prod_code IS '产品代码'",
    "COMMENT ON COLUMN dws_prod_flow_daily.trade_date IS '交易日期'",
    "COMMENT ON COLUMN dws_prod_flow_daily.flow_type IS '申赎类型'",
    "COMMENT ON COLUMN dws_prod_flow_daily.amount IS '申赎金额'",
    "COMMENT ON COLUMN dws_prod_flow_daily.manager_id IS '基金经理编码'",
]

# 6 只产品：MGR_A 4 只、MGR_B 2 只
PRODUCTS: list[tuple[str, str, str, str, str, str, str]] = [
    ("Y001", "Y产品(稳健权益)", "01", "R3", "MGR_A", "张明", "2021-03-15"),
    ("Y002", "蓝筹精选混合", "03", "R4", "MGR_A", "张明", "2020-06-01"),
    ("Y003", "稳健固收一号", "02", "R2", "MGR_A", "张明", "2019-09-10"),
    ("Y004", "均衡配置精选", "03", "R3", "MGR_A", "张明", "2022-01-20"),
    ("Y005", "增益纯债债券", "02", "R2", "MGR_B", "李华", "2018-11-05"),
    ("Y006", "成长优选权益", "01", "R4", "MGR_B", "李华", "2023-04-12"),
]

# 估值表最近 10 个交易日：2026-12-07 至 2026-12-18（最新日 2026-12-18）
VAL_DATES: list[str] = [
    "2026-12-07",
    "2026-12-08",
    "2026-12-09",
    "2026-12-10",
    "2026-12-11",
    "2026-12-14",
    "2026-12-15",
    "2026-12-16",
    "2026-12-17",
    "2026-12-18",
]

# 业绩表最近 10 个交易日：2026-12-04 至 2026-12-17（最新日故意停留在 2026-12-17）
PERF_DATES: list[str] = [
    "2026-12-04",
    "2026-12-07",
    "2026-12-08",
    "2026-12-09",
    "2026-12-10",
    "2026-12-11",
    "2026-12-14",
    "2026-12-15",
    "2026-12-16",
    "2026-12-17",
]

# Phase 3A 历史同比/环比对照日期（相对 VAL_DATES[0]=2026-12-07 的交易日偏移）
HISTORICAL_VAL_DATES: tuple[str, ...] = ("2026-11-18", "2025-12-18")

# 产品 -> (初始份额, 每日份额增量, 初始净值, 每日净值增量)
VALUATION_PARAMS: dict[str, tuple[int, int, float, float]] = {
    "Y001": (120_000_000, 250_000, 1.0500, 0.0012),
    "Y002": (80_000_000, -180_000, 1.3200, 0.0020),
    "Y003": (200_000_000, 320_000, 1.0200, 0.0003),
    "Y004": (60_000_000, 90_000, 1.1500, 0.0008),
    "Y005": (150_000_000, -150_000, 1.0100, 0.0002),
    "Y006": (45_000_000, 110_000, 1.2800, 0.0015),
}

# 产品 -> (最新日近1月收益率%, 最新日今年以来收益率%, 最新日最大回撤%)
PERF_PARAMS: dict[str, tuple[float, float, float]] = {
    "Y001": (1.20, 8.50, -3.10),
    "Y002": (2.35, 12.80, -6.40),
    "Y003": (0.45, 4.20, -0.80),
    "Y004": (1.65, 9.60, -4.50),
    "Y005": (0.32, 3.80, -0.60),
    "Y006": (2.80, 15.40, -8.20),
}


def build_product_rows() -> list[tuple[str, str, str, str, str, str, date]]:
    return [
        (
            prod_code,
            prod_name,
            prod_type,
            risk_level,
            manager_id,
            manager_name,
            date.fromisoformat(setup_date),
        )
        for prod_code, prod_name, prod_type, risk_level, manager_id, manager_name, setup_date in PRODUCTS
    ]


def _weekday_offset(target_date: str, base_date: str) -> int:
    """计算 target_date 相对 base_date 的交易日偏移（仅工作日，无节假日）。"""
    current = date.fromisoformat(target_date)
    base = date.fromisoformat(base_date)
    offset = 0
    while current < base:
        if current.weekday() < 5:
            offset += 1
        current += timedelta(days=1)
    return -offset


def build_valuation_rows() -> list[tuple[str, date, int, float, float, str]]:
    """生成估值持仓明细：6 只产品 × 10 个交易日 + 历史同比/环比对照日。"""
    rows: list[tuple[str, date, int, float, float, str]] = []
    base_day = VAL_DATES[0]
    historical_offsets = {
        trade_date: _weekday_offset(trade_date, base_day)
        for trade_date in HISTORICAL_VAL_DATES
    }
    for prod_code, _, _, _, manager_id, _, _ in PRODUCTS:
        base_share, share_step, base_nav, nav_step = VALUATION_PARAMS[prod_code]
        for day_idx, trade_date in enumerate(VAL_DATES):
            holding_share = base_share + share_step * day_idx
            nav = round(base_nav + nav_step * day_idx, 4)
            aum = round(holding_share * nav, 2)
            rows.append(
                (prod_code, date.fromisoformat(trade_date), holding_share, nav, aum, manager_id)
            )
        for trade_date, day_idx in historical_offsets.items():
            holding_share = base_share + share_step * day_idx
            nav = round(base_nav + nav_step * day_idx, 4)
            aum = round(holding_share * nav, 2)
            rows.append(
                (prod_code, date.fromisoformat(trade_date), holding_share, nav, aum, manager_id)
            )
    return rows


def build_perf_rows() -> list[tuple[str, date, float, float, float, str]]:
    """生成每日业绩明细：6 只产品 × 10 个交易日，最新日参数即基准值。"""
    rows: list[tuple[str, date, float, float, float, str]] = []
    last_idx = len(PERF_DATES) - 1
    for prod_code, _, _, _, manager_id, _, _ in PRODUCTS:
        base_r1m, base_ytd, base_mdd = PERF_PARAMS[prod_code]
        for day_idx, trade_date in enumerate(PERF_DATES):
            offset = last_idx - day_idx
            return_1m = round(base_r1m - offset * 0.03, 2)
            return_ytd = round(base_ytd - offset * 0.08, 2)
            max_drawdown = round(base_mdd - offset * 0.02, 2)
            rows.append(
                (
                    prod_code,
                    date.fromisoformat(trade_date),
                    return_1m,
                    return_ytd,
                    max_drawdown,
                    manager_id,
                )
            )
    return rows


def build_calendar_rows() -> list[tuple[date, bool]]:
    """生成 2025-2026 年交易日历：周一至周五为交易日，周末为非交易日。"""
    rows: list[tuple[date, bool]] = []
    current = date(2025, 1, 1)
    end = date(2026, 12, 31)
    while current <= end:
        rows.append((current, current.weekday() < 5))
        current += timedelta(days=1)
    return rows


# ---------------------------------------------------------------------------
# Phase 2A：合规限额与申赎流水模拟数仓
# ---------------------------------------------------------------------------

# 6 条合规限额规则：DESK_A 3 条、DESK_B 3 条
# (limit_id, limit_name, portfolio_id, desk_id, limit_type, limit_cap, warn_ratio)
LIMIT_RULES: list[tuple[str, str, str, str, str, float, float]] = [
    ("LIM_A001", "权益产品持仓集中度限额", "Y001", "DESK_A", "集中度限额", 100_000_000.0, 0.80),
    ("LIM_A002", "蓝筹精选单一产品风险限额", "Y002", "DESK_A", "单一产品限额", 80_000_000.0, 0.80),
    ("LIM_A003", "固收组合久期敞口限额", "Y003", "DESK_A", "组合敞口限额", 50_000_000.0, 0.80),
    ("LIM_B001", "纯债产品信用债敞口限额", "Y005", "DESK_B", "敞口限额", 120_000_000.0, 0.80),
    ("LIM_B002", "成长优选权益敞口限额", "Y006", "DESK_B", "权益敞口限额", 60_000_000.0, 0.80),
    ("LIM_B003", "混合策略组合风险限额", "Y004", "DESK_B", "组合风险限额", 40_000_000.0, 0.80),
]

# limit_id -> (最新交易日使用率, 每日使用率增量)
# 最新日（2026-12-18）覆盖正常（<80%）、预警（>=80%）、超限（>=100%）三种状态
LIMIT_USAGE_PARAMS: dict[str, tuple[float, float]] = {
    "LIM_A001": (0.64, 0.008),  # 正常
    "LIM_A002": (0.90, 0.012),  # 预警（首日仍为正常）
    "LIM_A003": (1.10, 0.004),  # 超限
    "LIM_B001": (0.55, 0.006),  # 正常
    "LIM_B002": (0.88, 0.004),  # 预警
    "LIM_B003": (1.04, 0.002),  # 超限
}

# 申赎流水模板：同一产品同一交易日 3 笔（2 申购 + 1 赎回），与估值表构成典型 N:M
# (flow_type, base_amount, daily_step)
FLOW_TEMPLATES: list[tuple[str, float, float]] = [
    ("SUBSCRIBE", 1_200_000.0, 45_000.0),
    ("SUBSCRIBE", 860_000.0, 30_000.0),
    ("REDEEM", 420_000.0, 18_000.0),
]


def build_limit_rule_rows() -> list[tuple[str, str, str, str, str, float, float]]:
    return list(LIMIT_RULES)


def build_limit_usage_rows() -> list[tuple[str, date, float, str]]:
    """生成 6 条限额 × 2026-12-07~2026-12-18 的每日占用敞口。"""
    rows: list[tuple[str, date, float, str]] = []
    last_idx = len(VAL_DATES) - 1
    rule_by_id = {rule[0]: rule for rule in LIMIT_RULES}
    for limit_id, (latest_ratio, daily_step) in LIMIT_USAGE_PARAMS.items():
        _, _, _, desk_id, _, limit_cap, _ = rule_by_id[limit_id]
        for day_idx, trade_date in enumerate(VAL_DATES):
            ratio = round(latest_ratio - daily_step * (last_idx - day_idx), 6)
            used_exposure = round(limit_cap * ratio, 2)
            rows.append(
                (limit_id, date.fromisoformat(trade_date), used_exposure, desk_id)
            )
    return rows


def build_prod_flow_rows() -> list[tuple[str, str, date, str, float, str]]:
    """生成 6 只产品 × 10 个交易日 × 每日 3 笔的申赎流水明细。"""
    rows: list[tuple[str, str, date, str, float, str]] = []
    seq = 0
    for prod_idx, (prod_code, _, _, _, manager_id, _, _) in enumerate(PRODUCTS):
        for day_idx, trade_date in enumerate(VAL_DATES):
            for flow_idx, (flow_type, base_amount, daily_step) in enumerate(FLOW_TEMPLATES):
                seq += 1
                amount = round(
                    base_amount + day_idx * daily_step + prod_idx * 10_000.0 + flow_idx * 1_000.0,
                    2,
                )
                rows.append(
                    (
                        f"FL{seq:05d}",
                        prod_code,
                        date.fromisoformat(trade_date),
                        flow_type,
                        amount,
                        manager_id,
                    )
                )
    return rows


def seed_warehouse(conn: psycopg.Connection) -> None:
    """重建并灌入模拟数仓（幂等），并向 wh_readonly 授予表级 SELECT。"""
    with conn.cursor() as cur:
        for statement in WAREHOUSE_DDL_STATEMENTS:
            cur.execute(statement)

        cur.executemany(
            "INSERT INTO dwd_prod_info "
            "(prod_code, prod_name, prod_type, risk_level, manager_id, manager_name, setup_date) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            build_product_rows(),
        )
        cur.executemany(
            "INSERT INTO dws_prod_val_daily "
            "(prod_code, trade_date, holding_share, nav, aum, manager_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            build_valuation_rows(),
        )
        cur.executemany(
            "INSERT INTO dws_prod_perf_daily "
            "(prod_code, trade_date, return_1m, return_ytd, max_drawdown, manager_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            build_perf_rows(),
        )
        cur.executemany(
            "INSERT INTO dim_trade_calendar (cal_date, is_trading_day) VALUES (%s, %s)",
            build_calendar_rows(),
        )
        cur.executemany(
            "INSERT INTO dwd_limit_rule "
            "(limit_id, limit_name, portfolio_id, desk_id, limit_type, limit_cap, warn_ratio) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            build_limit_rule_rows(),
        )
        cur.executemany(
            "INSERT INTO dws_limit_usage_daily "
            "(limit_id, trade_date, used_exposure, desk_id) "
            "VALUES (%s, %s, %s, %s)",
            build_limit_usage_rows(),
        )
        cur.executemany(
            "INSERT INTO dws_prod_flow_daily "
            "(flow_id, prod_code, trade_date, flow_type, amount, manager_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            build_prod_flow_rows(),
        )

        # 只读账号仅表级 SELECT；不授予任何写权限
        cur.execute("GRANT USAGE ON SCHEMA public TO wh_readonly")
        cur.execute(
            "REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER "
            "ON ALL TABLES IN SCHEMA public FROM wh_readonly"
        )
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO wh_readonly")
        cur.execute(
            "GRANT SELECT ON dwd_limit_rule, dws_limit_usage_daily, dws_prod_flow_daily "
            "TO wh_readonly"
        )
    conn.commit()


# ---------------------------------------------------------------------------
# 二、元数据库 DDL（chatbi_meta，启用 pgvector）
# ---------------------------------------------------------------------------

METADATA_DDL_STATEMENTS: list[str] = [
    "DROP TABLE IF EXISTS meta_business_rule CASCADE",
    "DROP TABLE IF EXISTS meta_field_group CASCADE",
    "DROP TABLE IF EXISTS meta_entity_object_binding CASCADE",
    "DROP TABLE IF EXISTS meta_entity_relation CASCADE",
    "DROP TABLE IF EXISTS meta_master_value_source CASCADE",
    "DROP TABLE IF EXISTS meta_master_alias CASCADE",
    "DROP TABLE IF EXISTS meta_dict_physical_override CASCADE",
    "DROP TABLE IF EXISTS meta_dictionary_item CASCADE",
    "DROP TABLE IF EXISTS meta_dictionary CASCADE",
    "DROP TABLE IF EXISTS meta_entity CASCADE",
    "DROP TABLE IF EXISTS ai_eval_item CASCADE",
    "DROP TABLE IF EXISTS ai_eval_run CASCADE",
    "DROP TABLE IF EXISTS ai_golden_dataset CASCADE",
    "DROP TABLE IF EXISTS ai_model_route CASCADE",
    "DROP TABLE IF EXISTS meta_inspection_item CASCADE",
    "DROP TABLE IF EXISTS meta_inspection_run CASCADE",
    "DROP TABLE IF EXISTS meta_lineage_edge CASCADE",
    "DROP TABLE IF EXISTS meta_governance_alert_channel CASCADE",
    "DROP TABLE IF EXISTS subscription_run_log CASCADE",
    "DROP TABLE IF EXISTS meta_subscription CASCADE",
    "DROP TABLE IF EXISTS query_snapshot CASCADE",
    "DROP TABLE IF EXISTS user_favorite_query CASCADE",
    "DROP TABLE IF EXISTS im_user_binding CASCADE",
    "DROP TABLE IF EXISTS meta_datasource CASCADE",
    "DROP TABLE IF EXISTS meta_entity_config CASCADE",
    "DROP TABLE IF EXISTS meta_few_shot CASCADE",
    "DROP TABLE IF EXISTS meta_domain CASCADE",
    "DROP TABLE IF EXISTS meta_pool_mapping CASCADE",
    "DROP TABLE IF EXISTS meta_join_edge CASCADE",
    "DROP TABLE IF EXISTS meta_rls_rule CASCADE",
    "DROP TABLE IF EXISTS meta_field_pool CASCADE",
    "DROP TABLE IF EXISTS meta_data_object CASCADE",
    "DROP TABLE IF EXISTS query_audit_log CASCADE",
    "DROP TABLE IF EXISTS chat_session CASCADE",
    """
    CREATE TABLE meta_field_pool (
        pool_id      TEXT PRIMARY KEY,
        pool_name    TEXT NOT NULL,
        pool_desc    TEXT NOT NULL DEFAULT '',
        data_type    TEXT NOT NULL DEFAULT 'STRING',
        unit         TEXT,
        lock_level   TEXT NOT NULL DEFAULT 'SOFT' CHECK (lock_level IN ('HARD', 'SOFT')),
        is_time_axis BOOLEAN NOT NULL DEFAULT FALSE,
        synonyms     TEXT[] NOT NULL DEFAULT '{}',
        enum_values  JSONB,
        embedding    VECTOR(1024),
        status       TEXT NOT NULL DEFAULT 'ACTIVE',
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE meta_data_object (
        obj_id          TEXT PRIMARY KEY,
        obj_name        TEXT NOT NULL,
        obj_desc        TEXT NOT NULL DEFAULT '',
        table_name      TEXT NOT NULL,
        sql_template    TEXT NOT NULL,
        grain           TEXT NOT NULL,
        layer_weight    INTEGER NOT NULL DEFAULT 10,
        latest_biz_date DATE,
        rls_policy_key  TEXT,
        status          TEXT NOT NULL DEFAULT 'ACTIVE',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE meta_pool_mapping (
        mapping_id  BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        pool_id     TEXT NOT NULL,
        obj_id      TEXT NOT NULL,
        field_name  TEXT NOT NULL,
        is_primary  BOOLEAN NOT NULL DEFAULT FALSE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        FOREIGN KEY (pool_id) REFERENCES meta_field_pool (pool_id) ON DELETE CASCADE,
        FOREIGN KEY (obj_id) REFERENCES meta_data_object (obj_id) ON DELETE CASCADE,
        UNIQUE (pool_id, obj_id, field_name)
    )
    """,
    # 同一语义字段至多存在一条主映射（配合服务层校验形成双层保障）
    """
    CREATE UNIQUE INDEX idx_pool_single_primary
        ON meta_pool_mapping (pool_id)
        WHERE is_primary
    """,
    """
    CREATE TABLE meta_join_edge (
        edge_id        BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        left_obj_id    TEXT NOT NULL,
        right_obj_id   TEXT NOT NULL,
        cardinality    TEXT NOT NULL CHECK (cardinality IN ('1:1', '1:N', 'N:1', 'N:M')),
        join_keys      JSONB NOT NULL,
        description    TEXT NOT NULL DEFAULT '',
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        FOREIGN KEY (left_obj_id) REFERENCES meta_data_object (obj_id) ON DELETE CASCADE,
        FOREIGN KEY (right_obj_id) REFERENCES meta_data_object (obj_id) ON DELETE CASCADE,
        UNIQUE (left_obj_id, right_obj_id)
    )
    """,
    """
    CREATE TABLE meta_rls_rule (
        rule_id      BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        policy_key   TEXT NOT NULL UNIQUE,
        policy_name  TEXT NOT NULL,
        filter_expr  TEXT NOT NULL,
        description  TEXT NOT NULL DEFAULT '',
        is_active    BOOLEAN NOT NULL DEFAULT TRUE,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE query_audit_log (
        log_id              BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        trace_id            TEXT NOT NULL,
        user_id             TEXT NOT NULL,
        question            TEXT NOT NULL,
        recalled_pools      JSONB,
        dsl                 JSONB,
        compiled_sql        TEXT,
        caliber_card        JSONB,
        row_count           INTEGER,
        duration_ms         INTEGER,
        status              TEXT NOT NULL DEFAULT 'SUCCESS',
        answer_summary      TEXT,
        error_message       TEXT,
        user_feedback       TEXT,
        execution_trace_json JSONB,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX idx_audit_trace_id ON query_audit_log (trace_id)",
    "CREATE INDEX idx_audit_created_at ON query_audit_log (created_at)",
    "ALTER TABLE query_audit_log ADD COLUMN IF NOT EXISTS execution_trace_json JSONB",
]

# 3 个数据对象
DATA_OBJECTS: list[tuple] = [
    (
        "obj_prod_master",
        "产品主数据",
        "产品基础信息（产品代码、名称、类型、风险等级、管理人、成立日期），粒度：产品",
        "dwd_prod_info",
        "SELECT * FROM dwd_prod_info",
        "PRODUCT",
        1,
        None,
        "rls_fund_manager",
        "ACTIVE",
    ),
    (
        "obj_prod_valuation",
        "产品每日估值持仓",
        "产品每日估值、持仓份额、净值与资产规模，粒度：产品×交易日",
        "dws_prod_val_daily",
        "SELECT * FROM dws_prod_val_daily",
        "PRODUCT_DATE",
        2,
        date(2026, 12, 18),
        "rls_fund_manager",
        "ACTIVE",
    ),
    (
        "obj_prod_perf",
        "产品每日业绩",
        "产品每日收益率与最大回撤，粒度：产品×交易日",
        "dws_prod_perf_daily",
        "SELECT * FROM dws_prod_perf_daily",
        "PRODUCT_DATE",
        3,
        date(2026, 12, 17),
        "rls_fund_manager",
        "ACTIVE",
    ),
]

# 12 个语义字段：(pool_id, pool_name, pool_desc, data_type, unit, lock_level,
#              is_time_axis, synonyms, enum_values)
FIELD_POOLS: list[tuple] = [
    (
        "pool_prod_code",
        "产品代码",
        "产品唯一代码标识，如 Y001",
        "STRING",
        None,
        "SOFT",
        False,
        ["产品编码", "代码", "产品编号", "基金代码"],
        None,
    ),
    (
        "pool_prod_name",
        "产品名称",
        "产品的中文全称，如 Y产品(稳健权益)",
        "STRING",
        None,
        "HARD",
        False,
        ["产品名", "名称", "基金名称"],
        None,
    ),
    (
        "pool_holding_share",
        "持仓份额",
        "产品持有份额数量（份）",
        "NUMBER",
        "份",
        "HARD",
        False,
        ["份额", "持有份额", "头寸"],
        None,
    ),
    (
        "pool_prod_type",
        "产品类型",
        "产品分类：权益类、固收类、混合类",
        "STRING",
        None,
        "HARD",
        False,
        ["类型", "产品类别", "产品分类"],
        {"权益类": "01", "固收类": "02", "混合类": "03"},
    ),
    (
        "pool_trade_date",
        "交易日期",
        "估值与业绩数据的交易日",
        "DATE",
        None,
        "SOFT",
        True,
        ["日期", "交易日", "估值日期", "时间"],
        None,
    ),
    (
        "pool_risk_level",
        "风险等级",
        "产品风险评级：R2、R3、R4",
        "STRING",
        None,
        "HARD",
        False,
        ["风险级别", "风险评级", "风险"],
        None,
    ),
    (
        "pool_manager_name",
        "基金经理",
        "产品所属基金经理姓名",
        "STRING",
        None,
        "HARD",
        False,
        ["管理人", "经理", "基金经理名称", "负责人"],
        None,
    ),
    (
        "pool_nav",
        "单位净值",
        "产品最新单位净值（元）",
        "NUMBER",
        "元",
        "HARD",
        False,
        ["净值", "单位净值", "NAV"],
        None,
    ),
    (
        "pool_aum",
        "资产规模",
        "产品资产管理规模（元）",
        "NUMBER",
        "元",
        "HARD",
        False,
        ["规模", "资产管理规模", "AUM", "总资产"],
        None,
    ),
    (
        "pool_return_1m",
        "近1月收益率",
        "产品近一个月收益率（%）",
        "NUMBER",
        "%",
        "HARD",
        False,
        ["近一月收益", "近一个月收益率", "月收益率", "1月收益"],
        None,
    ),
    (
        "pool_return_ytd",
        "今年以来收益率",
        "产品年初至今累计收益率（%）",
        "NUMBER",
        "%",
        "HARD",
        False,
        ["年初至今收益率", "YTD收益率", "年内收益", "今年以来收益"],
        None,
    ),
    (
        "pool_max_drawdown",
        "最大回撤",
        "产品区间最大回撤（%）",
        "NUMBER",
        "%",
        "HARD",
        False,
        ["回撤", "最大回撤率", "最大回撤幅度"],
        None,
    ),
]

# 语义字段 -> 数据对象映射：(pool_id, obj_id, field_name, is_primary)
POOL_MAPPINGS: list[tuple[str, str, str, bool]] = [
    # 产品代码：主映射主数据表，副映射估值表与业绩表（支持单表 0-JOIN 降级）
    ("pool_prod_code", "obj_prod_master", "prod_code", True),
    ("pool_prod_code", "obj_prod_valuation", "prod_code", False),
    ("pool_prod_code", "obj_prod_perf", "prod_code", False),
    # 产品名称：HARD 锁，仅主数据表
    ("pool_prod_name", "obj_prod_master", "prod_name", True),
    # 持仓份额：HARD 锁，估值表
    ("pool_holding_share", "obj_prod_valuation", "holding_share", True),
    # 产品类型：主数据表（低基数枚举翻译）
    ("pool_prod_type", "obj_prod_master", "prod_type", True),
    # 交易日期：时间轴，主映射估值表、副映射业绩表
    ("pool_trade_date", "obj_prod_valuation", "trade_date", True),
    ("pool_trade_date", "obj_prod_perf", "trade_date", False),
    # 风险等级
    ("pool_risk_level", "obj_prod_master", "risk_level", True),
    # 基金经理
    ("pool_manager_name", "obj_prod_master", "manager_name", True),
    # 单位净值
    ("pool_nav", "obj_prod_valuation", "nav", True),
    # 资产规模
    ("pool_aum", "obj_prod_valuation", "aum", True),
    # 近1月收益率
    ("pool_return_1m", "obj_prod_perf", "return_1m", True),
    # 今年以来收益率
    ("pool_return_ytd", "obj_prod_perf", "return_ytd", True),
    # 最大回撤
    ("pool_max_drawdown", "obj_prod_perf", "max_drawdown", True),
]

# 关联拓扑边：(left_obj_id, right_obj_id, cardinality, join_keys, description)
JOIN_EDGES: list[tuple[str, str, str, list[dict[str, str]], str]] = [
    (
        "obj_prod_master",
        "obj_prod_valuation",
        "1:N",
        [{"left_field": "prod_code", "right_field": "prod_code"}],
        "产品主数据与每日估值持仓按产品代码关联（1:N）",
    ),
    (
        "obj_prod_master",
        "obj_prod_perf",
        "1:N",
        [{"left_field": "prod_code", "right_field": "prod_code"}],
        "产品主数据与每日业绩按产品代码关联（1:N）",
    ),
    (
        "obj_prod_valuation",
        "obj_prod_perf",
        "1:1",
        [
            {"left_field": "prod_code", "right_field": "prod_code"},
            {"left_field": "trade_date", "right_field": "trade_date"},
        ],
        "每日估值持仓与每日业绩按产品代码+交易日期关联（1:1）",
    ),
]

# RLS 规则：(policy_key, policy_name, filter_expr, description, is_active)
RLS_RULES: list[tuple[str, str, str, str, bool]] = [
    (
        "rls_fund_manager",
        "基金经理数据权限隔离",
        "manager_id IN (:allowed_values)",
        "按当前登录用户可访问的经理列表过滤 manager_id",
        True,
    ),
    (
        "rls_desk",
        "合规限额交易台数据权限隔离",
        "desk_id IN (:allowed_values)",
        "按当前登录用户可访问的交易台列表过滤 desk_id",
        True,
    ),
]


def _seed_default_datasource(cur: psycopg.Cursor) -> None:
    """幂等写入默认 PostgreSQL 数据源，密码使用 MASTER_ENCRYPTION_KEY 加密落库。"""
    settings = get_settings()
    encrypted_password = encrypt_secret(settings.WH_RO_PASSWORD)
    cur.execute(
        """
        INSERT INTO meta_datasource (
            ds_id, ds_name, dialect, host, port, database_name, username,
            encrypted_password, extra_params_json, is_default, status
        ) VALUES (
            'ds_default_pg', '默认数据仓库 PostgreSQL', 'postgres',
            %s, %s, %s, %s, %s, %s, TRUE, 'ACTIVE'
        )
        ON CONFLICT (ds_id) DO UPDATE SET
            ds_name = EXCLUDED.ds_name,
            dialect = EXCLUDED.dialect,
            host = EXCLUDED.host,
            port = EXCLUDED.port,
            database_name = EXCLUDED.database_name,
            username = EXCLUDED.username,
            encrypted_password = EXCLUDED.encrypted_password,
            extra_params_json = EXCLUDED.extra_params_json,
            is_default = TRUE,
            status = 'ACTIVE',
            updated_at = now()
        """,
        (
            settings.POSTGRES_HOST,
            settings.POSTGRES_PORT,
            settings.WH_DB_NAME,
            settings.WH_RO_USER,
            encrypted_password,
            Jsonb({}),
        ),
    )


def _apply_phase2b_migration(cur: psycopg.Cursor) -> None:
    """应用 phase2b.sql 并写入 Fernet 加密的默认数据源（幂等）。"""
    cur.execute(PHASE2B_MIGRATION_SQL.read_text(encoding="utf-8"))
    _seed_default_datasource(cur)


def _apply_phase3a_migration(cur: psycopg.Cursor) -> None:
    """应用 phase3a.sql 幂等迁移：高阶分析 5 张业务表与默认 IM 绑定。"""
    cur.execute(PHASE3A_MIGRATION_SQL.read_text(encoding="utf-8"))


def _seed_default_governance_alert_channel(cur: psycopg.Cursor) -> None:
    """IM_MOCK_ENABLED=true 时幂等写入本地 Mock Sink 默认治理告警通道。"""
    settings = get_settings()
    if not bool(getattr(settings, "IM_MOCK_ENABLED", False)):
        return
    encrypted_url = encrypt_secret(DEFAULT_MOCK_SINK_URL)
    encrypted_secret = encrypt_secret(str(settings.IM_CALLBACK_SECRET or "dev-im-secret"))
    cur.execute(
        """
        INSERT INTO meta_governance_alert_channel (
            channel_id, channel_name, channel_type, webhook_url_encrypted,
            sign_secret_encrypted, notify_on_broken, notify_on_recovery,
            is_enabled, updated_at
        ) VALUES (
            %s, '本地 Mock Sink 告警通道', 'mock_webhook', %s, %s,
            TRUE, TRUE, TRUE, now()
        )
        ON CONFLICT (channel_id) DO UPDATE SET
            channel_name = EXCLUDED.channel_name,
            channel_type = EXCLUDED.channel_type,
            webhook_url_encrypted = EXCLUDED.webhook_url_encrypted,
            sign_secret_encrypted = EXCLUDED.sign_secret_encrypted,
            notify_on_broken = EXCLUDED.notify_on_broken,
            notify_on_recovery = EXCLUDED.notify_on_recovery,
            is_enabled = EXCLUDED.is_enabled,
            updated_at = now()
        """,
        (DEFAULT_ALERT_CHANNEL_ID, encrypted_url, encrypted_secret),
    )


def _apply_phase3b_1_migration(cur: psycopg.Cursor) -> None:
    """应用 phase3b_1.sql 幂等迁移：血缘图谱、巡检记录与治理告警通道表。"""
    cur.execute(PHASE3B_1_MIGRATION_SQL.read_text(encoding="utf-8"))
    _seed_default_governance_alert_channel(cur)


def _apply_phase3b_2_migration(cur: psycopg.Cursor) -> None:
    """应用 phase3b_2.sql 幂等迁移：ModelOps 元数据表、模型路由与种子黄金集。"""
    cur.execute(PHASE3B_2_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase5b_migration(cur: psycopg.Cursor) -> None:
    """应用 phase5b.sql 幂等迁移：关系结构化字段、种子关系标签与兼容视图。"""
    cur.execute(PHASE5B_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase6a_migration(cur: psycopg.Cursor) -> None:
    """应用 phase6a.sql 幂等迁移：会话归档/置顶/软删持久化与语义字段预留列。"""
    cur.execute(PHASE6A_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase6b_migration(cur: psycopg.Cursor) -> None:
    """应用 phase6b.sql 幂等迁移：RAG 索引版本、召回评测批次与明细表。"""
    cur.execute(PHASE6B_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase7a_migration(cur: psycopg.Cursor) -> None:
    """应用 phase7a.sql 幂等迁移：资产本体表、1:N 防呆索引、标准字典与机构别名。"""
    cur.execute(PHASE7A_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase8_migration(cur: psycopg.Cursor) -> None:
    """应用 phase8.sql 幂等迁移：双引擎契约、两段式解析产物与记忆回流表。"""
    cur.execute(PHASE8_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase9_migration(cur: psycopg.Cursor) -> None:
    """应用 phase9.sql 幂等迁移：ModelOps SUMMARY 阶段独立模型绑定与开关。"""
    cur.execute(PHASE9_MIGRATION_SQL.read_text(encoding="utf-8"))


def _apply_phase10a_migration(cur: psycopg.Cursor) -> None:
    """应用 phase10a.sql 幂等迁移：字段分组、业务口径规则与关系派生标记。"""
    cur.execute(PHASE10A_MIGRATION_SQL.read_text(encoding="utf-8"))


def seed_metadata(conn: psycopg.Connection) -> None:
    """重建并灌入元数据库（幂等）。"""
    with conn.cursor() as cur:
        for statement in METADATA_DDL_STATEMENTS:
            cur.execute(statement)

        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            DATA_OBJECTS,
        )
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, enum_values, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE')",
            [
                (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    lock_level,
                    is_time_axis,
                    synonyms,
                    Jsonb(enum_values) if enum_values is not None else None,
                )
                for (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    lock_level,
                    is_time_axis,
                    synonyms,
                    enum_values,
                ) in FIELD_POOLS
            ],
        )
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            POOL_MAPPINGS,
        )
        cur.executemany(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (
                    left_id,
                    right_id,
                    cardinality,
                    Jsonb(keys),
                    description,
                )
                for left_id, right_id, cardinality, keys, description in JOIN_EDGES
            ],
        )
        cur.executemany(
            "INSERT INTO meta_rls_rule (policy_key, policy_name, filter_expr, description, is_active) "
            "VALUES (%s, %s, %s, %s, %s)",
            RLS_RULES,
        )
        # Phase 2A 幂等迁移：扩展元数据表结构并灌入默认业务域/公式池/实体配置/Few-Shot
        cur.execute(PHASE2A_MIGRATION_SQL.read_text(encoding="utf-8"))
        # Phase 2B 幂等迁移：多数据源表、脱敏与通用 RLS 扩展、默认数据源 Fernet 密文
        _apply_phase2b_migration(cur)
        # Phase 3A 幂等迁移：高阶分析 5 张业务表与默认 IM 用户绑定
        _apply_phase3a_migration(cur)
        # Phase 3B-1 幂等迁移：血缘图谱、巡检记录、告警通道与默认 Mock 告警通道
        _apply_phase3b_1_migration(cur)
        # Phase 3B-2 幂等迁移：ModelOps 标注/评测/路由表与种子数据
        _apply_phase3b_2_migration(cur)
        # Phase 5B 幂等迁移：关系结构化字段、种子关系标签与兼容视图
        _apply_phase5b_migration(cur)
        # Phase 6A 幂等迁移：会话持久化治理列与语义字段预留列
        _apply_phase6a_migration(cur)
        # Phase 6B 幂等迁移：RAG 索引版本、召回评测批次与明细表
        _apply_phase6b_migration(cur)
        # Phase 7A 幂等迁移：资产本体建模底座（实体/1:N 绑定/关系/字典/主数据）
        _apply_phase7a_migration(cur)
        # Phase 8 幂等迁移：双引擎契约、两段式解析产物与记忆回流表
        _apply_phase8_migration(cur)
        # Phase 9 幂等迁移：ModelOps SUMMARY 阶段独立模型绑定与开关
        _apply_phase9_migration(cur)
        # Phase 10A 幂等迁移：字段分组、业务口径规则与单轨关系派生列
        _apply_phase10a_migration(cur)
    conn.commit()


def apply_phase2b_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 2B 幂等迁移入口（执行 phase2b.sql + 加密默认数据源）。"""
    with conn.cursor() as cur:
        _apply_phase2b_migration(cur)
    conn.commit()


def apply_phase3a_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 3A 幂等迁移入口（执行 phase3a.sql）。"""
    with conn.cursor() as cur:
        _apply_phase3a_migration(cur)
    conn.commit()


def apply_phase3b_1_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 3B-1 幂等迁移入口（执行 phase3b_1.sql 并写默认告警通道）。"""
    with conn.cursor() as cur:
        _apply_phase3b_1_migration(cur)
    conn.commit()


def apply_phase3b_2_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 3B-2 幂等迁移入口（执行 phase3b_2.sql）。"""
    with conn.cursor() as cur:
        _apply_phase3b_2_migration(cur)
    conn.commit()


def apply_phase5b_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 5B 幂等迁移入口（执行 phase5b.sql）。"""
    with conn.cursor() as cur:
        _apply_phase5b_migration(cur)
    conn.commit()


def apply_phase6a_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 6A 幂等迁移入口（执行 phase6a.sql）。"""
    with conn.cursor() as cur:
        _apply_phase6a_migration(cur)
    conn.commit()


def apply_phase6b_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 6B 幂等迁移入口（执行 phase6b.sql）。"""
    with conn.cursor() as cur:
        _apply_phase6b_migration(cur)
    conn.commit()


def apply_phase7a_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 7A 幂等迁移入口（执行 phase7a.sql）。"""
    with conn.cursor() as cur:
        _apply_phase7a_migration(cur)
    conn.commit()


def apply_phase8_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 8 幂等迁移入口（执行 phase8.sql）。"""
    with conn.cursor() as cur:
        _apply_phase8_migration(cur)
    conn.commit()


def apply_phase10a_migration(conn: psycopg.Connection) -> None:
    """对外暴露的 Phase 10A 幂等迁移入口（执行 phase10a.sql）。"""
    with conn.cursor() as cur:
        _apply_phase10a_migration(cur)
    conn.commit()


def init_warehouse_db() -> None:
    """重建并灌入模拟数仓（幂等）。"""
    conn = get_warehouse_admin_conn()
    try:
        seed_warehouse(conn)
    finally:
        conn.close()


def init_metadata_db() -> None:
    """重建并灌入元数据库（幂等），并刷新基线血缘图谱。"""
    conn = get_meta_conn()
    try:
        seed_metadata(conn)
    finally:
        conn.close()
    try:
        from app.services import lineage_service

        lineage_service.rebuild_lineage()
    except Exception:  # noqa: BLE001 - 血缘刷新失败不阻断双库初始化
        logger.warning("初始化后重建基线血缘失败", exc_info=True)


def init_all() -> None:
    """幂等初始化双库，并清空依赖元数据的热点查询结果缓存。"""
    init_metadata_db()
    init_warehouse_db()
    try:
        from app.db import redis_client

        redis_client.clear_result_cache()
    except Exception:  # noqa: BLE001 - Redis 不可用时不阻断双库初始化
        pass


if __name__ == "__main__":
    init_all()
    print("[init_seed] chatbi_meta 初始化完成")
    print("[init_seed] chatbi_warehouse 初始化完成")
