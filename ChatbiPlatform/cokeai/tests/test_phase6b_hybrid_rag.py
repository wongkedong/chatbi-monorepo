"""Phase 6B Task 3 验收测试：三路混合检索 + RRF 融合 + Rerank + 关系网图拓扑补全。"""

from __future__ import annotations

import copy
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from elasticsearch import Elasticsearch, NotFoundError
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
_foreign_app_loaded = any(
    "cokeai" not in str(getattr(module, "__file__", "") or "").replace("\\", "/")
    for module in _existing_app_modules.values()
)
if _foreign_app_loaded:
    saved_foreign_modules = dict(_existing_app_modules)
    for name in list(_existing_app_modules):
        sys.modules.pop(name, None)
    from app.config import get_settings
    from app.main import app
    from app.services import (
        embedding_service,
        graph_completion,
        recall_service,
        reranker_service,
    )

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
    from app.services import (
        embedding_service,
        graph_completion,
        recall_service,
        reranker_service,
    )

TEST_INDEX = "coke_semantic_p6b3_test"
ACTIVE_ALIAS = "coke_semantic_active"
ENTITY_INDEX = "chatbi_entity_idx_product"

DOMAINS = [
    {
        "domain_id": "dom_product",
        "domain_name": "产品域",
        "entity_name": "产品",
        "description": "产品基础信息、每日估值持仓与业绩指标分析",
        "prompt_hints": "产品代码形如 Y001",
        "status": "ACTIVE",
    }
]

POOLS: list[dict[str, Any]] = [
    {
        "pool_id": "pool_prod_name",
        "pool_name": "产品名称",
        "pool_desc": "产品的中文全称",
        "data_type": "STRING",
        "unit": None,
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["产品名", "名称", "基金名称"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": "idx_product",
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "产品中文全称",
        "object_ids": ["obj_prod_master"],
    },
    {
        "pool_id": "pool_prod_code",
        "pool_name": "产品代码",
        "pool_desc": "产品唯一代码标识，如 Y001",
        "data_type": "STRING",
        "unit": None,
        "lock_level": "SOFT",
        "is_time_axis": False,
        "synonyms": ["产品编码", "代码", "产品编号", "基金代码"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "产品代码",
        "object_ids": ["obj_prod_master", "obj_prod_valuation", "obj_prod_perf"],
    },
    {
        "pool_id": "pool_prod_type",
        "pool_name": "产品类型",
        "pool_desc": "产品分类：权益类、固收类、混合类",
        "data_type": "STRING",
        "unit": None,
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["类型", "产品类别", "产品分类"],
        "enum_values": {"权益类": "01", "固收类": "02", "混合类": "03"},
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "产品类型",
        "object_ids": ["obj_prod_master"],
    },
    {
        "pool_id": "pool_holding_share",
        "pool_name": "持仓份额",
        "pool_desc": "产品持有份额数量（份）",
        "data_type": "NUMBER",
        "unit": "份",
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["份额", "持有份额", "头寸"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "SEMI_ADDITIVE_LAST",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "持仓份额",
        "object_ids": ["obj_prod_valuation"],
    },
    {
        "pool_id": "pool_max_drawdown",
        "pool_name": "最大回撤",
        "pool_desc": "产品区间最大回撤（%）",
        "data_type": "NUMBER",
        "unit": "%",
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["回撤", "最大回撤率", "最大回撤幅度", "抗跌"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "NON_ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "最大回撤",
        "object_ids": ["obj_prod_perf"],
    },
    {
        "pool_id": "pool_volatility",
        "pool_name": "波动率",
        "pool_desc": "产品收益波动率",
        "data_type": "NUMBER",
        "unit": "%",
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["波动", "震荡", "波动率"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "NON_ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "波动率",
        "object_ids": ["obj_prod_perf"],
    },
    {
        "pool_id": "pool_manager_name",
        "pool_name": "基金经理",
        "pool_desc": "产品所属基金经理姓名",
        "data_type": "STRING",
        "unit": None,
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["管理人", "经理", "基金经理名称", "负责人"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "基金经理",
        "object_ids": ["obj_prod_master"],
    },
    {
        "pool_id": "pool_nav",
        "pool_name": "单位净值",
        "pool_desc": "产品最新单位净值（元）",
        "data_type": "NUMBER",
        "unit": "元",
        "lock_level": "HARD",
        "is_time_axis": False,
        "synonyms": ["净值", "单位净值", "NAV"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "单位净值",
        "object_ids": ["obj_prod_valuation"],
    },
    {
        "pool_id": "pool_trade_date",
        "pool_name": "交易日期",
        "pool_desc": "估值与业绩数据的交易日",
        "data_type": "DATE",
        "unit": None,
        "lock_level": "SOFT",
        "is_time_axis": True,
        "synonyms": ["日期", "交易日", "估值日期", "时间"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": None,
        "scope_type": "SHARED_POOL",
        "owner_object_id": None,
        "column_comment": "交易日期",
        "object_ids": ["obj_prod_valuation", "obj_prod_perf"],
    },
]

OBJECTS: list[dict[str, Any]] = [
    {
        "object_id": "obj_prod_master",
        "obj_id": "obj_prod_master",
        "object_name": "产品主数据",
        "obj_name": "产品主数据",
        "status": "ACTIVE",
        "health_status": "HEALTHY",
        "domain_id": "dom_product",
        "rls_policy_key": "rls_fund_manager",
        "primary_key_columns": ["prod_code"],
        "join_key_columns": ["prod_code"],
        "time_columns": [],
        "rls_columns": ["manager_id"],
        "field_mappings": [
            {"field_name": "prod_code", "pool_id": "pool_prod_code", "pool_name": "产品代码", "data_type": "STRING", "is_primary": True, "is_time_axis": False},
            {"field_name": "prod_name", "pool_id": "pool_prod_name", "pool_name": "产品名称", "data_type": "STRING", "is_primary": True, "is_time_axis": False},
            {"field_name": "prod_type", "pool_id": "pool_prod_type", "pool_name": "产品类型", "data_type": "STRING", "is_primary": True, "is_time_axis": False},
            {"field_name": "manager_name", "pool_id": "pool_manager_name", "pool_name": "基金经理", "data_type": "STRING", "is_primary": True, "is_time_axis": False},
        ],
    },
    {
        "object_id": "obj_prod_valuation",
        "obj_id": "obj_prod_valuation",
        "object_name": "产品每日估值",
        "obj_name": "产品每日估值",
        "status": "ACTIVE",
        "health_status": "HEALTHY",
        "domain_id": "dom_product",
        "rls_policy_key": "rls_fund_manager",
        "primary_key_columns": ["prod_code"],
        "join_key_columns": ["prod_code", "trade_date"],
        "time_columns": ["trade_date"],
        "rls_columns": ["manager_id"],
        "field_mappings": [
            {"field_name": "prod_code", "pool_id": "pool_prod_code", "pool_name": "产品代码", "data_type": "STRING", "is_primary": True, "is_time_axis": False},
            {"field_name": "trade_date", "pool_id": "pool_trade_date", "pool_name": "交易日期", "data_type": "DATE", "is_primary": True, "is_time_axis": True},
            {"field_name": "holding_share", "pool_id": "pool_holding_share", "pool_name": "持仓份额", "data_type": "NUMBER", "is_primary": True, "is_time_axis": False},
            {"field_name": "nav", "pool_id": "pool_nav", "pool_name": "单位净值", "data_type": "NUMBER", "is_primary": True, "is_time_axis": False},
        ],
    },
    {
        "object_id": "obj_prod_perf",
        "obj_id": "obj_prod_perf",
        "object_name": "产品每日业绩",
        "obj_name": "产品每日业绩",
        "status": "ACTIVE",
        "health_status": "HEALTHY",
        "domain_id": "dom_product",
        "rls_policy_key": "rls_fund_manager",
        "primary_key_columns": ["prod_code"],
        "join_key_columns": ["prod_code", "trade_date"],
        "time_columns": ["trade_date"],
        "rls_columns": ["manager_id"],
        "field_mappings": [
            {"field_name": "prod_code", "pool_id": "pool_prod_code", "pool_name": "产品代码", "data_type": "STRING", "is_primary": True, "is_time_axis": False},
            {"field_name": "trade_date", "pool_id": "pool_trade_date", "pool_name": "交易日期", "data_type": "DATE", "is_primary": True, "is_time_axis": True},
            {"field_name": "max_drawdown", "pool_id": "pool_max_drawdown", "pool_name": "最大回撤", "data_type": "NUMBER", "is_primary": True, "is_time_axis": False},
            {"field_name": "volatility", "pool_id": "pool_volatility", "pool_name": "波动率", "data_type": "NUMBER", "is_primary": True, "is_time_axis": False},
        ],
    },
]

RELATIONS: list[dict[str, Any]] = [
    {
        "edge_id": 1,
        "source_object_id": "obj_prod_master",
        "target_object_id": "obj_prod_valuation",
        "cardinality": "1:N",
        "join_keys": [{"left_field": "prod_code", "right_field": "prod_code"}],
        "relation_label": "产品每日估值归属",
        "time_align_mode": "NONE",
        "route_priority": "NORMAL",
        "join_type": "INNER",
        "description": "产品主数据与每日估值持仓按产品代码关联（1:N）",
    },
    {
        "edge_id": 2,
        "source_object_id": "obj_prod_master",
        "target_object_id": "obj_prod_perf",
        "cardinality": "1:N",
        "join_keys": [{"left_field": "prod_code", "right_field": "prod_code"}],
        "relation_label": "产品每日业绩归属",
        "time_align_mode": "NONE",
        "route_priority": "NORMAL",
        "join_type": "INNER",
        "description": "产品主数据与每日业绩按产品代码关联（1:N）",
    },
    {
        "edge_id": 3,
        "source_object_id": "obj_prod_valuation",
        "target_object_id": "obj_prod_perf",
        "cardinality": "1:1",
        "join_keys": [
            {"left_field": "prod_code", "right_field": "prod_code"},
            {"left_field": "trade_date", "right_field": "trade_date"},
        ],
        "relation_label": "同日估值业绩对照",
        "time_align_mode": "COMMON_WATERMARK",
        "route_priority": "PREFERRED",
        "join_type": "INNER",
        "description": "每日估值持仓与每日业绩按产品代码+交易日期关联（1:1）",
    },
]

ENTITIES: list[dict[str, Any]] = [
    {
        "entity_index_key": "idx_product",
        "display_name": "产品",
        "domain_id": "dom_product",
        "source_object_id": "obj_prod_master",
        "target_code_pool_id": "pool_prod_code",
        "records": [
            {"code": "Y007", "name": "稳健双债", "aliases": ["稳健双债A", "稳健双债增强"]}
        ],
    }
]


def _card_text(pool: dict[str, Any]) -> str:
    lines = [
        f"字段名称：{pool['pool_name']}",
        f"字段说明：{pool['pool_desc']}",
        f"字段角色：{'指标' if pool.get('data_type') == 'NUMBER' else '维度'}",
    ]
    if pool.get("synonyms"):
        lines.append(f"同义词：{'、'.join(pool['synonyms'])}")
    if pool.get("enum_values"):
        lines.append(
            "典型枚举值：" + "、".join(f"{k}({v})" for k, v in pool["enum_values"].items())
        )
    if pool.get("column_comment"):
        lines.append(f"字段注释：{pool['column_comment']}")
    return "\n".join(lines)


def _es_docs() -> list[dict[str, Any]]:
    cards = [dict(pool, card_text=_card_text(pool)) for pool in POOLS]
    vectors, dim, _model = embedding_service.encode([card["card_text"] for card in cards])
    assert dim == 512
    docs = []
    for card, vector in zip(cards, vectors):
        doc = dict(card)
        doc["embedding"] = vector
        docs.append(doc)
    return docs


@pytest.fixture(scope="module", autouse=True)
def force_mock_modes() -> Iterator[None]:
    keys = [
        "EMBEDDING_MODE",
        "EMBEDDING_MODEL_NAME",
        "EMBEDDING_DIM",
        "RERANKER_MODE",
        "RERANKER_MODEL_NAME",
    ]
    old = {key: os.environ.get(key) for key in keys}
    os.environ["EMBEDDING_MODE"] = "mock"
    os.environ["EMBEDDING_MODEL_NAME"] = "BAAI/bge-small-zh-v1.5"
    os.environ["EMBEDDING_DIM"] = "512"
    os.environ["RERANKER_MODE"] = "mock"
    os.environ["RERANKER_MODEL_NAME"] = "BAAI/bge-reranker-base"
    embedding_service.clear_cache()
    reranker_service.clear_cache()
    yield
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(scope="module")
def es_client() -> Iterator[Elasticsearch]:
    settings = get_settings()
    client = Elasticsearch(hosts=[settings.ELASTICSEARCH_URL], request_timeout=10.0)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if bool(client.ping()):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    else:
        pytest.fail(f"Elasticsearch 不可用：{settings.ELASTICSEARCH_URL}")
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="module", autouse=True)
def prepared_hybrid_stack(es_client: Elasticsearch, force_mock_modes: None) -> Iterator[None]:
    # 记录既有别名指向并临时独占 coke_semantic_active，测试结束后恢复
    try:
        old_alias_indices = sorted(es_client.indices.get_alias(name=ACTIVE_ALIAS).keys())
    except NotFoundError:
        old_alias_indices = []
    except Exception:  # noqa: BLE001
        old_alias_indices = []

    if bool(es_client.indices.exists(index=TEST_INDEX)):
        es_client.indices.delete(index=TEST_INDEX)
    mapping = {
        "properties": {
            "pool_id": {"type": "keyword"},
            "pool_name": {"type": "text", "analyzer": "standard"},
            "synonyms": {"type": "text", "analyzer": "standard"},
            "card_text": {"type": "text", "analyzer": "standard"},
            "embedding": {
                "type": "dense_vector",
                "dims": 512,
                "index": True,
                "similarity": "cosine",
            },
        }
    }
    es_client.indices.create(
        index=TEST_INDEX,
        settings={"number_of_shards": 1, "number_of_replicas": 0},
        mappings=mapping,
    )
    docs = _es_docs()
    operations: list[dict[str, Any]] = []
    for doc in docs:
        operations.append({"index": {"_index": TEST_INDEX, "_id": doc["pool_id"]}})
        operations.append(doc)
    response = es_client.bulk(operations=operations, refresh=True)
    assert not response.get("errors"), "测试语义索引写入失败"

    actions: list[dict[str, Any]] = []
    for old_index in old_alias_indices:
        if old_index != TEST_INDEX:
            actions.append({"remove": {"index": old_index, "alias": ACTIVE_ALIAS}})
    actions.append({"add": {"index": TEST_INDEX, "alias": ACTIVE_ALIAS}})
    es_client.indices.update_aliases(actions=actions)

    entity_created = False
    if not bool(es_client.indices.exists(index=ENTITY_INDEX)):
        es_client.indices.create(
            index=ENTITY_INDEX,
            settings={"number_of_shards": 1, "number_of_replicas": 0},
            mappings={
                "properties": {
                    "code": {"type": "keyword"},
                    "name": {"type": "keyword"},
                    "aliases": {"type": "keyword"},
                }
            },
        )
        entity_created = True
    es_client.index(
        index=ENTITY_INDEX,
        id="Y007",
        document={"code": "Y007", "name": "稳健双债", "aliases": ["稳健双债A", "稳健双债增强"]},
        refresh=True,
    )

    recall_service.reload_snapshot(
        domains=copy.deepcopy(DOMAINS),
        pools=copy.deepcopy(POOLS),
        entities=copy.deepcopy(ENTITIES),
        relations=copy.deepcopy(RELATIONS),
        objects=copy.deepcopy(OBJECTS),
        active_es_alias=ACTIVE_ALIAS,
        rag_config={
            "active_es_alias": ACTIVE_ALIAS,
            "bm25_weight": 0.4,
            "vector_weight": 0.6,
            "value_weight": 1.0,
            "rrf_k": 60,
        },
    )
    try:
        yield
    finally:
        try:
            alias_indices = sorted(es_client.indices.get_alias(name=ACTIVE_ALIAS).keys())
        except Exception:  # noqa: BLE001
            alias_indices = []
        remove_actions = [
            {"remove": {"index": index, "alias": ACTIVE_ALIAS}}
            for index in alias_indices
            if index == TEST_INDEX
        ]
        if remove_actions:
            es_client.indices.update_aliases(actions=remove_actions)
        if bool(es_client.indices.exists(index=TEST_INDEX)):
            es_client.indices.delete(index=TEST_INDEX)
        restore_actions = []
        for old_index in old_alias_indices:
            if old_index == TEST_INDEX:
                continue
            try:
                if bool(es_client.indices.exists(index=old_index)):
                    restore_actions.append(
                        {"add": {"index": old_index, "alias": ACTIVE_ALIAS}}
                    )
            except Exception:  # noqa: BLE001
                pass
        if restore_actions:
            es_client.indices.update_aliases(actions=restore_actions)
        if entity_created and bool(es_client.indices.exists(index=ENTITY_INDEX)):
            es_client.indices.delete(index=ENTITY_INDEX)
        recall_service.reload_snapshot(domains=[], pools=[], entities=[], relations=[], objects=[])


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


# ---------------------------------------------------------------------------
# DoD 1：口语化问句通过向量路 + RRF 精准召回 最大回撤 / 波动率
# ---------------------------------------------------------------------------


def test_01_hybrid_vector_recall_finds_drawdown_and_volatility() -> None:
    diagnostics = recall_service.debug_recall("哪只产品最抗跌", top_k=15)
    assert diagnostics["question"] == "哪只产品最抗跌"
    assert diagnostics["es_index_name"] == ACTIVE_ALIAS
    assert diagnostics["bm25_hits"]
    assert diagnostics["vector_hits"]
    assert diagnostics["rrf_fused"]
    assert diagnostics["reranked"]
    assert diagnostics["final_results"]

    vector_top_ids = [hit["pool_id"] for hit in diagnostics["vector_hits"][:5]]
    assert "pool_max_drawdown" in vector_top_ids
    assert "pool_volatility" in vector_top_ids

    rrf_top_ids = [item["pool_id"] for item in diagnostics["rrf_fused"][:5]]
    assert "pool_max_drawdown" in rrf_top_ids
    assert "pool_volatility" in rrf_top_ids

    final_top_ids = [item["pool_id"] for item in diagnostics["final_results"][:5]]
    assert "pool_max_drawdown" in final_top_ids
    assert "pool_volatility" in final_top_ids
    assert diagnostics["final_results"][0]["pool_id"] == "pool_max_drawdown"
    assert all(
        item["rerank_score"] >= next_item["rerank_score"]
        for item, next_item in zip(
            diagnostics["reranked"], diagnostics["reranked"][1:]
        )
    )
    assert any(channel == "vector" for item in diagnostics["rrf_fused"] for channel in item.get("channels", {}))

    # recall_pools 在活跃别名存在时走混合召回
    recalled = recall_service.recall_pools("哪只产品最抗跌", top_k=15)
    recalled_ids = [item["pool_id"] for item in recalled]
    assert "pool_max_drawdown" in recalled_ids
    assert "pool_volatility" in recalled_ids


def test_02_debug_recall_endpoint_contract() -> None:
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/rag/debug-recall",
            json={"question": "哪只产品最抗跌", "top_k": 15},
            headers=_internal_headers(),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        required_keys = {
            "bm25_hits",
            "vector_hits",
            "value_hits",
            "rrf_fused",
            "reranked",
            "graph_completed",
            "final_results",
        }
        assert required_keys <= set(payload.keys())
        assert payload["bm25_hits"]
        assert payload["vector_hits"]
        assert payload["rrf_fused"]
        assert payload["reranked"]
        final_ids = [item["pool_id"] for item in payload["final_results"][:5]]
        assert "pool_max_drawdown" in final_ids
        assert "pool_volatility" in final_ids

        unauthorized = client.post(
            "/internal/v1/rag/debug-recall",
            json={"question": "哪只产品最抗跌"},
        )
        assert unauthorized.status_code == 401


# ---------------------------------------------------------------------------
# DoD 2：包含实体值的问句通过值反查路为 产品名称 提权命中
# ---------------------------------------------------------------------------


def test_03_value_route_boosts_product_name_for_entity_question() -> None:
    diagnostics = recall_service.debug_recall("稳健双债的持仓", top_k=15)
    value_hits = diagnostics["value_hits"]
    assert value_hits
    top_value = value_hits[0]
    assert top_value["pool_id"] == "pool_prod_name"
    assert top_value["matched_term"] == "稳健双债"
    assert top_value["entity_code"] == "Y007"
    assert top_value["match_type"] == "ENTITY"
    assert any(
        hit["pool_id"] == "pool_prod_name" and hit["value_score"] >= 1.0
        for hit in value_hits
    )

    # 值反查命中进入 RRF 融合结果，并在精排/最终推荐中获得提权
    rrf_ids = [item["pool_id"] for item in diagnostics["rrf_fused"][:5]]
    assert "pool_prod_name" in rrf_ids
    top_product_name = next(
        item for item in diagnostics["rrf_fused"] if item["pool_id"] == "pool_prod_name"
    )
    assert "value" in top_product_name.get("channels", {})
    assert top_product_name["value_rank"] == 1

    final_ids = [item["pool_id"] for item in diagnostics["final_results"][:5]]
    assert "pool_prod_name" in final_ids
    recalled_ids = [
        item["pool_id"] for item in recall_service.recall_pools("稳健双债的持仓", top_k=15)
    ]
    assert "pool_prod_name" in recalled_ids[:5]


# ---------------------------------------------------------------------------
# DoD 3：跨表最小连通子图补齐关联键/时间列，并严格跳过熔断对象与字段池
# ---------------------------------------------------------------------------


def test_04_graph_completion_adds_join_key_watermark_and_relation_hints() -> None:
    recalled = [
        {
            "pool_id": "pool_holding_share",
            "pool_name": "持仓份额",
            "card_text": "字段名称：持仓份额\n字段说明：产品持有份额数量（份）",
            "object_ids": ["obj_prod_valuation"],
            "rerank_score": 0.9,
            "score": 0.9,
        },
        {
            "pool_id": "pool_max_drawdown",
            "pool_name": "最大回撤",
            "card_text": "字段名称：最大回撤\n字段说明：产品区间最大回撤（%）",
            "object_ids": ["obj_prod_perf"],
            "rerank_score": 0.8,
            "score": 0.8,
        },
    ]
    result = graph_completion.complete_topology(recalled, question="各产品持仓份额和最大回撤")
    completions = result["graph_completed"]
    completion_pool_ids = [item.get("pool_id") for item in completions]
    assert "pool_prod_code" in completion_pool_ids
    assert "pool_trade_date" in completion_pool_ids
    # RLS 列即使没有对应语义字段池也记录在拓扑补全诊断中
    assert any(item.get("field_name") == "manager_id" for item in completions)
    join_completion = next(
        item for item in completions if item.get("pool_id") == "pool_prod_code"
    )
    assert join_completion["completion_type"] == "JOIN_KEY"
    assert join_completion["field_name"] == "prod_code"
    time_completion = next(
        item for item in completions if item.get("pool_id") == "pool_trade_date"
    )
    assert time_completion["completion_type"] == "TIME_WATERMARK"
    assert time_completion["field_name"] == "trade_date"

    completed_pool_ids = [item["pool_id"] for item in result["pools"]]
    assert completed_pool_ids[:2] == ["pool_holding_share", "pool_max_drawdown"]
    assert "pool_prod_code" in completed_pool_ids
    assert "pool_trade_date" in completed_pool_ids
    assert result["relation_hints"]
    assert any("1:1" in hint and "同日估值业绩对照" in hint for hint in result["relation_hints"])
    assert result["relations"][0]["relation_label"]
    assert result["relations"][0]["cardinality"]

    # 主数据 + 估值对象走 1:N 关系边，同样补齐关联键与时间列
    master_valuation_result = graph_completion.complete_topology(
        [
            {"pool_id": "pool_holding_share", "object_ids": ["obj_prod_valuation"]},
            {"pool_id": "pool_prod_name", "object_ids": ["obj_prod_master"]},
        ],
        question="产品名称与持仓份额",
    )
    assert any(
        "1:N" in hint and "产品每日估值归属" in hint
        for hint in master_valuation_result["relation_hints"]
    )
    assert {
        item.get("pool_id") for item in master_valuation_result["graph_completed"]
    } >= {"pool_prod_code", "pool_trade_date"}

    # 未显式提供 object_ids 的候选也可通过字段池目录反查所属对象
    catalog_candidates = [
        {"pool_id": "pool_holding_share", "score": 0.7},
        {"pool_id": "pool_max_drawdown", "score": 0.6},
    ]
    result_from_catalog = graph_completion.complete_topology(catalog_candidates)
    assert {
        item.get("pool_id") for item in result_from_catalog["graph_completed"]
    } >= {"pool_prod_code", "pool_trade_date"}


def test_05_graph_completion_skips_broken_objects_and_pools() -> None:
    recalled = [
        {
            "pool_id": "pool_holding_share",
            "pool_name": "持仓份额",
            "object_ids": ["obj_prod_valuation"],
            "score": 0.8,
        },
        {
            "pool_id": "pool_max_drawdown",
            "pool_name": "最大回撤",
            "object_ids": ["obj_prod_perf"],
            "score": 0.7,
        },
        {
            "pool_id": "pool_nav",
            "pool_name": "单位净值",
            "object_ids": ["obj_prod_valuation"],
            "score": 0.6,
        },
    ]
    broken_objects = copy.deepcopy(OBJECTS)
    for obj in broken_objects:
        if obj["obj_id"] == "obj_prod_perf":
            obj["health_status"] = "BROKEN"

    result = graph_completion.complete_topology(
        recalled,
        objects=broken_objects,
        pools=POOLS,
        broken_pool_ids=["pool_nav"],
    )
    result_pool_ids = [item["pool_id"] for item in result["pools"]]
    # 已熔断字段池与仅属于 BROKEN 对象的字段池都被跳过
    assert "pool_nav" not in result_pool_ids
    assert "pool_max_drawdown" not in result_pool_ids
    assert "pool_holding_share" in result_pool_ids
    for completion in result["graph_completed"]:
        assert completion.get("object_id") != "obj_prod_perf"
        assert "obj_prod_perf" not in (completion.get("object_ids") or [])
    assert all(
        "obj_prod_perf" not in (pool.get("object_ids") or [])
        for pool in result["pools"]
        if pool.get("pool_id") != "pool_holding_share"
    )
