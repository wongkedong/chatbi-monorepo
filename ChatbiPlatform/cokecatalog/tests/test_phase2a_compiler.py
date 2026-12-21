"""Phase 2A Task 3 验收测试：N:M 防膨胀、衍生公式展开、半可加期末保护与代价寻路。"""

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

from app.db.database import get_meta_conn, get_warehouse_admin_conn, get_warehouse_ro_conn
from app.db.init_seed import init_all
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
# 测试元数据：申赎流水对象（N:M 关联）+ 合规限额对象/公式池
# ---------------------------------------------------------------------------


def _insert_test_metadata(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        # ---- 数据对象 ----
        objects = [
            (
                "obj_prod_flow",
                "产品申赎流水",
                "产品每日申赎流水明细，粒度：产品×交易日×流水",
                "dws_prod_flow_daily",
                "SELECT * FROM dws_prod_flow_daily",
                "PRODUCT_DATE_FLOW",
                4,
                date(2026, 12, 18),
                "rls_fund_manager",
                "ACTIVE",
                "dom_product",
            ),
            (
                "obj_limit_rule",
                "合规限额规则",
                "合规限额规则基础信息，粒度：限额规则",
                "dwd_limit_rule",
                "SELECT * FROM dwd_limit_rule",
                "LIMIT_RULE",
                5,
                None,
                None,
                "ACTIVE",
                "dom_limit",
            ),
            (
                "obj_limit_usage",
                "合规限额每日占用",
                "合规限额每日占用敞口，粒度：限额×交易日",
                "dws_limit_usage_daily",
                "SELECT * FROM dws_limit_usage_daily",
                "LIMIT_DATE",
                6,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_limit",
            ),
            (
                "obj_cost_bridge",
                "成本路径桥接对象",
                "仅用于验证代价寻路：高跳数路径应被淘汰",
                "dwd_prod_info",
                "SELECT * FROM dwd_prod_info",
                "PRODUCT",
                0,
                None,
                None,
                "ACTIVE",
                "dom_product",
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            objects,
        )

        # ---- 字段池 ----
        # (pool_id, name, desc, data_type, unit, lock_level, is_time_axis,
        #  synonyms, enum_values, domain_id, pool_kind, formula_expr, formula_deps,
        #  additivity, entity_index_key)
        pools: list[tuple[Any, ...]] = [
            (
                "pool_flow_type",
                "申赎类型",
                "资金流向类型：申购、赎回",
                "STRING",
                None,
                "SOFT",
                False,
                ["类型", "流水类型", "申赎方向", "资金方向"],
                {"申购": "SUBSCRIBE", "赎回": "REDEEM"},
                "dom_product",
                "BASE",
                None,
                [],
                "ADDITIVE",
                None,
            ),
            (
                "pool_flow_amount",
                "申赎金额",
                "单笔申赎流水发生金额（元）",
                "NUMBER",
                "元",
                "HARD",
                False,
                ["流水金额", "申购金额", "赎回金额", "申赎流水金额"],
                None,
                "dom_product",
                "BASE",
                None,
                [],
                "ADDITIVE",
                None,
            ),
            (
                "pool_limit_name",
                "限额名称",
                "合规限额规则名称",
                "STRING",
                None,
                "HARD",
                False,
                ["限额名", "规则名称", "限额标题"],
                None,
                "dom_limit",
                "BASE",
                None,
                [],
                "ADDITIVE",
                None,
            ),
            (
                "pool_limit_cap",
                "限额上限",
                "合规限额上限金额（元）",
                "NUMBER",
                "元",
                "HARD",
                False,
                ["上限", "限额上限金额", "限额额度"],
                None,
                "dom_limit",
                "BASE",
                None,
                [],
                "ADDITIVE",
                None,
            ),
            (
                "pool_used_exposure",
                "占用敞口",
                "当前占用敞口金额（元）",
                "NUMBER",
                "元",
                "HARD",
                False,
                ["敞口", "占用敞口金额", "已用敞口"],
                None,
                "dom_limit",
                "BASE",
                None,
                [],
                "ADDITIVE",
                None,
            ),
            (
                "pool_limit_date",
                "统计日期",
                "限额占用敞口的统计交易日",
                "DATE",
                None,
                "SOFT",
                True,
                ["日期", "交易日", "统计日", "数据日期"],
                None,
                "dom_limit",
                "BASE",
                None,
                [],
                "ADDITIVE",
                None,
            ),
            (
                "pool_limit_usage_rate",
                "限额使用率",
                "占用敞口 / 限额上限 * 100（%）",
                "NUMBER",
                "%",
                "HARD",
                False,
                ["使用率", "限额占用率", "限额使用比例"],
                None,
                "dom_limit",
                "FORMULA",
                "ROUND(SUM(${pool_used_exposure}) * 100.0 / "
                "NULLIF(SUM(${pool_limit_cap}), 0), 2)",
                ["pool_used_exposure", "pool_limit_cap"],
                "NON_ADDITIVE",
                None,
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, enum_values, status, domain_id, pool_kind, formula_expr, "
            " formula_deps, additivity, entity_index_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s, %s, %s, %s)",
            [
                (
                    pid,
                    pname,
                    pdesc,
                    dtype,
                    unit,
                    lock,
                    is_time,
                    synonyms,
                    Jsonb(enum_values) if enum_values is not None else None,
                    domain_id,
                    kind,
                    expr,
                    deps,
                    additivity,
                    entity_key,
                )
                for (
                    pid,
                    pname,
                    pdesc,
                    dtype,
                    unit,
                    lock,
                    is_time,
                    synonyms,
                    enum_values,
                    domain_id,
                    kind,
                    expr,
                    deps,
                    additivity,
                    entity_key,
                ) in pools
            ],
        )

        # ---- 字段池映射 ----
        mappings = [
            ("pool_flow_type", "obj_prod_flow", "flow_type", True),
            ("pool_flow_amount", "obj_prod_flow", "amount", True),
            ("pool_prod_code", "obj_prod_flow", "prod_code", False),
            ("pool_trade_date", "obj_prod_flow", "trade_date", False),
            ("pool_limit_name", "obj_limit_rule", "limit_name", True),
            ("pool_limit_cap", "obj_limit_rule", "limit_cap", True),
            ("pool_used_exposure", "obj_limit_usage", "used_exposure", True),
            ("pool_limit_date", "obj_limit_usage", "trade_date", True),
        ]
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            mappings,
        )

        # ---- 关联边：申赎流水使用 N:M 关联（防膨胀核心场景） ----
        edges = [
            (
                "obj_prod_master",
                "obj_prod_flow",
                "N:M",
                [{"left_field": "prod_code", "right_field": "prod_code"}],
                "产品主数据与申赎流水按产品代码关联（N:M 测试）",
            ),
            (
                "obj_limit_rule",
                "obj_limit_usage",
                "1:N",
                [{"left_field": "limit_id", "right_field": "limit_id"}],
                "合规限额规则与每日占用按限额编号关联（1:N）",
            ),
            (
                "obj_prod_master",
                "obj_cost_bridge",
                "1:1",
                [{"left_field": "prod_code", "right_field": "prod_code"}],
                "代价寻路备选高跳数路径：master -> bridge",
            ),
            (
                "obj_cost_bridge",
                "obj_prod_valuation",
                "1:1",
                [{"left_field": "prod_code", "right_field": "prod_code"}],
                "代价寻路备选高跳数路径：bridge -> valuation",
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (left, right, card, Jsonb(keys), desc)
                for left, right, card, keys, desc in edges
            ],
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def phase2a_compiler_metadata() -> Any:
    """模块级：重建基线双库并注入 Task 3 测试元数据，结束后恢复基线。"""
    init_all()
    conn = get_meta_conn()
    try:
        _insert_test_metadata(conn)
    finally:
        conn.close()
    yield
    init_all()


# ---------------------------------------------------------------------------
# DoD 1：N:M / 多事实对象先聚合再 JOIN，防数据膨胀
# ---------------------------------------------------------------------------


def test_01_nm_pre_aggregation_prevents_fanout() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
            {"pool_id": "pool_flow_amount", "agg": "SUM", "alias": "累计申购金额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_flow_type", "agg": "NONE", "op": "EQ", "value": ["申购"]}
            ],
        },
        order_by=[{"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}],
        limit=100,
    )
    plan = route_query(dsl)
    assert not plan.is_downgraded
    assert plan.requires_pre_agg is True
    assert set(plan.fact_objects) == {"obj_prod_valuation", "obj_prod_flow"}
    assert plan.fact_group_keys["obj_prod_valuation"] == ["prod_code"]
    assert "prod_code" in plan.fact_group_keys["obj_prod_flow"]

    result = compile_sql(dsl, plan, "admin")
    sql = result.sql
    assert "agg_cte_obj_prod_valuation" in sql
    assert "agg_cte_obj_prod_flow" in sql
    assert "GROUP BY" in sql
    assert result.caliber_card["fanout_protected"] is True
    assert set(result.caliber_card["pre_agg_objects"]) == {
        "obj_prod_valuation",
        "obj_prod_flow",
    }

    rows = run_sql(sql)
    assert len(rows) == 6
    by_name = {row["产品名称"]: row for row in rows}

    # 持仓份额必须与单查估值表 100% 相等（不被一天多笔申赎流水放大）
    single_dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=100,
    )
    single_plan = route_query(single_dsl)
    assert single_plan.requires_pre_agg is False
    single_result = compile_sql(single_dsl, single_plan, "admin")
    single_by_name = {
        row["产品名称"]: row["持仓份额"] for row in run_sql(single_result.sql)
    }
    assert len(single_by_name) == 6
    for name, row in by_name.items():
        assert row["持仓份额"] == single_by_name[name]

    # 累计申购金额与直接按流水表聚合口径一致
    ro = get_warehouse_ro_conn()
    try:
        expected_flow = {
            row["prod_name"]: row["subscribe_amount"]
            for row in ro.execute(
                """
                SELECT i.prod_name, SUM(f.amount) AS subscribe_amount
                FROM dws_prod_flow_daily f
                JOIN dwd_prod_info i ON i.prod_code = f.prod_code
                WHERE f.flow_type = 'SUBSCRIBE'
                  AND f.trade_date = DATE '2026-12-18'
                GROUP BY i.prod_name
                """
            ).fetchall()
        }
    finally:
        ro.close()
    for name, row in by_name.items():
        assert row["累计申购金额"] == pytest.approx(float(expected_flow[name]))


def test_01b_nm_edge_alone_triggers_pre_agg() -> None:
    """仅单个事实对象 + N:M 关联边 + 聚合指标，也必须标记 requires_pre_agg。"""
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_flow_amount", "agg": "SUM", "alias": "累计申赎金额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=100,
    )
    plan = route_query(dsl)
    assert plan.requires_pre_agg is True
    assert plan.fact_objects == ["obj_prod_flow"]
    result = compile_sql(dsl, plan, "admin")
    assert "agg_cte_obj_prod_flow" in result.sql
    assert result.caliber_card["fanout_protected"] is True
    rows = run_sql(result.sql)
    assert len(rows) == 6


# ---------------------------------------------------------------------------
# DoD 2：衍生公式池展开、先聚后除、HAVING 过滤与分母为 0 安全
# ---------------------------------------------------------------------------


def test_02_formula_pool_expansion_and_having() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_limit_name", "agg": "NONE", "alias": "限额名称"},
            {"pool_id": "pool_limit_cap", "agg": "SUM", "alias": "限额上限"},
            {"pool_id": "pool_used_exposure", "agg": "SUM", "alias": "占用敞口"},
            {"pool_id": "pool_limit_usage_rate", "agg": "NONE", "alias": "限额使用率"},
        ],
        time_range={"time_pool_id": "pool_limit_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_limit_usage_rate",
                    "agg": "NONE",
                    "op": "GTE",
                    "value": [80],
                }
            ],
        },
        order_by=[
            {"pool_id": "pool_limit_usage_rate", "agg": "NONE", "direction": "DESC"}
        ],
        limit=100,
    )
    plan = route_query(dsl)
    assert not plan.is_downgraded
    assert set(plan.objects) == {"obj_limit_rule", "obj_limit_usage"}
    # 公式依赖已自动加入路由字段池集合
    assert "pool_limit_usage_rate" in plan.required_pools
    assert "pool_used_exposure" in plan.required_pools
    assert "pool_limit_cap" in plan.required_pools
    assert plan.requires_pre_agg is False

    result = compile_sql(dsl, plan, "admin")
    sql = result.sql
    assert "${" not in sql
    assert "SUM(" in sql
    assert "/ NULLIF(SUM(" in sql
    assert "HAVING" in sql
    assert ">= 80" in sql
    assert "ROUND(" in sql
    applied = result.caliber_card["applied_filters"]
    assert applied and applied[0]["target"] == "HAVING"

    rows = run_sql(sql)
    assert len(rows) == 4
    by_name = {row["限额名称"]: row for row in rows}
    assert by_name["固收组合久期敞口限额"]["限额使用率"] == pytest.approx(110.0)
    assert by_name["蓝筹精选单一产品风险限额"]["限额使用率"] == pytest.approx(90.0)
    assert by_name["混合策略组合风险限额"]["限额使用率"] == pytest.approx(104.0)
    assert by_name["成长优选权益敞口限额"]["限额使用率"] == pytest.approx(88.0)
    # 结果按使用率倒序
    assert [row["限额使用率"] for row in rows] == sorted(
        [row["限额使用率"] for row in rows], reverse=True
    )

    # 再验证高阈值过滤（HAVING 可复用公式结果）
    dsl_over = make_dsl(
        select=[
            {"pool_id": "pool_limit_name", "agg": "NONE", "alias": "限额名称"},
            {"pool_id": "pool_limit_usage_rate", "agg": "NONE", "alias": "限额使用率"},
        ],
        time_range={"time_pool_id": "pool_limit_date", "type": "LATEST"},
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_limit_usage_rate",
                    "agg": "NONE",
                    "op": "GTE",
                    "value": [100],
                }
            ],
        },
        limit=100,
    )
    over_plan = route_query(dsl_over)
    over_result = compile_sql(dsl_over, over_plan, "admin")
    over_rows = run_sql(over_result.sql)
    assert {row["限额名称"] for row in over_rows} == {
        "固收组合久期敞口限额",
        "混合策略组合风险限额",
    }


def test_02b_formula_zero_denominator_is_safe() -> None:
    admin = get_warehouse_admin_conn()
    try:
        with admin.cursor() as cur:
            cur.execute(
                "INSERT INTO dwd_limit_rule "
                "(limit_id, limit_name, portfolio_id, desk_id, limit_type, limit_cap, warn_ratio) "
                "VALUES ('LIM_ZERO', '零上限测试限额', 'Y999', 'DESK_A', '测试限额', 0.0, 0.8)"
            )
            cur.execute(
                "INSERT INTO dws_limit_usage_daily "
                "(limit_id, trade_date, used_exposure, desk_id) "
                "VALUES ('LIM_ZERO', DATE '2026-12-18', 500.0, 'DESK_A')"
            )
        admin.commit()

        dsl = make_dsl(
            select=[
                {"pool_id": "pool_limit_name", "agg": "NONE", "alias": "限额名称"},
                {"pool_id": "pool_limit_usage_rate", "agg": "NONE", "alias": "限额使用率"},
            ],
            time_range={"time_pool_id": "pool_limit_date", "type": "LATEST"},
            filters={
                "logic": "AND",
                "conditions": [
                    {
                        "pool_id": "pool_limit_name",
                        "agg": "NONE",
                        "op": "EQ",
                        "value": ["零上限测试限额"],
                    }
                ],
            },
            limit=10,
        )
        plan = route_query(dsl)
        result = compile_sql(dsl, plan, "admin")
        rows = run_sql(result.sql)
        assert len(rows) == 1
        assert rows[0]["限额名称"] == "零上限测试限额"
        assert rows[0]["限额使用率"] is None
    finally:
        with admin.cursor() as cur:
            cur.execute("DELETE FROM dws_limit_usage_daily WHERE limit_id = 'LIM_ZERO'")
            cur.execute("DELETE FROM dwd_limit_rule WHERE limit_id = 'LIM_ZERO'")
        admin.commit()
        admin.close()


# ---------------------------------------------------------------------------
# DoD 3：半可加指标跨多日自动取期末时点值
# ---------------------------------------------------------------------------


def test_03_semi_additive_last_uses_period_end_value() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "总持仓份额"},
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
                {"pool_id": "pool_prod_type", "agg": "NONE", "op": "EQ", "value": ["权益类"]}
            ],
        },
        limit=10,
    )
    plan = route_query(dsl)
    assert plan.requires_pre_agg is False
    result = compile_sql(dsl, plan, "admin")
    sql = result.sql
    assert "\"trade_date\" BETWEEN '2026-12-14' AND '2026-12-18'" in sql
    assert "\"trade_date\" = '2026-12-18'" in sql
    assert result.caliber_card["effective_date"] == "2026-12-14 ~ 2026-12-18"
    notes = result.caliber_card["semi_additive_notes"]
    assert len(notes) == 1
    assert "SEMI_ADDITIVE_LAST" in notes[0]
    assert "2026-12-18" in notes[0]
    assert result.caliber_card["fanout_protected"] is False

    rows = run_sql(sql)
    assert len(rows) == 1
    # Y001(122,250,000) + Y006(45,000,000 + 9*110,000) = 168,240,000（仅 12-18 时点，而非 5 日累加）
    assert rows[0]["总持仓份额"] == 168_240_000

    # 单日区间时不需要注入期末过滤
    single_day = make_dsl(
        select=[{"pool_id": "pool_holding_share", "agg": "SUM", "alias": "总持仓份额"}],
        time_range={
            "time_pool_id": "pool_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-18",
            "end_date": "2026-12-18",
        },
        limit=10,
    )
    single_plan = route_query(single_day)
    single_result = compile_sql(single_day, single_plan, "admin")
    assert single_result.caliber_card["semi_additive_notes"] == []

    # 输出包含时间轴列时保留逐日明细，不注入期末过滤
    with_date = make_dsl(
        select=[
            {"pool_id": "pool_trade_date", "agg": "NONE", "alias": "交易日"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={
            "time_pool_id": "pool_trade_date",
            "type": "RELATIVE",
            "relative_unit": "TRADING_DAY",
            "relative_value": 5,
        },
        order_by=[{"pool_id": "pool_trade_date", "agg": "NONE", "direction": "ASC"}],
        limit=20,
    )
    with_date_plan = route_query(with_date)
    with_date_result = compile_sql(with_date, with_date_plan, "admin")
    assert with_date_result.caliber_card["semi_additive_notes"] == []
    assert len(run_sql(with_date_result.sql)) == 5


# ---------------------------------------------------------------------------
# DoD 4：四层漏斗 + 代价寻路（两可选路径选总代价更低者）
# ---------------------------------------------------------------------------


def test_04_cost_based_steiner_routing_prefers_lower_total_cost() -> None:
    dsl = make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=20,
    )
    plan = route_query(dsl)
    # 路径 A：master -> valuation（1 跳，权重 1+2=3，cost = 100*1 + 30*0 + 3 = 103）
    # 路径 B：master -> cost_bridge -> valuation（2 跳，cost >= 203）
    assert plan.is_downgraded is False
    assert plan.objects == ["obj_prod_master", "obj_prod_valuation"]
    assert len(plan.joins) == 1
    assert plan.joins[0].left_obj_id == "obj_prod_master"
    assert plan.joins[0].right_obj_id == "obj_prod_valuation"
    assert plan.estimated_cost == pytest.approx(103.0)
    assert "obj_cost_bridge" not in plan.objects

    # 另一条天然可选路径：估值 + 业绩直连（1:1 复合键，1 跳）优于经主数据绕行（2 跳）
    dsl_direct = make_dsl(
        select=[
            {"pool_id": "pool_holding_share", "agg": "NONE", "alias": "持仓份额"},
            {"pool_id": "pool_return_1m", "agg": "NONE", "alias": "近1月收益率"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=20,
    )
    direct_plan = route_query(dsl_direct)
    assert direct_plan.is_downgraded is False
    assert set(direct_plan.objects) == {"obj_prod_valuation", "obj_prod_perf"}
    assert len(direct_plan.joins) == 1
    assert direct_plan.joins[0].cardinality == "1:1"
    # cost = 100*1 + 0 + (2+3) = 105 < 经 master 的 206
    assert direct_plan.estimated_cost == pytest.approx(105.0)


def test_05_formula_missing_dependency_raises_routing_error() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, status, domain_id, pool_kind, formula_expr, formula_deps, additivity) "
            "VALUES ('pool_formula_bad', '坏公式', '依赖不存在字段池', 'NUMBER', NULL, "
            " 'HARD', FALSE, '{}', 'ACTIVE', 'dom_limit', 'FORMULA', "
            " 'SUM(${pool_not_exist})', ARRAY['pool_not_exist'], 'NON_ADDITIVE')"
        )
        conn.commit()
        with pytest.raises(RoutingError):
            route_query(
                make_dsl(
                    select=[
                        {"pool_id": "pool_formula_bad", "agg": "NONE", "alias": "坏公式"}
                    ]
                )
            )
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM meta_field_pool WHERE pool_id = 'pool_formula_bad'")
        conn.commit()
        conn.close()
