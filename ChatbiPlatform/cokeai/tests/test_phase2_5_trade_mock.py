"""Phase 2.5 Task 3 验收测试：cokeai Mock 模式对动态交易流水字段池的泛化解析。

真实交易流水专题元数据由 Task 4 通过外部 API 动态灌入；本测试用等价的合成快照
（交易流水域 + 一个无关信用风险域）校验通用规则引擎，确保零业务词硬编码：
1. 单轮查询：成交金额、手续费、手续费率公式、净流入、交易员手机号，且业务域隔离；
2. 单轮 TopN（前3）与负向枚举（排除/不含卖出方向 → NOT_IN 且不误选入 SELECT）；
3. 多轮追问：剔除卖出方向 -> 只看前 3 名 -> 那净流入呢，前序字段与条件完整保留；
4. 多轮正向筛选与时间范围切换。
"""

from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path
from typing import Any

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.models.dsl import QueryDSL
from app.services import llm_service, recall_service

TRADE_DOMAIN = {
    "domain_id": "dom_trade_flow",
    "domain_name": "交易流水域",
    "entity_name": "交易台桌",
    "description": "ClickHouse 高频交易流水：逐笔成交、手续费与每日资金流向",
    "prompt_hints": "成交金额、手续费、手续费率、净流入与交易员信息",
    "status": "ACTIVE",
}

CREDIT_DOMAIN = {
    "domain_id": "dom_credit_risk",
    "domain_name": "信用风险域",
    "entity_name": "发行人",
    "description": "发行人基础信息与信用风险敞口",
    "prompt_hints": "信用敞口、风险价值与外部评级",
    "status": "ACTIVE",
}

# 与真实元数据一致：PG 存量产品域也包含同名“交易日期”时间轴字段池
PRODUCT_DOMAIN = {
    "domain_id": "dom_product",
    "domain_name": "产品域",
    "entity_name": "产品",
    "description": "产品基础信息、每日估值持仓与业绩指标分析",
    "prompt_hints": "产品类型枚举：权益类、固收类、混合类",
    "status": "ACTIVE",
}


def _pool(
    pool_id: str,
    pool_name: str,
    *,
    data_type: str = "STRING",
    domain_id: str = "dom_trade_flow",
    is_time_axis: bool = False,
    synonyms: list[str] | None = None,
    enum_values: dict[str, str] | None = None,
    additivity: str = "ADDITIVE",
    pool_kind: str = "BASE",
    formula_expr: str | None = None,
    formula_deps: list[str] | None = None,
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
        "pool_kind": pool_kind,
        "formula_expr": formula_expr,
        "formula_deps": formula_deps or [],
        "additivity": additivity,
        "entity_index_key": None,
        "status": "ACTIVE",
    }


TRADE_POOLS = [
    _pool("pool_trade_prod_code", "产品代码", synonyms=["产品", "标的代码"]),
    _pool("pool_trade_desk", "台桌", synonyms=["交易台桌", "台桌编号"]),
    _pool(
        "pool_trade_date",
        "交易日期",
        data_type="DATE",
        is_time_axis=True,
        synonyms=["交易日", "成交日期"],
    ),
    _pool(
        "pool_trade_side",
        "买卖方向",
        synonyms=["方向", "买卖方向"],
        enum_values={"买入": "BUY", "卖出": "SELL"},
    ),
    _pool("pool_trade_trader_name", "交易员", synonyms=["交易员姓名"]),
    _pool(
        "pool_trade_trader_phone",
        "交易员手机号",
        synonyms=["手机号", "手机号码", "联系电话"],
    ),
    _pool("pool_trade_amount", "成交金额", data_type="NUMBER", synonyms=["成交额", "成交金额合计"]),
    _pool("pool_trade_fee", "手续费", data_type="NUMBER", synonyms=["手续费金额", "佣金"]),
    _pool("pool_trade_net_flow", "净流入", data_type="NUMBER", synonyms=["资金净流入", "净流入金额"]),
    _pool(
        "pool_trade_fee_rate",
        "手续费率",
        data_type="NUMBER",
        pool_kind="FORMULA",
        formula_expr=(
            "ROUND(SUM(${pool_trade_fee}) / NULLIF(SUM(${pool_trade_amount}), 0), 6)"
        ),
        formula_deps=["pool_trade_fee", "pool_trade_amount"],
        synonyms=["费率", "手续费比例"],
        additivity="NON_ADDITIVE",
    ),
]

CREDIT_POOLS = [
    _pool(
        "pool_credit_contact_phone",
        "联系人手机号",
        domain_id="dom_credit_risk",
        synonyms=["手机号", "联系电话"],
    ),
    _pool(
        "pool_credit_exposure",
        "信用敞口",
        data_type="NUMBER",
        domain_id="dom_credit_risk",
        synonyms=["风险敞口"],
    ),
]

PRODUCT_POOLS = [
    _pool("pool_prod_name", "产品名称", domain_id="dom_product", synonyms=["名称", "产品名"]),
    _pool(
        "pool_prod_type",
        "产品类型",
        domain_id="dom_product",
        synonyms=["类型", "产品分类"],
        enum_values={"权益类": "01", "固收类": "02", "混合类": "03"},
    ),
    _pool(
        "pool_prod_trade_date",
        "交易日期",
        data_type="DATE",
        domain_id="dom_product",
        is_time_axis=True,
        synonyms=["日期", "交易日"],
    ),
]

SNAPSHOT = {
    "domains": [TRADE_DOMAIN, PRODUCT_DOMAIN, CREDIT_DOMAIN],
    "pools": TRADE_POOLS + PRODUCT_POOLS + CREDIT_POOLS,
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


def _agg_of(dsl: QueryDSL, pool_id: str) -> str | None:
    return next((item.agg for item in dsl.select if item.pool_id == pool_id), None)


def _condition(dsl: QueryDSL, pool_id: str) -> Any:
    return next(
        (condition for condition in dsl.filters.conditions if condition.pool_id == pool_id),
        None,
    )


# ---------------------------------------------------------------------------
# 1. 单轮查询：动态字段池 + 公式 + 业务域隔离
# ---------------------------------------------------------------------------


def test_single_turn_amount_fee_formula_and_domain_isolation() -> None:
    result = _parse_turn("查一下目前各台桌的成交金额、手续费和手续费率")
    assert result.intent_type == "NEW_QUERY"
    assert result.dsl.status == "READY"
    assert _select_ids(result.dsl) == [
        "pool_trade_desk",
        "pool_trade_amount",
        "pool_trade_fee",
        "pool_trade_fee_rate",
    ]
    assert _agg_of(result.dsl, "pool_trade_desk") == "NONE"
    assert _agg_of(result.dsl, "pool_trade_amount") == "SUM"
    assert _agg_of(result.dsl, "pool_trade_fee") == "SUM"
    # 衍生公式池不套聚合，交由编译器展开 NULLIF 公式
    assert _agg_of(result.dsl, "pool_trade_fee_rate") == "NONE"
    assert result.dsl.time_range is not None
    assert result.dsl.time_range.time_pool_id == "pool_trade_date"

    # 交易员手机号：命中交易流水域，不因同义词“手机号”串入信用风险域字段池
    phone_turn = _parse_turn("查交易员姓名、交易员手机号和成交金额")
    assert phone_turn.dsl.status == "READY"
    assert _select_ids(phone_turn.dsl) == [
        "pool_trade_trader_name",
        "pool_trade_trader_phone",
        "pool_trade_amount",
    ]
    assert "pool_credit_contact_phone" not in _select_ids(phone_turn.dsl)

    net_turn = _parse_turn("查各台桌的净流入")
    assert net_turn.dsl.status == "READY"
    assert _select_ids(net_turn.dsl) == ["pool_trade_desk", "pool_trade_net_flow"]
    assert _agg_of(net_turn.dsl, "pool_trade_net_flow") == "SUM"


# ---------------------------------------------------------------------------
# 2. 单轮 TopN 与枚举极性
# ---------------------------------------------------------------------------


def test_single_turn_topn_and_negative_enum_polarity() -> None:
    top = _parse_turn("查成交金额前3的交易台桌和手续费")
    assert top.dsl.status == "READY"
    assert top.dsl.limit == 3
    assert top.dsl.order_by
    assert top.dsl.order_by[0].pool_id == "pool_trade_amount"
    assert top.dsl.order_by[0].agg == "SUM"
    assert top.dsl.order_by[0].direction == "DESC"

    # 单轮负向枚举：排除/不含 → NOT_IN，且过滤维度不误选入 SELECT
    for question in (
        "查各产品代码的成交金额，排除卖出方向",
        "查各产品代码的成交金额，不含卖出方向",
    ):
        result = _parse_turn(question)
        assert result.dsl.status == "READY"
        assert _select_ids(result.dsl) == ["pool_trade_prod_code", "pool_trade_amount"]
        condition = _condition(result.dsl, "pool_trade_side")
        assert condition is not None
        assert condition.op == "NOT_IN"
        assert condition.value == ["卖出"]

    # 单轮正向枚举保持 EQ/IN 语义
    positive = _parse_turn("查各台桌买入方向的成交金额")
    condition = _condition(positive.dsl, "pool_trade_side")
    assert condition is not None
    assert condition.op == "EQ"
    assert condition.value == ["买入"]
    assert "pool_trade_amount" in _select_ids(positive.dsl)


# ---------------------------------------------------------------------------
# 3. 多轮追问：剔除卖出方向 -> 只看前 3 名 -> 追加净流入
# ---------------------------------------------------------------------------


def test_multiturn_remove_side_top3_space_and_append() -> None:
    first = _parse_turn("查一下目前各台桌的成交金额、手续费和手续费率")
    base_select = _select_ids(first.dsl)

    second = _parse_turn("剔除卖出方向", first.dsl.model_dump(mode="json"))
    assert second.intent_type == "MODIFY_PREVIOUS"
    assert second.dsl.status == "READY"
    assert _select_ids(second.dsl) == base_select
    condition = _condition(second.dsl, "pool_trade_side")
    assert condition is not None
    assert condition.op == "NOT_IN"
    assert condition.value == ["卖出"]
    assert any("剔除" in note for note in second.change_notes)

    # “只看前 3 名”含空格：应解析为 limit=3 + 度量降序，并保留剔除条件
    third = _parse_turn("只看前 3 名", second.dsl.model_dump(mode="json"))
    assert third.intent_type == "MODIFY_PREVIOUS"
    assert third.dsl.status == "READY"
    assert third.dsl.limit == 3
    assert _select_ids(third.dsl) == base_select
    assert _condition(third.dsl, "pool_trade_side").op == "NOT_IN"
    assert _condition(third.dsl, "pool_trade_side").value == ["卖出"]
    assert third.dsl.order_by
    assert third.dsl.order_by[0].pool_id == "pool_trade_amount"
    assert third.dsl.order_by[0].direction == "DESC"
    assert third.change_notes

    fourth = _parse_turn("那净流入呢", third.dsl.model_dump(mode="json"))
    assert fourth.intent_type == "MODIFY_PREVIOUS"
    assert fourth.dsl.status == "READY"
    assert _select_ids(fourth.dsl) == base_select + ["pool_trade_net_flow"]
    assert fourth.dsl.limit == 3
    assert _condition(fourth.dsl, "pool_trade_side").op == "NOT_IN"
    assert fourth.dsl.order_by[0].pool_id == "pool_trade_amount"
    assert any("追加字段" in note for note in fourth.change_notes)
    QueryDSL.model_validate(fourth.dsl.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# 4. 多轮正向筛选与时间范围切换
# ---------------------------------------------------------------------------


def test_multiturn_positive_filter_and_time_switch() -> None:
    first = _parse_turn("查一下目前各台桌的成交金额和手续费")

    filtered = _parse_turn("只看买入", first.dsl.model_dump(mode="json"))
    assert filtered.intent_type == "MODIFY_PREVIOUS"
    condition = _condition(filtered.dsl, "pool_trade_side")
    assert condition is not None
    assert condition.op == "EQ"
    assert condition.value == ["买入"]

    timed = _parse_turn("换成近5个交易日", filtered.dsl.model_dump(mode="json"))
    assert timed.intent_type == "MODIFY_PREVIOUS"
    assert timed.dsl.time_range is not None
    assert timed.dsl.time_range.type == "RELATIVE"
    assert timed.dsl.time_range.relative_unit == "TRADING_DAY"
    assert timed.dsl.time_range.relative_value == 5
    assert _condition(timed.dsl, "pool_trade_side").value == ["买入"]


# ---------------------------------------------------------------------------
# 5. 多业务域共存：时间轴池必须取实际命中业务域，不得误选其它域同名池
# ---------------------------------------------------------------------------


def test_cross_domain_coexistence_time_pool_and_mixed_domain_selection() -> None:
    # “各产品”同时命中产品域与交易流水域，最终目录按命中字段池所属域收敛
    result = _parse_turn("查目前各产品的总成交金额、手续费和手续费率")
    assert result.intent_type == "NEW_QUERY"
    assert result.dsl.status == "READY"
    assert _select_ids(result.dsl) == [
        "pool_trade_prod_code",
        "pool_trade_amount",
        "pool_trade_fee",
        "pool_trade_fee_rate",
    ]
    assert result.dsl.time_range is not None
    # 不能误选产品域的 pool_prod_trade_date
    assert result.dsl.time_range.time_pool_id == "pool_trade_date"

    # 真实跨域问句：两域字段池均被命中，交由后端跨物理数据源守卫拦截
    mixed = _parse_turn("查各产品的产品名称和成交金额")
    selected = _select_ids(mixed.dsl)
    assert "pool_prod_name" in selected
    assert "pool_trade_amount" in selected
