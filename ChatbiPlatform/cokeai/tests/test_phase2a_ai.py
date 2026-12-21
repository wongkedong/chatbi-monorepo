"""Phase 2A Task 2 验收测试：业务域加权召回、动态 Few-Shot、ES 实体值对齐与通用 Mock 解析。"""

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

from app.config import get_settings
from app.main import app
from app.models.dsl import QueryDSL
from app.services import entity_service, llm_service, recall_service

PRODUCT_DOMAIN = {
    "domain_id": "dom_product",
    "domain_name": "产品域",
    "entity_name": "产品",
    "description": "产品基础信息、每日估值持仓与业绩指标分析",
    "prompt_hints": (
        "产品代码形如 Y001；持仓份额、资产规模为时点半可加指标，"
        "跨多日查询且输出不含日期时默认取区间期末时点值；收益率为百分比。"
    ),
    "status": "ACTIVE",
}

LIMIT_DOMAIN = {
    "domain_id": "dom_limit",
    "domain_name": "合规限额监控",
    "entity_name": "限额规则",
    "description": "合规限额规则与每日占用敞口监控",
    "prompt_hints": "超限指使用率>=100%，预警指使用率>=80%；限额使用率=占用敞口/限额上限*100。",
    "status": "ACTIVE",
}


def _pool(
    pool_id: str,
    pool_name: str,
    pool_desc: str,
    data_type: str = "STRING",
    *,
    domain_id: str = "dom_product",
    unit: str | None = None,
    is_time_axis: bool = False,
    synonyms: list[str] | None = None,
    enum_values: dict[str, str] | None = None,
    pool_kind: str = "BASE",
    formula_expr: str | None = None,
    formula_deps: list[str] | None = None,
    additivity: str = "ADDITIVE",
    entity_index_key: str | None = None,
    status: str = "ACTIVE",
) -> dict[str, Any]:
    return {
        "pool_id": pool_id,
        "pool_name": pool_name,
        "pool_desc": pool_desc,
        "data_type": data_type,
        "unit": unit,
        "lock_level": "SOFT",
        "is_time_axis": is_time_axis,
        "synonyms": synonyms or [],
        "enum_values": enum_values,
        "status": status,
        "domain_id": domain_id,
        "pool_kind": pool_kind,
        "formula_expr": formula_expr,
        "formula_deps": formula_deps or [],
        "additivity": additivity,
        "entity_index_key": entity_index_key,
    }


PRODUCT_POOLS: list[dict[str, Any]] = [
    _pool(
        "pool_prod_code", "产品代码", "产品唯一代码标识，如 Y001",
        synonyms=["产品编码", "代码", "产品编号", "基金代码"],
    ),
    _pool(
        "pool_prod_name", "产品名称", "产品的中文全称，如 Y产品(稳健权益)",
        synonyms=["产品名", "名称", "基金名称"], entity_index_key="idx_product",
    ),
    _pool(
        "pool_holding_share", "持仓份额", "产品持有份额数量（份）",
        data_type="NUMBER", unit="份", synonyms=["份额", "持有份额", "头寸"],
        additivity="SEMI_ADDITIVE_LAST",
    ),
    _pool(
        "pool_aum", "资产规模", "产品资产管理规模（元）",
        data_type="NUMBER", unit="元", synonyms=["规模", "资产管理规模", "AUM", "总资产"],
        additivity="SEMI_ADDITIVE_LAST",
    ),
    _pool(
        "pool_prod_type", "产品类型", "产品分类：权益类、固收类、混合类",
        synonyms=["类型", "产品类别", "产品分类"],
        enum_values={"权益类": "01", "固收类": "02", "混合类": "03"},
    ),
    _pool(
        "pool_trade_date", "交易日期", "估值与业绩数据的交易日",
        data_type="DATE", is_time_axis=True, synonyms=["日期", "交易日", "估值日期", "时间"],
    ),
    _pool(
        "pool_risk_level", "风险等级", "产品风险评级：R2、R3、R4",
        synonyms=["风险级别", "风险评级", "风险"],
    ),
    _pool(
        "pool_manager_name", "基金经理", "产品所属基金经理姓名",
        synonyms=["管理人", "经理", "基金经理名称", "负责人"],
    ),
    _pool(
        "pool_nav", "单位净值", "产品最新单位净值（元）",
        data_type="NUMBER", unit="元", synonyms=["净值", "单位净值", "NAV"],
        additivity="NON_ADDITIVE",
    ),
    _pool(
        "pool_return_1m", "近1月收益率", "产品近一个月收益率（%）",
        data_type="NUMBER", unit="%",
        synonyms=["近一月收益", "近一个月收益率", "月收益率", "1月收益"],
        additivity="NON_ADDITIVE",
    ),
    _pool(
        "pool_return_ytd", "今年以来收益率", "产品年初至今累计收益率（%）",
        data_type="NUMBER", unit="%",
        synonyms=["年初至今收益率", "YTD收益率", "年内收益", "今年以来收益"],
        additivity="NON_ADDITIVE",
    ),
    _pool(
        "pool_max_drawdown", "最大回撤", "产品区间最大回撤（%）",
        data_type="NUMBER", unit="%", synonyms=["回撤", "最大回撤率", "最大回撤幅度"],
        additivity="NON_ADDITIVE",
    ),
    _pool(
        "pool_calc_nav", "推算单位净值", "由资产规模与持仓份额推导的单位净值（元）",
        data_type="NUMBER", unit="元", synonyms=["推算净值", "净值推算"],
        pool_kind="FORMULA",
        formula_expr="ROUND(SUM(${pool_aum}) / NULLIF(SUM(${pool_holding_share}), 0), 4)",
        formula_deps=["pool_aum", "pool_holding_share"],
        additivity="NON_ADDITIVE",
    ),
]

LIMIT_POOLS: list[dict[str, Any]] = [
    _pool(
        "pool_limit_name", "限额名称", "合规限额规则名称",
        domain_id="dom_limit", synonyms=["限额名", "限额规则名称"],
        entity_index_key="idx_limit_rule",
    ),
    _pool(
        "pool_limit_cap", "限额上限", "合规限额上限金额（元）",
        data_type="NUMBER", unit="元", domain_id="dom_limit",
        synonyms=["上限", "限额上限金额", "限额额度"],
    ),
    _pool(
        "pool_used_exposure", "占用敞口", "当前占用敞口金额（元）",
        data_type="NUMBER", unit="元", domain_id="dom_limit",
        synonyms=["敞口", "占用敞口金额", "已用敞口"],
    ),
    _pool(
        "pool_limit_usage_rate", "限额使用率", "占用敞口 / 限额上限 * 100（%）",
        data_type="NUMBER", unit="%", domain_id="dom_limit",
        synonyms=["使用率", "限额占用率", "限额使用比例"],
        pool_kind="FORMULA",
        formula_expr=(
            "ROUND(SUM(${pool_used_exposure}) * 100.0 / "
            "NULLIF(SUM(${pool_limit_cap}), 0), 2)"
        ),
        formula_deps=["pool_used_exposure", "pool_limit_cap"],
        additivity="NON_ADDITIVE",
    ),
    _pool(
        "pool_limit_date", "统计日期", "限额占用敞口的统计交易日",
        data_type="DATE", domain_id="dom_limit", is_time_axis=True,
        synonyms=["日期", "交易日", "数据日期"],
    ),
]

FEW_SHOTS: list[dict[str, Any]] = [
    {
        "shot_id": "shot_prod_single",
        "domain_id": "dom_product",
        "question": "查一下目前各产品的产品代码和持仓份额",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_code", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "SUM"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {"logic": "AND", "conditions": []},
            "limit": 1000,
        },
        "note": "单表 0-JOIN",
        "status": "ACTIVE",
    },
    {
        "shot_id": "shot_prod_top3",
        "domain_id": "dom_product",
        "question": "查目前权益类产品中持仓份额前3的产品名称和持仓份额",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "SUM"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_prod_type", "agg": "NONE", "op": "EQ", "value": ["权益类"]}
                ],
            },
            "order_by": [{"pool_id": "pool_holding_share", "agg": "SUM", "direction": "DESC"}],
            "limit": 3,
        },
        "note": "跨表 + 枚举 + Top3",
        "status": "ACTIVE",
    },
    {
        "shot_id": "shot_prod_watermark",
        "domain_id": "dom_product",
        "question": "查目前所有产品的名称、持仓份额和近一月收益率",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "SUM"},
                {"pool_id": "pool_return_1m", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {"logic": "AND", "conditions": []},
            "limit": 1000,
        },
        "note": "公共水位线",
        "status": "ACTIVE",
    },
    {
        "shot_id": "shot_limit_usage",
        "domain_id": "dom_limit",
        "question": "查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_limit_name", "agg": "NONE"},
                {"pool_id": "pool_limit_cap", "agg": "SUM"},
                {"pool_id": "pool_used_exposure", "agg": "SUM"},
                {"pool_id": "pool_limit_usage_rate", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_limit_date", "type": "LATEST"},
            "filters": {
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
            "limit": 1000,
        },
        "note": "限额预警/超限",
        "status": "ACTIVE",
    },
    {
        "shot_id": "shot_limit_over",
        "domain_id": "dom_limit",
        "question": "查目前超限的限额名称和占用敞口",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_limit_name", "agg": "NONE"},
                {"pool_id": "pool_used_exposure", "agg": "SUM"},
            ],
            "time_range": {"time_pool_id": "pool_limit_date", "type": "LATEST"},
            "filters": {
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
            "limit": 1000,
        },
        "note": "超限",
        "status": "ACTIVE",
    },
    {
        "shot_id": "shot_limit_by_name",
        "domain_id": "dom_limit",
        "question": "按限额名称查占用敞口",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_limit_name", "agg": "NONE"},
                {"pool_id": "pool_used_exposure", "agg": "SUM"},
            ],
            "time_range": {"time_pool_id": "pool_limit_date", "type": "LATEST"},
            "filters": {"logic": "AND", "conditions": []},
            "limit": 1000,
        },
        "note": "按名称查看占用敞口",
        "status": "ACTIVE",
    },
]

ENTITIES: list[dict[str, Any]] = [
    {
        "entity_index_key": "idx_product",
        "records": [
            {"code": "Y001", "name": "Y产品(稳健权益)", "aliases": []},
            {"code": "Y002", "name": "蓝筹精选混合", "aliases": []},
            {"code": "Y003", "name": "稳健固收一号", "aliases": []},
            {"code": "Y004", "name": "均衡配置精选", "aliases": []},
            {"code": "Y005", "name": "增益纯债债券", "aliases": []},
            {"code": "Y006", "name": "成长优选权益", "aliases": []},
        ],
    },
    {
        "entity_index_key": "idx_limit_rule",
        "records": [
            {"code": "LIM_A001", "name": "权益产品持仓集中度限额", "aliases": []},
            {"code": "LIM_A002", "name": "蓝筹精选单一产品风险限额", "aliases": []},
            {"code": "LIM_A003", "name": "固收组合久期敞口限额", "aliases": []},
            {"code": "LIM_B001", "name": "纯债产品信用债敞口限额", "aliases": []},
            {"code": "LIM_B002", "name": "成长优选权益敞口限额", "aliases": []},
            {"code": "LIM_B003", "name": "混合策略组合风险限额", "aliases": []},
        ],
    },
]

ALL_POOLS = PRODUCT_POOLS + LIMIT_POOLS
DUAL_SNAPSHOT = {
    "domains": [PRODUCT_DOMAIN, LIMIT_DOMAIN],
    "pools": ALL_POOLS,
    "few_shots": FEW_SHOTS,
    "entities": ENTITIES,
}
LIMIT_QUESTION = "查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率"


@pytest.fixture(autouse=True)
def reset_dual_snapshot() -> None:
    recall_service.reload_snapshot(**copy.deepcopy(DUAL_SNAPSHOT))


def _auth_headers(token: str | None = None) -> dict[str, str]:
    return {"X-Internal-Token": token if token is not None else get_settings().INTERNAL_TOKEN}


# ---------------------------------------------------------------------------
# DoD 1：双域快照下，限额问句 Top 15 优先命中限额域池并拉出限额域 Few-Shot
# ---------------------------------------------------------------------------


def test_01_dual_domain_weighted_recall_prioritizes_limit_pools() -> None:
    domains = recall_service.match_domains(LIMIT_QUESTION)
    assert domains, "未识别出相关业务域"
    assert domains[0]["domain_id"] == "dom_limit"

    recalled = recall_service.recall_pools(LIMIT_QUESTION, top_k=15, domains=domains)
    assert len(recalled) <= 15
    ids = [pool["pool_id"] for pool in recalled]
    top4 = ids[:4]
    assert set(top4) == {
        "pool_limit_name",
        "pool_limit_cap",
        "pool_used_exposure",
        "pool_limit_usage_rate",
    }, f"限额域核心字段池未优先命中：{top4}"
    assert "pool_limit_date" in ids
    assert ids.index("pool_limit_usage_rate") < ids.index("pool_prod_name")

    weighted = {
        pool["pool_id"]: pool
        for pool in recalled
        if pool["pool_id"] in {"pool_limit_usage_rate", "pool_prod_name"}
    }
    assert weighted["pool_limit_usage_rate"]["domain_weight"] == pytest.approx(1.5)
    if "pool_prod_name" in weighted:
        assert weighted["pool_prod_name"]["domain_weight"] == pytest.approx(1.0)
        assert weighted["pool_limit_usage_rate"]["score"] == pytest.approx(
            weighted["pool_limit_usage_rate"]["base_score"] * 1.5
        )

    # 双域 1.5x 加权验证：去掉 domains 时非命中域权重应为 1.0
    unweighted_recall = recall_service.recall_pools(LIMIT_QUESTION, top_k=15, domains=[])
    unweighted = {
        pool["pool_id"]: pool
        for pool in unweighted_recall
        if pool["pool_id"] == "pool_limit_usage_rate"
    }["pool_limit_usage_rate"]
    assert unweighted["domain_weight"] == pytest.approx(1.0)
    weighted_rate = weighted["pool_limit_usage_rate"]
    assert weighted_rate["score"] == pytest.approx(unweighted["score"] * 1.5)

    # 动态 Few-Shot：优先命中限额域样例 Top 3
    shots = recall_service.recall_few_shots(LIMIT_QUESTION, domains=domains, top_k=3)
    assert len(shots) == 3
    assert all(shot["domain_id"] == "dom_limit" for shot in shots)
    assert shots[0]["shot_id"] == "shot_limit_usage"
    assert all(shot["dsl_json"].get("status") == "READY" for shot in shots)

    # Mock 语义解析：仅选限额域字段池，不串入同名“名称”的产品域字段
    dsl = asyncio.run(
        llm_service.parse_dsl(
            LIMIT_QUESTION, recalled, domains=domains, few_shots=shots
        )
    )
    assert dsl.status == "READY"
    select_ids = {item.pool_id for item in dsl.select}
    assert select_ids == {
        "pool_limit_name",
        "pool_limit_cap",
        "pool_used_exposure",
        "pool_limit_usage_rate",
    }
    assert "pool_prod_name" not in select_ids
    cond = next(
        (c for c in dsl.filters.conditions if c.pool_id == "pool_limit_usage_rate"),
        None,
    )
    assert cond is not None
    assert cond.op == "GTE" and cond.value == [80]
    assert dsl.time_range is not None and dsl.time_range.time_pool_id == "pool_limit_date"


def test_02_dynamic_prompt_contains_domain_hints_formula_and_limit_few_shots() -> None:
    domains = recall_service.match_domains(LIMIT_QUESTION)
    recalled = recall_service.recall_pools(LIMIT_QUESTION, top_k=15, domains=domains)
    shots = recall_service.recall_few_shots(LIMIT_QUESTION, domains=domains, top_k=3)
    prompt = llm_service.build_system_prompt(recalled, domains=domains, few_shots=shots)

    assert "超限指使用率>=100%" in prompt
    assert "合规限额监控" in prompt
    assert "pool_limit_usage_rate" in prompt
    assert "${pool_used_exposure}" in prompt
    assert "shot_limit_usage" not in prompt  # 只注入样例内容，不注入内部 shot_id
    assert "查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率" in prompt
    # 已删除代码内硬编码静态业务 Few-Shot
    assert "查目前权益类产品中持仓份额前3的产品名称和持仓份额" not in prompt


# ---------------------------------------------------------------------------
# DoD 2：全量快照同步至 ES + 实体值对齐三态判定
# ---------------------------------------------------------------------------


def test_03_internal_reload_full_snapshot_and_entity_ground(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CORE_SERVICE_URL", "")
    monkeypatch.setenv("INTERNAL_TOKEN", "test-internal-token")
    headers = {"X-Internal-Token": "test-internal-token"}

    with TestClient(app) as client:
        # 鉴权
        assert client.post("/internal/v1/index/reload", json=DUAL_SNAPSHOT).status_code == 401
        assert (
            client.post(
                "/internal/v1/entity/ground",
                json={"entity_index_key": "idx_product", "raw_value": "Y产品", "top_k": 5},
            ).status_code
            == 401
        )

        reload_resp = client.post(
            "/internal/v1/index/reload",
            json=DUAL_SNAPSHOT,
            headers=headers,
        )
        assert reload_resp.status_code == 200, reload_resp.text
        assert reload_resp.json() == {
            "status": "ok",
            "indexed_count": len(ALL_POOLS),
        }

        # 全量快照应已同步到内存索引
        assert recall_service.indexed_count() == len(ALL_POOLS)
        assert [domain["domain_id"] for domain in recall_service.match_domains(LIMIT_QUESTION)][:1] == [
            "dom_limit"
        ]

        # 精确/子串唯一命中 -> EXACT_MATCH
        exact = client.post(
            "/internal/v1/entity/ground",
            json={"entity_index_key": "idx_product", "raw_value": "Y产品", "top_k": 5},
            headers=headers,
        )
        assert exact.status_code == 200, exact.text
        exact_data = exact.json()
        assert exact_data["match_status"] == "EXACT_MATCH"
        assert exact_data["resolved_code"] == "Y001"
        assert exact_data["resolved_name"] == "Y产品(稳健权益)"
        assert exact_data["candidates"][0]["code"] == "Y001"
        assert exact_data["candidates"][0]["score"] >= 3.0

        # 精确编码命中 -> EXACT_MATCH
        exact_code = client.post(
            "/internal/v1/entity/ground",
            json={"entity_index_key": "idx_product", "raw_value": "Y003", "top_k": 5},
            headers=headers,
        )
        assert exact_code.status_code == 200, exact_code.text
        assert exact_code.json()["match_status"] == "EXACT_MATCH"
        assert exact_code.json()["resolved_code"] == "Y003"

        # 多候选接近 -> AMBIGUOUS（Y001 / Y003 两个候选）
        ambiguous = client.post(
            "/internal/v1/entity/ground",
            json={"entity_index_key": "idx_product", "raw_value": "稳健", "top_k": 5},
            headers=headers,
        )
        assert ambiguous.status_code == 200, ambiguous.text
        amb_data = ambiguous.json()
        assert amb_data["match_status"] == "AMBIGUOUS"
        assert amb_data["resolved_code"] is None
        assert amb_data["resolved_name"] is None
        assert len(amb_data["candidates"]) == 2
        assert {item["code"] for item in amb_data["candidates"]} == {"Y001", "Y003"}
        assert all(item["score"] >= 3.0 for item in amb_data["candidates"])
        assert (
            amb_data["candidates"][0]["score"]
            < amb_data["candidates"][1]["score"] * 1.35
        )

        # 无命中 -> NOT_FOUND
        not_found = client.post(
            "/internal/v1/entity/ground",
            json={
                "entity_index_key": "idx_product",
                "raw_value": "不存在基金XYZ",
                "top_k": 5,
            },
            headers=headers,
        )
        assert not_found.status_code == 200, not_found.text
        assert not_found.json() == {
            "match_status": "NOT_FOUND",
            "resolved_code": None,
            "resolved_name": None,
            "candidates": [],
        }

        # parse-dsl 内部接口返回命中业务域与限额域 Few-Shot
        parsed = client.post(
            "/internal/v1/semantic/parse-dsl",
            json={"trace_id": "task2-limit", "question": LIMIT_QUESTION, "top_k": 15},
            headers=headers,
        )
        assert parsed.status_code == 200, parsed.text
        parsed_data = parsed.json()
        assert parsed_data["matched_domains"][0]["domain_id"] == "dom_limit"
        assert parsed_data["matched_few_shots"]
        assert all(
            shot["domain_id"] == "dom_limit"
            for shot in parsed_data["matched_few_shots"]
        )
        assert {
            item["pool_id"] for item in parsed_data["dsl"]["select"]
        } == {
            "pool_limit_name",
            "pool_limit_cap",
            "pool_used_exposure",
            "pool_limit_usage_rate",
        }
        QueryDSL.model_validate(parsed_data["dsl"])


def test_04_entity_service_sync_is_idempotent_and_handles_missing_index() -> None:
    async def _run() -> None:
        first = await entity_service.sync_entities(copy.deepcopy(ENTITIES))
        second = await entity_service.sync_entities(copy.deepcopy(ENTITIES))
        assert first == 12
        assert second == 12

        missing_index = await entity_service.ground_entity(
            "idx_not_exists", "任意值", top_k=5
        )
        assert missing_index["match_status"] == "NOT_FOUND"
        assert missing_index["candidates"] == []

        empty_value = await entity_service.ground_entity("idx_product", "   ", top_k=5)
        assert empty_value["match_status"] == "NOT_FOUND"

        top1 = await entity_service.ground_entity("idx_product", "稳健", top_k=1)
        assert top1["match_status"] == "AMBIGUOUS"
        assert len(top1["candidates"]) == 1

        limit_hit = await entity_service.ground_entity(
            "idx_limit_rule", "固收组合久期敞口限额", top_k=5
        )
        assert limit_hit["match_status"] == "EXACT_MATCH"
        assert limit_hit["resolved_code"] == "LIM_A003"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# DoD 3：Mock 通用解析限额字段池与模糊实体名
# ---------------------------------------------------------------------------


def test_05_mock_parses_limit_pools_generically() -> None:
    dsl = asyncio.run(llm_service.parse_dsl(LIMIT_QUESTION))
    assert dsl.status == "READY"
    select_by_id = {item.pool_id: item for item in dsl.select}
    assert set(select_by_id) == {
        "pool_limit_name",
        "pool_limit_cap",
        "pool_used_exposure",
        "pool_limit_usage_rate",
    }
    # 公式池不套聚合；可加性基础指标按 SUM 聚合
    assert select_by_id["pool_limit_usage_rate"].agg == "NONE"
    assert select_by_id["pool_limit_cap"].agg == "SUM"
    assert select_by_id["pool_used_exposure"].agg == "SUM"
    assert select_by_id["pool_limit_name"].agg == "NONE"

    conditions = {(c.pool_id, c.op, tuple(c.value)) for c in dsl.filters.conditions}
    assert ("pool_limit_usage_rate", "GTE", (80,)) in conditions
    # 限额名称不应被误判为模糊产品实体
    assert not any(c.pool_id == "pool_limit_name" for c in dsl.filters.conditions)
    assert dsl.time_range is not None
    assert dsl.time_range.time_pool_id == "pool_limit_date"


def test_06_mock_parses_fuzzy_entity_names_into_bound_pool_filters() -> None:
    y_product = asyncio.run(llm_service.parse_dsl("查一下Y产品目前的持仓份额"))
    assert y_product.status == "READY"
    assert "pool_holding_share" in {item.pool_id for item in y_product.select}
    entity_cond = next(
        (c for c in y_product.filters.conditions if c.pool_id == "pool_prod_name"),
        None,
    )
    assert entity_cond is not None
    assert entity_cond.op == "EQ" and entity_cond.value == ["Y产品"]

    steady = asyncio.run(llm_service.parse_dsl("查一下稳健的持仓份额"))
    assert steady.status == "READY"
    steady_cond = next(
        (c for c in steady.filters.conditions if c.pool_id == "pool_prod_name"),
        None,
    )
    assert steady_cond is not None
    assert steady_cond.value == ["稳健"]

    # 精确编码问句仍走编码字段池过滤
    code_dsl = asyncio.run(llm_service.parse_dsl("查一下Y001的风险等级和基金经理"))
    assert code_dsl.status == "READY"
    assert any(
        c.pool_id == "pool_prod_code" and c.value == ["Y001"]
        for c in code_dsl.filters.conditions
    )
    assert {"pool_risk_level", "pool_manager_name"} <= {
        item.pool_id for item in code_dsl.select
    }

    # 泛化“产品”不被误判为具体实体过滤；模糊收益问句仍需反问
    generic = asyncio.run(llm_service.parse_dsl("查一下目前各产品的产品代码和持仓份额"))
    assert generic.status == "READY"
    assert not any(
        c.pool_id == "pool_prod_name" for c in generic.filters.conditions
    )

    vague = asyncio.run(llm_service.parse_dsl("查一下Y产品的收益"))
    assert vague.status == "NEED_CLARIFICATION"
