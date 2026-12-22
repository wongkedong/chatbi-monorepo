"""Phase 9 Task 1 验收测试：截断探测、伴随全局聚合与 Fact Pack 统计器。"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_warehouse_ro_conn
from app.models.dsl import QueryDSL
from app.services import companion_agg_service as companion_service
from app.services import result_profiler, s2sql_translator
from app.services.companion_agg_service import (
    build_companion_agg_sql,
    execute_companion_agg,
    execute_with_truncation_probe,
    rewrite_limit_for_probe,
)
from app.services.result_profiler import (
    FULL_AUTH_SCOPE_TEXT,
    build_fact_pack,
    resolve_rls_scope_text,
    should_auto_summarize,
)
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query


def _compile_dsl(dsl_payload: dict[str, Any], user: str = "admin"):
    dsl = QueryDSL.model_validate(dsl_payload)
    plan = route_query(dsl)
    from app.security.auth import resolve_auth_user

    return compile_sql(dsl, plan, resolve_auth_user(user))


def _latest_products_dsl(limit: int) -> dict[str, Any]:
    return {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_name", "agg": "NONE"},
            {"pool_id": "pool_holding_share", "agg": "NONE"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "order_by": [
            {"pool_id": "pool_holding_share", "agg": "NONE", "direction": "DESC"}
        ],
        "limit": limit,
    }


def _profile_by_name(fact_pack, field_name: str):
    for profile in fact_pack.metrics_profile:
        if profile.field_name == field_name:
            return profile
    raise AssertionError(f"未找到指标画像：{field_name}")


def _to_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def test_rewrite_limit_for_probe_rewrites_outer_limit_only() -> None:
    sql = (
        'WITH cte AS (SELECT * FROM t LIMIT 5) '
        'SELECT cte.a AS "指标" FROM cte ORDER BY cte.a DESC LIMIT 2'
    )
    rewritten, limit_value = rewrite_limit_for_probe(sql)
    assert limit_value == 2
    assert rewritten.strip().endswith("LIMIT 3")
    assert "LIMIT 5" in rewritten

    custom, custom_limit = rewrite_limit_for_probe(sql, max_rows=1)
    assert custom_limit == 2
    assert custom.endswith("LIMIT 3")


def test_truncation_probe_and_companion_agg_real_db() -> None:
    compiled = _compile_dsl(_latest_products_dsl(limit=2), user="admin")
    assert compiled.columns_meta
    assert any(meta.get("additive_type") or meta.get("additivity") for meta in compiled.columns_meta)

    probe = execute_with_truncation_probe(
        compiled.sql, compiled.datasource_id, dialect="postgres"
    )
    assert probe.is_truncated is True
    assert probe.limit == 2
    assert probe.raw_row_count == 3
    assert len(probe.rows) == 2

    conn = get_warehouse_ro_conn()
    try:
        expected = dict(
            conn.execute(
                "SELECT COUNT(*) AS cnt, SUM(holding_share) AS total_share, "
                "       AVG(holding_share) AS avg_share, "
                "       MIN(holding_share) AS min_share, "
                "       MAX(holding_share) AS max_share "
                "FROM dws_prod_val_daily WHERE trade_date = DATE '2026-12-18'"
            ).fetchone()
        )
    finally:
        conn.close()

    agg = execute_companion_agg(
        compiled.sql,
        compiled.columns_meta,
        columns=probe.columns,
        rows=probe.rows,
        datasource_id=compiled.datasource_id,
        caliber_card=compiled.caliber_card,
    )
    assert agg.aggregation_scope == "FULL_COMPANION_AGG"
    assert agg.degraded_reason is None
    assert agg.total_rows == int(expected["cnt"])
    assert agg.total_rows == 6
    assert agg.is_single_day is True

    share_stats = agg.metric_stats["持仓份额"]
    assert _to_decimal(share_stats["sum"]) == _to_decimal(expected["total_share"])
    assert _to_decimal(share_stats["min"]) == _to_decimal(expected["min_share"])
    assert _to_decimal(share_stats["max"]) == _to_decimal(expected["max_share"])
    assert share_stats["max_entity"] is not None

    fact_pack = build_fact_pack(
        "查一下最近各产品的持仓份额",
        probe.rows,
        compiled.columns_meta,
        companion_agg=agg,
        auth_user="admin",
        caliber_card=compiled.caliber_card,
        is_truncated=probe.is_truncated,
        columns=probe.columns,
    )
    assert fact_pack.aggregation_scope == "FULL_COMPANION_AGG"
    assert fact_pack.is_truncated is True
    assert fact_pack.total_rows == 6
    assert fact_pack.displayed_rows == 2
    assert fact_pack.rls_scope_text == FULL_AUTH_SCOPE_TEXT
    assert fact_pack.has_row_level_rls is False
    assert "2026-12-18" in fact_pack.time_basis
    assert "6" in fact_pack.valid_number_pool
    assert "2" in fact_pack.valid_number_pool

    share_profile = _profile_by_name(fact_pack, "持仓份额")
    assert share_profile.additive_type == "SEMI_ADDITIVE"
    assert share_profile.sum_display is not None
    assert "精确值" in share_profile.sum_display
    assert share_profile.avg_display is not None
    assert share_profile.max_item is not None
    assert share_profile.max_item.entity
    assert share_profile.top3_concentration_display is not None
    assert "%" in share_profile.top3_concentration_display


def test_companion_agg_timeout_degrades_to_sample_top_n(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert get_settings().COMPANION_AGG_TIMEOUT_SEC == pytest.approx(3.5)

    # 真实 PG statement_timeout 触发：模拟 3.5s 超时守卫的短预算路径
    slow_sql = (
        'SELECT pg_sleep(1) AS "耗时", 1 AS "指标" FROM dwd_prod_info LIMIT 5'
    )
    timeout_result = execute_companion_agg(
        slow_sql,
        [
            {
                "column": "指标",
                "additive_type": "ADDITIVE",
                "data_type": "NUMBER",
            }
        ],
        timeout_sec=0.1,
        datasource_id="ds_default_pg",
    )
    assert timeout_result.aggregation_scope == "SAMPLE_TOP_N"
    assert timeout_result.degraded_reason
    assert "TIMEOUT" in timeout_result.degraded_reason.upper()
    assert timeout_result.total_rows is None

    # 异常捕获路径：任何伴随聚合异常都不得阻断主流程
    def _raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("simulated companion aggregation timeout > 3.5s")

    monkeypatch.setattr(companion_service, "_execute_companion_query", _raise_timeout)
    degraded = execute_companion_agg(
        'SELECT 1 AS "指标" LIMIT 5',
        [{"column": "指标", "additive_type": "ADDITIVE", "data_type": "NUMBER"}],
    )
    assert degraded.aggregation_scope == "SAMPLE_TOP_N"
    assert degraded.degraded_reason
    assert "simulated" in degraded.degraded_reason

    fact_pack = build_fact_pack(
        "超时降级测试",
        [{"指标": 1}, {"指标": 2}],
        [{"column": "指标", "additive_type": "ADDITIVE", "data_type": "NUMBER"}],
        companion_agg=degraded,
        is_truncated=True,
        auth_user="admin",
    )
    assert fact_pack.aggregation_scope == "SAMPLE_TOP_N"
    assert fact_pack.is_truncated is True
    assert _profile_by_name(fact_pack, "指标").sum_display == "3.00"


def test_multiday_semi_additive_and_ratio_never_sum() -> None:
    dsl_payload = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_name", "agg": "NONE"},
            {"pool_id": "pool_trade_date", "agg": "NONE"},
            {"pool_id": "pool_holding_share", "agg": "NONE"},
            {"pool_id": "pool_return_1m", "agg": "NONE"},
        ],
        "time_range": {
            "time_pool_id": "pool_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-14",
            "end_date": "2026-12-17",
        },
        "order_by": [
            {"pool_id": "pool_trade_date", "agg": "NONE", "direction": "DESC"}
        ],
        "limit": 5,
    }
    compiled = _compile_dsl(dsl_payload, user="admin")
    probe = execute_with_truncation_probe(
        compiled.sql, compiled.datasource_id, dialect="postgres"
    )
    assert probe.is_truncated is True
    assert len(probe.rows) == 5
    trade_dates = {str(row.get("交易日期"))[:10] for row in probe.rows}
    # 前 5 行来自同一交易日（按日期倒序），直接构造多日样本行集验证跨日语义
    conn = get_warehouse_ro_conn()
    try:
        multi_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT m.prod_name AS \"产品名称\", "
                "       CAST(v.trade_date AS TEXT) AS \"交易日期\", "
                "       v.holding_share AS \"持仓份额\", "
                "       p.return_1m AS \"近1月收益率\" "
                "FROM dwd_prod_info m "
                "JOIN dws_prod_val_daily v ON v.prod_code = m.prod_code "
                "JOIN dws_prod_perf_daily p ON p.prod_code = m.prod_code "
                "     AND p.trade_date = v.trade_date "
                "WHERE v.trade_date BETWEEN DATE '2026-12-14' AND DATE '2026-12-17' "
                "ORDER BY v.trade_date DESC, v.prod_code "
                "LIMIT 40"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert multi_rows
    assert len({row["交易日期"] for row in multi_rows}) > 1
    _ = trade_dates

    agg = execute_companion_agg(
        compiled.sql,
        compiled.columns_meta,
        columns=probe.columns,
        rows=multi_rows,
        datasource_id=compiled.datasource_id,
        caliber_card=compiled.caliber_card,
    )
    assert agg.aggregation_scope == "FULL_COMPANION_AGG"
    assert agg.is_single_day is False
    assert agg.day_count is not None and agg.day_count > 1
    share_stats = agg.metric_stats["持仓份额"]
    assert share_stats.get("sum") is None
    assert share_stats.get("avg") is None
    assert share_stats.get("min") is not None
    assert share_stats.get("max") is not None
    ratio_stats = agg.metric_stats["收益"] if "收益" in agg.metric_stats else agg.metric_stats["近1月收益率"]
    assert ratio_stats.get("sum") is None
    assert ratio_stats.get("avg") is None
    assert ratio_stats.get("negative_count") is not None
    assert ratio_stats.get("positive_count") is not None

    fact_pack_with_agg = build_fact_pack(
        "跨多日持仓与收益情况",
        multi_rows,
        compiled.columns_meta,
        companion_agg=agg,
        auth_user="admin",
        caliber_card=compiled.caliber_card,
        is_truncated=probe.is_truncated,
        columns=probe.columns,
        sample_limit=5,
    )
    assert fact_pack_with_agg.aggregation_scope == "FULL_COMPANION_AGG"
    assert fact_pack_with_agg.is_truncated is True
    share_profile = _profile_by_name(fact_pack_with_agg, "持仓份额")
    assert share_profile.additive_type == "SEMI_ADDITIVE"
    assert share_profile.sum_display is None
    assert share_profile.avg_display is None
    assert share_profile.min_display is not None
    assert share_profile.max_display is not None
    ratio_profile = _profile_by_name(fact_pack_with_agg, "近1月收益率")
    assert ratio_profile.additive_type == "RATIO"
    assert ratio_profile.sum_display is None
    assert ratio_profile.avg_display is None
    assert ratio_profile.min_display is not None
    assert ratio_profile.max_display is not None
    assert ratio_profile.positive_count is not None
    assert ratio_profile.negative_count is not None

    # 即使无伴随聚合（样本口径），跨多日 SEMI/RATIO 也绝不产出 sum_display
    fact_pack_sample = build_fact_pack(
        "跨多日样本口径",
        multi_rows,
        compiled.columns_meta,
        companion_agg=agg.model_copy(
            update={"aggregation_scope": "SAMPLE_TOP_N", "metric_stats": {}}
        ),
        auth_user="admin",
        caliber_card=compiled.caliber_card,
        is_truncated=True,
        columns=probe.columns,
        sample_limit=5,
    )
    assert fact_pack_sample.aggregation_scope == "SAMPLE_TOP_N"
    assert _profile_by_name(fact_pack_sample, "持仓份额").sum_display is None
    assert _profile_by_name(fact_pack_sample, "持仓份额").avg_display is None
    assert _profile_by_name(fact_pack_sample, "近1月收益率").sum_display is None
    assert _profile_by_name(fact_pack_sample, "近1月收益率").avg_display is None


def test_mgr_a_companion_inherits_rls_and_fact_pack_rls_text() -> None:
    compiled = _compile_dsl(_latest_products_dsl(limit=1), user="mgr_a")
    assert "manager_id IN ('MGR_A')" in compiled.sql

    probe = execute_with_truncation_probe(
        compiled.sql, compiled.datasource_id, dialect="postgres"
    )
    assert probe.is_truncated is True
    assert len(probe.rows) == 1

    agg = execute_companion_agg(
        compiled.sql,
        compiled.columns_meta,
        columns=probe.columns,
        rows=probe.rows,
        datasource_id=compiled.datasource_id,
        caliber_card=compiled.caliber_card,
    )
    assert agg.aggregation_scope == "FULL_COMPANION_AGG"
    assert agg.sql is not None
    assert "manager_id IN ('MGR_A')" in agg.sql
    assert "MGR_B" not in agg.sql
    assert "__coke_full_scope" in agg.sql
    assert agg.total_rows == 4

    conn = get_warehouse_ro_conn()
    try:
        expected = dict(
            conn.execute(
                "SELECT COUNT(*) AS cnt, SUM(holding_share) AS total_share "
                "FROM dws_prod_val_daily "
                "WHERE trade_date = DATE '2026-12-18' AND manager_id = 'MGR_A'"
            ).fetchone()
        )
    finally:
        conn.close()
    assert agg.total_rows == int(expected["cnt"])
    assert _to_decimal(agg.metric_stats["持仓份额"]["sum"]) == _to_decimal(
        expected["total_share"]
    )

    fact_pack = build_fact_pack(
        "查一下我的产品持仓份额",
        probe.rows,
        compiled.columns_meta,
        companion_agg=agg,
        auth_user="mgr_a",
        caliber_card=compiled.caliber_card,
        is_truncated=probe.is_truncated,
        columns=probe.columns,
    )
    assert fact_pack.is_truncated is True
    assert fact_pack.total_rows == 4
    assert fact_pack.has_row_level_rls is True
    assert "权限范围" in fact_pack.rls_scope_text
    assert "管辖基金经理" in fact_pack.rls_scope_text
    assert "MGR_A" in fact_pack.rls_scope_text
    assert "全量授权" not in fact_pack.rls_scope_text
    assert fact_pack.rls_scope_text == resolve_rls_scope_text(
        "mgr_a", caliber_card=compiled.caliber_card
    )


def test_s2sql_engine_companion_truncation_compat() -> None:
    translated = s2sql_translator.translate_s2sql(
        "SELECT pool_prod_name, pool_holding_share FROM ontology",
        "admin",
        limit=2,
    )
    probe = execute_with_truncation_probe(
        str(translated), translated.datasource_id, dialect=translated.dialect
    )
    assert probe.is_truncated is True
    assert len(probe.rows) == 2
    agg = execute_companion_agg(
        str(translated),
        translated.columns_meta,
        columns=probe.columns,
        rows=probe.rows,
        datasource_id=translated.datasource_id,
        caliber_card=translated.caliber_card,
        dialect=translated.dialect,
    )
    assert agg.aggregation_scope == "FULL_COMPANION_AGG"
    assert agg.total_rows == 6
    share_stats = (
        agg.metric_stats.get("pool_holding_share")
        or agg.metric_stats.get("持仓份额")
        or {}
    )
    assert share_stats.get("sum") is not None


def test_build_companion_sql_unit_no_db() -> None:
    sql = build_companion_agg_sql(
        'SELECT name AS "产品名称", amount AS "金额" FROM t ORDER BY amount DESC LIMIT 5',
        [
            {"column": "产品名称", "data_type": "STRING", "additive_type": "ADDITIVE"},
            {"column": "金额", "data_type": "NUMBER", "additive_type": "ADDITIVE", "unit": "元"},
        ],
    )
    assert "__coke_full_scope AS" in sql
    assert 'SUM("金额")' in sql
    assert "LIMIT 5" not in sql.split("__coke_full_scope AS", 1)[1].split(") AS _t", 1)[0]


def test_should_auto_summarize_rules() -> None:
    scalar_meta = [
        {"column": "汇总值", "data_type": "NUMBER", "additive_type": "ADDITIVE"}
    ]
    multi_meta = [
        {"column": "产品名称", "data_type": "STRING"},
        {"column": "持仓份额", "data_type": "NUMBER", "additive_type": "SEMI_ADDITIVE"},
    ]
    assert should_auto_summarize([], multi_meta, False) is False
    assert should_auto_summarize([{"汇总值": 6}], scalar_meta, False) is False
    assert should_auto_summarize(
        [{"产品名称": "A", "持仓份额": 1}, {"产品名称": "B", "持仓份额": 2}],
        multi_meta,
        False,
    ) is True
    assert should_auto_summarize([{"汇总值": 6}], scalar_meta, True) is True
    assert result_profiler.resolve_rls_scope_text("admin") == FULL_AUTH_SCOPE_TEXT
