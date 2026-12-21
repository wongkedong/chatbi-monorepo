"""Phase 2.5 Task 2 验收测试：ClickHouse 驱动、Dry-Run 与方言编译适配。

覆盖（DoD，真实在 clickhouse-trade 上执行校验）：
1. 动态注册 ds_ck_trade 数据源并调用 test_connection 返回成功，
   结果安全清洗（NaN/Inf → None、Decimal → float、date/UUID → str）生效；
2. 对 dwd_trade_execution 执行 Dry-Run 正确提取全部物理列名，
   非法 SQL 返回明确语法错误；
3. 真实在 CK 上执行通过：单表 0-JOIN、跨表 JOIN（N:M 防膨胀 agg CTE）、
   衍生公式（分母为 0 返回 None 不崩溃）、半可加时点保护、
   RLS desk_id 隔离（含 1=0 Fail-Closed）；
4. 同时引用 PG 对象与 CK 对象的查询被 CrossDatasourceJoinError 精准拦截。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.models.dsl import QueryDSL
from app.security.crypto import decrypt_secret
from app.services import meta_service
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_compiler import compile_sql
from app.services.sql_router import (
    CrossDatasourceJoinError,
    JoinStep,
    RoutePlan,
    route_query,
)

CK_DS_ID = "ds_ck_trade"
CK_DS_NAME = "ClickHouse 高频交易流水模拟库"
CK_DOMAIN_ID = "dom_trade_ck"
RLS_CK_DESK = "rls_ck_desk"

EXPECTED_EXEC_COLUMNS = [
    "exec_id",
    "prod_code",
    "trade_date",
    "side",
    "trade_amount",
    "fee_amount",
    "desk_id",
    "trader_name",
    "trader_phone",
]


def _close(actual: Any, expected: Any, tol: float = 0.01) -> None:
    assert abs(float(actual) - float(expected)) <= tol, (
        f"数值不相等: {actual} vs {expected}"
    )


def _insert_ck_trade_metadata(conn: psycopg.Connection, settings: Any) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meta_domain "
            "(domain_id, domain_name, entity_name, description, prompt_hints, status) "
            "VALUES (%s, '高频交易流水域', '交易台桌', "
            "'ClickHouse 高频交易流水模拟库：逐笔成交与每日资金流', "
            "'成交金额、手续费、资金流入流出与台桌', 'ACTIVE')",
            (CK_DOMAIN_ID,),
        )

        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    "obj_ck_execution",
                    "CK 逐笔成交明细",
                    "高频交易逐笔成交明细（含交易员手机号敏感列），粒度：逐笔成交",
                    "dwd_trade_execution",
                    "SELECT * FROM dwd_trade_execution",
                    "EXEC",
                    10,
                    date(2026, 12, 18),
                    RLS_CK_DESK,
                    "ACTIVE",
                    CK_DOMAIN_ID,
                    CK_DS_ID,
                ),
                (
                    "obj_ck_flow",
                    "CK 每日资金流汇总",
                    "交易台桌每日资金流入流出汇总，粒度：台桌×产品×交易日",
                    "dws_trade_flow_daily",
                    "SELECT * FROM dws_trade_flow_daily",
                    "DESK_PROD_DATE",
                    20,
                    date(2026, 12, 18),
                    RLS_CK_DESK,
                    "ACTIVE",
                    CK_DOMAIN_ID,
                    CK_DS_ID,
                ),
            ],
        )

        pools: list[tuple[Any, ...]] = [
            (
                "pool_ck_prod_code", "产品代码", "交易产品代码", "STRING", None,
                "HARD", False, ["产品代码", "标的"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_desk", "台桌", "交易台桌编号", "STRING", None,
                "SOFT", False, ["台桌", "交易台"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_trade_date", "成交日期", "成交/资金流交易日", "DATE", None,
                "SOFT", True, ["交易日", "成交日期"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_side", "买卖方向", "成交方向（BUY/SELL）", "STRING", None,
                "SOFT", False, ["方向", "买卖"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_trader_name", "交易员", "交易员姓名（敏感列）", "STRING", None,
                "SOFT", False, ["交易员"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_trade_amount", "成交金额", "逐笔成交金额（元）", "NUMBER", "元",
                "HARD", False, ["成交金额", "成交额"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_fee_amount", "手续费", "逐笔成交手续费（元）", "NUMBER", "元",
                "SOFT", False, ["手续费", "费用"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_inflow", "资金流入", "台桌每日资金流入（元）", "NUMBER", "元",
                "SOFT", False, ["流入", "资金流入"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_outflow", "资金流出", "台桌每日资金流出（元）", "NUMBER", "元",
                "SOFT", False, ["流出", "资金流出"], CK_DOMAIN_ID, "BASE", None, [], "ADDITIVE",
            ),
            (
                "pool_ck_net_flow", "期末净头寸", "台桌每日净头寸（半可加时点指标）",
                "NUMBER", "元",
                "SOFT", False, ["净头寸", "净流入"], CK_DOMAIN_ID, "BASE", None, [],
                "SEMI_ADDITIVE_LAST",
            ),
            (
                "pool_ck_flow_ratio", "流入覆盖倍数",
                "净头寸 / 资金流入（含 NULLIF 防除零）", "NUMBER", "倍",
                "SOFT", False, ["覆盖倍数"], CK_DOMAIN_ID, "FORMULA",
                "ROUND(SUM(${pool_ck_net_flow}) / NULLIF(SUM(${pool_ck_inflow}), 0), 4)",
                ["pool_ck_net_flow", "pool_ck_inflow"],
                "NON_ADDITIVE",
            ),
            (
                "pool_ck_bare_ratio", "裸流入倍数",
                "净头寸 / 资金流入（无 NULLIF，CK 分母 0 产生 Inf/NaN 依赖出口清洗）",
                "NUMBER", "倍",
                "SOFT", False, ["裸倍数"], CK_DOMAIN_ID, "FORMULA",
                "ROUND(SUM(${pool_ck_net_flow}) / SUM(${pool_ck_inflow}), 4)",
                ["pool_ck_net_flow", "pool_ck_inflow"],
                "NON_ADDITIVE",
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

        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            [
                ("pool_ck_prod_code", "obj_ck_execution", "prod_code", True),
                ("pool_ck_prod_code", "obj_ck_flow", "prod_code", False),
                ("pool_ck_desk", "obj_ck_execution", "desk_id", True),
                ("pool_ck_desk", "obj_ck_flow", "desk_id", False),
                ("pool_ck_trade_date", "obj_ck_execution", "trade_date", True),
                ("pool_ck_trade_date", "obj_ck_flow", "trade_date", False),
                ("pool_ck_side", "obj_ck_execution", "side", True),
                ("pool_ck_trader_name", "obj_ck_execution", "trader_name", True),
                ("pool_ck_trade_amount", "obj_ck_execution", "trade_amount", True),
                ("pool_ck_fee_amount", "obj_ck_execution", "fee_amount", True),
                ("pool_ck_inflow", "obj_ck_flow", "inflow_amount", True),
                ("pool_ck_outflow", "obj_ck_flow", "outflow_amount", True),
                ("pool_ck_net_flow", "obj_ck_flow", "net_flow", True),
            ],
        )
        cur.execute(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                "obj_ck_flow",
                "obj_ck_execution",
                "N:M",
                Jsonb([
                    {"left_field": "prod_code", "right_field": "prod_code"},
                    {"left_field": "trade_date", "right_field": "trade_date"},
                    {"left_field": "desk_id", "right_field": "desk_id"},
                ]),
                "资金流汇总与逐笔成交按台桌/产品/交易日关联（N:M，需先聚合防膨胀）",
            ),
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def ck_trade_metadata() -> Any:
    """模块级：重置基线并动态注册 ClickHouse 交易流水数据源/元数据，测试后恢复基线。"""
    settings = get_settings()
    init_all()
    ds_manager.close_all_pools()
    meta_service.create_datasource(
        {
            "ds_id": CK_DS_ID,
            "ds_name": CK_DS_NAME,
            "dialect": "clickhouse",
            "host": settings.CLICKHOUSE_TRADE_HOST,
            "port": settings.CLICKHOUSE_TRADE_HTTP_PORT,
            "database_name": settings.CLICKHOUSE_TRADE_DB,
            "username": settings.CLICKHOUSE_TRADE_RO_USER,
            "password": settings.CLICKHOUSE_TRADE_RO_PASSWORD,
            "extra_params_json": {},
            "is_default": False,
            "status": "ACTIVE",
        }
    )
    meta_service.create_rls_rule(
        {
            "policy_key": RLS_CK_DESK,
            "policy_name": "交易台桌数据权限隔离",
            "rule_name": "交易台桌数据权限隔离",
            "filter_expr": "desk_id IN (:allowed_values)",
            "description": "按当前用户可访问的交易台桌过滤 desk_id",
            "value_type": "STRING",
            "allow_bypass_roles": ["ADMIN"],
            "user_attr_key": "allowed_desk_ids",
            "status": "ACTIVE",
            "is_active": True,
        }
    )
    conn = get_meta_conn()
    try:
        _insert_ck_trade_metadata(conn, settings)
    finally:
        conn.close()
    yield
    ds_manager.close_all_pools()
    init_all()


# ---------------------------------------------------------------------------
# 1. 动态注册 + test_connection + 结果安全清洗 + 只读强制
# ---------------------------------------------------------------------------


def test_ck_datasource_registration_and_test_connection() -> None:
    settings = get_settings()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_datasource WHERE ds_id = %s", (CK_DS_ID,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["dialect"] == "clickhouse"
    assert row["host"] == settings.CLICKHOUSE_TRADE_HOST
    assert int(row["port"]) == int(settings.CLICKHOUSE_TRADE_HTTP_PORT) == 8123
    assert row["database_name"] == "trade_ck"
    assert row["username"] == "ck_ro"
    assert row["encrypted_password"] != settings.CLICKHOUSE_TRADE_RO_PASSWORD
    assert decrypt_secret(row["encrypted_password"]) == settings.CLICKHOUSE_TRADE_RO_PASSWORD

    cfg = ds_manager.load_datasource_config(CK_DS_ID)
    assert cfg.dialect == "clickhouse"
    assert cfg.password == settings.CLICKHOUSE_TRADE_RO_PASSWORD

    result = ds_manager.test_connection(cfg)
    assert result["success"] is True
    assert result.success is True
    assert result["ok"] is True
    assert result["error"] is None
    assert result["dialect"] == "clickhouse"
    assert result["latency_ms"] >= 0

    plain_result = ds_manager.test_connection(
        {
            "ds_id": CK_DS_ID,
            "dialect": "clickhouse",
            "host": settings.CLICKHOUSE_TRADE_HOST,
            "port": settings.CLICKHOUSE_TRADE_HTTP_PORT,
            "database_name": settings.CLICKHOUSE_TRADE_DB,
            "username": settings.CLICKHOUSE_TRADE_RO_USER,
            "password": settings.CLICKHOUSE_TRADE_RO_PASSWORD,
        }
    )
    assert plain_result["success"] is True

    bad_result = ds_manager.test_connection(
        {
            "ds_id": CK_DS_ID,
            "dialect": "clickhouse",
            "host": settings.CLICKHOUSE_TRADE_HOST,
            "port": settings.CLICKHOUSE_TRADE_HTTP_PORT,
            "database_name": settings.CLICKHOUSE_TRADE_DB,
            "username": settings.CLICKHOUSE_TRADE_RO_USER,
            "password": "definitely-wrong-password",
        }
    )
    assert bad_result["success"] is False
    assert bool(bad_result) is False
    assert bad_result["error"]

    columns, rows = ds_manager.execute_readonly_query(CK_DS_ID, "SELECT 1 AS ok")
    assert columns == ["ok"]
    assert rows == [{"ok": 1}]
    assert CK_DS_ID in ds_manager.get_cached_ds_ids()


def test_ck_result_safety_cleaning() -> None:
    columns, rows = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT 0/0 AS nan_val, 1/0 AS inf_val, -1/0 AS neg_inf_val, "
        "toDate('2026-12-18') AS biz_date, "
        "toUUID('61f04040-2e64-11e3-b974-000000000000') AS uid, "
        "toDecimal64('12.30', 2) AS dec_val",
    )
    assert columns == [
        "nan_val", "inf_val", "neg_inf_val", "biz_date", "uid", "dec_val",
    ]
    row = rows[0]
    assert row["nan_val"] is None
    assert row["inf_val"] is None
    assert row["neg_inf_val"] is None
    assert row["biz_date"] == "2026-12-18"
    assert row["uid"] == "61f04040-2e64-11e3-b974-000000000000"
    assert isinstance(row["dec_val"], float)
    assert row["dec_val"] == 12.3


def test_ck_readonly_enforcement() -> None:
    (count_before,) = ds_manager.execute_readonly_query(
        CK_DS_ID, "SELECT count() AS cnt FROM dwd_trade_execution"
    )[1][0].values()

    with pytest.raises(Exception):
        ds_manager.execute_readonly_query(
            CK_DS_ID,
            "INSERT INTO trade_ck.dwd_trade_execution "
            "(exec_id, prod_code, trade_date, side, trade_amount, fee_amount, desk_id, "
            "trader_name, trader_phone) VALUES "
            "('EX_HACK', 'X', '2026-12-18', 'BUY', 1.0, 0.0, 'DESK_A', 'test', '13800000000')",
        )

    with pytest.raises(Exception):
        ds_manager.execute_readonly_query(
            CK_DS_ID, "DROP TABLE trade_ck.dwd_trade_execution"
        )

    (count_after,) = ds_manager.execute_readonly_query(
        CK_DS_ID, "SELECT count() AS cnt FROM dwd_trade_execution"
    )[1][0].values()
    assert count_after == count_before


# ---------------------------------------------------------------------------
# 2. Dry-Run 列名提取与非法 SQL 拦截
# ---------------------------------------------------------------------------


def test_ck_dry_run_extracts_columns_and_rejects_invalid_sql() -> None:
    dry = meta_service.dry_run_sql("SELECT * FROM dwd_trade_execution", CK_DS_ID)
    assert dry["valid"] is True, dry["error"]
    assert dry["columns"] == EXPECTED_EXEC_COLUMNS

    dry_agg = meta_service.dry_run_sql(
        "SELECT prod_code, sum(trade_amount) AS amt FROM dwd_trade_execution "
        "GROUP BY prod_code",
        CK_DS_ID,
    )
    assert dry_agg["valid"] is True, dry_agg["error"]
    assert dry_agg["columns"] == ["prod_code", "amt"]

    dry_flow = meta_service.dry_run_sql("SELECT * FROM dws_trade_flow_daily", CK_DS_ID)
    assert dry_flow["valid"] is True, dry_flow["error"]
    assert dry_flow["columns"] == [
        "prod_code", "trade_date", "inflow_amount", "outflow_amount", "net_flow", "desk_id",
    ]

    bad_syntax = meta_service.dry_run_sql("SELECTT * FROM dwd_trade_execution", CK_DS_ID)
    assert bad_syntax["valid"] is False
    assert bad_syntax["error"]
    assert bad_syntax["columns"] == []

    bad_table = meta_service.dry_run_sql("SELECT * FROM no_such_table_xyz", CK_DS_ID)
    assert bad_table["valid"] is False
    assert bad_table["error"]

    # 默认 PG 数据源 Dry-Run 不受影响（向后零退化）
    dry_pg = meta_service.dry_run_sql("SELECT * FROM dwd_prod_info")
    assert dry_pg["valid"] is True
    assert "prod_code" in dry_pg["columns"]


# ---------------------------------------------------------------------------
# 3. 真实 CK 执行：0-JOIN / JOIN + 防膨胀 / 衍生公式 / 半可加 / RLS
# ---------------------------------------------------------------------------


def test_ck_single_table_zero_join_real_execution() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_ck_desk", "agg": "NONE", "alias": "台桌"},
            {"pool_id": "pool_ck_trade_amount", "agg": "SUM", "alias": "成交金额"},
        ],
        time_range={
            "time_pool_id": "pool_ck_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-14",
            "end_date": "2026-12-18",
        },
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_ck_prod_code",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": ["600519.SH"],
                }
            ],
        },
        order_by=[{"pool_id": "pool_ck_desk", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    plan = route_query(dsl)
    assert plan.datasource_id == CK_DS_ID
    assert plan.dialect == "clickhouse"
    assert plan.datasource_name == CK_DS_NAME
    assert plan.objects == ["obj_ck_execution"]
    assert not plan.joins

    compiled = compile_sql(dsl, plan, "admin")
    assert compiled.dialect == "clickhouse"
    assert compiled.datasource_id == CK_DS_ID
    assert compiled.caliber_card["dialect"] == "clickhouse"
    assert compiled.caliber_card["datasource_id"] == CK_DS_ID

    sql = compiled.sql
    assert "cte_obj_ck_execution" in sql
    assert '"台桌"' in sql and '"成交金额"' in sql
    assert "'600519.SH'" in sql
    assert "'2026-12-14'" in sql and "'2026-12-18'" in sql

    columns, rows = execute_compiled_sql(sql, compiled.datasource_id)
    assert columns == ["台桌", "成交金额"]
    expected = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT desk_id, sum(trade_amount) AS amt FROM dwd_trade_execution "
        "WHERE prod_code = '600519.SH' AND trade_date BETWEEN '2026-12-14' AND '2026-12-18' "
        "GROUP BY desk_id ORDER BY desk_id",
    )[1]
    assert [r["台桌"] for r in rows] == [r["desk_id"] for r in expected]
    for got, exp in zip(rows, expected):
        _close(got["成交金额"], exp["amt"])


def test_ck_join_preagg_and_formula_zero_denominator() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_ck_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_ck_trade_amount", "agg": "SUM", "alias": "成交金额"},
            {"pool_id": "pool_ck_inflow", "agg": "SUM", "alias": "资金流入"},
            {"pool_id": "pool_ck_flow_ratio", "agg": "NONE", "alias": "流入覆盖倍数"},
            {"pool_id": "pool_ck_bare_ratio", "agg": "NONE", "alias": "裸流入倍数"},
        ],
        time_range={
            "time_pool_id": "pool_ck_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-16",
            "end_date": "2026-12-16",
        },
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_ck_desk", "agg": "NONE", "op": "EQ", "value": ["DESK_B"]}
            ],
        },
        order_by=[{"pool_id": "pool_ck_prod_code", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    plan = route_query(dsl)
    assert set(plan.objects) == {"obj_ck_execution", "obj_ck_flow"}
    assert plan.requires_pre_agg is True

    compiled = compile_sql(dsl, plan, "admin")
    assert compiled.dialect == "clickhouse"
    sql = compiled.sql
    # 多层 CTE：常规 CTE + N:M 防膨胀 agg CTE
    assert "cte_obj_ck_execution" in sql and "cte_obj_ck_flow" in sql
    assert "agg_cte_obj_ck_execution" in sql and "agg_cte_obj_ck_flow" in sql
    assert "NULLIF" in sql.upper()

    columns, rows = execute_compiled_sql(sql, compiled.datasource_id)
    assert columns == ["产品代码", "成交金额", "资金流入", "流入覆盖倍数", "裸流入倍数"]
    by_prod = {r["产品代码"]: r for r in rows}
    assert set(by_prod) == {"600519.SH", "000001.SZ", "601318.SH"}

    # 边界记录：2026-12-16 / 000001.SZ / DESK_B 的 inflow_amount = 0 → 分母为 0
    boundary = by_prod["000001.SZ"]
    assert float(boundary["资金流入"]) == 0.0
    assert boundary["流入覆盖倍数"] is None, "NULLIF 防除零应返回 NULL"
    assert boundary["裸流入倍数"] is None, "CK -Inf 应被出口清洗为 None 而非崩溃"

    # 交叉核对逐笔成交金额（真实 CK 直接查询对照）
    expected = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT prod_code, sum(trade_amount) AS amt FROM dwd_trade_execution "
        "WHERE desk_id = 'DESK_B' AND trade_date = '2026-12-16' GROUP BY prod_code",
    )[1]
    assert len(expected) == 3
    for row in expected:
        _close(by_prod[row["prod_code"]]["成交金额"], row["amt"])

    # 非边界产品：NULLIF 公式正常返回数值
    for prod in ("600519.SH", "601318.SH"):
        assert by_prod[prod]["流入覆盖倍数"] is not None


def test_ck_semi_additive_last_protection() -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_ck_desk", "agg": "NONE", "alias": "台桌"},
            {"pool_id": "pool_ck_net_flow", "agg": "SUM", "alias": "期末净头寸"},
        ],
        time_range={
            "time_pool_id": "pool_ck_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-09",
            "end_date": "2026-12-18",
        },
        filters={"logic": "AND", "conditions": []},
        order_by=[{"pool_id": "pool_ck_desk", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    plan = route_query(dsl)
    assert plan.objects == ["obj_ck_flow"]

    compiled = compile_sql(dsl, plan, "admin")
    sql = compiled.sql
    # 半可加时点保护：自动注入期末时点过滤
    assert "\"trade_date\" = '2026-12-18'" in sql

    columns, rows = execute_compiled_sql(sql, compiled.datasource_id)
    assert columns == ["台桌", "期末净头寸"]
    expected = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT desk_id, sum(net_flow) AS nf FROM dws_trade_flow_daily "
        "WHERE trade_date = '2026-12-18' GROUP BY desk_id ORDER BY desk_id",
    )[1]
    assert [r["台桌"] for r in rows] == [r["desk_id"] for r in expected]
    for got, exp in zip(rows, expected):
        _close(got["期末净头寸"], exp["nf"])

    # 全区间未收敛口径与期末时点口径明显不同，证明时点过滤真实生效
    (full_range,) = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT sum(net_flow) AS nf FROM dws_trade_flow_daily "
        "WHERE trade_date BETWEEN '2026-12-09' AND '2026-12-18'",
    )[1][0].values()
    last_day_total = sum(float(r["nf"]) for r in expected)
    assert abs(float(full_range) - last_day_total) > 1.0


def _desk_sum_dsl() -> QueryDSL:
    return QueryDSL(
        select=[
            {"pool_id": "pool_ck_desk", "agg": "NONE", "alias": "台桌"},
            {"pool_id": "pool_ck_trade_amount", "agg": "SUM", "alias": "成交金额"},
        ],
        filters={"logic": "AND", "conditions": []},
        order_by=[{"pool_id": "pool_ck_desk", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )


def test_ck_rls_desk_isolation_and_fail_closed() -> None:
    # admin 命中 allow_bypass_roles → 放行全部台桌
    dsl_admin = _desk_sum_dsl()
    compiled_admin = compile_sql(dsl_admin, route_query(dsl_admin), "admin")
    columns, rows = execute_compiled_sql(
        compiled_admin.sql, compiled_admin.datasource_id
    )
    assert columns == ["台桌", "成交金额"]
    assert {r["台桌"] for r in rows} == {"DESK_A", "DESK_B"}

    # mgr_a（allowed_desk_ids=[DESK_A]）→ 仅可见 DESK_A
    dsl_a = _desk_sum_dsl()
    compiled_a = compile_sql(dsl_a, route_query(dsl_a), "mgr_a")
    assert "'DESK_A'" in compiled_a.sql
    assert "'DESK_B'" not in compiled_a.sql
    _, rows_a = execute_compiled_sql(compiled_a.sql, compiled_a.datasource_id)
    assert [r["台桌"] for r in rows_a] == ["DESK_A"]
    (expected_a,) = ds_manager.execute_readonly_query(
        CK_DS_ID,
        "SELECT sum(trade_amount) AS amt FROM dwd_trade_execution "
        "WHERE desk_id = 'DESK_A' AND trade_date = '2026-12-18'",
    )[1][0].values()
    _close(rows_a[0]["成交金额"], expected_a)

    # compliance_01 无 allowed_desk_ids 属性 → Fail-Closed 1=0，返回零行
    dsl_c = _desk_sum_dsl()
    compiled_c = compile_sql(dsl_c, route_query(dsl_c), "compliance_01")
    assert "1 = 0" in compiled_c.sql
    _, rows_c = execute_compiled_sql(compiled_c.sql, compiled_c.datasource_id)
    assert rows_c == []


# ---------------------------------------------------------------------------
# 4. 跨物理数据源关联守卫
# ---------------------------------------------------------------------------


def test_cross_pg_ck_join_is_blocked() -> None:
    conn = get_meta_conn()
    try:
        edge = conn.execute(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description) "
            "VALUES ('obj_prod_master', 'obj_ck_execution', '1:1', %s, %s) "
            "RETURNING edge_id",
            (
                Jsonb([{"left_field": "prod_code", "right_field": "prod_code"}]),
                "跨 PG/CK 测试边",
            ),
        ).fetchone()
        conn.commit()
        edge_id = edge["edge_id"]
    finally:
        conn.close()

    cross_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE"},
            {"pool_id": "pool_ck_trade_amount", "agg": "SUM"},
        ],
        limit=10,
    )
    try:
        with pytest.raises(CrossDatasourceJoinError) as excinfo:
            route_query(cross_dsl)
        message = str(excinfo.value)
        assert "跨物理数据源" in message
        assert "ds_default_pg" in message
        assert CK_DS_ID in message

        # 即使绕过路由器直接构造跨库 RoutePlan，编译器同样拦截
        manual_plan = RoutePlan(
            required_pools=["pool_prod_name", "pool_ck_trade_amount"],
            objects=["obj_prod_master", "obj_ck_execution"],
            joins=[
                JoinStep(
                    left_obj_id="obj_prod_master",
                    right_obj_id="obj_ck_execution",
                    cardinality="1:1",
                    join_keys=[{"left_field": "prod_code", "right_field": "prod_code"}],
                )
            ],
            datasource_id="ds_default_pg",
            dialect="postgres",
        )
        with pytest.raises(CrossDatasourceJoinError):
            compile_sql(cross_dsl, manual_plan, "admin")
    finally:
        conn = get_meta_conn()
        try:
            conn.execute("DELETE FROM meta_join_edge WHERE edge_id = %s", (edge_id,))
            conn.commit()
        finally:
            conn.close()
