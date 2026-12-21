"""Task 3 验收：确定性 SQL 引擎在 PostgreSQL 上的路由、编译、RLS 与 10 类核心场景。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.models.dsl import QueryDSL
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_compiler import CompileError, compile_sql
from app.services.sql_router import RoutingError, route_query


def run_sql(sql: str) -> list[dict[str, Any]]:
    _, rows = execute_compiled_sql(sql)
    return rows


def make_dsl(**kwargs: Any) -> QueryDSL:
    return QueryDSL(**kwargs)


# ---------------------------------------------------------------------------
# 场景 1：单表降级 0-JOIN
# ---------------------------------------------------------------------------
def test_01_single_table_downgrade_no_join() -> None:
    dsl = make_dsl(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "总持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    plan = route_query(dsl)
    assert plan.is_downgraded is True
    assert plan.objects == ["obj_prod_valuation"]
    assert plan.joins == []

    result = compile_sql(dsl, plan, "admin")
    assert "JOIN" not in result.sql.upper()
    assert result.caliber_card["is_downgraded"] is True
    assert result.caliber_card["effective_date"] == "2026-12-18"
    assert "降级" in (result.caliber_card["downgrade_reason"] or "")

    rows = run_sql(result.sql)
    assert len(rows) == 6
    by_code = {row["产品代码"]: row["总持仓份额"] for row in rows}
    # Y001 在 2026-12-18 的持仓份额 = 120,000,000 + 9 * 250,000
    assert by_code["Y001"] == 122_250_000


# ---------------------------------------------------------------------------
# 场景 2：跨表 JOIN
# ---------------------------------------------------------------------------
def test_02_cross_table_join_master_and_valuation() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        order_by=[{"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    assert plan.is_downgraded is False
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation"}
    assert len(plan.joins) == 1
    step = plan.joins[0]
    assert {step.left_obj_id, step.right_obj_id} == {"obj_prod_master", "obj_prod_valuation"}
    assert step.cardinality == "1:N"

    result = compile_sql(dsl, plan, "admin")
    assert "INNER JOIN" in result.sql
    assert "cte_obj_prod_master" in result.sql
    assert "cte_obj_prod_valuation" in result.sql
    assert "prod_code" in result.sql
    assert result.caliber_card["is_downgraded"] is False

    rows = run_sql(result.sql)
    assert len(rows) == 6
    by_name = {row["产品名称"]: row["持仓份额"] for row in rows}
    assert by_name["Y产品(稳健权益)"] == 122_250_000


def test_02b_cross_table_rating_1to1_composite_key() -> None:
    """仅查估值 + 业绩字段时，应命中估值-业绩 1:1 复合键（prod_code + trade_date）直连。"""
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_holding_share", "agg": "NONE", "alias": "持仓份额"},
            {"pool_id": "pool_return_1m", "agg": "NONE", "alias": "近1月收益率"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=20,
    )
    plan = route_query(dsl)
    assert not plan.is_downgraded
    assert set(plan.objects) == {"obj_prod_valuation", "obj_prod_perf"}
    assert len(plan.joins) == 1
    join = plan.joins[0]
    assert join.cardinality == "1:1"
    assert len(join.join_keys) == 2

    result = compile_sql(dsl, plan, "admin")
    assert "trade_date" in result.sql
    rows = run_sql(result.sql)
    assert len(rows) == 6
    by_share = {row["持仓份额"]: row["近1月收益率"] for row in rows}
    assert by_share[122_000_000] == pytest.approx(1.20)


# ---------------------------------------------------------------------------
# 场景 3：公共水位线对齐
# ---------------------------------------------------------------------------
def test_03_common_watermark_aligns_to_2026_12_17() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
            {"pool_id": "pool_return_1m", "agg": "MAX", "alias": "近1月收益率"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        order_by=[{"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation", "obj_prod_perf"}

    result = compile_sql(dsl, plan, "admin")
    assert result.caliber_card["effective_date"] == "2026-12-17"
    assert result.sql.count("\"trade_date\" = '2026-12-17'") == 2
    assert "'2026-12-18'" not in result.sql

    rows = run_sql(result.sql)
    assert len(rows) == 6
    by_name = {row["产品名称"]: row for row in rows}
    assert by_name["Y产品(稳健权益)"]["持仓份额"] == 122_000_000
    assert by_name["Y产品(稳健权益)"]["近1月收益率"] == pytest.approx(1.20)


# ---------------------------------------------------------------------------
# 场景 4：低基数枚举翻译
# ---------------------------------------------------------------------------
def test_04_enum_translation_filters_equity_products() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
        ],
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_type", "agg": "NONE", "op": "EQ", "value": ["权益类"]}
            ],
        },
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    assert plan.is_downgraded and plan.objects == ["obj_prod_master"]

    result = compile_sql(dsl, plan, "admin")
    assert "\"prod_type\" = '01'" in result.sql
    applied = result.caliber_card["applied_filters"]
    assert applied[0]["translated_values"] == ["01"]
    assert applied[0]["original_values"] == ["权益类"]

    rows = run_sql(result.sql)
    assert {row["产品代码"] for row in rows} == {"Y001", "Y006"}


# ---------------------------------------------------------------------------
# 场景 5：聚合 + 自动 GROUP BY + HAVING + ORDER BY + LIMIT
# ---------------------------------------------------------------------------
def test_05_aggregation_group_by_having_order_limit() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_manager_name", "agg": "NONE", "alias": "基金经理"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "总持仓份额"},
            {"pool_id": "pool_prod_code", "agg": "COUNT_DISTINCT", "alias": "产品数"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_holding_share",
                    "agg": "SUM",
                    "op": "GT",
                    "value": [300_000_000],
                }
            ],
        },
        order_by=[{"pool_id": "pool_holding_share", "agg": "SUM", "direction": "DESC"}],
        limit=1,
    )
    plan = route_query(dsl)
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation"}

    result = compile_sql(dsl, plan, "admin")
    sql_upper = result.sql.upper()
    assert "GROUP BY" in sql_upper
    assert "HAVING SUM(" in sql_upper
    assert "ORDER BY SUM(" in sql_upper
    assert sql_upper.rstrip().endswith("LIMIT 1")
    outer_sql = result.sql.split("\nFROM cte_", 1)[1]
    assert "WHERE" not in outer_sql
    assert "SUM(" not in outer_sql.split("GROUP BY")[0]

    rows = run_sql(result.sql)
    assert len(rows) == 1
    assert rows[0]["基金经理"] == "张明"
    assert rows[0]["总持仓份额"] == 464_320_000
    assert rows[0]["产品数"] == 4


# ---------------------------------------------------------------------------
# 场景 6：RLS 行级权限隔离
# ---------------------------------------------------------------------------
def test_06_rls_isolation_admin_mgr_a_mgr_b() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
        ],
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)

    result_admin = compile_sql(dsl, plan, "admin")
    result_a = compile_sql(dsl, plan, "mgr_a")
    result_b = compile_sql(dsl, plan, "mgr_b")

    assert "manager_id" not in result_admin.sql
    assert result_admin.caliber_card["rls_scope"] == "ALL"
    assert "manager_id IN ('MGR_A')" in result_a.sql
    assert result_a.caliber_card["rls_scope"] == "manager_id IN ('MGR_A')"
    assert "manager_id IN ('MGR_B')" in result_b.sql

    codes_admin = {row["产品代码"] for row in run_sql(result_admin.sql)}
    codes_a = {row["产品代码"] for row in run_sql(result_a.sql)}
    codes_b = {row["产品代码"] for row in run_sql(result_b.sql)}
    assert len(codes_admin) == 6
    assert codes_a == {"Y001", "Y002", "Y003", "Y004"}
    assert codes_b == {"Y005", "Y006"}
    assert codes_a.isdisjoint(codes_b)

    with pytest.raises(CompileError):
        compile_sql(dsl, plan, "unknown_user")


# ---------------------------------------------------------------------------
# 场景 7：相对时间翻译（近 5 个交易日，跳过周末）
# ---------------------------------------------------------------------------
def test_07_relative_five_trading_days_range() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_trade_date", "agg": "NONE", "alias": "交易日"},
            {"pool_id": "pool_nav", "agg": "MAX", "alias": "最高净值"},
        ],
        time_range={
            "time_pool_id": "pool_trade_date",
            "type": "RELATIVE",
            "relative_unit": "TRADING_DAY",
            "relative_value": 5,
        },
        order_by=[{"pool_id": "pool_trade_date", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    assert plan.is_downgraded and plan.objects == ["obj_prod_valuation"]

    result = compile_sql(dsl, plan, "admin")
    assert "\"trade_date\" BETWEEN '2026-12-14' AND '2026-12-18'" in result.sql
    assert result.caliber_card["effective_date"] == "2026-12-14 ~ 2026-12-18"
    assert result.caliber_card["time_range"]["start"] == "2026-12-14"
    assert result.caliber_card["time_range"]["end"] == "2026-12-18"

    rows = run_sql(result.sql)
    assert [row["交易日"] for row in rows] == [
        "2026-12-14",
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
    ]


# ---------------------------------------------------------------------------
# 场景 8：多算子支持（LIKE / BETWEEN / IN）
# ---------------------------------------------------------------------------
def test_08_multi_operators_like_between_in() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_prod_name",
                    "agg": "NONE",
                    "op": "LIKE",
                    "value": ["%精选%"],
                },
                {
                    "pool_id": "pool_holding_share",
                    "agg": "NONE",
                    "op": "BETWEEN",
                    "value": [60_000_000, 80_000_000],
                },
                {
                    "pool_id": "pool_prod_code",
                    "agg": "NONE",
                    "op": "IN",
                    "value": ["Y002", "Y004"],
                },
            ],
        },
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
    )
    plan = route_query(dsl)
    assert not plan.is_downgraded
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation"}

    result = compile_sql(dsl, plan, "admin")
    sql_upper = result.sql.upper()
    assert " LIKE " in sql_upper
    assert " BETWEEN " in sql_upper
    assert " IN (" in sql_upper
    assert "ORDER BY" in sql_upper
    assert "LIMIT 1000" in sql_upper

    rows = run_sql(result.sql)
    assert [row["产品代码"] for row in rows] == ["Y002", "Y004"]


# ---------------------------------------------------------------------------
# 补充安全与异常用例
# ---------------------------------------------------------------------------
def test_09_string_values_are_escaped_against_injection() -> None:
    malicious = "Y产品(稳健权益)' OR '1'='1"
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
        ],
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_name", "agg": "NONE", "op": "EQ", "value": [malicious]}
            ],
        },
    )
    plan = route_query(dsl)
    result = compile_sql(dsl, plan, "admin")
    assert "'' OR ''1''=''1" in result.sql
    rows = run_sql(result.sql)
    assert rows == []


def test_10_router_unknown_pool_and_missing_time_range_fallback() -> None:
    with pytest.raises(RoutingError):
        route_query(
            make_dsl(
                select=[{"pool_id": "pool_not_exists", "agg": "NONE", "alias": "x"}],
            )
        )

    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ]
    )
    plan = route_query(dsl)
    result = compile_sql(dsl, plan, "admin")
    assert result.caliber_card["effective_date"] == "2026-12-18"
    assert "自动兜底" in " ".join(result.caliber_card["notes"])
    rows = run_sql(result.sql)
    assert len(rows) == 6
