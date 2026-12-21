"""Phase 7B Task 1 验收测试：标准字典精确匹配、主数据角色消歧与值级锚定召回提权。"""

from __future__ import annotations

import asyncio
import copy
import os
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
        entity_service,
        graph_completion,
        llm_service,
        recall_service,
        reranker_service,
        value_grounding_service,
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
        entity_service,
        graph_completion,
        llm_service,
        recall_service,
        reranker_service,
        value_grounding_service,
    )


def _pool(
    pool_id: str,
    pool_name: str,
    *,
    pool_desc: str = "",
    data_type: str = "STRING",
    domain_id: str = "dom_product",
    synonyms: list[str] | None = None,
    enum_values: dict[str, str] | None = None,
    is_time_axis: bool = False,
    additivity: str = "ADDITIVE",
    dict_id: str | None = None,
    entity_id: str | None = None,
    is_metric: bool = False,
) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "pool_name": pool_name,
        "pool_desc": pool_desc or pool_name,
        "data_type": data_type,
        "unit": "元" if is_metric else None,
        "lock_level": "SOFT",
        "is_time_axis": is_time_axis,
        "synonyms": synonyms or [],
        "enum_values": enum_values,
        "domain_id": domain_id,
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": additivity if not is_metric else "ADDITIVE",
        "entity_index_key": None,
        "status": "ACTIVE",
        "dict_id": dict_id,
        "entity_id": entity_id,
        "object_ids": ["obj_prod_master"],
    }


DOMAINS: list[dict[str, Any]] = [
    {
        "domain_id": "dom_product",
        "domain_name": "产品域",
        "entity_name": "产品",
        "description": "资管产品基础信息、每日估值与持仓分析",
        "prompt_hints": "产品代码形如 Y001",
        "status": "ACTIVE",
    }
]

POOLS: list[dict[str, Any]] = [
    _pool(
        "pool_trade_side",
        "买卖方向",
        pool_desc="成交方向：买入/卖出",
        domain_id="dom_product",
        synonyms=["方向", "交易方向", "买卖方向"],
        enum_values={"买入": "BUY", "卖出": "SELL"},
        dict_id="dict_trade_side",
    ),
    _pool(
        "pool_trade_amount",
        "成交金额",
        pool_desc="成交金额合计（元）",
        data_type="NUMBER",
        domain_id="dom_product",
        synonyms=["成交额", "成交金额合计"],
        is_metric=True,
    ),
    _pool(
        "pool_custodian_bank",
        "托管行",
        pool_desc="产品托管银行名称",
        synonyms=["托管人", "托管银行"],
        entity_id="ent_org",
    ),
    _pool(
        "pool_issuer_name",
        "发行主体",
        pool_desc="证券发行主体名称",
        synonyms=["发行人", "发行机构"],
        entity_id="ent_org",
    ),
    _pool(
        "pool_prod_name",
        "产品名称",
        pool_desc="产品中文全称",
        synonyms=["产品", "产品名", "基金名称"],
    ),
    _pool(
        "pool_sec_name",
        "证券名称",
        pool_desc="证券中文简称",
        synonyms=["证券简称", "信用债", "债券名称"],
        domain_id="dom_product",
    ),
    _pool(
        "pool_trade_date",
        "交易日期",
        pool_desc="交易日",
        data_type="DATE",
        synonyms=["交易日", "日期"],
        is_time_axis=True,
    ),
    _pool(
        "pool_holding_share",
        "持仓份额",
        pool_desc="产品持有份额（份）",
        data_type="NUMBER",
        synonyms=["份额", "持有份额"],
        is_metric=True,
        additivity="SEMI_ADDITIVE_LAST",
    ),
]

DICTIONARIES: list[dict[str, Any]] = [
    {
        "dict_id": "dict_trade_side",
        "dict_name": "交易方向",
        "description": "买卖方向标准字典",
        "items": [
            {
                "item_id": 1,
                "dict_id": "dict_trade_side",
                "logical_code": "BUY",
                "display_label": "买入",
                "synonyms": ["买进", "做多", "建仓"],
                "default_physical_value": "BUY",
                "overrides": [],
            },
            {
                "item_id": 2,
                "dict_id": "dict_trade_side",
                "logical_code": "SELL",
                "display_label": "卖出",
                "synonyms": ["做空", "抛出", "平仓"],
                "default_physical_value": "SELL",
                "overrides": [],
            },
        ],
    }
]

MASTER_VALUE_SOURCES: list[dict[str, Any]] = [
    {
        "source_id": "src_org_role",
        "entity_id": "ent_org",
        "object_id": "obj_prod_master",
        "value_col": "custodian_bank",
        "role_pool_ids": ["pool_custodian_bank", "pool_issuer_name"],
        "last_synced_at": None,
    }
]

MASTER_ALIASES: list[dict[str, Any]] = [
    {
        "alias_id": 1,
        "entity_id": "ent_org",
        "alias_text": "招行",
        "canonical_value": "招商银行股份有限公司",
    }
]

ENTITY_RELATIONS: list[dict[str, Any]] = [
    {
        "relation_id": "rel_prod_custody",
        "source_entity_id": "ent_product",
        "target_entity_id": "ent_org",
        "cardinality": "N:1",
        "join_type": "LEFT",
        "relation_label": "托管于",
        "trigger_keywords": ["托管", "托管行"],
        "join_keys": [{"source_key": "custodian_code", "target_key": "org_code"}],
        "time_align_mode": "NONE",
        "is_active": True,
    },
    {
        "relation_id": "rel_prod_issue",
        "source_entity_id": "ent_product",
        "target_entity_id": "ent_org",
        "cardinality": "N:1",
        "join_type": "LEFT",
        "relation_label": "发行于",
        "trigger_keywords": ["发行", "发行人"],
        "join_keys": [{"source_key": "issuer_code", "target_key": "org_code"}],
        "time_align_mode": "NONE",
        "is_active": True,
    },
]

ENTITIES: list[dict[str, Any]] = [
    {
        "entity_id": "ent_product",
        "entity_name": "资管产品",
        "entity_index_key": "idx_product",
        "records": [{"code": "Y001", "name": "稳健权益", "aliases": ["稳健权益A"]}],
    },
    {"entity_id": "ent_org", "entity_name": "机构主体", "entity_index_key": "", "records": []},
]


@pytest.fixture(scope="module", autouse=True)
def force_mock_modes() -> Iterator[None]:
    keys = [
        "EMBEDDING_MODE",
        "EMBEDDING_MODEL_NAME",
        "EMBEDDING_DIM",
        "RERANKER_MODE",
        "RERANKER_MODEL_NAME",
        "LLM_MODE",
    ]
    old = {key: os.environ.get(key) for key in keys}
    os.environ["EMBEDDING_MODE"] = "mock"
    os.environ["EMBEDDING_MODEL_NAME"] = "BAAI/bge-small-zh-v1.5"
    os.environ["EMBEDDING_DIM"] = "512"
    os.environ["RERANKER_MODE"] = "mock"
    os.environ["RERANKER_MODEL_NAME"] = "BAAI/bge-reranker-base"
    os.environ["LLM_MODE"] = "mock"
    embedding_service.clear_cache()
    reranker_service.clear_cache()
    yield
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(scope="module", autouse=True)
def loaded_grounding_snapshot(force_mock_modes: None) -> Iterator[None]:
    recall_service.reload_snapshot(
        domains=copy.deepcopy(DOMAINS),
        pools=copy.deepcopy(POOLS),
        broken_pools=[],
        few_shots=[],
        entities=copy.deepcopy(ENTITIES),
        relations=[],
        objects=[],
        active_es_alias="coke_semantic_p7b_test",
        rag_config={},
        dictionaries=copy.deepcopy(DICTIONARIES),
        master_value_sources=copy.deepcopy(MASTER_VALUE_SOURCES),
        master_aliases=copy.deepcopy(MASTER_ALIASES),
        entity_relations=copy.deepcopy(ENTITY_RELATIONS),
    )
    try:
        yield
    finally:
        recall_service.reload_snapshot(
            domains=[],
            pools=[],
            broken_pools=[],
            few_shots=[],
            entities=[],
            relations=[],
            objects=[],
            dictionaries=[],
            master_value_sources=[],
            master_aliases=[],
            entity_relations=[],
        )


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


# ---------------------------------------------------------------------------
# DoD 1：交易方向黑话精准锚定 dict_trade_side:BUY（买入）并提权命中 pool_trade_side
# ---------------------------------------------------------------------------


def test_dod1_dictionary_exact_match_anchors_trade_side() -> None:
    question = "查做多方向的成交金额"
    matches = value_grounding_service.match_dictionaries(question)
    assert matches, "字典精确匹配不应为空"
    buy = next(item for item in matches if item["dict_id"] == "dict_trade_side")
    assert buy["matched_text"] == "做多"
    assert buy["logical_code"] == "BUY"
    assert buy["display_label"] == "买入"
    assert buy["pool_id"] == "pool_trade_side"

    # 最长匹配与同义扩展：买进/建仓 等同样命中 BUY
    for text in ("买进", "建仓", "买入"):
        result = value_grounding_service.match_dictionaries(f"查{text}方向成交额")
        assert any(
            item["dict_id"] == "dict_trade_side"
            and item["logical_code"] == "BUY"
            for item in result
        )

    grounding = value_grounding_service.ground_question(question)
    assert grounding.dict_matches
    assert grounding.dict_matches[0].logical_code == "BUY"
    assert grounding.dict_matches[0].pool_id == "pool_trade_side"
    anchored = value_grounding_service.anchored_pool_ids(grounding)
    assert "pool_trade_side" in anchored

    # 本地召回回退路径强制置顶 pool_trade_side
    recalled = recall_service._recall_pools_legacy(question, top_k=5, domains=[])
    assert recalled, "字段池召回结果不应为空"
    assert recalled[0]["pool_id"] == "pool_trade_side"
    assert recalled[0]["matched_by"] == "value_grounding"
    assert recalled[0]["grounded"] is True

    # 语义解析：锚定字典标准逻辑码写入过滤条件，且不丢失成交金额字段池
    recalled_pools = recall_service._recall_pools_legacy(question, top_k=10, domains=[])
    result = asyncio.run(
        llm_service.parse_dsl_with_intent(
            question,
            recalled_pools=recalled_pools,
            domains=DOMAINS,
            few_shots=[],
        )
    )
    assert result.dsl.status == "READY"
    assert result.value_grounding is not None
    condition = next(
        (
            item
            for item in result.dsl.filters.conditions
            if item.pool_id == "pool_trade_side"
        ),
        None,
    )
    assert condition is not None
    assert condition.value == ["BUY"]
    select_ids = [item.pool_id for item in result.dsl.select]
    assert "pool_trade_amount" in select_ids


def test_hybrid_recall_boosts_grounded_pool_and_exposes_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeEsClient:
        def close(self) -> None:
            return None

    monkeypatch.setattr(recall_service, "_create_es_client", lambda: _FakeEsClient())
    monkeypatch.setattr(recall_service, "_bm25_route", lambda *a, **k: [])
    monkeypatch.setattr(recall_service, "_vector_route", lambda *a, **k: [])
    monkeypatch.setattr(recall_service, "_value_route", lambda *a, **k: [])
    monkeypatch.setattr(
        recall_service,
        "_create_es_client",
        lambda: _FakeEsClient(),
    )
    monkeypatch.setattr(graph_completion, "complete_topology", lambda *a, **k: {"pools": []})

    # 确保 graph_completion 走空补全，不依赖快照对象
    def _identity_graph(pools: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        return {
            "pools": pools,
            "graph_completed": [],
            "relation_hints": [],
            "relation_hint": "",
            "paths": [],
        }

    monkeypatch.setattr(graph_completion, "complete_topology", _identity_graph)

    diagnostics = recall_service.debug_recall("查做多方向的成交金额", top_k=10)
    assert diagnostics["value_grounding"]["dict_matches"]
    assert diagnostics["value_grounding"]["dict_matches"][0]["logical_code"] == "BUY"
    final_ids = [item["pool_id"] for item in diagnostics["final_results"][:5]]
    assert "pool_trade_side" in final_ids
    assert diagnostics["final_results"][0]["pool_id"] == "pool_trade_side"
    assert diagnostics["final_results"][0]["grounded"] is True

    # 调试接口透出 value_grounding 诊断明细
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/rag/debug-recall",
            json={"question": "查做多方向的成交金额", "top_k": 10},
            headers=_internal_headers(),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["value_grounding"]["dict_matches"][0]["logical_code"] == "BUY"
        final_ids_http = [item["pool_id"] for item in payload["final_results"][:5]]
        assert "pool_trade_side" in final_ids_http


# ---------------------------------------------------------------------------
# DoD 2：同值多角色精准分流（托管行 / 发行主体）
# ---------------------------------------------------------------------------


def test_dod2_master_alias_resolves_role_by_trigger_keywords() -> None:
    custody = value_grounding_service.match_master_entities("托管在招行的产品")
    assert custody, "托管在招行的产品 应命中主数据主体"
    custody_match = custody[0]
    assert custody_match["matched_text"] == "招行"
    assert custody_match["entity_id"] == "ent_org"
    assert custody_match["canonical_value"] == "招商银行股份有限公司"
    assert custody_match["resolved_pool_id"] == "pool_custodian_bank"
    assert custody_match["resolved_role_label"] == "托管行"
    assert custody_match["trigger_keyword"] == "托管"
    assert custody_match["ambiguous_roles"] == []

    issue = value_grounding_service.match_master_entities("招行发行的信用债")
    assert issue, "招行发行的信用债 应命中主数据主体"
    issue_match = issue[0]
    assert issue_match["matched_text"] == "招行"
    assert issue_match["entity_id"] == "ent_org"
    assert issue_match["canonical_value"] == "招商银行股份有限公司"
    assert issue_match["resolved_pool_id"] == "pool_issuer_name"
    assert issue_match["resolved_role_label"] == "发行主体"
    assert issue_match["trigger_keyword"] == "发行"
    assert issue_match["ambiguous_roles"] == []

    # 两个问句均不触发角色澄清，并在解析 DSL 中落地锚定条件
    for question, expected_pool in (
        ("托管在招行的产品", "pool_custodian_bank"),
        ("招行发行的信用债", "pool_issuer_name"),
    ):
        recall_result = recall_service._recall_pools_legacy(
            question, top_k=10, domains=[]
        )
        result = asyncio.run(
            llm_service.parse_dsl_with_intent(
                question,
                recalled_pools=recall_result,
                domains=DOMAINS,
                few_shots=[],
            )
        )
        assert result.dsl.status != "NEED_ROLE_CLARIFICATION"
        assert result.value_grounding is not None
        grounding_master = result.value_grounding.master_matches[0]
        assert grounding_master.resolved_pool_id == expected_pool
        assert grounding_master.canonical_value == "招商银行股份有限公司"
        condition = next(
            (
                item
                for item in result.dsl.filters.conditions
                if item.pool_id == expected_pool
            ),
            None,
        )
        assert condition is not None
        assert condition.value == ["招商银行股份有限公司"]


# ---------------------------------------------------------------------------
# DoD 3：裸问“查一下招行相关数据”触发 NEED_ROLE_CLARIFICATION 不瞎猜字段
# ---------------------------------------------------------------------------


def test_dod3_bare_master_question_triggers_role_clarification() -> None:
    grounding = value_grounding_service.ground_question("查一下招行相关数据")
    assert grounding.master_matches, "裸问应命中主数据主体"
    master = grounding.master_matches[0]
    assert master.canonical_value == "招商银行股份有限公司"
    assert master.resolved_pool_id is None
    assert master.ambiguous_roles
    ambiguous_pool_ids = {option.pool_id for option in master.ambiguous_roles}
    assert ambiguous_pool_ids == {"pool_custodian_bank", "pool_issuer_name"}
    assert all(option.label for option in master.ambiguous_roles)

    clarification = value_grounding_service.get_role_clarification(grounding)
    assert clarification is not None
    assert clarification["status"] == "NEED_ROLE_CLARIFICATION"
    assert clarification["entity_value"] == "招商银行股份有限公司"
    assert "招商银行股份有限公司" in clarification["message"]
    assert len(clarification["role_options"]) == 2
    labels = {item["pool_id"]: item["label"] for item in clarification["role_options"]}
    assert "托管行" in labels["pool_custodian_bank"]
    assert "发行主体" in labels["pool_issuer_name"]

    recalled_pools = recall_service._recall_pools_legacy(
        "查一下招行相关数据", top_k=10, domains=[]
    )
    result = asyncio.run(
        llm_service.parse_dsl_with_intent(
            "查一下招行相关数据",
            recalled_pools=recalled_pools,
            domains=DOMAINS,
            few_shots=[],
        )
    )
    assert result.dsl.status == "NEED_ROLE_CLARIFICATION"
    assert result.dsl.select == []
    assert result.dsl.filters.conditions == []
    assert result.entity_value == "招商银行股份有限公司"
    assert len(result.role_options) == 2
    assert {option.pool_id for option in result.role_options} == {
        "pool_custodian_bank",
        "pool_issuer_name",
    }
    assert result.value_grounding is not None
    assert result.value_grounding.master_matches[0].ambiguous_roles


def test_parse_dsl_endpoint_exposes_value_grounding_and_role_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_recall_pools(
        question: str, top_k: int = 15, domains: list[dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        return recall_service._recall_pools_legacy(question, top_k=top_k, domains=domains)

    monkeypatch.setattr(recall_service, "recall_pools", _fake_recall_pools)
    with TestClient(app) as client:
        ready_resp = client.post(
            "/internal/v1/semantic/parse-dsl",
            json={"trace_id": "p7b-t1-dict", "question": "查做多方向的成交金额"},
            headers=_internal_headers(),
        )
        assert ready_resp.status_code == 200, ready_resp.text
        ready_data = ready_resp.json()
        assert ready_data["value_grounding"]["dict_matches"][0]["logical_code"] == "BUY"
        assert ready_data["dsl"]["status"] == "READY"

        clarify_resp = client.post(
            "/internal/v1/semantic/parse-dsl",
            json={"trace_id": "p7b-t1-role", "question": "查一下招行相关数据"},
            headers=_internal_headers(),
        )
        assert clarify_resp.status_code == 200, clarify_resp.text
        clarify_data = clarify_resp.json()
        assert clarify_data["dsl"]["status"] == "NEED_ROLE_CLARIFICATION"
        assert clarify_data["entity_value"] == "招商银行股份有限公司"
        assert len(clarify_data["role_options"]) == 2
        assert clarify_data["value_grounding"]["master_matches"][0]["canonical_value"] == (
            "招商银行股份有限公司"
        )


def test_reload_endpoint_accepts_grounding_snapshot_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_sync_entities(
        entities: list[dict[str, Any]] | None = None, settings: Any = None
    ) -> int:
        return 0

    monkeypatch.setattr(entity_service, "sync_entities", _noop_sync_entities)
    payload = {
        "domains": copy.deepcopy(DOMAINS),
        "pools": copy.deepcopy(POOLS),
        "broken_pools": [],
        "few_shots": [],
        "entities": copy.deepcopy(ENTITIES),
        "relations": [],
        "objects": [],
        "dictionaries": copy.deepcopy(DICTIONARIES),
        "master_value_sources": copy.deepcopy(MASTER_VALUE_SOURCES),
        "master_aliases": copy.deepcopy(MASTER_ALIASES),
        "entity_relations": copy.deepcopy(ENTITY_RELATIONS),
        "rag_config": {},
    }
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/index/reload",
            json=payload,
            headers=_internal_headers(),
        )
        assert response.status_code == 200, response.text
        assert response.json()["indexed_count"] == len(POOLS)
    summary = value_grounding_service.get_snapshot_summary()
    assert summary["dict_terms"] >= 6
    assert summary["master_terms"] >= 1
    assert summary["role_entities"] >= 1
    assert summary["trigger_entities"] >= 1
