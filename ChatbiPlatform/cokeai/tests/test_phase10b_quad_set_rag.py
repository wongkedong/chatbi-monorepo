"""Phase 10B Task 1 验收测试：干净四件套、字段分组召回与业务口径规则匹配。"""

from __future__ import annotations

import ast
import asyncio
import copy
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.main import app
from app.services import (
    graph_completion,
    llm_service,
    prompt_builder,
    recall_service,
    rule_matcher,
    s2sql_prompt_builder,
)

DOMAINS: list[dict[str, Any]] = [
    {
        "domain_id": "dom_product",
        "domain_name": "产品域",
        "entity_name": "资管产品",
        "description": "产品基础信息、每日估值持仓与风险指标分析",
        "prompt_hints": "产品代码形如 Y001",
        "status": "ACTIVE",
    }
]

FIELD_GROUPS: list[dict[str, Any]] = [
    {
        "group_id": "grp_prod_basic",
        "entity_id": "ent_product",
        "group_name": "基本信息",
        "trigger_keywords": ["基本信息", "产品概况", "基础信息"],
        "sort_order": 1,
        "description": "产品主数据基础属性",
    },
    {
        "group_id": "grp_prod_val",
        "entity_id": "ent_product",
        "group_name": "估值与持仓",
        "trigger_keywords": ["估值", "净值", "持仓"],
        "sort_order": 2,
        "description": "产品每日估值与持仓数据",
    },
    {
        "group_id": "grp_prod_risk",
        "entity_id": "ent_product",
        "group_name": "风险指标",
        "trigger_keywords": ["风险", "风控", "回撤"],
        "sort_order": 3,
        "description": "产品收益风险与最大回撤",
    },
]

ENTITIES: list[dict[str, Any]] = [
    {
        "entity_index_key": "idx_product",
        "display_name": "资管产品",
        "entity_id": "ent_product",
        "entity_name": "资管产品",
        "business_key_name": "产品代码",
        "domain_id": "dom_product",
        "records": [
            {"code": "Y001", "name": "稳健成长1号", "aliases": ["稳健成长"]},
            {"code": "Y002", "name": "稳健双债", "aliases": ["稳健双债增强"]},
        ],
    }
]


def _pool(
    pool_id: str,
    pool_name: str,
    *,
    pool_desc: str = "",
    data_type: str = "STRING",
    group_id: str | None = None,
    synonyms: list[str] | None = None,
    enum_values: dict[str, str] | None = None,
    is_time_axis: bool = False,
    entity_index_key: str | None = None,
    additivity: str = "ADDITIVE",
    unit: str | None = None,
    ai_visible: bool = True,
    is_join_only: bool = False,
) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "pool_name": pool_name,
        "pool_desc": pool_desc,
        "data_type": data_type,
        "unit": unit,
        "lock_level": "HARD" if data_type != "NUMBER" else "SOFT",
        "is_time_axis": is_time_axis,
        "synonyms": synonyms or [],
        "enum_values": enum_values,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": additivity,
        "entity_index_key": entity_index_key,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": pool_name,
        "entity_id": "ent_product",
        "group_id": group_id,
        "ai_visible": ai_visible,
        "is_join_only": is_join_only,
    }


POOLS: list[dict[str, Any]] = [
    _pool(
        "pool_prod_code",
        "产品代码",
        pool_desc="资管产品主数据唯一业务主键，如 Y001",
        group_id="grp_prod_basic",
        synonyms=["产品编码", "产品编号"],
    ),
    _pool(
        "pool_prod_name",
        "产品名称",
        pool_desc="产品中文全称",
        group_id="grp_prod_basic",
        synonyms=["产品名", "名称"],
        entity_index_key="idx_product",
    ),
    _pool(
        "pool_prod_type",
        "产品类型",
        pool_desc="产品分类：权益类、固收类、混合类",
        group_id="grp_prod_basic",
        synonyms=["类型", "产品分类"],
        enum_values={"权益类": "01", "固收类": "02", "混合类": "03"},
    ),
    _pool(
        "pool_prod_status",
        "产品状态",
        pool_desc="产品运作状态",
        group_id="grp_prod_basic",
        synonyms=["状态", "运作状态"],
    ),
    _pool(
        "pool_trade_date",
        "交易日期",
        pool_desc="估值与持仓数据的交易日",
        data_type="DATE",
        group_id="grp_prod_val",
        synonyms=["日期", "交易日"],
        is_time_axis=True,
    ),
    _pool(
        "pool_holding_share",
        "持仓份额",
        pool_desc="产品持有份额数量（份）",
        data_type="NUMBER",
        group_id="grp_prod_val",
        synonyms=["持仓", "份额", "持仓数量"],
        additivity="SEMI_ADDITIVE_LAST",
        unit="份",
    ),
    _pool(
        "pool_nav",
        "单位净值",
        pool_desc="产品单位净值",
        data_type="NUMBER",
        group_id="grp_prod_val",
        synonyms=["净值"],
        additivity="NON_ADDITIVE",
        unit="元",
    ),
    _pool(
        "pool_aum",
        "资产净值",
        pool_desc="产品资产净值合计",
        data_type="NUMBER",
        group_id="grp_prod_val",
        synonyms=["资产规模"],
        additivity="SEMI_ADDITIVE_LAST",
        unit="元",
    ),
    _pool(
        "pool_max_drawdown",
        "最大回撤",
        pool_desc="产品区间最大回撤（%）",
        data_type="NUMBER",
        group_id="grp_prod_risk",
        synonyms=["回撤", "最大回撤率"],
        additivity="NON_ADDITIVE",
        unit="%",
    ),
    _pool(
        "pool_volatility",
        "年化波动率",
        pool_desc="产品收益年化波动率（%）",
        data_type="NUMBER",
        group_id="grp_prod_risk",
        synonyms=["波动率", "年化波动"],
        additivity="NON_ADDITIVE",
        unit="%",
    ),
    _pool(
        "pool_return_1m",
        "近1月收益率",
        pool_desc="产品近一个月收益率（%）",
        data_type="NUMBER",
        group_id="grp_prod_risk",
        synonyms=["近1月收益", "月收益率"],
        additivity="NON_ADDITIVE",
        unit="%",
    ),
    # 从表 JOIN_ONLY 噪声外键列：严禁出现在召回与 Prompt 中
    _pool(
        "pool_trade_prod_code",
        "产品代码",
        pool_desc="逐笔成交从表 prod_code 物理外键列（JOIN_ONLY）",
        group_id=None,
        synonyms=["产品代码", "prod_code"],
        is_join_only=True,
        ai_visible=False,
    ),
    # ai_visible=False 内部技术列：同样严禁进入召回与 Prompt
    _pool(
        "pool_internal_row_id",
        "内部行号",
        pool_desc="内部技术行号（AI 不可见）",
        group_id=None,
        synonyms=["行号", "row_id"],
        ai_visible=False,
    ),
]

BUSINESS_RULES: list[dict[str, Any]] = [
    {
        "rule_id": "rule_active_prod",
        "rule_name": "存续产品",
        "rule_type": "NAMED_FILTER",
        "domain_id": "dom_product",
        "entity_id": "ent_product",
        "trigger_keywords": ["存续产品", "在运作产品", "存续"],
        "filter_expr_json": {
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_status", "op": "EQ", "value": "存续"}
            ],
        },
        "rule_prompt_text": "“存续产品”指当前仍在运作的产品（存续状态为存续），排除已清算、终止或募集失败的产品；用户询问存续/在运作产品时自动附加该过滤口径。",
        "is_active": True,
    },
    {
        "rule_id": "rule_latest_trade_date",
        "rule_name": "未指定日期默认最新交易日",
        "rule_type": "DEFAULT_SCOPE",
        "domain_id": "dom_product",
        "entity_id": "ent_product",
        "trigger_keywords": ["最新交易日", "未指定日期", "默认日期"],
        "filter_expr_json": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "rule_prompt_text": "查询产品估值或持仓指标且用户未指定日期范围时，默认锁定最新交易日（MAX(trade_date)）的时点数据。",
        "is_active": True,
    },
    {
        "rule_id": "rule_ytd_convention",
        "rule_name": "今年以来 YTD 统计口径",
        "rule_type": "TERM_CONVENTION",
        "domain_id": "dom_product",
        "entity_id": None,
        "trigger_keywords": ["今年以来", "YTD", "年内收益"],
        "filter_expr_json": {
            "term": "YTD",
            "time_pool_id": "pool_trade_date",
            "start": "YEAR_START",
            "end": "LATEST_TRADE_DATE",
        },
        "rule_prompt_text": "“今年以来 / YTD”统计口径指从当年 1 月 1 日（或当年首个交易日）起至最新交易日的累计表现。",
        "is_active": True,
    },
    {
        "rule_id": "rule_inactive_hidden",
        "rule_name": "已停用规则",
        "rule_type": "NAMED_FILTER",
        "domain_id": "dom_product",
        "entity_id": "ent_product",
        "trigger_keywords": ["停用测试词"],
        "filter_expr_json": {
            "conditions": [
                {"pool_id": "pool_prod_type", "op": "EQ", "value": "权益类"}
            ]
        },
        "rule_prompt_text": "该规则已停用，不得触发。",
        "is_active": False,
    },
]


@pytest.fixture(autouse=True)
def quad_snapshot() -> Iterator[None]:
    recall_service.reload_snapshot(
        domains=copy.deepcopy(DOMAINS),
        pools=copy.deepcopy(POOLS),
        few_shots=[],
        entities=copy.deepcopy(ENTITIES),
        broken_pools=[],
        field_groups=copy.deepcopy(FIELD_GROUPS),
        business_rules=copy.deepcopy(BUSINESS_RULES),
    )
    try:
        yield
    finally:
        recall_service.reload_snapshot(
            domains=[],
            pools=[],
            few_shots=[],
            entities=[],
            broken_pools=[],
            field_groups=[],
            business_rules=[],
        )


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _recall_context(question: str, top_k: int = 15) -> dict[str, Any]:
    return recall_service.recall_with_context(question, top_k=top_k)


def _prompt_with_context(question: str) -> dict[str, Any]:
    return prompt_builder.build_prompt_for_question(question, prompt_mode="FULL", top_k=15)


def test_noise_columns_are_isolated_from_recall_and_prompt() -> None:
    context = _recall_context("查一下产品代码和产品持仓份额情况")
    recalled_ids = [item["pool_id"] for item in context["pools"]]
    assert "pool_prod_code" in recalled_ids
    assert "pool_trade_prod_code" not in recalled_ids
    assert "pool_internal_row_id" not in recalled_ids
    assert context["filtered_noise_count"] == 2
    assert "pool_trade_prod_code" not in {
        pool["pool_id"] for pool in recall_service.get_catalog().values()
    }

    prompt = _prompt_with_context("查一下各产品的产品代码和持仓份额")
    system_prompt = prompt["system_prompt"]
    assert "pool_trade_prod_code" not in system_prompt
    assert "pool_internal_row_id" not in system_prompt
    assert "产品代码" in system_prompt
    assert "pool_prod_code" in system_prompt
    assert prompt["filtered_noise_count"] == 2

    s2sql_prompt = s2sql_prompt_builder.build_s2sql_prompt(
        "查一下各产品的产品代码和持仓份额",
        recall_service.recall_pools("查一下各产品的产品代码和持仓份额", top_k=15),
    )
    assert "pool_trade_prod_code" not in s2sql_prompt["system_prompt"]
    assert "pool_internal_row_id" not in s2sql_prompt["system_prompt"]
    assert "pool_prod_code" in s2sql_prompt["system_prompt"]

    # 即使调用方误传噪声池，Prompt 构造层也必须再次硬过滤
    raw_pools = copy.deepcopy(POOLS)
    direct_prompt = prompt_builder.build_prompt(
        "产品代码",
        raw_pools,
        triggered_rules=[],
        matched_field_groups=[],
    )
    assert "pool_trade_prod_code" not in direct_prompt["system_prompt"]


def test_risk_topic_field_group_recall_pulls_drawdown_and_volatility() -> None:
    question = "看看稳健成长1号的风险情况"
    context = _recall_context(question)
    pool_ids = [item["pool_id"] for item in context["pools"]]
    assert "pool_max_drawdown" in pool_ids
    assert "pool_volatility" in pool_ids
    assert "pool_return_1m" in pool_ids
    assert "pool_trade_prod_code" not in pool_ids
    group_ids = [group["group_id"] for group in context["matched_field_groups"]]
    assert "grp_prod_risk" in group_ids
    risk_group = next(
        group
        for group in context["matched_field_groups"]
        if group["group_id"] == "grp_prod_risk"
    )
    assert "pool_max_drawdown" in risk_group["pool_ids"]
    assert "pool_volatility" in risk_group["pool_ids"]

    prompt = _prompt_with_context(question)
    system_prompt = prompt["system_prompt"]
    assert "grp_prod_risk" in [
        group["group_id"] for group in prompt["matched_field_groups"]
    ]
    assert "风险指标" in system_prompt
    assert "最大回撤" in system_prompt
    assert "年化波动率" in system_prompt
    assert "实体" in system_prompt
    assert "资管产品" in system_prompt
    assert "实体关系白名单" in system_prompt or "关系" in system_prompt

    result = asyncio.run(
        llm_service.parse_dsl_with_intent(
            question,
            recalled_pools=context["pools"],
            domains=context["domains"],
            few_shots=[],
            engine_mode="DSL",
        )
    )
    assert result.dsl.status == "READY"
    selected = {item.pool_id for item in result.dsl.select}
    assert {"pool_max_drawdown", "pool_volatility"} <= selected
    assert "grp_prod_risk" in {
        group["group_id"] for group in result.dsl.matched_field_groups
    }
    assert result.dsl.filtered_noise_count == 2


def test_named_filter_and_default_scope_rules_flow_into_dsl_and_s2sql_prompt() -> None:
    question = "查一下存续产品的最新持仓"
    context = _recall_context(question)
    triggered_ids = [rule["rule_id"] for rule in context["triggered_rules"]]
    assert "rule_active_prod" in triggered_ids
    assert "rule_latest_trade_date" in triggered_ids
    assert "rule_inactive_hidden" not in triggered_ids
    matched_rule = next(
        rule for rule in context["triggered_rules"] if rule["rule_id"] == "rule_active_prod"
    )
    assert matched_rule["rule_type"] == "NAMED_FILTER"
    assert matched_rule["filter_expr_json"]["conditions"][0]["pool_id"] == "pool_prod_status"

    result = asyncio.run(
        llm_service.parse_dsl_with_intent(
            question,
            recalled_pools=context["pools"],
            domains=context["domains"],
            few_shots=[],
            engine_mode="DSL",
        )
    )
    assert result.dsl.status == "READY"
    assert {"rule_active_prod", "rule_latest_trade_date"} <= {
        rule["rule_id"] for rule in result.dsl.triggered_rules
    }
    status_condition = next(
        (
            condition
            for condition in result.dsl.filters.conditions
            if condition.pool_id == "pool_prod_status"
        ),
        None,
    )
    assert status_condition is not None
    assert status_condition.value == ["存续"]
    assert result.dsl.time_range is not None
    assert result.dsl.time_range.type == "LATEST"
    assert result.dsl.time_range.time_pool_id == "pool_trade_date"
    assert "pool_holding_share" in {item.pool_id for item in result.dsl.select}

    dsl_prompt = _prompt_with_context(question)
    system_prompt = dsl_prompt["system_prompt"]
    assert "Business Rules" in system_prompt
    assert "业务口径与规则" in system_prompt
    assert "命名筛选" in system_prompt
    assert "存续产品" in system_prompt
    assert "最新交易日" in system_prompt
    assert "pool_prod_status" in system_prompt
    assert "pool_trade_date" in system_prompt
    assert "pool_trade_prod_code" not in system_prompt

    s2sql_prompt = s2sql_prompt_builder.build_s2sql_prompt(
        question,
        context["pools"],
        domains=context["domains"],
    )
    s2sql_text = s2sql_prompt["system_prompt"]
    assert "业务口径与规则" in s2sql_text
    assert "存续产品" in s2sql_text
    assert "最新交易日" in s2sql_text
    assert "pool_prod_status" in s2sql_text
    assert "实体与字段分组" in s2sql_text
    assert "pool_trade_prod_code" not in s2sql_text
    assert {"rule_active_prod", "rule_latest_trade_date"} <= {
        rule["rule_id"] for rule in s2sql_prompt["triggered_rules"]
    }


def test_rule_matcher_explicit_time_and_inactive_rules() -> None:
    rules = rule_matcher.match_rules(
        "查一下存续产品 2026-12-01 的持仓份额",
        domains=DOMAINS,
        recalled_pools=POOLS[:8],
    )
    ids = {rule["rule_id"] for rule in rules}
    assert "rule_active_prod" in ids
    assert "rule_latest_trade_date" not in ids
    assert "rule_inactive_hidden" not in ids
    # 显式时间存在时不应触发默认口径
    assert not rule_matcher.has_explicit_time_condition("查一下最新持仓")
    assert rule_matcher.has_explicit_time_condition("查一下近5个交易日持仓")
    assert rule_matcher.has_explicit_time_condition("查一下2026-12-01持仓")


def test_debug_recall_endpoint_exposes_quad_set_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeEsClient:
        def close(self) -> None:
            return None

    def _identity_graph(pools: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        return {
            "pools": pools,
            "graph_completed": [],
            "relation_hints": [],
            "relation_hint": "",
            "paths": [],
        }

    monkeypatch.setattr(recall_service, "_create_es_client", lambda: _FakeEsClient())
    monkeypatch.setattr(recall_service, "_bm25_route", lambda *a, **k: [])
    monkeypatch.setattr(recall_service, "_vector_route", lambda *a, **k: [])
    monkeypatch.setattr(recall_service, "_value_route", lambda *a, **k: [])
    monkeypatch.setattr(graph_completion, "complete_topology", _identity_graph)

    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/rag/debug-recall",
            json={"question": "查一下存续产品的风险情况和最新持仓", "top_k": 15},
            headers=_internal_headers(),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["filtered_noise_count"] == 2
        assert "grp_prod_risk" in [
            group["group_id"] for group in payload["matched_field_groups"]
        ]
        assert {"rule_active_prod", "rule_latest_trade_date"} <= {
            rule["rule_id"] for rule in payload["triggered_rules"]
        }
        pool_ids = [item["pool_id"] for item in payload["final_results"]]
        assert "pool_max_drawdown" in pool_ids
        assert "pool_volatility" in pool_ids
        assert "pool_trade_prod_code" not in pool_ids
        assert "pool_internal_row_id" not in pool_ids


def test_cokeai_remains_zero_database_and_redis_direct() -> None:
    forbidden = {
        "psycopg",
        "psycopg2",
        "asyncpg",
        "sqlalchemy",
        "redis",
        "pymysql",
        "mysql",
        "clickhouse_driver",
        "clickhouse_connect",
        "pgvector",
    }
    app_root = SERVICE_ROOT / "app"
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            for module in modules:
                root = module.split(".", 1)[0].lower()
                if root in forbidden:
                    offenders.append(f"{path.relative_to(SERVICE_ROOT)}: {module}")
    assert offenders == [], offenders
