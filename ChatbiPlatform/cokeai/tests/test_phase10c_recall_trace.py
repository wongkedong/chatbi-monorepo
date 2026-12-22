"""Phase 10C Task 1 验收测试：确定性召回轨迹 recall_trace 与噪声列过滤清单。"""

from __future__ import annotations

import ast
import copy
import re
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) in sys.path:
    sys.path.remove(str(SERVICE_ROOT))
sys.path.insert(0, str(SERVICE_ROOT))

# 兼容与 cokecatalog 测试在同一次 pytest 进程中执行
_existing_app_modules = {
    name: module
    for name, module in list(sys.modules.items())
    if name == "app" or name.startswith("app.")
}
from prometheus_client import REGISTRY as _PROM_REGISTRY

for _collector, _names in list(_PROM_REGISTRY._collector_to_names.items()):
    if any(str(metric_name).startswith('chatbi_') for metric_name in _names):
        _PROM_REGISTRY.unregister(_collector)

_foreign_app_loaded = any(
    "cokeai" not in str(getattr(module, "__file__", "") or "").replace("\\", "/")
    for module in _existing_app_modules.values()
)
if _foreign_app_loaded:
    saved_foreign_modules = dict(_existing_app_modules)
    for name in list(_existing_app_modules):
        sys.modules.pop(name, None)
    from prometheus_client import REGISTRY as _PROM_REGISTRY

    for _collector, _names in list(_PROM_REGISTRY._collector_to_names.items()):
        if any(str(metric_name).startswith('chatbi_') for metric_name in _names):
            _PROM_REGISTRY.unregister(_collector)
    from app.config import get_settings
    from app.main import app
    from app.services import recall_service

    _cokeai_modules = {
        name: module
        for name, module in list(sys.modules.items())
        if name == "app" or name.startswith("app.")
    }
    for name in list(_cokeai_modules):
        sys.modules.pop(name, None)
    sys.modules.update(saved_foreign_modules)
else:
    from app.config import get_settings
    from app.main import app
    from app.services import recall_service

ALLOWED_CHANNELS = {
    "BM25_EXACT",
    "VECTOR_RERANK",
    "GROUP_EXPANSION",
    "VALUE_GROUNDING",
    "GRAPH_COMPLETION",
    "BUSINESS_RULE",
}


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
    additivity: str = "ADDITIVE",
    unit: str | None = None,
    entity_id: str = "ent_product",
    dict_id: str | None = None,
    ai_visible: bool = True,
    is_join_only: bool = False,
) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "pool_name": pool_name,
        "pool_desc": pool_desc or pool_name,
        "data_type": data_type,
        "unit": unit,
        "lock_level": "SOFT",
        "is_time_axis": is_time_axis,
        "synonyms": synonyms or [],
        "enum_values": enum_values,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": additivity,
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": pool_name,
        "entity_id": entity_id,
        "group_id": group_id,
        "dict_id": dict_id,
        "ai_visible": ai_visible,
        "is_join_only": is_join_only,
    }


DOMAINS: list[dict[str, Any]] = [
    {
        "domain_id": "dom_product",
        "domain_name": "产品域",
        "entity_name": "资管产品",
        "description": "产品基础信息、每日估值持仓、风险指标与基金经理分析",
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
    {
        "group_id": "grp_manager_team",
        "entity_id": "ent_manager",
        "group_name": "管理团队",
        "trigger_keywords": ["基金经理", "管理团队"],
        "sort_order": 4,
        "description": "产品基金经理信息",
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
    },
    {
        "entity_index_key": "idx_manager",
        "display_name": "基金经理",
        "entity_id": "ent_manager",
        "entity_name": "基金经理",
        "business_key_name": "经理工号",
        "domain_id": "dom_product",
        "records": [
            {"code": "M001", "name": "张三", "aliases": ["张经理"]},
        ],
    },
]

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
    ),
    _pool(
        "pool_prod_type",
        "产品类型",
        pool_desc="产品分类：权益类、固收类",
        group_id="grp_prod_basic",
        synonyms=["类型", "产品分类"],
        enum_values={"权益类": "01", "固收类": "02"},
        dict_id="dict_prod_type",
    ),
    _pool(
        "pool_prod_status",
        "产品状态",
        pool_desc="产品运作状态",
        group_id="grp_prod_basic",
        synonyms=["状态", "运作状态"],
        enum_values={"存续": "A", "已清算": "Z"},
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
        synonyms=["持仓", "份额", "持有份额"],
        additivity="SEMI_ADDITIVE_LAST",
        unit="份",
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
        "pool_manager_name",
        "基金经理",
        pool_desc="产品现任基金经理姓名",
        group_id="grp_manager_team",
        synonyms=["基金经理姓名", "经理"],
        entity_id="ent_manager",
    ),
    # 噪声列：JOIN_ONLY 物理外键列与 AI 不可见内部列均不得进入召回与 Prompt
    _pool(
        "pool_trade_prod_code",
        "产品代码",
        pool_desc="逐笔成交从表 prod_code 物理外键列（JOIN_ONLY）",
        group_id=None,
        synonyms=["prod_code"],
        ai_visible=False,
        is_join_only=True,
    ),
    _pool(
        "pool_internal_row_id",
        "内部行号",
        pool_desc="内部技术行号（AI 不可见）",
        group_id=None,
        synonyms=["行号", "row_id"],
        ai_visible=False,
    ),
]

DICTIONARIES: list[dict[str, Any]] = [
    {
        "dict_id": "dict_prod_type",
        "dict_name": "产品类型",
        "description": "产品分类标准字典",
        "items": [
            {
                "item_id": 1,
                "dict_id": "dict_prod_type",
                "logical_code": "01",
                "display_label": "权益类",
                "synonyms": ["权益型", "股票型"],
                "default_physical_value": "01",
                "overrides": [],
            },
            {
                "item_id": 2,
                "dict_id": "dict_prod_type",
                "logical_code": "02",
                "display_label": "固收类",
                "synonyms": ["固收型", "债券型"],
                "default_physical_value": "02",
                "overrides": [],
            },
        ],
    }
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
        "rule_prompt_text": "“存续产品”指当前仍在运作的产品。",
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
]


@pytest.fixture(autouse=True)
def recall_trace_snapshot() -> Iterator[None]:
    recall_service.reload_snapshot(
        domains=copy.deepcopy(DOMAINS),
        pools=copy.deepcopy(POOLS),
        few_shots=[],
        entities=copy.deepcopy(ENTITIES),
        broken_pools=[],
        dictionaries=copy.deepcopy(DICTIONARIES),
        master_value_sources=[],
        master_aliases=[],
        entity_relations=[],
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
            dictionaries=[],
            master_value_sources=[],
            master_aliases=[],
            entity_relations=[],
            field_groups=[],
            business_rules=[],
        )


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _assert_trace_contract(trace: dict[str, Any]) -> None:
    assert isinstance(trace, dict)
    for key in (
        "entities",
        "field_groups",
        "fields",
        "value_groundings",
        "business_rules",
        "filtered_noise",
    ):
        assert key in trace, f"recall_trace 缺少字段 {key}"
    assert trace["fields"], "recall_trace.fields 不应为空"
    for field in trace["fields"]:
        assert field["pool_id"]
        assert field["field_name"]
        assert field["field_role"] in {"METRIC", "DIMENSION", "TIME", "FORMULA"}
        assert field["source_channel"] in ALLOWED_CHANNELS
        assert str(field["reason"]).strip()
        assert re.search(r"[\u4e00-\u9fff]", field["reason"])
        assert isinstance(field["score"], (int, float))
    noise = trace["filtered_noise"]
    assert isinstance(noise["count"], int)
    assert isinstance(noise["samples"], list)
    assert len(noise["samples"]) <= 10


def test_generalized_question_produces_complete_recall_trace() -> None:
    context = recall_service.recall_with_context("查一下存续产品的风险情况", top_k=15)
    trace = context["recall_trace"]
    _assert_trace_contract(trace)

    field_ids = {field["pool_id"] for field in trace["fields"]}
    assert {"pool_max_drawdown", "pool_volatility"} <= field_ids
    channels = {field["source_channel"] for field in trace["fields"]}
    assert "GROUP_EXPANSION" in channels
    assert "BUSINESS_RULE" in channels

    group_ids = {group["group_id"] for group in trace["field_groups"]}
    assert "grp_prod_risk" in group_ids
    risk_group = next(
        group for group in trace["field_groups"] if group["group_id"] == "grp_prod_risk"
    )
    assert risk_group["group_name"] == "风险指标"
    assert risk_group["entity_name"] == "资管产品"
    assert "风险" in risk_group["reason"]

    rule_ids = {rule["rule_id"] for rule in trace["business_rules"]}
    assert {"rule_active_prod", "rule_latest_trade_date"} <= rule_ids
    for rule in trace["business_rules"]:
        assert rule["rule_name"]
        assert re.search(r"[\u4e00-\u9fff]", rule["reason"])

    entity_names = {entity["entity_name"] for entity in trace["entities"]}
    assert "资管产品" in entity_names

    noise = trace["filtered_noise"]
    assert noise["count"] == 2
    assert any("JOIN_ONLY" in sample for sample in noise["samples"])
    assert any("AI 不可见" in sample for sample in noise["samples"])
    for field in trace["fields"]:
        assert field["pool_id"] not in {"pool_trade_prod_code", "pool_internal_row_id"}


def test_dictionary_value_grounding_question_produces_grounding_trace() -> None:
    context = recall_service.recall_with_context(
        "查一下权益类产品的持仓份额", top_k=15
    )
    trace = context["recall_trace"]
    _assert_trace_contract(trace)

    groundings = trace["value_groundings"]
    assert groundings
    item = next(
        (entry for entry in groundings if entry["raw_text"] == "权益类"), None
    )
    assert item is not None
    assert item["field_name"] == "产品类型"
    assert item["source"] == "DICT_VALUE"
    assert item["reason"]

    type_field = next(
        field for field in trace["fields"] if field["pool_id"] == "pool_prod_type"
    )
    assert type_field["source_channel"] == "VALUE_GROUNDING"
    assert "权益类" in type_field["reason"]
    assert "产品类型" in type_field["reason"]

    holding_field = next(
        field for field in trace["fields"] if field["pool_id"] == "pool_holding_share"
    )
    assert holding_field["source_channel"] in ALLOWED_CHANNELS
    assert holding_field["field_role"] == "METRIC"


def test_cross_entity_question_records_multiple_entity_trace() -> None:
    context = recall_service.recall_with_context(
        "查一下产品代码、基金经理和持仓份额", top_k=15
    )
    trace = context["recall_trace"]
    _assert_trace_contract(trace)

    field_ids = {field["pool_id"] for field in trace["fields"]}
    assert {"pool_prod_code", "pool_manager_name", "pool_holding_share"} <= field_ids
    entity_names = {entity["entity_name"] for entity in trace["entities"]}
    assert {"资管产品", "基金经理"} <= entity_names
    manager_field = next(
        field for field in trace["fields"] if field["pool_id"] == "pool_manager_name"
    )
    assert manager_field["entity_name"] == "基金经理"
    assert manager_field["group_name"] == "管理团队"


def test_parse_dsl_endpoint_exposes_recall_trace() -> None:
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/semantic/parse-dsl",
            json={
                "trace_id": "phase10c-trace-test",
                "question": "查一下存续产品的风险情况",
                "top_k": 15,
            },
            headers=_internal_headers(),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        trace = payload["recall_trace"]
        _assert_trace_contract(trace)
        assert trace["filtered_noise"]["count"] == 2
        assert any(group["group_id"] == "grp_prod_risk" for group in trace["field_groups"])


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
