"""Phase 10B Task 2 验收测试：智能 0-JOIN 编译、业务规则强制落地与取数说明书透出。"""

from __future__ import annotations

import copy
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.models.dsl import QueryDSL
from app.services import (
    business_rule_engine as rule_engine,
    s2sql_translator,
    sql_compiler,
    sql_router,
)
from app.services.sql_router import route_query


class _FakeCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class _FakeConn:
    def __init__(self, meta: dict[str, Any]) -> None:
        self.meta = meta

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        text = " ".join(str(sql or "").lower().split())
        if "from meta_data_object" in text:
            return _FakeCursor(copy.deepcopy(list(self.meta["objects"].values())))
        if "from meta_field_pool" in text:
            return _FakeCursor(copy.deepcopy(list(self.meta["pools"].values())))
        if "from meta_pool_mapping" in text:
            return _FakeCursor(copy.deepcopy(self.meta["mapping_rows"]))
        if "from meta_join_edge" in text:
            return _FakeCursor(copy.deepcopy(self.meta["join_edges"]))
        if "from meta_datasource" in text:
            return _FakeCursor(copy.deepcopy(list(self.meta["datasources"].values())))
        if "from meta_entity_object_binding" in text:
            return _FakeCursor(copy.deepcopy(self.meta["binding_rows"]))
        if "from meta_entity_relation" in text:
            return _FakeCursor(copy.deepcopy(self.meta["relation_rows"]))
        if "from meta_entity " in text:
            return _FakeCursor(copy.deepcopy(list(self.meta["entities"].values())))
        if "from meta_rls_rule" in text:
            return _FakeCursor(copy.deepcopy(list(self.meta["rls_rules"].values())))
        if "from meta_business_rule" in text:
            return _FakeCursor(copy.deepcopy(self.meta["business_rule_rows"]))
        return _FakeCursor([])

    def close(self) -> None:
        return None


def _pool(
    pool_id: str,
    pool_name: str,
    *,
    data_type: str = "STRING",
    lock_level: str = "SOFT",
    is_time_axis: bool = False,
    additivity: str = "ADDITIVE",
) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "pool_name": pool_name,
        "pool_desc": pool_name,
        "data_type": data_type,
        "unit": "份" if data_type == "NUMBER" else None,
        "lock_level": lock_level,
        "is_time_axis": is_time_axis,
        "synonyms": [],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": additivity,
        "entity_id": "ent_product",
        "dict_id": None,
        "masking_rule": "NONE",
        "unmask_roles": [],
    }


def _build_meta(
    *,
    snapshot_has_manager: bool = False,
    snapshot_rls_policy: str | None = None,
) -> dict[str, Any]:
    snapshot_columns = (
        "prod_code, trade_date, holding_share, nav, aum, manager_id"
        if snapshot_has_manager
        else "prod_code, trade_date, holding_share, nav, aum"
    )
    objects = {
        "obj_prod_master": {
            "obj_id": "obj_prod_master",
            "obj_name": "产品主数据",
            "obj_desc": "产品主数据锚点表",
            "table_name": "dwd_prod_info",
            "sql_template": (
                "SELECT prod_code, prod_name, prod_type, status, manager_id, manager_name "
                "FROM dwd_prod_info"
            ),
            "grain": "PRODUCT",
            "layer_weight": 1,
            "latest_biz_date": None,
            "rls_policy_key": "rls_fund_manager",
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
        "obj_prod_valuation": {
            "obj_id": "obj_prod_valuation",
            "obj_name": "产品每日估值持仓",
            "obj_desc": "产品每日估值与持仓份额快照表",
            "table_name": "dws_prod_val_daily",
            "sql_template": f"SELECT {snapshot_columns} FROM dws_prod_val_daily",
            "grain": "PRODUCT_DATE",
            "layer_weight": 2,
            "latest_biz_date": date(2026, 12, 18),
            "rls_policy_key": snapshot_rls_policy,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
    }
    pools = {
        pool["pool_id"]: pool
        for pool in [
            _pool("pool_prod_code", "产品代码"),
            _pool("pool_prod_name", "产品名称", lock_level="HARD"),
            _pool("pool_prod_status", "产品状态"),
            _pool("pool_manager_name", "基金经理", lock_level="HARD"),
            _pool(
                "pool_holding_share",
                "持仓份额",
                data_type="NUMBER",
                lock_level="HARD",
                additivity="SEMI_ADDITIVE_LAST",
            ),
            _pool(
                "pool_nav",
                "单位净值",
                data_type="NUMBER",
                lock_level="HARD",
                additivity="NON_ADDITIVE",
            ),
            _pool(
                "pool_trade_date",
                "交易日期",
                data_type="DATE",
                is_time_axis=True,
            ),
        ]
    }
    mapping_rows = [
        {
            "mapping_id": 1,
            "pool_id": "pool_prod_code",
            "obj_id": "obj_prod_master",
            "field_name": "prod_code",
            "is_primary": True,
        },
        {
            "mapping_id": 2,
            "pool_id": "pool_prod_code",
            "obj_id": "obj_prod_valuation",
            "field_name": "prod_code",
            "is_primary": False,
        },
        {
            "mapping_id": 3,
            "pool_id": "pool_prod_name",
            "obj_id": "obj_prod_master",
            "field_name": "prod_name",
            "is_primary": True,
        },
        {
            "mapping_id": 4,
            "pool_id": "pool_prod_status",
            "obj_id": "obj_prod_master",
            "field_name": "status",
            "is_primary": True,
        },
        {
            "mapping_id": 5,
            "pool_id": "pool_manager_name",
            "obj_id": "obj_prod_master",
            "field_name": "manager_name",
            "is_primary": True,
        },
        {
            "mapping_id": 6,
            "pool_id": "pool_holding_share",
            "obj_id": "obj_prod_valuation",
            "field_name": "holding_share",
            "is_primary": True,
        },
        {
            "mapping_id": 7,
            "pool_id": "pool_nav",
            "obj_id": "obj_prod_valuation",
            "field_name": "nav",
            "is_primary": True,
        },
        {
            "mapping_id": 8,
            "pool_id": "pool_trade_date",
            "obj_id": "obj_prod_valuation",
            "field_name": "trade_date",
            "is_primary": True,
        },
    ]
    mappings_by_pool: dict[str, list[dict[str, Any]]] = {}
    mapping_lookup: dict[tuple[str, str], str] = {}
    for row in mapping_rows:
        mappings_by_pool.setdefault(row["pool_id"], []).append(row)
        mapping_lookup.setdefault((row["pool_id"], row["obj_id"]), row["field_name"])

    entities = {
        "ent_product": {
            "entity_id": "ent_product",
            "entity_name": "资管产品",
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
            "business_key_type": "STRING",
            "display_field_name": "产品名称",
            "domain_id": "dom_product",
            "is_active": True,
        }
    }
    binding_rows = [
        {
            "binding_id": 1,
            "entity_id": "ent_product",
            "object_id": "obj_prod_master",
            "datasource_id": "ds_default_pg",
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
            "grain_cols": [],
            "grain_cols_json": [],
        },
        {
            "binding_id": 2,
            "entity_id": "ent_product",
            "object_id": "obj_prod_valuation",
            "datasource_id": "ds_default_pg",
            "binding_role": "SNAPSHOT",
            "business_key_col": "prod_code",
            "grain_cols": ["trade_date"],
            "grain_cols_json": ["trade_date"],
        },
    ]
    rls_rules = {
        "rls_fund_manager": {
            "policy_key": "rls_fund_manager",
            "rule_name": "基金经理数据权限隔离",
            "filter_expr": "manager_id IN (:allowed_values)",
            "is_active": True,
            "status": "ACTIVE",
            "allow_bypass_roles": ["ADMIN"],
            "user_attr_key": "allowed_manager_ids",
            "value_type": "STRING",
        }
    }
    business_rule_rows = [
        {
            "rule_id": "rule_active_prod",
            "rule_name": "存续产品",
            "rule_type": "NAMED_FILTER",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["存续产品", "存续"],
            "filter_expr_json": {
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_prod_status", "op": "EQ", "value": "存续"}
                ],
            },
            "rule_prompt_text": "“存续产品”指当前仍在运作的产品（存续状态为存续）。",
            "is_active": True,
        },
        {
            "rule_id": "rule_latest_trade_date",
            "rule_name": "未指定日期默认最新交易日",
            "rule_type": "DEFAULT_SCOPE",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["最新交易日", "未指定日期"],
            "filter_expr_json": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "rule_prompt_text": "未指定日期时默认锁定最新交易日。",
            "is_active": True,
        },
        {
            "rule_id": "rule_status_default",
            "rule_name": "默认仅存续产品",
            "rule_type": "DEFAULT_SCOPE",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["默认存续"],
            "filter_expr_json": {
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_prod_status", "op": "EQ", "value": "存续"}
                ],
            },
            "rule_prompt_text": "产品默认口径仅统计存续产品。",
            "is_active": True,
        },
        {
            "rule_id": "rule_ytd_convention",
            "rule_name": "今年以来 YTD 统计口径",
            "rule_type": "TERM_CONVENTION",
            "domain_id": "dom_product",
            "entity_id": None,
            "trigger_keywords": ["今年以来", "YTD"],
            "filter_expr_json": {"term": "YTD"},
            "rule_prompt_text": "YTD 指年初至最新交易日。",
            "is_active": True,
        },
    ]
    return {
        "objects": objects,
        "pools": pools,
        "mapping_rows": mapping_rows,
        "mappings_by_pool": mappings_by_pool,
        "mapping_lookup": mapping_lookup,
        "join_edges": [],
        "datasources": {
            "ds_default_pg": {
                "ds_id": "ds_default_pg",
                "ds_name": "默认数据仓库 PostgreSQL",
                "dialect": "postgres",
            }
        },
        "entities": entities,
        "binding_rows": binding_rows,
        "relation_rows": [],
        "rls_rules": rls_rules,
        "business_rule_rows": business_rule_rows,
        "business_rules": rule_engine.normalize_rules(business_rule_rows),
    }


def _install(monkeypatch: pytest.MonkeyPatch, meta: dict[str, Any]) -> None:
    monkeypatch.setattr(sql_router, "get_meta_conn", lambda: _FakeConn(meta))
    monkeypatch.setattr(s2sql_translator, "get_meta_conn", lambda: _FakeConn(meta))
    monkeypatch.setattr(
        sql_compiler, "_load_metadata", lambda: copy.deepcopy(meta)
    )
    monkeypatch.setattr(
        s2sql_translator,
        "_load_metadata",
        lambda: {
            "objects": copy.deepcopy(meta["objects"]),
            "pools": copy.deepcopy(meta["pools"]),
            "mappings": copy.deepcopy(meta["mapping_rows"]),
            "rls_rules": {
                key: copy.deepcopy(rule)
                for key, rule in meta["rls_rules"].items()
                if rule.get("is_active", True)
            },
            "datasources": copy.deepcopy(meta["datasources"]),
            "business_rules": copy.deepcopy(meta["business_rule_rows"]),
        },
    )


def _rule(meta: dict[str, Any], rule_id: str) -> dict[str, Any]:
    return copy.deepcopy(
        next(rule for rule in meta["business_rule_rows"] if rule["rule_id"] == rule_id)
    )


def test_smart_0join_admin_single_snapshot_for_dsl_and_s2sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _build_meta()
    _install(monkeypatch, meta)
    question = "按产品代码看昨日持仓份额前 10"
    dsl = QueryDSL(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    plan_admin = route_query(dsl, "admin", question=question)
    assert plan_admin.join_strategy == "SMART_0_JOIN"
    assert plan_admin.objects == ["obj_prod_valuation"]
    assert plan_admin.joins == []
    assert plan_admin.effective_mappings["pool_prod_code"]["obj_id"] == "obj_prod_valuation"
    assert "智能单表优化" in (plan_admin.join_strategy_reason or "")

    compiled = sql_compiler.compile_sql(dsl, plan_admin, "admin")
    assert "JOIN" not in compiled.sql.upper()
    assert "cte_obj_prod_valuation" in compiled.sql
    assert "cte_obj_prod_master" not in compiled.sql
    card = compiled.caliber_card
    assert card["join_strategy"] == "SMART_0_JOIN"
    assert "智能" in card["join_strategy_reason"]
    assert card["triggered_rules"] == []
    assert card["is_downgraded"] is True
    assert card["effective_date"] == "2026-12-18"

    s2sql = (
        "SELECT pool_prod_code, SUM(pool_holding_share) AS holding_share "
        "FROM ontology GROUP BY pool_prod_code ORDER BY pool_prod_code LIMIT 10"
    )
    translated = s2sql_translator.translate_s2sql(
        s2sql, "admin", question=question, limit=10
    )
    assert "JOIN" not in translated.sql.upper()
    assert "cte_obj_prod_master" not in translated.sql
    assert "cte_obj_prod_valuation" in translated.sql
    assert translated.caliber_card["join_strategy"] == "SMART_0_JOIN"
    assert "智能" in (translated.caliber_card["join_strategy_reason"] or "")
    assert translated.route_plan is not None
    assert translated.route_plan.join_strategy == "SMART_0_JOIN"


def test_anchor_join_when_query_requires_master_attribute_in_both_engines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _build_meta()
    _install(monkeypatch, meta)
    question = "按产品代码和产品名称看昨日持仓份额前 10"
    dsl = QueryDSL(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    plan = route_query(dsl, "admin", question=question)
    assert plan.join_strategy == "ANCHOR_JOIN"
    assert plan.snapshot_object_id is None
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation"}
    assert len(plan.joins) == 1
    assert plan.effective_mappings["pool_prod_code"]["obj_id"] == "obj_prod_master"
    assert plan.effective_mappings["pool_prod_code"]["field_name"] == "prod_code"
    assert "主表" in (plan.join_strategy_reason or "") or "Anchor" in (
        plan.join_strategy_reason or ""
    )

    compiled = sql_compiler.compile_sql(dsl, plan, "admin")
    sql_upper = compiled.sql.upper()
    assert "JOIN" in sql_upper
    assert "cte_obj_prod_master" in compiled.sql
    assert "cte_obj_prod_valuation" in compiled.sql
    assert 'cte_obj_prod_master."prod_code"' in compiled.sql
    card = compiled.caliber_card
    assert card["join_strategy"] == "ANCHOR_JOIN"
    assert card["is_downgraded"] is False

    s2sql = (
        "SELECT pool_prod_code, pool_prod_name, SUM(pool_holding_share) "
        "FROM ontology GROUP BY pool_prod_code, pool_prod_name ORDER BY pool_prod_code LIMIT 10"
    )
    translated = s2sql_translator.translate_s2sql(
        s2sql, "admin", question=question, limit=10
    )
    t_upper = translated.sql.upper()
    assert "JOIN" in t_upper
    assert "cte_obj_prod_master" in translated.sql
    assert "cte_obj_prod_valuation" in translated.sql
    assert 'cte_obj_prod_master."prod_code" AS "pool_prod_code"' in translated.sql
    assert translated.caliber_card["join_strategy"] == "ANCHOR_JOIN"
    assert translated.route_plan is not None
    assert translated.route_plan.join_strategy == "ANCHOR_JOIN"


def test_rls_manager_forces_anchor_join_and_zero_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _build_meta(snapshot_has_manager=False, snapshot_rls_policy=None)
    _install(monkeypatch, meta)
    question = "按产品代码看昨日持仓份额前 10"
    dsl = QueryDSL(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        order_by=[{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        limit=10,
    )
    # 无主表 RLS 限制的 admin 可走 SMART_0_JOIN
    admin_plan = route_query(dsl, "admin", question=question)
    assert admin_plan.join_strategy == "SMART_0_JOIN"
    admin_compiled = sql_compiler.compile_sql(dsl, admin_plan, "admin")
    assert "JOIN" not in admin_compiled.sql.upper()

    # 切换为受 RLS 约束的基金经理：快照表无 manager_id 且无同等 RLS 策略，必须回退 Anchor JOIN
    mgr_plan = route_query(dsl, "mgr_a", question=question)
    assert mgr_plan.join_strategy == "ANCHOR_JOIN"
    assert set(mgr_plan.objects) == {"obj_prod_master", "obj_prod_valuation"}
    assert mgr_plan.effective_mappings["pool_prod_code"]["obj_id"] == "obj_prod_master"

    mgr_compiled = sql_compiler.compile_sql(dsl, mgr_plan, "mgr_a")
    mgr_sql_upper = mgr_compiled.sql.upper()
    assert "JOIN" in mgr_sql_upper
    assert "cte_obj_prod_master" in mgr_compiled.sql
    assert "MANAGER_ID IN ('MGR_A')" in mgr_sql_upper
    assert mgr_compiled.caliber_card["rls_scope"] == "manager_id IN ('MGR_A')"
    assert mgr_compiled.caliber_card["join_strategy"] == "ANCHOR_JOIN"

    # 即便路由计划来自 admin，编译期安全复验也必须自动回退 Anchor JOIN，0 越权
    revalidated = sql_compiler.compile_sql(dsl, admin_plan, "mgr_a")
    assert "JOIN" in revalidated.sql.upper()
    assert "cte_obj_prod_master" in revalidated.sql
    assert "MANAGER_ID IN ('MGR_A')" in revalidated.sql.upper()
    assert revalidated.caliber_card["join_strategy"] == "ANCHOR_JOIN"

    s2sql = (
        "SELECT pool_prod_code, SUM(pool_holding_share) AS holding_share "
        "FROM ontology GROUP BY pool_prod_code ORDER BY pool_prod_code LIMIT 10"
    )
    translated = s2sql_translator.translate_s2sql(
        s2sql, "mgr_a", question=question, limit=10
    )
    assert "JOIN" in translated.sql.upper()
    assert "cte_obj_prod_master" in translated.sql
    assert "MANAGER_ID IN ('MGR_A')" in translated.sql.upper()
    assert translated.caliber_card["join_strategy"] == "ANCHOR_JOIN"


def test_rls_column_missing_on_snapshot_forces_anchor_even_if_policy_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _build_meta(
        snapshot_has_manager=False,
        snapshot_rls_policy="rls_fund_manager",
    )
    _install(monkeypatch, meta)
    dsl = QueryDSL(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=10,
    )
    plan = route_query(dsl, "mgr_a")
    assert plan.join_strategy == "ANCHOR_JOIN"
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation"}


def test_default_scope_rule_missing_condition_auto_injected_and_anchor_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _build_meta()
    _install(monkeypatch, meta)
    triggered = [
        _rule(meta, "rule_status_default"),
        _rule(meta, "rule_latest_trade_date"),
    ]
    question = "查一下存续产品的持仓份额"
    dsl = QueryDSL(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        limit=10,
        triggered_rules=triggered,
    )
    plan = route_query(dsl, "admin", question=question)
    # 规则依赖仅主表存在的 pool_prod_status，前置条件 3 不满足 → ANCHOR_JOIN
    assert plan.join_strategy == "ANCHOR_JOIN"
    assert set(plan.objects) == {"obj_prod_master", "obj_prod_valuation"}
    assert "pool_prod_status" in plan.required_pools

    compiled = sql_compiler.compile_sql(dsl, plan, "admin")
    assert "JOIN" in compiled.sql.upper()
    assert 'cte_obj_prod_master."status" = \'存续\'' in compiled.sql
    assert "\"trade_date\" = '2026-12-18'" in compiled.sql
    card = compiled.caliber_card
    assert card["join_strategy"] == "ANCHOR_JOIN"
    assert {rule["rule_id"] for rule in card["triggered_rules"]} >= {
        "rule_status_default",
        "rule_latest_trade_date",
    }
    injected = card["rule_enforcements"]["injected_filters"]
    assert [item["pool_id"] for item in injected] == ["pool_prod_status"]
    assert any(
        filter_item.get("source") == "RULE"
        and filter_item["pool_id"] == "pool_prod_status"
        for filter_item in card["applied_filters"]
    )
    assert card["time_range"]["type"] == "LATEST"

    s2sql = (
        "SELECT pool_prod_code, SUM(pool_holding_share) AS holding_share "
        "FROM ontology GROUP BY pool_prod_code ORDER BY pool_prod_code LIMIT 10"
    )
    translated = s2sql_translator.translate_s2sql(
        s2sql,
        "admin",
        question=question,
        triggered_rules=triggered,
        limit=10,
    )
    assert "JOIN" in translated.sql.upper()
    assert "pool_prod_status" in translated.sql
    assert "'存续'" in translated.sql
    assert "\"trade_date\" = '2026-12-18'" in translated.sql
    assert translated.caliber_card["join_strategy"] == "ANCHOR_JOIN"
    assert {rule["rule_id"] for rule in translated.caliber_card["triggered_rules"]} >= {
        "rule_status_default",
        "rule_latest_trade_date",
    }
    assert any(
        item["pool_id"] == "pool_prod_status"
        for item in translated.caliber_card["rule_enforcements"]["injected_filters"]
    )


def test_named_filter_rule_auto_injected_in_dsl_and_s2sql_prompt_matched_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = _build_meta()
    _install(monkeypatch, meta)
    question = "查一下存续产品的最新持仓份额"
    triggered = [
        _rule(meta, "rule_active_prod"),
        _rule(meta, "rule_latest_trade_date"),
    ]
    dsl = QueryDSL(
        status="READY",
        select=[
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        time_range={"time_pool_id": "pool_trade_date", "type": "LATEST"},
        limit=10,
        triggered_rules=triggered,
    )
    plan = route_query(dsl, "admin", question=question)
    assert plan.join_strategy == "ANCHOR_JOIN"
    compiled = sql_compiler.compile_sql(dsl, plan, "admin")
    assert 'cte_obj_prod_master."status" = \'存续\'' in compiled.sql
    assert {rule["rule_id"] for rule in compiled.caliber_card["triggered_rules"]} >= {
        "rule_active_prod",
        "rule_latest_trade_date",
    }
    assert all(
        {"rule_name", "rule_type", "rule_prompt_text"}
        <= set(rule.keys())
        for rule in compiled.caliber_card["triggered_rules"]
    )

    s2sql = (
        "SELECT pool_prod_code, SUM(pool_holding_share) AS holding_share "
        "FROM ontology GROUP BY pool_prod_code LIMIT 10"
    )
    # 不显式传入 triggered_rules，S2SQL 翻译器按问句与元数据规则快照自动匹配
    translated = s2sql_translator.translate_s2sql(
        s2sql, "admin", question=question, limit=10
    )
    assert "pool_prod_status" in translated.sql
    assert "'存续'" in translated.sql
    assert "JOIN" in translated.sql.upper()
    rule_ids = {rule["rule_id"] for rule in translated.caliber_card["triggered_rules"]}
    assert "rule_active_prod" in rule_ids
    assert "rule_latest_trade_date" in rule_ids
    assert "rule_ytd_convention" in rule_ids
    assert translated.caliber_card["join_strategy"] == "ANCHOR_JOIN"


def test_caliber_card_model_exposes_triggered_rules_and_join_strategy() -> None:
    from app.models.query import CaliberCard

    card = CaliberCard(
        triggered_rules=[{"rule_id": "rule_active_prod", "rule_name": "存续产品"}],
        join_strategy="SMART_0_JOIN",
        join_strategy_reason="已启用智能单表优化，免除主表冗余关联",
    )
    assert card.triggered_rules[0]["rule_name"] == "存续产品"
    assert card.join_strategy == "SMART_0_JOIN"
    payload = card.model_dump(mode="json")
    assert payload["join_strategy"] == "SMART_0_JOIN"
    assert payload["triggered_rules"][0]["rule_id"] == "rule_active_prod"
