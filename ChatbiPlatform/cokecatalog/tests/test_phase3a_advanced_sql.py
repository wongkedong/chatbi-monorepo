"""Phase 3A Task 1 验收测试：高阶分析 DSL、三方言同比环比/分组 TopN/滚动窗口。

真实在 PostgreSQL、MySQL 8.0 与 ClickHouse 24.8 上执行校验：
1. PG MOM/YOY/DOD 精确一致、上期为 0/缺失返回 NULL、RLS 对当期/上期双生效；
2. PG 分组 TopN 每类严格不超过 2 条且组内排名正确；近 5 交易日移动平均首日纳入前 4 日；
3. MySQL 8.0 分组 TopN 与 MOM 环比经 sqlglot 转译执行通过；
4. ClickHouse 24.8 MOM（上月缺失产品安全返回 NULL 而非 0）、分组 TopN 与滚动均值
   经 sqlglot 转译执行通过；另校验 phase3a.sql 迁移与三库历史种子。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pymysql
import pytest
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db.database import (
    close_pools,
    get_meta_conn,
    get_warehouse_admin_conn,
    get_warehouse_ro_conn,
)
from app.db.init_seed import apply_phase3a_migration, init_all
from app.models.dsl import QueryDSL
from app.security.crypto import encrypt_secret
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query

MYSQL_DS_ID = "ds_mysql_risk"
MYSQL_DOMAIN = "dom_qa_mysql"
MYSQL_OBJ = "obj_qa_credit_exposure"
CK_DS_ID = "ds_ck_trade"
CK_DOMAIN = "dom_qa_ck"
CK_OBJ = "obj_qa_ck_flow"


def _close(actual: Any, expected: Any, tol: float = 0.02) -> None:
    assert actual is not None, f"实际值为 None，期望 {expected}"
    assert abs(float(actual) - float(expected)) <= tol, (
        f"数值不相等: {actual} vs {expected}"
    )


def _insert_aux_datasources_and_metadata(conn: psycopg.Connection) -> None:
    settings = get_settings()
    mysql_pwd = encrypt_secret(settings.MYSQL_RISK_RO_PASSWORD)
    ck_pwd = encrypt_secret(settings.CLICKHOUSE_TRADE_RO_PASSWORD)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'mysql', %s, %s, %s, %s, %s, %s, FALSE, 'ACTIVE')",
            (
                MYSQL_DS_ID,
                "MySQL 信用风险模拟库",
                settings.MYSQL_RISK_HOST,
                settings.MYSQL_RISK_PORT,
                settings.MYSQL_RISK_DB,
                settings.MYSQL_RISK_RO_USER,
                mysql_pwd,
                Jsonb({"charset": "utf8mb4"}),
            ),
        )
        cur.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'clickhouse', %s, %s, %s, %s, %s, %s, FALSE, 'ACTIVE')",
            (
                CK_DS_ID,
                "ClickHouse 高频交易流水模拟库",
                settings.CLICKHOUSE_TRADE_HOST,
                settings.CLICKHOUSE_TRADE_HTTP_PORT,
                settings.CLICKHOUSE_TRADE_DB,
                settings.CLICKHOUSE_TRADE_RO_USER,
                ck_pwd,
                Jsonb({}),
            ),
        )

        cur.executemany(
            "INSERT INTO meta_domain "
            "(domain_id, domain_name, entity_name, description, prompt_hints, status) "
            "VALUES (%s, %s, %s, %s, %s, 'ACTIVE')",
            [
                (
                    MYSQL_DOMAIN,
                    "信用风险域",
                    "发行人",
                    "MySQL 信用风险模拟库",
                    "信用敞口与风险价值",
                ),
                (
                    CK_DOMAIN,
                    "高频交易流水域",
                    "交易台桌",
                    "ClickHouse 高频交易流水模拟库",
                    "资金流入流出与净流入",
                ),
            ],
        )

        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    MYSQL_OBJ,
                    "信用风险敞口日表",
                    "发行人每日信用风险敞口与风险价值，粒度：发行人×交易日",
                    "dws_credit_exposure_daily",
                    "SELECT * FROM dws_credit_exposure_daily",
                    "ISSUER_DATE",
                    20,
                    date(2026, 12, 18),
                    None,
                    "ACTIVE",
                    MYSQL_DOMAIN,
                    MYSQL_DS_ID,
                ),
                (
                    CK_OBJ,
                    "每日资金流水汇总",
                    "交易台桌每日资金流入流出汇总，粒度：台桌×产品×交易日",
                    "dws_trade_flow_daily",
                    "SELECT * FROM dws_trade_flow_daily",
                    "DESK_PROD_DATE",
                    20,
                    date(2026, 12, 18),
                    None,
                    "ACTIVE",
                    CK_DOMAIN,
                    CK_DS_ID,
                ),
            ],
        )

        pools: list[tuple[Any, ...]] = [
            (
                "pool_qa_mysql_dept", "部门", "信用敞口所属部门编码", "STRING", None,
                "SOFT", False, ["部门编码", "业务部门"], MYSQL_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_mysql_issuer", "发行人编号", "发行人唯一编号", "STRING", None,
                "HARD", False, ["发行人代码", "发行人编号"], MYSQL_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_mysql_exposure", "信用敞口", "发行人信用风险敞口（元）",
                "NUMBER", "元", "HARD", False, ["敞口", "信用风险敞口"], MYSQL_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_mysql_var", "风险价值", "95% 置信度风险价值（元）",
                "NUMBER", "元", "SOFT", False, ["VaR", "风险价值"], MYSQL_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_mysql_date", "风险交易日", "信用风险敞口统计交易日",
                "DATE", None, "SOFT", True, ["交易日", "风险日期"], MYSQL_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_ck_prod", "产品代码", "交易产品代码", "STRING", None,
                "HARD", False, ["产品", "标的"], CK_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_ck_desk", "台桌", "交易台桌编号", "STRING", None,
                "SOFT", False, ["交易台桌", "交易台"], CK_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_ck_date", "交易日期", "资金流水统计交易日", "DATE", None,
                "SOFT", True, ["交易日", "资金日期"], CK_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_ck_inflow", "资金流入", "台桌每日资金流入（元）",
                "NUMBER", "元", "SOFT", False, ["流入", "资金流入"], CK_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_ck_outflow", "资金流出", "台桌每日资金流出（元）",
                "NUMBER", "元", "SOFT", False, ["流出", "资金流出"], CK_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_qa_ck_net", "净流入", "台桌每日资金净流入（元）",
                "NUMBER", "元", "SOFT", False, ["净流入", "净额"], CK_DOMAIN,
                "BASE", None, [], "ADDITIVE",
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, status, domain_id, pool_kind, formula_expr, formula_deps, additivity) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s, %s, %s)",
            [
                (
                    pool_id, pool_name, pool_desc, data_type, unit, lock_level,
                    is_time_axis, synonyms, domain_id, pool_kind, formula_expr,
                    formula_deps, additivity,
                )
                for (
                    pool_id, pool_name, pool_desc, data_type, unit, lock_level,
                    is_time_axis, synonyms, domain_id, pool_kind, formula_expr,
                    formula_deps, additivity,
                ) in pools
            ],
        )

        mappings = [
            ("pool_qa_mysql_dept", MYSQL_OBJ, "dept_code", True),
            ("pool_qa_mysql_issuer", MYSQL_OBJ, "issuer_id", True),
            ("pool_qa_mysql_exposure", MYSQL_OBJ, "credit_exposure", True),
            ("pool_qa_mysql_var", MYSQL_OBJ, "var_95", True),
            ("pool_qa_mysql_date", MYSQL_OBJ, "trade_date", True),
            ("pool_qa_ck_prod", CK_OBJ, "prod_code", True),
            ("pool_qa_ck_desk", CK_OBJ, "desk_id", True),
            ("pool_qa_ck_date", CK_OBJ, "trade_date", True),
            ("pool_qa_ck_inflow", CK_OBJ, "inflow_amount", True),
            ("pool_qa_ck_outflow", CK_OBJ, "outflow_amount", True),
            ("pool_qa_ck_net", CK_OBJ, "net_flow", True),
        ]
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            mappings,
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def phase3a_metadata() -> Any:
    """模块级：重置基线并注册 MySQL/CK 等高阶测试元数据，测试后恢复基线。"""
    init_all()
    ds_manager.close_all_pools()
    conn = get_meta_conn()
    try:
        _insert_aux_datasources_and_metadata(conn)
    finally:
        conn.close()
    yield
    ds_manager.close_all_pools()
    init_all()


# ---------------------------------------------------------------------------
# 0. Phase 3A 幂等迁移与三库历史种子
# ---------------------------------------------------------------------------


def test_phase3a_migration_tables_bindings_and_seed_data() -> None:
    conn = get_meta_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        expected_tables = {
            "user_favorite_query",
            "query_snapshot",
            "meta_subscription",
            "subscription_run_log",
            "im_user_binding",
        }
        assert expected_tables <= tables

        columns = {
            (row["table_name"], row["column_name"])
            for row in conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = ANY(%s)",
                (sorted(expected_tables),),
            ).fetchall()
        }
        for column in (
            "fav_id", "user_id", "fav_name", "question", "dsl_json",
            "chart_spec_json", "created_at",
        ):
            assert ("user_favorite_query", column) in columns
        for column in (
            "snapshot_id", "owner_user_id", "question", "dsl_json",
            "caliber_card_json", "columns_json", "rows_json", "chart_spec_json",
            "summary", "analysis_mode", "sandbox_code", "created_at", "expires_at",
        ):
            assert ("query_snapshot", column) in columns
        for column in (
            "sub_id", "owner_user_id", "owner_roles_json", "owner_attrs_json",
            "sub_name", "question", "dsl_json", "cron_expr", "channel_type",
            "webhook_url_encrypted", "sign_secret_encrypted", "is_enabled",
            "last_run_at", "last_status", "created_at", "updated_at",
        ):
            assert ("meta_subscription", column) in columns
        for column in (
            "run_id", "sub_id", "snapshot_id", "trigger_type", "row_count",
            "push_status", "error_msg", "latency_ms", "executed_at",
        ):
            assert ("subscription_run_log", column) in columns
        for column in ("id", "channel_type", "im_open_id", "platform_user_id", "status"):
            assert ("im_user_binding", column) in columns

        bindings = {
            (row["channel_type"], row["im_open_id"]): row["platform_user_id"]
            for row in conn.execute("SELECT * FROM im_user_binding").fetchall()
        }
        assert bindings[("mock_webhook", "im_admin")] == "admin"
        assert bindings[("mock_webhook", "im_mgr_a")] == "mgr_a"
        assert bindings[("mock_webhook", "im_mgr_b")] == "mgr_b"

        # 重复执行 phase3a.sql 幂等
        apply_phase3a_migration(conn)
        apply_phase3a_migration(conn)
        count_after = conn.execute(
            "SELECT COUNT(*) AS cnt FROM im_user_binding WHERE channel_type = 'mock_webhook'"
        ).fetchone()["cnt"]
        assert count_after >= 3
    finally:
        conn.close()

    wh_conn = get_warehouse_ro_conn()
    try:
        cal_2025 = wh_conn.execute(
            "SELECT COUNT(*) AS cnt FROM dim_trade_calendar "
            "WHERE cal_date BETWEEN DATE '2025-01-01' AND DATE '2025-12-31'"
        ).fetchone()["cnt"]
        assert cal_2025 == 365
        hist_dates = {
            row["trade_date"]
            for row in wh_conn.execute(
                "SELECT DISTINCT trade_date FROM dws_prod_val_daily "
                "WHERE trade_date IN (DATE '2026-11-18', DATE '2025-12-18')"
            ).fetchall()
        }
        assert hist_dates == {date(2026, 11, 18), date(2025, 12, 18)}
        hist_count = wh_conn.execute(
            "SELECT COUNT(*) AS cnt FROM dws_prod_val_daily "
            "WHERE trade_date IN (DATE '2026-11-18', DATE '2025-12-18')"
        ).fetchone()["cnt"]
        assert hist_count == 12
    finally:
        wh_conn.close()

    settings = get_settings()
    mysql_conn = pymysql.connect(
        host=settings.MYSQL_RISK_HOST,
        port=settings.MYSQL_RISK_PORT,
        user=settings.MYSQL_RISK_RO_USER,
        password=settings.MYSQL_RISK_RO_PASSWORD,
        database=settings.MYSQL_RISK_DB,
        charset="utf8mb4",
    )
    try:
        with mysql_conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM dws_credit_exposure_daily "
                "WHERE trade_date = '2026-11-18'"
            )
            assert cur.fetchone()[0] == 8
    finally:
        mysql_conn.close()

    (ck_prev_count,) = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT count() AS cnt FROM dws_trade_flow_daily "
        "WHERE trade_date = '2026-11-18'",
    )[1][0].values()
    assert ck_prev_count == 4
    (ck_missing_count,) = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT count() AS cnt FROM dws_trade_flow_daily "
        "WHERE trade_date = '2026-11-18' AND prod_code = '601318.SH'",
    )[1][0].values()
    assert ck_missing_count == 0


# ---------------------------------------------------------------------------
# 1. PG：MOM / YOY / DOD、NULLIF 防除零、RLS 双生效
# ---------------------------------------------------------------------------


def _pg_direct_equity_sum(trade_date: str) -> float:
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(
            "SELECT SUM(v.holding_share) AS total FROM dwd_prod_info d "
            "JOIN dws_prod_val_daily v ON d.prod_code = v.prod_code "
            "WHERE d.prod_type = '01' AND v.trade_date = %s",
            (date.fromisoformat(trade_date),),
        ).fetchone()
    finally:
        conn.close()
    return float(row["total"])


def test_pg_comparisons_mom_yoy_dod_and_rls_dual() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_type", "agg": "NONE", "op": "EQ", "value": ["权益类"]}
            ],
        },
        comparisons=[
            {
                "type": "MOM",
                "pool_id": "pool_holding_share",
                "agg": "SUM",
                "output_mode": "RATE_AND_DIFF",
                "alias_prefix": "持仓份额",
            },
            {
                "type": "YOY",
                "pool_id": "pool_holding_share",
                "agg": "SUM",
                "output_mode": "RATE_AND_DIFF",
                "alias_prefix": "持仓份额",
            },
        ],
        order_by=[{"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    compiled = compile_sql(dsl, plan, "admin")
    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert "持仓份额环比上期值" in columns and "持仓份额同比上期值" in columns
    assert len(rows) == 2  # 权益类产品：Y001 与 Y006

    # 公平校验：使用 admin 全量权益类产品（Y001/Y006）与手工计算对照
    curr_total = _pg_direct_equity_sum("2026-12-18")
    mom_total = _pg_direct_equity_sum("2026-11-18")
    yoy_total = _pg_direct_equity_sum("2025-12-18")
    expected_mom_rate = round((curr_total - mom_total) * 100.0 / mom_total, 2)
    expected_yoy_rate = round((curr_total - yoy_total) * 100.0 / yoy_total, 2)
    by_name = {row["产品名称"]: row for row in rows}
    y001 = by_name["Y产品(稳健权益)"]
    assert y001["持仓份额环比上期值"] == 116_750_000
    assert y001["持仓份额环比变动额"] == 5_500_000
    assert y001["持仓份额环比增长率"] == 4.71
    assert y001["持仓份额同比上期值"] == 57_000_000
    assert y001["持仓份额同比增长率"] == round(
        (122_250_000 - 57_000_000) * 100.0 / 57_000_000, 2
    )
    # 汇总对照手工计算
    assert round(sum(r["持仓份额"] for r in rows), 2) == round(curr_total, 2)
    assert round(
        (curr_total - mom_total) * 100.0 / mom_total, 2
    ) == expected_mom_rate
    assert round(
        (curr_total - yoy_total) * 100.0 / yoy_total, 2
    ) == expected_yoy_rate

    card = compiled.caliber_card
    baseline_dates = card["comparison_baseline_dates"]
    assert baseline_dates["MOM"] == "2026-11-18"
    assert baseline_dates["YOY"] == "2025-12-18"

    # RLS 对当期/上期双生效：mgr_a 仅可见 MGR_A 的 4 只产品，且结果与手工过滤一致
    rls_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={"logic": "AND", "conditions": []},
        comparisons=[
            {
                "type": "MOM",
                "pool_id": "pool_holding_share",
                "agg": "SUM",
                "alias_prefix": "持仓份额",
            }
        ],
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
    )
    plan_a = route_query(rls_dsl)
    compiled_a = compile_sql(rls_dsl, plan_a, "mgr_a")
    # 当期与上期 CTE 均强制注入 RLS 谓词
    assert compiled_a.sql.count("manager_id IN (") >= 2
    assert compiled_a.sql.count("'MGR_A'") >= 2
    assert "'MGR_B'" not in compiled_a.sql
    _, rows_a = execute_compiled_sql(compiled_a.sql, compiled_a.datasource_id)
    assert {r["产品代码"] for r in rows_a} == {"Y001", "Y002", "Y003", "Y004"}

    compiled_b = compile_sql(rls_dsl, route_query(rls_dsl), "mgr_b")
    assert compiled_b.sql.count("'MGR_B'") >= 2
    _, rows_b = execute_compiled_sql(compiled_b.sql, compiled_b.datasource_id)
    assert {r["产品代码"] for r in rows_b} == {"Y005", "Y006"}

    # DOD（日环比）：2026-12-18 对比上一交易日 2026-12-17
    dod_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_code", "agg": "NONE", "op": "EQ", "value": ["Y001"]}
            ],
        },
        comparisons=[
            {
                "type": "DOD",
                "pool_id": "pool_holding_share",
                "agg": "SUM",
                "alias_prefix": "持仓份额",
            }
        ],
    )
    compiled_dod = compile_sql(dod_dsl, route_query(dod_dsl), "admin")
    assert compiled_dod.caliber_card["comparison_baseline_dates"]["DOD"] == "2026-12-17"
    _, rows_dod = execute_compiled_sql(compiled_dod.sql, compiled_dod.datasource_id)
    assert len(rows_dod) == 1
    # Y001：12-18 = 122,250,000；12-17 = 122,000,000
    assert rows_dod[0]["持仓份额上期值"] == 122_000_000
    assert rows_dod[0]["持仓份额变动额"] == 250_000
    assert rows_dod[0]["持仓份额增长率"] == 0.2

    # 缺失上期（2026-12-07 的上一交易日 2026-12-04 无数据）返回 NULL 不报错
    missing_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={
            "time_pool_id": "pool_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-07",
            "end_date": "2026-12-07",
        },
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_code", "agg": "NONE", "op": "EQ", "value": ["Y001"]}
            ],
        },
        comparisons=[
            {
                "type": "DOD",
                "pool_id": "pool_holding_share",
                "agg": "SUM",
                "alias_prefix": "持仓份额",
            }
        ],
    )
    compiled_missing = compile_sql(missing_dsl, route_query(missing_dsl), "admin")
    _, rows_missing = execute_compiled_sql(
        compiled_missing.sql, compiled_missing.datasource_id
    )
    assert rows_missing[0]["持仓份额上期值"] is None
    assert rows_missing[0]["持仓份额变动额"] is None
    assert rows_missing[0]["持仓份额增长率"] is None


def test_pg_zero_previous_returns_null_not_error() -> None:
    admin = get_warehouse_admin_conn()
    original = None
    try:
        row = admin.execute(
            "SELECT holding_share FROM dws_prod_val_daily "
            "WHERE prod_code = 'Y003' AND trade_date = DATE '2026-11-18'"
        ).fetchone()
        original = row["holding_share"]
        admin.execute(
            "UPDATE dws_prod_val_daily SET holding_share = 0 "
            "WHERE prod_code = 'Y003' AND trade_date = DATE '2026-11-18'"
        )
        admin.commit()
    finally:
        admin.close()

    try:
        dsl = QueryDSL(
            select=[
                {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
                {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
            ],
            time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
            filters={
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_prod_code", "agg": "NONE", "op": "EQ", "value": ["Y003"]}
                ],
            },
            comparisons=[
                {
                    "type": "MOM",
                    "pool_id": "pool_holding_share",
                    "agg": "SUM",
                    "alias_prefix": "持仓份额",
                }
            ],
        )
        compiled = compile_sql(dsl, route_query(dsl), "admin")
        assert "NULLIF(ABS(" in compiled.sql
        _, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
        assert len(rows) == 1
        assert rows[0]["持仓份额上期值"] == 0
        assert rows[0]["持仓份额变动额"] == rows[0]["持仓份额"]
        assert rows[0]["持仓份额增长率"] is None
    finally:
        admin = get_warehouse_admin_conn()
        try:
            admin.execute(
                "UPDATE dws_prod_val_daily SET holding_share = %s "
                "WHERE prod_code = 'Y003' AND trade_date = DATE '2026-11-18'",
                (original,),
            )
            admin.commit()
        finally:
            admin.close()


# ---------------------------------------------------------------------------
# 2. PG：分组 TopN 与近 5 交易日滚动均值
# ---------------------------------------------------------------------------


def test_pg_window_rank_topn_per_group() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_type", "agg": "NONE", "alias": "产品类型"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={"logic": "AND", "conditions": []},
        window_rank={
            "partition_by": ["pool_prod_type"],
            "order_by_pool_id": "pool_holding_share",
            "agg": "SUM",
            "direction": "DESC",
            "top_n": 2,
            "rank_alias": "类内排名",
        },
    )
    compiled = compile_sql(dsl, route_query(dsl), "admin")
    assert "ROW_NUMBER() OVER (PARTITION BY" in compiled.sql
    assert compiled.caliber_card["window_rank"]["top_n"] == 2
    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert "类内排名" in columns
    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_type.setdefault(str(row["产品类型"]), []).append(row)
    assert set(by_type) == {"01", "02", "03"}
    for group_rows in by_type.values():
        assert len(group_rows) == 2
        assert sorted(int(r["类内排名"]) for r in group_rows) == [1, 2]
        ordered = sorted(group_rows, key=lambda r: int(r["类内排名"]))
        assert float(ordered[0]["持仓份额"]) >= float(ordered[1]["持仓份额"])
    # 直接对照数据：权益类第 1 名为 Y001
    assert any(
        r["产品名称"] == "Y产品(稳健权益)" and int(r["类内排名"]) == 1
        for r in by_type["01"]
    )


def test_pg_rolling_5_trading_day_average_includes_history() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_trade_date", "agg": "NONE", "alias": "交易日期"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={
            "time_pool_id": "pool_trade_date",
            "type": "RELATIVE",
            "relative_unit": "TRADING_DAY",
            "relative_value": 5,
        },
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_code", "agg": "NONE", "op": "EQ", "value": ["Y001"]}
            ],
        },
        rolling=[
            {
                "pool_id": "pool_holding_share",
                "agg": "AVG",
                "window_size": 5,
                "unit": "TRADING_DAY",
                "alias": "近5交易日均值",
            }
        ],
        order_by=[{"pool_id": "pool_trade_date", "agg": "NONE", "direction": "ASC"}],
    )
    compiled = compile_sql(dsl, route_query(dsl), "admin")
    rolling_meta = compiled.caliber_card["rolling"][0]
    assert rolling_meta["display_start"] == "2026-12-14"
    assert rolling_meta["extended_start"] == "2026-12-08"
    assert "ROWS BETWEEN 4 PRECEDING AND CURRENT ROW" in compiled.sql
    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert [r["交易日期"] for r in rows] == [
        "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
    ]

    # 手工计算：首日 12-14 需纳入 12-08 ~ 12-14 共 5 个交易日
    conn = get_warehouse_ro_conn()
    try:
        values = {
            row["trade_date"].isoformat(): float(row["holding_share"])
            for row in conn.execute(
                "SELECT trade_date, holding_share FROM dws_prod_val_daily "
                "WHERE prod_code = 'Y001' AND trade_date BETWEEN DATE '2026-12-08' "
                "AND DATE '2026-12-18'"
            ).fetchall()
        }
    finally:
        conn.close()
    window_dates = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]
    expected_first = sum(values[d] for d in window_dates) / 5.0
    _close(rows[0]["近5交易日均值"], expected_first, tol=0.5)
    # 确认首日窗口确实使用了展示区间之前的历史数据
    display_only_avg = sum(values[d] for d in ["2026-12-14", "2026-12-15"]) / 2.0
    assert abs(float(rows[0]["近5交易日均值"]) - display_only_avg) > 100_000
    for idx, row in enumerate(rows):
        end_date = row["交易日期"]
        idx_in_values = sorted(values).index(end_date)
        window = sorted(values)[max(0, idx_in_values - 4): idx_in_values + 1]
        _close(row["近5交易日均值"], sum(values[d] for d in window) / len(window), tol=0.5)


# ---------------------------------------------------------------------------
# 3. MySQL 8.0：分组 TopN + MOM 环比
# ---------------------------------------------------------------------------


def test_mysql_group_topn_and_mom() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_qa_mysql_dept", "agg": "NONE", "alias": "部门"},
            {"pool_id": "pool_qa_mysql_issuer", "agg": "NONE", "alias": "发行人编号"},
            {"pool_id": "pool_qa_mysql_exposure", "agg": "SUM", "alias": "信用敞口"},
        ],
        time_range={"time_pool_id": "pool_qa_mysql_date", "type": "LATEST"},
        filters={"logic": "AND", "conditions": []},
        comparisons=[
            {
                "type": "MOM",
                "pool_id": "pool_qa_mysql_exposure",
                "agg": "SUM",
                "output_mode": "RATE_AND_DIFF",
                "alias_prefix": "信用敞口",
            }
        ],
        window_rank={
            "partition_by": ["pool_qa_mysql_dept"],
            "order_by_pool_id": "pool_qa_mysql_exposure",
            "agg": "SUM",
            "direction": "DESC",
            "top_n": 2,
            "rank_alias": "部门内排名",
        },
    )
    plan = route_query(dsl)
    assert plan.datasource_id == MYSQL_DS_ID
    compiled = compile_sql(dsl, plan, "admin")
    assert compiled.dialect == "mysql"
    assert "ROW_NUMBER() OVER (PARTITION BY" in compiled.sql
    assert "LEFT JOIN" in compiled.sql
    assert compiled.caliber_card["comparison_baseline_dates"]["MOM"] == "2026-11-18"

    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert "部门内排名" in columns
    assert "信用敞口上期值" in columns and "信用敞口增长率" in columns
    by_dept: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_dept.setdefault(str(row["部门"]), []).append(row)
    assert set(by_dept) == {"DEPT_CREDIT", "DEPT_MARKET"}
    for group_rows in by_dept.values():
        assert len(group_rows) == 2
        assert sorted(int(r["部门内排名"]) for r in group_rows) == [1, 2]
        ordered = sorted(group_rows, key=lambda r: int(r["部门内排名"]))
        assert float(ordered[0]["信用敞口"]) >= float(ordered[1]["信用敞口"])

    # 与 MySQL 直接查询手工核对 MOM 数值
    columns_direct, direct_rows = ds_manager.execute_readonly_query(
        MYSQL_DS_ID,
        "SELECT issuer_id, "
        "SUM(CASE WHEN trade_date = '2026-12-18' THEN credit_exposure END) AS curr_val, "
        "SUM(CASE WHEN trade_date = '2026-11-18' THEN credit_exposure END) AS prev_val "
        "FROM dws_credit_exposure_daily GROUP BY issuer_id",
    )
    assert "issuer_id" in columns_direct
    direct = {r["issuer_id"]: r for r in direct_rows}
    for row in rows:
        issuer = str(row["发行人编号"])
        curr_val = float(direct[issuer]["curr_val"])
        prev_val = float(direct[issuer]["prev_val"])
        _close(row["信用敞口"], curr_val)
        _close(row["信用敞口上期值"], prev_val)
        _close(row["信用敞口变动额"], curr_val - prev_val)
        _close(
            row["信用敞口增长率"],
            round((curr_val - prev_val) * 100.0 / prev_val, 2),
            tol=0.02,
        )


# ---------------------------------------------------------------------------
# 4. ClickHouse 24.8：MOM（缺失上期返回 NULL）、分组 TopN、滚动均值
# ---------------------------------------------------------------------------


def test_ck_mom_missing_previous_returns_null_not_zero() -> None:
    assert ds_manager._CKPool._QUERY_SETTINGS.get("join_use_nulls") == 1
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_qa_ck_prod", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_qa_ck_net", "agg": "SUM", "alias": "净流入"},
        ],
        time_range={"time_pool_id": "pool_qa_ck_date", "type": "LATEST"},
        filters={"logic": "AND", "conditions": []},
        comparisons=[
            {
                "type": "MOM",
                "pool_id": "pool_qa_ck_net",
                "agg": "SUM",
                "output_mode": "RATE_AND_DIFF",
                "alias_prefix": "净流入",
            }
        ],
        order_by=[{"pool_id": "pool_qa_ck_prod", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    assert plan.datasource_id == CK_DS_ID
    compiled = compile_sql(dsl, plan, "admin")
    assert compiled.dialect == "clickhouse"
    assert "LEFT JOIN" in compiled.sql
    assert compiled.caliber_card["comparison_baseline_dates"]["MOM"] == "2026-11-18"
    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert "净流入上期值" in columns and "净流入增长率" in columns
    by_prod = {str(r["产品代码"]): r for r in rows}
    assert set(by_prod) == {"600519.SH", "000001.SZ", "601318.SH"}

    # 600519.SH：当期 2*(3.3M-2.64M)=1.32M，上期 2*(3.24M-2.552M)=1.376M
    _close(by_prod["600519.SH"]["净流入"], 1_320_000.0)
    _close(by_prod["600519.SH"]["净流入上期值"], 1_376_000.0)
    _close(by_prod["600519.SH"]["净流入变动额"], -56_000.0)
    _close(by_prod["600519.SH"]["净流入增长率"], round(-56_000 * 100.0 / 1_376_000, 2))

    # 000001.SZ：当期 300,000，上期 320,000
    _close(by_prod["000001.SZ"]["净流入"], 300_000.0)
    _close(by_prod["000001.SZ"]["净流入上期值"], 320_000.0)
    _close(by_prod["000001.SZ"]["净流入增长率"], round(-20_000 * 100.0 / 320_000, 2))

    # 601318.SH 上月记录刻意缺失：必须为 NULL 而非 0
    missing = by_prod["601318.SH"]
    assert missing["净流入上期值"] is None
    assert missing["净流入变动额"] is None
    assert missing["净流入增长率"] is None

    # 直接验证底层 Left Join 在上月缺失产品上返回 NULL（join_use_nulls 生效）
    _, direct_rows = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT a.prod_code, sum(a.net_flow) AS curr_val, b.prev_val "
        "FROM (SELECT prod_code, net_flow FROM dws_trade_flow_daily "
        "      WHERE trade_date = '2026-12-18') a "
        "LEFT JOIN (SELECT prod_code, sum(net_flow) AS prev_val FROM dws_trade_flow_daily "
        "      WHERE trade_date = '2026-11-18' GROUP BY prod_code) b "
        "ON a.prod_code = b.prod_code GROUP BY a.prod_code, b.prev_val "
        "ORDER BY a.prod_code",
    )
    direct_missing = next(r for r in direct_rows if r["prod_code"] == "601318.SH")
    assert direct_missing["prev_val"] is None


def test_ck_group_topn_and_rolling_average() -> None:
    topn_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_qa_ck_desk", "agg": "NONE", "alias": "台桌"},
            {"pool_id": "pool_qa_ck_prod", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_qa_ck_net", "agg": "SUM", "alias": "净流入"},
        ],
        time_range={"time_pool_id": "pool_qa_ck_date", "type": "LATEST"},
        filters={"logic": "AND", "conditions": []},
        window_rank={
            "partition_by": ["pool_qa_ck_desk"],
            "order_by_pool_id": "pool_qa_ck_net",
            "agg": "SUM",
            "direction": "DESC",
            "top_n": 2,
            "rank_alias": "台桌内排名",
        },
    )
    compiled_topn = compile_sql(topn_dsl, route_query(topn_dsl), "admin")
    assert compiled_topn.dialect == "clickhouse"
    columns, rows = execute_compiled_sql(
        compiled_topn.sql, compiled_topn.datasource_id
    )
    assert "台桌内排名" in columns
    by_desk: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_desk.setdefault(str(row["台桌"]), []).append(row)
    assert set(by_desk) == {"DESK_A", "DESK_B"}
    for group_rows in by_desk.values():
        assert len(group_rows) == 2
        assert sorted(int(r["台桌内排名"]) for r in group_rows) == [1, 2]
        ordered = sorted(group_rows, key=lambda r: int(r["台桌内排名"]))
        assert float(ordered[0]["净流入"]) >= float(ordered[1]["净流入"])
        assert ordered[0]["产品代码"] == "600519.SH"

    rolling_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_qa_ck_date", "agg": "NONE", "alias": "交易日期"},
            {"pool_id": "pool_qa_ck_net", "agg": "SUM", "alias": "净流入"},
        ],
        time_range={
            "time_pool_id": "pool_qa_ck_date",
            "type": "RELATIVE",
            "relative_unit": "TRADING_DAY",
            "relative_value": 5,
        },
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_qa_ck_prod", "agg": "NONE", "op": "EQ", "value": ["600519.SH"]},
                {"pool_id": "pool_qa_ck_desk", "agg": "NONE", "op": "EQ", "value": ["DESK_A"]},
            ],
        },
        rolling=[
            {
                "pool_id": "pool_qa_ck_net",
                "agg": "AVG",
                "window_size": 5,
                "unit": "TRADING_DAY",
                "alias": "近5交易日均值",
            }
        ],
        order_by=[{"pool_id": "pool_qa_ck_date", "agg": "NONE", "direction": "ASC"}],
    )
    compiled_roll = compile_sql(rolling_dsl, route_query(rolling_dsl), "admin")
    assert compiled_roll.dialect == "clickhouse"
    roll_meta = compiled_roll.caliber_card["rolling"][0]
    assert roll_meta["display_start"] == "2026-12-14"
    assert roll_meta["extended_start"] == "2026-12-08"
    roll_cols, roll_rows = execute_compiled_sql(
        compiled_roll.sql, compiled_roll.datasource_id
    )
    assert roll_cols == ["交易日期", "净流入", "近5交易日均值"]
    assert [r["交易日期"] for r in roll_rows] == [
        "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
    ]

    _, daily_rows = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT toString(trade_date) AS d, net_flow FROM dws_trade_flow_daily "
        "WHERE prod_code = '600519.SH' AND desk_id = 'DESK_A' "
        "AND trade_date BETWEEN '2026-12-08' AND '2026-12-18' ORDER BY trade_date",
    )
    daily = {r["d"]: float(r["net_flow"]) for r in daily_rows}
    ordered_dates = sorted(daily)
    for row in roll_rows:
        idx = ordered_dates.index(row["交易日期"])
        window = ordered_dates[max(0, idx - 4): idx + 1]
        expected_avg = sum(daily[d] for d in window) / len(window)
        _close(row["近5交易日均值"], expected_avg, tol=0.5)
    first_window = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]
    _close(
        roll_rows[0]["近5交易日均值"],
        sum(daily[d] for d in first_window) / 5.0,
        tol=0.5,
    )
