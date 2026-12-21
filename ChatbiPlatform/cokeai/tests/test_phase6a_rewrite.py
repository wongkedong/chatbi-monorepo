"""Phase 6A Task 1 验收测试：多轮上下文独立改写与软/硬歧义分级。"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) in sys.path:
    sys.path.remove(str(SERVICE_ROOT))
sys.path.insert(0, str(SERVICE_ROOT))

# 兼容与 cokecatalog 测试在同一次 pytest 进程中执行：两服务顶层包名均为 app，
# 若 sys.modules 已被 cokecatalog 的 app 占用，则临时切回本服务 app 模块导入后再还原，
# 且仅导入纯服务模块（不导入 Prometheus 观测模块，避免同进程指标冲突）。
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
    from app.models.dsl import QueryDSL
    from app.services import llm_service, recall_service

    for name in [
        name
        for name in list(sys.modules)
        if name == "app" or name.startswith("app.")
    ]:
        sys.modules.pop(name, None)
    sys.modules.update(saved_foreign_modules)
else:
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
    _pool("pool_prod_code", "产品代码", synonyms=["产品编码", "代码", "产品编号"]),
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
        synonyms=["近一月收益", "近一个月收益率"],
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

SNAPSHOT = {
    "domains": [PRODUCT_DOMAIN],
    "pools": PRODUCT_POOLS,
    "few_shots": [],
    "entities": [],
}

FIRST_QUESTION = "查一下目前各产品的产品代码和持仓份额？"
FOLLOWUP_QUESTION = "按产品类型分组查看环比变化"


@pytest.fixture(autouse=True)
def reset_index() -> None:
    recall_service.reload_snapshot(**copy.deepcopy(SNAPSHOT))


def _parse_turn(
    question: str,
    previous_dsl: dict[str, Any] | None = None,
    previous_question: str | None = None,
) -> llm_service.ParseDslTurnResult:
    # 模拟旧调用方仅按本轮短问句召回，验证改写句会触发完整指标再召回
    domains = recall_service.match_domains(question)
    recalled = recall_service.recall_pools(question, top_k=15, domains=domains)
    return asyncio.run(
        llm_service.parse_dsl_with_intent(
            question,
            recalled,
            domains=domains,
            few_shots=[],
            previous_dsl=previous_dsl,
            previous_question=previous_question,
            history_brief=(
                [{"turn_index": 1, "question": previous_question}]
                if previous_dsl
                else None
            ),
        )
    )


def _select_ids(dsl: QueryDSL) -> list[str]:
    return [item.pool_id for item in dsl.select]


# ---------------------------------------------------------------------------
# DoD 1：首轮跳过改写直接出数；第 2 轮分组追问完整改写 + 软歧义备选口径
# ---------------------------------------------------------------------------


def test_first_turn_skips_rewrite_and_followup_groups_with_mom() -> None:
    first = _parse_turn("查一下目前各产品的产品代码和持仓份额？")
    assert first.intent_type == "NEW_QUERY"
    assert first.dsl.status == "READY"
    assert first.rewritten_question == FIRST_QUESTION
    assert first.dsl.rewritten_question == FIRST_QUESTION
    assert first.alternative_interpretations == []
    assert _select_ids(first.dsl) == ["pool_prod_code", "pool_holding_share"]

    previous_dsl = first.dsl.model_dump(mode="json")
    second = _parse_turn(FOLLOWUP_QUESTION, previous_dsl, FIRST_QUESTION)

    assert second.intent_type == "MODIFY_PREVIOUS"
    assert second.dsl.status == "READY"
    assert second.dsl.status != "NEED_CLARIFICATION"
    rewritten = second.rewritten_question or ""
    for keyword in ("产品类型", "产品代码", "持仓份额", "环比变化"):
        assert keyword in rewritten, f"改写句缺少关键语义 {keyword}：{rewritten}"
    assert second.dsl.rewritten_question == rewritten

    # 默认最高置信度口径：保留原明细列，按产品类型分组并计算持仓份额环比
    select_ids = _select_ids(second.dsl)
    assert {"pool_prod_type", "pool_prod_code", "pool_holding_share"} <= set(select_ids)
    assert select_ids.index("pool_prod_type") < select_ids.index("pool_prod_code")
    assert second.dsl.comparisons
    mom = next((c for c in second.dsl.comparisons if c.type == "MOM"), None)
    assert mom is not None
    assert mom.pool_id == "pool_holding_share"

    # 软歧义备选口径：移除产品代码明细列，按产品类型汇总持仓份额并计算环比
    assert second.alternative_interpretations
    assert second.dsl.alternative_interpretations
    alternative = next(
        (
            item
            for item in second.alternative_interpretations
            if "切换为按产品类型汇总" in item.label
        ),
        None,
    )
    assert alternative is not None, [
        item.label for item in second.alternative_interpretations
    ]
    alt_select_ids = [item.pool_id for item in alternative.dsl.select]
    assert alt_select_ids == ["pool_prod_type", "pool_holding_share"]
    assert "pool_prod_code" not in alt_select_ids
    assert alternative.dsl.status == "READY"
    assert any(
        item.type == "MOM" and item.pool_id == "pool_holding_share"
        for item in alternative.dsl.comparisons
    )
    assert "移除产品代码" in alternative.description

    # 序列化后仍可通过严格 DSL 校验
    dumped = second.dsl.model_dump(mode="json")
    QueryDSL.model_validate_json(json.dumps(dumped, ensure_ascii=False))


def test_comparison_only_followup_rewrites_naturally_and_stays_ready() -> None:
    first = _parse_turn(FIRST_QUESTION)
    previous_dsl = first.dsl.model_dump(mode="json")

    followup = _parse_turn("环比变化呢？", previous_dsl, FIRST_QUESTION)
    assert followup.intent_type == "MODIFY_PREVIOUS"
    assert followup.dsl.status == "READY"
    assert followup.rewritten_question == (
        "查一下目前各产品的产品代码和持仓份额的环比变化？"
    )
    assert any(
        item.type == "MOM" and item.pool_id == "pool_holding_share"
        for item in followup.dsl.comparisons
    )


# ---------------------------------------------------------------------------
# DoD 2：追问全新无关话题 -> NEW_QUERY，不继承上轮产品持仓条件
# ---------------------------------------------------------------------------


def test_new_topic_does_not_inherit_previous_conditions() -> None:
    first = _parse_turn(FIRST_QUESTION)
    previous_dsl = first.dsl.model_dump(mode="json")

    new_topic = _parse_turn(
        "查一下昨天的成交滑点", previous_dsl, FIRST_QUESTION
    )
    assert new_topic.intent_type == "NEW_QUERY"
    assert new_topic.rewritten_question == "查一下昨天的成交滑点"
    assert "pool_holding_share" not in _select_ids(new_topic.dsl)
    assert "pool_prod_code" not in _select_ids(new_topic.dsl)
    assert new_topic.dsl.model_dump(mode="json").get("filters", {}).get(
        "conditions"
    ) in ([], None)
    assert new_topic.alternative_interpretations == []


# ---------------------------------------------------------------------------
# DoD 3：真正的歧义问句依然触发 NEED_CLARIFICATION
# ---------------------------------------------------------------------------


def test_true_ambiguity_still_returns_need_clarification() -> None:
    ambiguous = _parse_turn("查一下Y产品的收益", None, None)
    assert ambiguous.intent_type == "NEW_QUERY"
    assert ambiguous.dsl.status == "NEED_CLARIFICATION"
    assert ambiguous.dsl.clarification_msg
    assert ambiguous.dsl.select == []

    # 多轮追问中的硬歧义仍不得被软改写掩盖
    first = _parse_turn(FIRST_QUESTION)
    hard = _parse_turn(
        "查一下Y产品的收益",
        first.dsl.model_dump(mode="json"),
        FIRST_QUESTION,
    )
    assert hard.dsl.status == "NEED_CLARIFICATION"


# ---------------------------------------------------------------------------
# 追加筛选 / 剔除 / TopN / 换时间 / 追加指标等确定性改写规则
# ---------------------------------------------------------------------------


def test_mock_rewrite_covers_remove_filter_topn_time_and_append() -> None:
    first = _parse_turn(FIRST_QUESTION)
    previous_dsl = first.dsl.model_dump(mode="json")

    removed = _parse_turn("剔除权益类", previous_dsl, FIRST_QUESTION)
    assert removed.intent_type == "MODIFY_PREVIOUS"
    assert removed.rewritten_question
    assert "产品代码" in removed.rewritten_question
    assert "持仓份额" in removed.rewritten_question
    assert any("剔除" in note for note in removed.change_notes)
    removed_cond = next(
        (
            item
            for item in removed.dsl.filters.conditions
            if item.pool_id == "pool_prod_type"
        ),
        None,
    )
    assert removed_cond is not None
    assert removed_cond.op == "NOT_IN"
    assert removed_cond.value == ["权益类"]

    filtered = _parse_turn("只看权益类", previous_dsl, FIRST_QUESTION)
    assert filtered.intent_type == "MODIFY_PREVIOUS"
    filter_cond = next(
        (
            item
            for item in filtered.dsl.filters.conditions
            if item.pool_id == "pool_prod_type"
        ),
        None,
    )
    assert filter_cond is not None
    assert filter_cond.op == "EQ"
    assert filter_cond.value == ["权益类"]

    topn = _parse_turn("只看前3", previous_dsl, FIRST_QUESTION)
    assert topn.intent_type == "MODIFY_PREVIOUS"
    assert "前3" in (topn.rewritten_question or "")
    assert topn.dsl.limit == 3
    assert topn.dsl.order_by

    timed = _parse_turn("换成近5个交易日", previous_dsl, FIRST_QUESTION)
    assert timed.intent_type == "MODIFY_PREVIOUS"
    assert "近5个交易日" in (timed.rewritten_question or "")
    assert timed.dsl.time_range is not None
    assert timed.dsl.time_range.type == "RELATIVE"
    assert timed.dsl.time_range.relative_value == 5

    appended = _parse_turn("追加近1月收益率", previous_dsl, FIRST_QUESTION)
    assert appended.intent_type == "MODIFY_PREVIOUS"
    assert "近1月收益率" in (appended.rewritten_question or "")
    assert "pool_return_1m" in _select_ids(appended.dsl)
    assert any("追加字段" in note for note in appended.change_notes)
