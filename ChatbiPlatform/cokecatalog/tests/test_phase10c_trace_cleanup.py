"""Phase 10C Task 1 验收测试：cokecatalog recall_trace 透传、审计持久化与全链路去旧术语。"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
PLATFORM_ROOT = SERVICE_ROOT.parent
if str(SERVICE_ROOT) in sys.path:
    sys.path.remove(str(SERVICE_ROOT))
sys.path.insert(0, str(SERVICE_ROOT))

# 兼容与 cokeai 测试在同一次 pytest 进程中执行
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
    "cokecatalog" not in str(getattr(module, "__file__", "") or "").replace("\\", "/")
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
    from app.models.query import ExecutionTrace, RecallTracePayload
    from app.security.auth import build_auth_headers
    from app.services import query_orchestrator

    _catalog_modules = {
        name: module
        for name, module in list(sys.modules.items())
        if name == "app" or name.startswith("app.")
    }
    for name in list(_catalog_modules):
        sys.modules.pop(name, None)
    sys.modules.update(saved_foreign_modules)
else:
    from app.config import get_settings
    from app.main import app
    from app.models.query import ExecutionTrace, RecallTracePayload
    from app.security.auth import build_auth_headers
    from app.services import query_orchestrator

BANNED_TERMS = ("字段池", "公共池", "锁定字段池", "召回字段池")


def parse_sse(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not event_name:
            continue
        raw_data = "\n".join(data_lines)
        if raw_data == "[DONE]":
            payload: Any = "[DONE]"
        else:
            payload = json.loads(raw_data) if raw_data else None
        events.append((event_name, payload))
    return events


def _sample_recall_trace() -> dict[str, Any]:
    return {
        "entities": [
            {
                "entity_id": "ent_product",
                "entity_name": "资管产品",
                "reason": "命中语义字段所属主体",
            }
        ],
        "field_groups": [
            {
                "group_id": "grp_prod_risk",
                "group_name": "风险指标",
                "entity_name": "资管产品",
                "reason": "问句命中分组触发词「风险」",
            }
        ],
        "fields": [
            {
                "pool_id": "pool_max_drawdown",
                "field_name": "最大回撤",
                "entity_name": "资管产品",
                "group_name": "风险指标",
                "field_role": "METRIC",
                "source_channel": "GROUP_EXPANSION",
                "score": 0.91,
                "reason": "问句命中「资管产品 · 风险指标」主题分组，打包带出核心字段",
            }
        ],
        "value_groundings": [],
        "business_rules": [
            {
                "rule_id": "rule_active_prod",
                "rule_name": "存续产品",
                "rule_type": "NAMED_FILTER",
                "reason": "问句命中触发词「存续产品」",
            }
        ],
        "filtered_noise": {
            "count": 2,
            "samples": ["产品代码.pool_trade_prod_code (JOIN_ONLY)"],
        },
    }


def test_execution_trace_models_carry_recall_trace() -> None:
    payload = _sample_recall_trace()
    trace = ExecutionTrace(recall_trace=payload)
    assert trace.recall_trace is not None
    assert trace.recall_trace.fields[0].pool_id == "pool_max_drawdown"
    assert trace.recall_trace.fields[0].source_channel == "GROUP_EXPANSION"
    assert trace.recall_trace.filtered_noise.count == 2
    parsed = RecallTracePayload(**payload)
    assert parsed.business_rules[0].rule_id == "rule_active_prod"


def test_emit_stage_and_normalizer_expose_recall_trace() -> None:
    trace = _sample_recall_trace()
    stage = query_orchestrator._emit_stage(
        "SEMANTIC_PARSE",
        1,
        "理解问题与上下文",
        "done",
        "命中 1 个指标语义字段 · 新建查询上下文",
        120,
        None,
        ["召回 1 个语义字段", "意图 NEW_QUERY"],
        rewritten_question="查一下存续产品的风险情况",
        recall_trace=trace,
    )
    assert stage["recall_trace"] == trace
    assert stage["execution_trace"]["recall_trace"]["fields"][0]["pool_id"] == "pool_max_drawdown"
    serialized = json.dumps(stage, ensure_ascii=False)
    for term in BANNED_TERMS:
        assert term not in serialized

    normalized = query_orchestrator._extract_recall_trace({"recall_trace": trace})
    assert normalized["filtered_noise"]["count"] == 2
    assert normalized["fields"][0]["reason"]
    empty = query_orchestrator._extract_recall_trace({})
    assert empty["fields"] == []
    assert empty["filtered_noise"] == {"count": 0, "samples": []}


def test_backend_source_strings_free_of_legacy_terms() -> None:
    offenders: list[str] = []
    for service in ("cokeai", "cokecatalog"):
        app_root = PLATFORM_ROOT / service / "app"
        for path in app_root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for term in BANNED_TERMS:
                        if term in node.value:
                            offenders.append(
                                f"{path.relative_to(PLATFORM_ROOT)}:{getattr(node, 'lineno', 0)} -> {term}"
                            )
    assert offenders == [], offenders


@pytest.fixture(scope="module")
def client() -> TestClient:
    with TestClient(app, headers=build_auth_headers("admin")) as test_client:
        yield test_client


def test_stream_sse_and_audit_expose_recall_trace_without_legacy_terms(
    client: TestClient,
) -> None:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下存续产品的风险情况"},
        headers=build_auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    event_names = [name for name, _ in events]
    assert "stage" in event_names
    assert "result" in event_names

    stages = [payload for name, payload in events if name == "stage"]
    semantic_done = next(
        payload
        for payload in stages
        if payload.get("step_key") == "SEMANTIC_PARSE"
        and payload.get("status") == "done"
    )
    stage_trace = semantic_done["recall_trace"]
    assert stage_trace["fields"]
    assert semantic_done["execution_trace"]["recall_trace"] == stage_trace
    for field in stage_trace["fields"]:
        assert field["source_channel"]
        assert field["reason"]
    assert stage_trace["filtered_noise"]["count"] >= 0

    result_payload = next(payload for name, payload in events if name == "result")
    result_trace = result_payload["execution_trace"]["recall_trace"]
    assert result_trace["fields"]
    assert result_payload["recall_trace"] == result_trace
    for field in result_trace["fields"]:
        assert field["source_channel"]
        assert field["reason"]
    assert {"group_id"} <= set().union(
        *[set(group.keys()) for group in result_trace["field_groups"]]
    ) if result_trace["field_groups"] else True

    # 完整 SSE 流与 CaliberCard 均不得出现“字段池 / 公共池”旧术语
    raw_stream = response.text
    caliber_text = json.dumps(result_payload.get("caliber_card") or {}, ensure_ascii=False)
    for term in BANNED_TERMS:
        assert term not in raw_stream
        assert term not in caliber_text

    # 审计日志中持久化 recall_trace（复用 execution_trace_json 列）
    logs = client.get("/api/v1/audit/logs").json()
    target = next(
        (log for log in logs if log["trace_id"] == result_payload["trace_id"]), None
    )
    assert target is not None
    audit_trace = (target.get("execution_trace") or {}).get("recall_trace")
    assert audit_trace is not None
    assert audit_trace["fields"]
    assert target.get("recall_trace") == audit_trace
    audit_trace_text = json.dumps(
        {"recall_trace": audit_trace, "execution_trace": target.get("execution_trace")},
        ensure_ascii=False,
    )
    for term in BANNED_TERMS:
        assert term not in audit_trace_text


def test_caliber_card_and_stage_payload_text_clean() -> None:
    # 无需外部服务即可验证的后端文案清理断言（模型默认契约）
    trace = _sample_recall_trace()
    stage = query_orchestrator._emit_stage(
        "SEMANTIC_PARSE",
        1,
        "理解问题与上下文",
        "done",
        "命中 1 个指标语义字段 · 新建查询上下文",
        10,
        None,
        ["召回 1 个语义字段", "意图 NEW_QUERY"],
        recall_trace=trace,
    )
    assert "语义字段" in stage["summary"] or "语义字段" in " ".join(stage["detail_tags"])
    for term in BANNED_TERMS:
        assert term not in json.dumps(stage, ensure_ascii=False)
