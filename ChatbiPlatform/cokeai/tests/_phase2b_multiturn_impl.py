"""Phase 2B Task 4 验收测试：cokeai 多轮意图识别与增量 DSL 修改。"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.main import app
from app.models.dsl import QueryDSL
from app.services import llm_service, recall_service

PRODUCT_DOMAIN = {
    "domain_id": "dom_product",
    "domain_name": "产品域",
    "entity_name": "产品",
    "description": "产品基础信息、每日估值持仓与业绩指标分析",
    "prompt_hints": "产品类型枚举：权益类、固收类、混合类；收益率为百分比。",
    "status": "ACTIVE",
}
CREDIT_DOMAIN = {
    "domain_id": "dom_credit_risk",
    "domain_name": "信用风险域",
    "entity_name": "发行人",
    "description": "发行人基础信息与信用风险敞口",
    "prompt_hints": "信用敞口、风险价值、外部评级与联系人信息。",
    "status": "ACTIVE",
}


def _pool(
    pool_id: str,
    pool_name: str,
    *,
    data_type: str = "STRING",
    domain_id: str = "dom_product",
    is_time_axis: bool = False,
    synonyms: list[str] | None = None,
    enum_values: dict[str, str] | None = None,
    additivity: str = "ADDITIVE",
) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "pool_name": pool_name,
        "pool_desc": pool_name,
        "data_type": data_type,
        "unit": None,
        "lock_level": "SOFT",
        "is_time_axis": is_time_axis,
        "synonyms": synonyms or [],
        "enum_values": enum_values,
        "domain_id": domain_id,
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": additivity,
        "entity_index_key": None,
        "status": "ACTIVE",
    }


PRODUCT_POOLS = [
    _pool("pool_prod_name", "产品名称", synonyms=["名称", "产品名"]),
    _pool(
        "pool_prod_type",
        "产品类型",
        synonyms=["类型", "产品分类"],
        enum_values={"权益类": "01", "固收类": "02", "混合类": "03"},
    ),
    _pool(
        "pool_holding_share",
        "持仓份额",
        data_type="NUMBER",
        synonyms=["份额", "持有份额"],
        additivity="SEMI_ADDITIVE_LAST",
    ),
    _pool(
        "pool_return_1m",
        "近1月收益率",
        data_type="NUMBER",
        synonyms=["近一月收益", "近一个月收益率", "月收益率"],
        additivity="NON_ADDITIVE",
    ),
    _pool(
        "pool_trade_date",
        "交易日期",
        data_type="DATE",
        is_time_axis=True,
        synonyms=["日期", "交易日"],
    ),
]

CREDIT_POOLS = [
    _pool(
        "pool_issuer_name",
        "发行人名称",
        domain_id="dom_credit_risk",
        synonyms=["发行人", "企业名称"],
    ),
    _pool(
        "pool_ext_rating",
        "外部评级",
        domain_id="dom_credit_risk",
        synonyms=["评级", "信用评级"],
    ),
    _pool(
        "pool_contact_phone",
        "联系人手机号",
        domain_id="dom_credit_risk",
        synonyms=["手机号", "联系电话"],
    ),
    _pool(
        "pool_credit_exposure",
        "信用敞口",
        data_type="NUMBER",
        domain_id="dom_credit_risk",
        synonyms=["信用风险敞口", "风险敞口", "敞口"],
        additivity="ADDITIVE",
    ),
    _pool(
        "pool_risk_trade_date",
        "风险交易日",
        data_type="DATE",
        domain_id="dom_credit_risk",
        is_time_axis=True,
        synonyms=["交易日", "风险日期"],
    ),
]

SNAPSHOT = {
    "domains": [PRODUCT_DOMAIN, CREDIT_DOMAIN],
    "pools": PRODUCT_POOLS + CREDIT_POOLS,
    "few_shots": [],
    "entities": [],
}


@pytest.fixture(autouse=True)
def reset_index() -> None:
    recall_service.reload_snapshot(**copy.deepcopy(SNAPSHOT))


def _parse_turn(
    question: str, previous_dsl: dict[str, Any] | None = None
) -> llm_service.ParseDslTurnResult:
    domains = recall_service.match_domains(question)
    recalled = recall_service.recall_pools(question, top_k=15, domains=domains)
    return asyncio.run(
        llm_service.parse_dsl_with_intent(
            question,
            recalled,
            domains=domains,
            few_shots=[],
            previous_dsl=previous_dsl,
            previous_question="上一轮问题" if previous_dsl else None,
            history_brief=[{"turn_index": 1, "question": "上一轮问题"}]
            if previous_dsl
            else None,
        )
    )


def _select_ids(dsl: QueryDSL) -> list[str]:
    return [item.pool_id for item in dsl.select]


def _condition(dsl: QueryDSL, pool_id: str) -> Any:
    return next(
        (condition for condition in dsl.filters.conditions if condition.pool_id == pool_id),
        None,
    )


# ---------------------------------------------------------------------------
# 1. 连续 4 轮追问：初始 -> 剔除固收 -> 只看前 2 -> 追加近一月收益率
# ---------------------------------------------------------------------------


def test_four_turn_followups_preserve_all_previous_conditions() -> None:
    first = _parse_turn("查一下目前各产品的产品名称、产品类型和持仓份额")
    assert first.intent_type == "NEW_QUERY"
    assert first.dsl.status == "READY"
    assert _select_ids(first.dsl) == [
        "pool_prod_name",
        "pool_prod_type",
        "pool_holding_share",
    ]
    assert first.change_notes == []

    second = _parse_turn("剔除固收", first.dsl.model_dump(mode="json"))
    assert second.intent_type == "MODIFY_PREVIOUS"
    assert second.dsl.status == "READY"
    assert _select_ids(second.dsl) == _select_ids(first.dsl)
    removed = _condition(second.dsl, "pool_prod_type")
    assert removed is not None
    assert removed.op == "NOT_IN"
    assert removed.value == ["固收类"]
    assert any("剔除" in note for note in second.change_notes)

    third = _parse_turn("只看前2", second.dsl.model_dump(mode="json"))
    assert third.intent_type == "MODIFY_PREVIOUS"
    assert third.dsl.limit == 2
    assert _select_ids(third.dsl) == _select_ids(second.dsl)
    assert _condition(third.dsl, "pool_prod_type").op == "NOT_IN"
    assert third.dsl.order_by
    assert third.dsl.order_by[0].pool_id == "pool_holding_share"
    assert third.dsl.order_by[0].direction == "DESC"

    fourth = _parse_turn("追加近一月收益率", third.dsl.model_dump(mode="json"))
    assert fourth.intent_type == "MODIFY_PREVIOUS"
    assert _select_ids(fourth.dsl) == [
        "pool_prod_name",
        "pool_prod_type",
        "pool_holding_share",
        "pool_return_1m",
    ]
    # 第 4 轮完整保留全部前序条件
    assert fourth.dsl.limit == 2
    assert _condition(fourth.dsl, "pool_prod_type").op == "NOT_IN"
    assert _condition(fourth.dsl, "pool_prod_type").value == ["固收类"]
    assert fourth.dsl.order_by[0].pool_id == "pool_holding_share"
    assert any("追加字段" in note for note in fourth.change_notes)
    # 严格复验
    QueryDSL.model_validate(fourth.dsl.model_dump(mode="json"))


def test_followup_add_filter_time_and_new_topic() -> None:
    first = _parse_turn("查一下目前各产品的产品名称和持仓份额")

    filtered = _parse_turn("只看权益类", first.dsl.model_dump(mode="json"))
    assert filtered.intent_type == "MODIFY_PREVIOUS"
    condition = _condition(filtered.dsl, "pool_prod_type")
    assert condition is not None and condition.op == "EQ"
    assert condition.value == ["权益类"]
    assert _select_ids(filtered.dsl) == _select_ids(first.dsl)

    timed = _parse_turn("换成近5个交易日", filtered.dsl.model_dump(mode="json"))
    assert timed.intent_type == "MODIFY_PREVIOUS"
    assert timed.dsl.time_range is not None
    assert timed.dsl.time_range.type == "RELATIVE"
    assert timed.dsl.time_range.relative_unit == "TRADING_DAY"
    assert timed.dsl.time_range.relative_value == 5
    assert _condition(timed.dsl, "pool_prod_type").value == ["权益类"]

    # 切新话题：完整新问句应识别为 NEW_QUERY，不继承上一轮产品域条件
    credit = _parse_turn(
        "查信用风险敞口前3的发行人名称、外部评级、联系人手机号和信用敞口",
        timed.dsl.model_dump(mode="json"),
    )
    assert credit.intent_type == "NEW_QUERY"
    assert credit.dsl.status == "READY"
    assert set(_select_ids(credit.dsl)) == {
        "pool_issuer_name",
        "pool_ext_rating",
        "pool_contact_phone",
        "pool_credit_exposure",
    }
    assert credit.dsl.limit == 3
    assert credit.dsl.order_by[0].pool_id == "pool_credit_exposure"
    assert _condition(credit.dsl, "pool_prod_type") is None


def test_reset_context_and_invalid_modify_fallback() -> None:
    first = _parse_turn("查一下目前各产品的产品名称和持仓份额")

    reset = _parse_turn(
        "重新开始，查一下目前各产品的产品名称和持仓份额",
        first.dsl.model_dump(mode="json"),
    )
    assert reset.intent_type == "RESET_CONTEXT"
    assert reset.dsl.status == "READY"
    assert any("重置" in note for note in reset.change_notes)

    # 非法历史 DSL：按无上下文处理，返回 NEW_QUERY
    invalid_previous = _parse_turn("查一下目前各产品的产品名称和持仓份额", {"status": "BROKEN"})
    assert invalid_previous.intent_type == "NEW_QUERY"
    assert invalid_previous.dsl.status == "READY"

    # 增量修改异常时自动回退单轮 NEW_QUERY
    original = llm_service._apply_mock_followup

    def _raise_invalid(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("forced invalid modify")

    llm_service._apply_mock_followup = _raise_invalid  # type: ignore[assignment]
    try:
        fallback = _parse_turn("剔除固收", first.dsl.model_dump(mode="json"))
    finally:
        llm_service._apply_mock_followup = original  # type: ignore[assignment]
    assert fallback.intent_type == "NEW_QUERY"
    assert fallback.dsl.status in {"READY", "NEED_CLARIFICATION", "OUT_OF_SCOPE"}
    assert any("回退" in note for note in fallback.change_notes)


# ---------------------------------------------------------------------------
# 2. 内部接口契约：多轮上下文入参与 intent_type/change_notes 出参
# ---------------------------------------------------------------------------


def test_internal_parse_dsl_multi_turn_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERNAL_TOKEN", "test-internal-token")
    headers = {"X-Internal-Token": "test-internal-token"}

    with TestClient(app) as client:
        reloaded = client.post(
            "/internal/v1/index/reload",
            json=SNAPSHOT,
            headers=headers,
        )
        assert reloaded.status_code == 200, reloaded.text

        first = client.post(
            "/internal/v1/semantic/parse-dsl",
            json={
                "trace_id": "turn-1",
                "question": "查一下目前各产品的产品名称、产品类型和持仓份额",
                "top_k": 15,
            },
            headers=headers,
        )
        assert first.status_code == 200, first.text
        first_data = first.json()
        assert first_data["intent_type"] == "NEW_QUERY"
        assert first_data["change_notes"] == []
        previous_dsl = first_data["dsl"]
        QueryDSL.model_validate(previous_dsl)

        second = client.post(
            "/internal/v1/semantic/parse-dsl",
            json={
                "trace_id": "turn-2",
                "question": "剔除固收",
                "top_k": 15,
                "previous_dsl": previous_dsl,
                "previous_question": "查一下目前各产品的产品名称、产品类型和持仓份额",
                "history_brief": [
                    {
                        "turn_index": 1,
                        "question": "查一下目前各产品的产品名称、产品类型和持仓份额",
                    }
                ],
            },
            headers=headers,
        )
        assert second.status_code == 200, second.text
        second_data = second.json()
        assert second_data["intent_type"] == "MODIFY_PREVIOUS"
        assert second_data["change_notes"]
        dsl = QueryDSL.model_validate(second_data["dsl"])
        assert any(
            condition.pool_id == "pool_prod_type" and condition.op == "NOT_IN"
            for condition in dsl.filters.conditions
        )
        # 兼容旧调用：llm_service.parse_dsl 仍返回 QueryDSL
        legacy = asyncio.run(
            llm_service.parse_dsl(
                "剔除固收",
                recalled_pools=recall_service.recall_pools("剔除固收", top_k=15),
                previous_dsl=previous_dsl,
            )
        )
        assert isinstance(legacy, QueryDSL)
