"""Phase 3B-1 Task 3 验收测试：cokeai 熔断字段池热同步、动态 Schema 排除与优雅降级。"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

_SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(_SERVICE_ROOT) in sys.path:
    sys.path.remove(str(_SERVICE_ROOT))
sys.path.insert(0, str(_SERVICE_ROOT))

# 兼容与 cokecatalog 测试在同一次 pytest 进程中执行：两服务顶层包名均为 app，
# 若 sys.modules 已被 cokecatalog 的 app 占用，则临时切换导入本服务 app 模块后再还原，
# 避免污染同进程后续 cokecatalog 测试。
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
    from app.models.dsl import QueryDSL, build_dynamic_dsl_schema
    from app.services import llm_service, recall_service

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
    from app.models.dsl import QueryDSL, build_dynamic_dsl_schema
    from app.services import llm_service, recall_service

PRODUCT_DOMAIN: dict[str, Any] = {
    "domain_id": "dom_product",
    "domain_name": "产品域",
    "entity_name": "产品",
    "description": "产品基础信息、每日估值持仓与业绩指标分析",
    "prompt_hints": "产品代码形如 Y001；持仓份额、资产规模为时点数指标。",
    "status": "ACTIVE",
}

HEALTHY_POOLS: list[dict[str, Any]] = [
    {
        "pool_id": "pool_prod_code",
        "pool_name": "产品代码",
        "pool_desc": "产品唯一代码标识，如 Y001",
        "data_type": "STRING",
        "unit": None,
        "lock_level": "SOFT",
        "is_time_axis": False,
        "synonyms": ["产品编码", "代码", "产品编号"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "formula_expr": None,
        "formula_deps": [],
        "additivity": "ADDITIVE",
        "entity_index_key": None,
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
    },
]

BROKEN_HOLDING_SHARE: dict[str, Any] = {
    "pool_id": "pool_holding_share",
    "pool_name": "持仓份额",
    "pool_desc": "产品持有份额数量（份）",
    "data_type": "NUMBER",
    "synonyms": ["份额", "持有份额", "头寸"],
    "domain_id": "dom_product",
    "pool_kind": "BASE",
    "reason": "映射的数据对象均已熔断维护：obj_prod_valuation",
}


def _auth_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _reload_healthy() -> None:
    recall_service.reload_snapshot(
        domains=[copy.deepcopy(PRODUCT_DOMAIN)],
        pools=copy.deepcopy(HEALTHY_POOLS),
        few_shots=[],
        entities=[],
        broken_pools=[],
    )


def _reload_with_broken() -> None:
    # 故意同时传入完整 pools 与 broken_pools 中重复的池，验证常规召回仅在健康池上进行
    recall_service.reload_snapshot(
        domains=[copy.deepcopy(PRODUCT_DOMAIN)],
        pools=copy.deepcopy(HEALTHY_POOLS),
        few_shots=[],
        entities=[],
        broken_pools=[copy.deepcopy(BROKEN_HOLDING_SHARE)],
    )


# ---------------------------------------------------------------------------
# 1. 召回服务缓存 broken_pools 且常规召回仅基于健康池
# ---------------------------------------------------------------------------


def test_recall_caches_broken_pools_and_excludes_them() -> None:
    _reload_with_broken()
    assert recall_service.indexed_count() == len(HEALTHY_POOLS) - 1
    catalog = recall_service.get_catalog()
    assert "pool_holding_share" not in catalog
    assert {"pool_prod_type", "pool_trade_date", "pool_prod_code"} <= set(catalog)
    assert recall_service.broken_count() == 1
    broken = recall_service.get_broken_pools()
    assert len(broken) == 1
    assert broken[0]["pool_id"] == "pool_holding_share"
    assert broken[0]["reason"]

    # 常规召回不得返回熔断池
    recalled = recall_service.recall_pools("查一下目前权益类产品的持仓份额")
    assert all(item["pool_id"] != "pool_holding_share" for item in recalled)

    # match_broken_pools 强命中名称/同义词；无关问句不命中
    hits = recall_service.match_broken_pools("查一下目前权益类产品的持仓份额")
    assert len(hits) == 1
    assert hits[0]["pool_id"] == "pool_holding_share"
    assert hits[0]["matched_term"] in {"持仓份额", "份额", "持有份额", "头寸"}
    assert hits[0]["reason"]
    assert recall_service.match_broken_pools("查一下目前各产品的产品类型") == []
    assert recall_service.match_broken_pools("") == []

    # 返回深拷贝不污染内存快照
    broken[0]["pool_name"] = "被篡改"
    assert recall_service.get_broken_pools()[0]["pool_name"] == "持仓份额"


# ---------------------------------------------------------------------------
# 2. Mock 模式：健康问句 READY，命中熔断池返回 MAINTENANCE_DEGRADED；Schema 排除熔断池
# ---------------------------------------------------------------------------


def test_mock_parse_degrades_on_broken_pool_and_schema_excludes_it() -> None:
    _reload_healthy()
    healthy_result = asyncio.run(
        llm_service.parse_dsl_with_intent("查一下目前权益类产品的持仓份额")
    )
    assert healthy_result.dsl.status == "READY"
    assert healthy_result.dsl.degraded_pools == []

    _reload_with_broken()
    degraded = asyncio.run(
        llm_service.parse_dsl_with_intent("查一下目前权益类产品的持仓份额")
    )
    assert degraded.dsl.status == "MAINTENANCE_DEGRADED"
    assert degraded.dsl.degraded_pools
    pool_ids = {item["pool_id"] for item in degraded.dsl.degraded_pools}
    assert "pool_holding_share" in pool_ids
    assert any(item.get("reason") for item in degraded.dsl.degraded_pools)
    assert "持仓份额" in str(degraded.dsl.clarification_msg)
    assert "熔断" in str(degraded.dsl.clarification_msg) or "维护" in str(
        degraded.dsl.clarification_msg
    )
    assert "MAINTENANCE" not in str(degraded.intent_type)
    # 返回 DSL 可被严格 QueryDSL 模型复验（含 degraded_pools 字段）
    dumped = degraded.dsl.model_dump(mode="json")
    assert dumped["status"] == "MAINTENANCE_DEGRADED"
    QueryDSL.model_validate(dumped)

    # 仅询问健康字段池仍可正常解析为 READY
    healthy_question = asyncio.run(
        llm_service.parse_dsl_with_intent("查一下目前各产品的产品类型")
    )
    assert healthy_question.dsl.status == "READY"

    # 动态 JSON Schema 基于健康召回集合，严格排除熔断池 ID
    recalled_ids = [
        pool["pool_id"]
        for pool in recall_service.recall_pools(
            "查一下目前权益类产品的持仓份额", top_k=15
        )
    ]
    assert "pool_holding_share" not in recalled_ids
    schema_json = json.dumps(
        build_dynamic_dsl_schema(recalled_ids), ensure_ascii=False
    )
    assert "pool_holding_share" not in schema_json

    # 恢复健康快照后重新可正常解析
    _reload_healthy()
    recovered = asyncio.run(
        llm_service.parse_dsl_with_intent("查一下目前权益类产品的持仓份额")
    )
    assert recovered.dsl.status == "READY"


# ---------------------------------------------------------------------------
# 3. OpenAI 模式同样支持 MAINTENANCE_DEGRADED 短路口
# ---------------------------------------------------------------------------


def test_openai_mode_returns_maintenance_degraded_without_llm_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reload_with_broken()
    monkeypatch.setattr(
        llm_service,
        "get_settings",
        lambda: types.SimpleNamespace(LLM_MODE="openai"),
    )
    # 短路发生在创建 AsyncOpenAI 客户端之前，无需真实网络
    direct = asyncio.run(
        llm_service._parse_dsl_with_openai(
            "查一下目前权益类产品的持仓份额",
            recall_service.recall_pools("查一下目前权益类产品的持仓份额"),
        )
    )
    assert direct.status == "MAINTENANCE_DEGRADED"
    assert direct.degraded_pools
    assert any(
        item["pool_id"] == "pool_holding_share"
        for item in direct.degraded_pools
    )

    result = asyncio.run(
        llm_service.parse_dsl_with_intent("查一下目前权益类产品的持仓份额")
    )
    assert result.dsl.status == "MAINTENANCE_DEGRADED"
    assert result.dsl.degraded_pools
    assert result.dsl.clarification_msg


# ---------------------------------------------------------------------------
# 4. 内部接口：/index/reload 接收 broken_pools，/semantic/parse-dsl 透传降级
# ---------------------------------------------------------------------------


def test_internal_reload_receives_broken_pools_and_returns_degraded_dsl() -> None:
    # 在独立子进程中验证 FastAPI 内部接口，避免与 cokecatalog 同进程时
    # 两服务同名 app 包及 Prometheus 默认注册表指标名冲突。
    script = r'''
import json
import os
import sys
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import app
from app.models.dsl import QueryDSL

payload = json.loads(os.environ["PHASE3B1_DEGRADE_PAYLOAD"])
token = get_settings().INTERNAL_TOKEN
headers = {"X-Internal-Token": token}
result = {}
with TestClient(app) as client:
    reloaded = client.post(
        "/internal/v1/index/reload",
        json={
            "domains": payload["domains"],
            "pools": payload["pools"],
            "broken_pools": payload["broken"],
            "few_shots": [],
            "entities": [],
        },
        headers=headers,
    )
    result["reload_status"] = reloaded.status_code
    result["reload_body"] = reloaded.json()

    parsed = client.post(
        "/internal/v1/semantic/parse-dsl",
        json={
            "trace_id": "trace-degraded-001",
            "question": "查一下目前权益类产品的持仓份额",
            "top_k": 15,
        },
        headers=headers,
    )
    result["parse_status"] = parsed.status_code
    parsed_data = parsed.json()
    result["parse_recalled_ids"] = [
        item.get("pool_id") for item in parsed_data.get("recalled_pools", [])
    ]
    result["parse_dsl"] = parsed_data.get("dsl")
    QueryDSL.model_validate(parsed_data["dsl"])

    recovered_reload = client.post(
        "/internal/v1/index/reload",
        json={
            "domains": payload["domains"],
            "pools": payload["pools"],
            "broken_pools": [],
            "few_shots": [],
            "entities": [],
        },
        headers=headers,
    )
    result["recovered_reload_status"] = recovered_reload.status_code

    recovered = client.post(
        "/internal/v1/semantic/parse-dsl",
        json={
            "trace_id": "trace-degraded-002",
            "question": "查一下目前权益类产品的持仓份额",
            "top_k": 15,
        },
        headers=headers,
    )
    result["recovered_parse_status"] = recovered.status_code
    result["recovered_dsl"] = recovered.json().get("dsl")
print("PHASE3B1_RESULT=" + json.dumps(result, ensure_ascii=False))
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SERVICE_ROOT)
    env["LLM_MODE"] = "mock"
    env.pop("CORE_SERVICE_URL", None)
    env["CORE_SERVICE_URL"] = ""
    env["PHASE3B1_DEGRADE_PAYLOAD"] = json.dumps(
        {
            "domains": [PRODUCT_DOMAIN],
            "pools": HEALTHY_POOLS,
            "broken": [BROKEN_HOLDING_SHARE],
        },
        ensure_ascii=False,
    )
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
    marker = "PHASE3B1_RESULT="
    line = next(
        (row for row in completed.stdout.splitlines() if row.startswith(marker)),
        None,
    )
    assert line is not None, completed.stdout
    result = json.loads(line[len(marker):])
    assert result["reload_status"] == 200
    assert result["reload_body"] == {
        "status": "ok",
        "indexed_count": len(HEALTHY_POOLS) - 1,
    }
    assert result["parse_status"] == 200
    assert all(
        pool_id != "pool_holding_share" for pool_id in result["parse_recalled_ids"]
    )
    dsl = result["parse_dsl"]
    assert dsl["status"] == "MAINTENANCE_DEGRADED"
    assert dsl["degraded_pools"]
    assert any(
        item["pool_id"] == "pool_holding_share"
        for item in dsl["degraded_pools"]
    )
    assert dsl["clarification_msg"]
    assert result["recovered_reload_status"] == 200
    assert result["recovered_parse_status"] == 200
    assert result["recovered_dsl"]["status"] == "READY"
