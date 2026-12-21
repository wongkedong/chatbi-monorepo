"""Phase 3B-2 Task 2 验收测试：双模式 Prompt、多 LoRA 分流器与分版本遥测指标。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]


def _product_domain() -> dict[str, Any]:
    return {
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


def _limit_domain() -> dict[str, Any]:
    return {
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
        "status": "ACTIVE",
        "domain_id": domain_id,
        "pool_kind": pool_kind,
        "formula_expr": formula_expr,
        "formula_deps": formula_deps or [],
        "additivity": additivity,
        "entity_index_key": None,
    }


PRODUCT_POOLS: list[dict[str, Any]] = [
    _pool(
        "pool_prod_code",
        "产品代码",
        "产品唯一代码标识，如 Y001",
        synonyms=["产品编码", "代码", "产品编号", "基金代码"],
    ),
    _pool(
        "pool_prod_name",
        "产品名称",
        "产品的中文全称，如 Y产品(稳健权益)",
        synonyms=["产品名", "名称", "基金名称"],
    ),
    _pool(
        "pool_holding_share",
        "持仓份额",
        "产品持有份额数量（份）",
        data_type="NUMBER",
        unit="份",
        synonyms=["份额", "持有份额", "头寸"],
        additivity="SEMI_ADDITIVE_LAST",
    ),
    _pool(
        "pool_prod_type",
        "产品类型",
        "产品分类：权益类、固收类、混合类",
        synonyms=["类型", "产品类别", "产品分类"],
        enum_values={"权益类": "01", "固收类": "02", "混合类": "03"},
    ),
    _pool(
        "pool_trade_date",
        "交易日期",
        "估值与业绩数据的交易日",
        data_type="DATE",
        is_time_axis=True,
        synonyms=["日期", "交易日", "估值日期", "时间"],
    ),
]

LIMIT_POOLS: list[dict[str, Any]] = [
    _pool(
        "pool_limit_name",
        "限额名称",
        "合规限额规则名称",
        domain_id="dom_limit",
        synonyms=["限额名", "限额规则名称"],
    ),
    _pool(
        "pool_limit_cap",
        "限额上限",
        "合规限额上限金额（元）",
        data_type="NUMBER",
        unit="元",
        domain_id="dom_limit",
        synonyms=["上限", "限额上限金额", "限额额度"],
    ),
    _pool(
        "pool_used_exposure",
        "占用敞口",
        "当前占用敞口金额（元）",
        data_type="NUMBER",
        unit="元",
        domain_id="dom_limit",
        synonyms=["敞口", "占用敞口金额", "已用敞口"],
    ),
    _pool(
        "pool_limit_usage_rate",
        "限额使用率",
        "占用敞口 / 限额上限 * 100（%）",
        data_type="NUMBER",
        unit="%",
        domain_id="dom_limit",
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
        "pool_limit_date",
        "统计日期",
        "限额占用敞口的统计交易日",
        data_type="DATE",
        domain_id="dom_limit",
        is_time_axis=True,
        synonyms=["日期", "交易日", "数据日期"],
    ),
]

FEW_SHOTS: list[dict[str, Any]] = [
    {
        "shot_id": "shot_prod_holding",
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
        "shot_id": "shot_limit_usage",
        "domain_id": "dom_limit",
        "question": "查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率",
        "dsl_json": {
            "status": "READY",
            "select": [
                {"pool_id": "pool_limit_name", "agg": "NONE"},
                {"pool_id": "pool_limit_cap", "agg": "NONE"},
                {"pool_id": "pool_used_exposure", "agg": "NONE"},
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
        "note": "衍生公式 + 阈值过滤",
        "status": "ACTIVE",
    },
]

LIMIT_QUESTION = "查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率"
PRODUCT_QUESTION = "查一下目前各产品的产品代码和持仓份额"


def _routes(
    *,
    base_weight: int = 100,
    lora_weight: int = 0,
    lora_pinning: list[str] | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "route_id": "base-27b",
            "display_name": "基座 27B（全量 Prompt 兜底）",
            "adapter_model_name": "base-27b",
            "prompt_mode": "FULL",
            "traffic_weight": base_weight,
            "domain_pinning": [],
            "is_fallback": True,
            "is_enabled": True,
            "description": "默认兜底基座模型",
        },
        {
            "route_id": "lora-finance-v1",
            "display_name": "金融领域 LoRA v1",
            "adapter_model_name": "lora-finance-v1",
            "prompt_mode": "COMPACT_LORA",
            "traffic_weight": lora_weight,
            "domain_pinning": list(lora_pinning or []),
            "is_fallback": False,
            "is_enabled": True,
            "description": "金融领域 Adapter",
        },
    ]


@pytest.fixture(scope="module")
def ai_modules() -> Iterator[SimpleNamespace]:
    """隔离加载 cokeai 纯服务模块（不导入 Prometheus 观测模块，避免同进程指标冲突）。"""
    saved = {
        name: module
        for name, module in list(sys.modules.items())
        if name == "app" or name.startswith("app.")
    }
    old_path = list(sys.path)
    for name in list(saved):
        sys.modules.pop(name, None)
    sys.path.insert(0, str(SERVICE_ROOT))
    try:
        from app.config import get_settings
        from app.models.dsl import QueryDSL
        from app.services import (
            llm_service,
            model_router,
            prompt_builder,
            recall_service,
        )

        yield SimpleNamespace(
            get_settings=get_settings,
            QueryDSL=QueryDSL,
            llm_service=llm_service,
            model_router=model_router,
            prompt_builder=prompt_builder,
            recall_service=recall_service,
        )
    finally:
        for name in [
            name
            for name in sys.modules
            if name == "app" or name.startswith("app.")
        ]:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
        sys.path[:] = old_path


def _reload_ai_snapshot(ns: SimpleNamespace) -> None:
    ns.recall_service.reload_snapshot(
        domains=[_product_domain(), _limit_domain()],
        pools=[*PRODUCT_POOLS, *LIMIT_POOLS],
        few_shots=FEW_SHOTS,
        entities=[],
        broken_pools=[],
    )


def test_01_compact_lora_prompt_reduces_tokens_by_40_percent(
    ai_modules: SimpleNamespace,
) -> None:
    _reload_ai_snapshot(ai_modules)
    full = ai_modules.prompt_builder.build_prompt_for_question(
        LIMIT_QUESTION, prompt_mode="FULL"
    )
    compact = ai_modules.prompt_builder.build_prompt_for_question(
        LIMIT_QUESTION, prompt_mode="COMPACT_LORA"
    )
    assert full["estimated_tokens"] > 0
    assert compact["estimated_tokens"] > 0
    assert compact["estimated_tokens"] <= full["estimated_tokens"] * 0.6, (
        full["estimated_tokens"],
        compact["estimated_tokens"],
    )
    assert "pool_limit_usage_rate" in compact["system_prompt"]
    assert "pool_limit_usage_rate" in full["system_prompt"]
    assert compact["prompt_mode"] == "COMPACT_LORA"
    assert full["prompt_mode"] == "FULL"

    with pytest.raises(Exception):
        ai_modules.prompt_builder.build_prompt_for_question(
            LIMIT_QUESTION, prompt_mode="INVALID_MODE"
        )


def test_02_domain_pinning_and_weighted_routing(
    ai_modules: SimpleNamespace,
) -> None:
    _reload_ai_snapshot(ai_modules)
    router = ai_modules.model_router

    # 1) dom_limit 绑定 lora-finance-v1，且 lora 全局权重为 0
    router.reload_routes(_routes(lora_weight=0, lora_pinning=["dom_limit"]))
    for index in range(20):
        selected = router.select_route(LIMIT_QUESTION, routing_key=f"limit-{index}")
        assert selected["route_id"] == "lora-finance-v1"
    product_selected = router.select_route(PRODUCT_QUESTION, routing_key="prod-0")
    assert product_selected["route_id"] == "base-27b"

    # 2) 全局 50/50 灰度：100 个不同 routing_key 分流比例落在 35%~65%，同 key 稳定
    router.reload_routes(_routes(base_weight=50, lora_weight=50))
    hits = {"base-27b": 0, "lora-finance-v1": 0}
    for index in range(100):
        route = router.select_route(
            PRODUCT_QUESTION, routing_key=f"gray-key-{index}"
        )
        hits[route["route_id"]] += 1
    assert 35 <= hits["lora-finance-v1"] <= 65, hits
    assert hits["base-27b"] + hits["lora-finance-v1"] == 100
    first = router.select_route(PRODUCT_QUESTION, routing_key="stable-key")[
        "route_id"
    ]
    for _ in range(20):
        assert (
            router.select_route(PRODUCT_QUESTION, routing_key="stable-key")[
                "route_id"
            ]
            == first
        )

    # 3) force_model_version 最高优先级
    router.reload_routes(_routes(lora_weight=0, lora_pinning=["dom_limit"]))
    forced = router.select_route(
        PRODUCT_QUESTION,
        routing_key="prod-0",
        force_model_version="lora-finance-v1",
    )
    assert forced["route_id"] == "lora-finance-v1"
    forced_base = router.select_route(
        LIMIT_QUESTION,
        routing_key="limit-0",
        force_model_version="base-27b",
    )
    assert forced_base["route_id"] == "base-27b"


def test_03_llm_service_telemetry_tracks_route_and_tokens(
    ai_modules: SimpleNamespace,
) -> None:
    _reload_ai_snapshot(ai_modules)
    ai_modules.model_router.reload_routes(_routes())
    base_result = asyncio.run(
        ai_modules.llm_service.parse_dsl_with_intent(
            PRODUCT_QUESTION,
            force_model_version="base-27b",
            routing_key="task2-key",
        )
    )
    lora_result = asyncio.run(
        ai_modules.llm_service.parse_dsl_with_intent(
            PRODUCT_QUESTION,
            force_model_version="lora-finance-v1",
            routing_key="task2-key",
        )
    )
    assert base_result.model_version == "base-27b"
    assert base_result.adapter_model_name == "base-27b"
    assert base_result.prompt_mode == "FULL"
    assert base_result.prompt_tokens > 0
    assert base_result.completion_tokens > 0
    assert lora_result.model_version == "lora-finance-v1"
    assert lora_result.adapter_model_name == "lora-finance-v1"
    assert lora_result.prompt_mode == "COMPACT_LORA"
    assert lora_result.prompt_tokens <= base_result.prompt_tokens * 0.6, (
        base_result.prompt_tokens,
        lora_result.prompt_tokens,
    )


def test_04_internal_endpoints_metrics_and_prompt_preview() -> None:
    """在独立子进程中验证内部接口（避免与 cokecatalog 同进程时 Prometheus 指标冲突）。"""
    payload = {
        "domains": [_product_domain(), _limit_domain()],
        "pools": [*PRODUCT_POOLS, *LIMIT_POOLS],
        "broken_pools": [],
        "few_shots": FEW_SHOTS,
        "entities": [],
        "model_routes": _routes(lora_weight=0, lora_pinning=["dom_limit"]),
    }
    script = r'''
import json
import os
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import app

payload = json.loads(os.environ["PHASE3B2_ROUTER_PAYLOAD"])
headers = {"X-Internal-Token": get_settings().INTERNAL_TOKEN}
client = TestClient(app)
result = {}

reload_resp = client.post("/internal/v1/index/reload", json=payload, headers=headers)
result["reload_status"] = reload_resp.status_code

base_resp = client.post(
    "/internal/v1/semantic/parse-dsl",
    headers=headers,
    json={
        "trace_id": "sub-base",
        "question": os.environ["PHASE3B2_PRODUCT_QUESTION"],
        "top_k": 15,
        "force_model_version": "base-27b",
        "routing_key": "sub-key",
    },
)
result["base_status"] = base_resp.status_code
base_data = base_resp.json()
result["base"] = base_data

lora_resp = client.post(
    "/internal/v1/semantic/parse-dsl",
    headers=headers,
    json={
        "trace_id": "sub-lora",
        "question": os.environ["PHASE3B2_PRODUCT_QUESTION"],
        "top_k": 15,
        "force_model_version": "lora-finance-v1",
        "routing_key": "sub-key",
    },
)
result["lora_status"] = lora_resp.status_code
result["lora"] = lora_resp.json()

limit_resp = client.post(
    "/internal/v1/semantic/parse-dsl",
    headers=headers,
    json={
        "trace_id": "sub-limit",
        "question": os.environ["PHASE3B2_LIMIT_QUESTION"],
        "top_k": 15,
        "routing_key": "sub-limit-key",
    },
)
result["limit_status"] = limit_resp.status_code
result["limit"] = limit_resp.json()

full_preview = client.post(
    "/internal/v1/prompt/preview",
    headers=headers,
    json={
        "question": os.environ["PHASE3B2_LIMIT_QUESTION"],
        "previous_dsl": None,
        "prompt_mode": "FULL",
        "top_k": 15,
    },
)
compact_preview = client.post(
    "/internal/v1/prompt/preview",
    headers=headers,
    json={
        "question": os.environ["PHASE3B2_LIMIT_QUESTION"],
        "previous_dsl": None,
        "prompt_mode": "COMPACT_LORA",
        "top_k": 15,
    },
)
result["full_preview"] = full_preview.json()
result["compact_preview"] = compact_preview.json()
result["full_preview_status"] = full_preview.status_code
result["compact_preview_status"] = compact_preview.status_code

metrics_resp = client.get("/metrics")
result["metrics_status"] = metrics_resp.status_code
metrics_text = metrics_resp.text
result["has_tokens_metric"] = "cokeai_llm_tokens_total" in metrics_text
result["has_latency_metric"] = "cokeai_llm_latency_seconds" in metrics_text
result["has_requests_metric"] = "cokeai_llm_requests_total" in metrics_text
result["has_lora_label"] = 'model_version="lora-finance-v1"' in metrics_text
print("PHASE3B2_ROUTER_RESULT=" + json.dumps(result, ensure_ascii=False))
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SERVICE_ROOT)
    env["LLM_MODE"] = "mock"
    env["CORE_SERVICE_URL"] = ""
    env["INTERNAL_TOKEN"] = "phase3b2-router-token"
    env["PHASE3B2_ROUTER_PAYLOAD"] = json.dumps(payload, ensure_ascii=False)
    env["PHASE3B2_PRODUCT_QUESTION"] = PRODUCT_QUESTION
    env["PHASE3B2_LIMIT_QUESTION"] = LIMIT_QUESTION
    completed = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert completed.returncode == 0, (
        f"subprocess failed: {completed.stdout}\n{completed.stderr}"
    )
    marker = "PHASE3B2_ROUTER_RESULT="
    result_line = next(
        (line for line in completed.stdout.splitlines() if line.startswith(marker)),
        None,
    )
    assert result_line is not None, completed.stdout
    result = json.loads(result_line[len(marker):])

    assert result["reload_status"] == 200
    assert result["base_status"] == 200
    assert result["lora_status"] == 200
    assert result["limit_status"] == 200

    base = result["base"]
    lora = result["lora"]
    limit = result["limit"]
    assert base["model_version"] == "base-27b"
    assert base["adapter_model_name"] == "base-27b"
    assert base["prompt_mode"] == "FULL"
    assert base["prompt_tokens"] > 0
    assert base["completion_tokens"] > 0
    assert isinstance(base["llm_latency_ms"], int)

    assert lora["model_version"] == "lora-finance-v1"
    assert lora["adapter_model_name"] == "lora-finance-v1"
    assert lora["prompt_mode"] == "COMPACT_LORA"
    assert lora["prompt_tokens"] > 0
    assert lora["prompt_tokens"] <= base["prompt_tokens"] * 0.6, (
        base["prompt_tokens"],
        lora["prompt_tokens"],
    )

    assert limit["model_version"] == "lora-finance-v1"
    assert limit["prompt_mode"] == "COMPACT_LORA"

    assert result["full_preview_status"] == 200
    assert result["compact_preview_status"] == 200
    full_preview = result["full_preview"]
    compact_preview = result["compact_preview"]
    assert full_preview["system_prompt"]
    assert full_preview["user_prompt"] == LIMIT_QUESTION
    assert compact_preview["estimated_tokens"] <= (
        full_preview["estimated_tokens"] * 0.6
    ), (full_preview["estimated_tokens"], compact_preview["estimated_tokens"])

    assert result["metrics_status"] == 200
    assert result["has_tokens_metric"] is True
    assert result["has_latency_metric"] is True
    assert result["has_requests_metric"] is True
    assert result["has_lora_label"] is True
