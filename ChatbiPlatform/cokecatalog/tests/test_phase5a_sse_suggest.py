"""Phase 5A Task 1 验收测试：SSE 5 步富阶段负载与 `/` 快捷联想接口。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db import redis_client
from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.models.dsl import QueryDSL
from app.security.auth import build_auth_headers as auth_headers
from app.services import ai_client, meta_service, query_orchestrator

STANDARD_STEP_KEYS = [
    "SEMANTIC_PARSE",
    "ROUTE_AND_GUARD",
    "CALIBER_AND_AUTH",
    "DATA_EXECUTION",
    "VISUAL_AND_EXPLAIN",
]


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    init_all()
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    with TestClient(app, headers=auth_headers("admin")) as test_client:
        yield test_client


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
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        if not event_name:
            continue
        raw_data = "\n".join(data_lines)
        payload: Any = (
            "[DONE]"
            if raw_data == "[DONE]"
            else (json.loads(raw_data) if raw_data else None)
        )
        events.append((event_name, payload))
    return events


def _stage_payloads(events: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [payload for name, payload in events if name == "stage"]


def _done_stages(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [payload for payload in stages if payload.get("status") == "done"]


def _set_object_health(obj_id: str, health_status: str) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE meta_data_object SET health_status = %s WHERE obj_id = %s",
            (health_status, obj_id),
        )
        conn.commit()
    finally:
        conn.close()


async def _collect_events(
    iterator: AsyncIterator[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    return [item async for item in iterator]


# ---------------------------------------------------------------------------
# 1. 正常问数流：依次收到 5 个标准 step_key，done 事件含 summary 与耗时
# ---------------------------------------------------------------------------


def test_01_stream_emits_five_rich_stages_in_order(client: TestClient) -> None:
    redis_client.clear_result_cache()
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names[0] == "stage"
    assert names[-1] == "done"
    assert "error" not in names

    stages = _stage_payloads(events)
    done_stages = _done_stages(stages)
    assert [payload["step_key"] for payload in done_stages] == STANDARD_STEP_KEYS

    for index, payload in enumerate(done_stages, start=1):
        assert payload["step_index"] == index
        assert payload["title"]
        assert isinstance(payload["summary"], str) and payload["summary"].strip()
        assert payload["message"].strip()
        assert isinstance(payload["latency_ms"], int) and payload["latency_ms"] >= 0
        assert isinstance(payload["detail_tags"], list)
        # 旧字段向后兼容
        assert payload["step"] and payload["stage"]
        assert "branch_badge" in payload

    # 每个步骤都有 running 事件且先于对应 done 事件
    for step_key in STANDARD_STEP_KEYS:
        statuses = [
            payload["status"] for payload in stages if payload["step_key"] == step_key
        ]
        assert "running" in statuses
        assert statuses.index("running") < statuses.index("done")


# ---------------------------------------------------------------------------
# 2. 热点缓存命中：DATA_EXECUTION 携带 branch_badge="缓存命中"
# ---------------------------------------------------------------------------


def test_02_cache_hit_carries_branch_badge(client: TestClient) -> None:
    redis_client.clear_result_cache()
    question = "查一下目前各产品的产品代码和持仓份额"
    first = client.post(
        "/api/v1/query/ask/stream",
        json={"question": question},
        headers=auth_headers("admin"),
    )
    assert first.status_code == 200, first.text
    first_events = parse_sse(first.text)
    first_result = next(payload for name, payload in first_events if name == "result")
    assert first_result["cache_hit"] is False

    second = client.post(
        "/api/v1/query/ask/stream",
        json={"question": question},
        headers=auth_headers("admin"),
    )
    assert second.status_code == 200, second.text
    second_events = parse_sse(second.text)
    second_result = next(payload for name, payload in second_events if name == "result")
    assert second_result["cache_hit"] is True

    data_done = next(
        payload
        for payload in _done_stages(_stage_payloads(second_events))
        if payload["step_key"] == "DATA_EXECUTION"
    )
    assert data_done["branch_badge"] == "缓存命中"
    assert "缓存" in data_done["summary"]
    assert data_done["latency_ms"] >= 0


# ---------------------------------------------------------------------------
# 3. 多轮追问：SEMANTIC_PARSE 携带 branch_badge="多轮继承"
# ---------------------------------------------------------------------------


def test_03_multiturn_carries_inherit_badge(client: TestClient) -> None:
    redis_client.clear_result_cache()
    first = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
        headers=auth_headers("admin"),
    )
    assert first.status_code == 200, first.text
    first_events = parse_sse(first.text)
    first_result = next(payload for name, payload in first_events if name == "result")
    session_id = first_result["session_id"]
    assert session_id

    followup = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "追加近一月收益率", "session_id": session_id},
        headers=auth_headers("admin"),
    )
    assert followup.status_code == 200, followup.text
    followup_events = parse_sse(followup.text)
    assert "error" not in [name for name, _ in followup_events]
    semantic_done = next(
        payload
        for payload in _done_stages(_stage_payloads(followup_events))
        if payload["step_key"] == "SEMANTIC_PARSE"
    )
    assert semantic_done["branch_badge"] == "多轮继承"
    assert "多轮继承" in semantic_done["summary"]


# ---------------------------------------------------------------------------
# 4. N:M / 多事实对象预聚合：ROUTE_AND_GUARD 携带 branch_badge="N:M 防膨胀"
# ---------------------------------------------------------------------------


def test_04_pre_agg_route_carries_nm_badge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis_client.clear_result_cache()
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
                {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
                {"pool_id": "pool_return_1m", "agg": "SUM", "alias": "近1月收益率"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {"logic": "AND", "conditions": []},
            "order_by": [
                {"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}
            ],
            "limit": 100,
        }
    )

    async def fake_parse_with_ai(*args: Any, **kwargs: Any) -> Any:
        payload = dsl.model_dump(mode="json")
        return [], payload, dsl, "NEW_QUERY", [], {}

    monkeypatch.setattr(query_orchestrator, "_parse_with_ai", fake_parse_with_ai)
    events = asyncio.run(
        _collect_events(
            query_orchestrator.stream_ask_events("多表聚合防膨胀测试", "admin")
        )
    )
    names = [name for name, _ in events]
    assert "error" not in names, [data for name, data in events if name == "error"]
    assert names[-1] == "done"
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["caliber_card"]["fanout_protected"] is True

    route_done = next(
        payload
        for payload in _done_stages(
            [data for name, data in events if name == "stage"]
        )
        if payload["step_key"] == "ROUTE_AND_GUARD"
    )
    assert route_done["branch_badge"] == "N:M 防膨胀"
    assert "N:M" in route_done["summary"]


# ---------------------------------------------------------------------------
# 5. 快捷联想接口：q 模糊匹配、limit 约束、未登录 401
# ---------------------------------------------------------------------------


def test_05_suggest_terms_contract_and_auth(client: TestClient) -> None:
    response = client.get(
        "/api/v1/query/suggest-terms",
        params={"q": "持仓"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict) and isinstance(payload.get("items"), list)
    items = payload["items"]
    assert items
    holding = next(
        (item for item in items if item["pool_id"] == "pool_holding_share"), None
    )
    assert holding is not None
    assert holding["term_type"] == "METRIC"
    assert holding["label"] == "持仓份额"
    assert holding["domain_name"]
    assert "最新交易日" in holding["hint"]
    for item in items:
        assert {"term_type", "label", "pool_id", "domain_name", "hint"} <= set(item)

    # 同义词模糊匹配
    synonym_resp = client.get(
        "/api/v1/query/suggest-terms",
        params={"q": "头寸"},
        headers=auth_headers("admin"),
    )
    assert synonym_resp.status_code == 200, synonym_resp.text
    synonym_ids = {item["pool_id"] for item in synonym_resp.json()["items"]}
    assert "pool_holding_share" in synonym_ids

    # limit 默认 15、最大 30
    limited = client.get(
        "/api/v1/query/suggest-terms",
        params={"limit": 2},
        headers=auth_headers("admin"),
    )
    assert limited.status_code == 200
    assert len(limited.json()["items"]) <= 2
    capped = client.get(
        "/api/v1/query/suggest-terms",
        params={"limit": 100},
        headers=auth_headers("admin"),
    )
    assert capped.status_code == 200
    assert len(capped.json()["items"]) <= 30

    # 未登录返回 401
    with TestClient(app) as anonymous_client:
        unauthorized = anonymous_client.get(
            "/api/v1/query/suggest-terms", params={"q": "持仓"}
        )
        assert unauthorized.status_code == 401


# ---------------------------------------------------------------------------
# 6. 已熔断字段池（及其依赖公式池）不得出现在联想结果中
# ---------------------------------------------------------------------------


def test_06_suggest_terms_excludes_broken_pools(client: TestClient) -> None:
    _set_object_health("obj_prod_valuation", "BROKEN")
    try:
        response = client.get(
            "/api/v1/query/suggest-terms",
            params={"q": "持仓"},
            headers=auth_headers("admin"),
        )
        assert response.status_code == 200, response.text
        pool_ids = {item["pool_id"] for item in response.json()["items"]}
        assert "pool_holding_share" not in pool_ids
        # 依赖 holding_share / aum 的衍生公式池同步熔断
        assert "pool_calc_nav" not in pool_ids

        all_resp = client.get(
            "/api/v1/query/suggest-terms",
            params={"limit": 30},
            headers=auth_headers("admin"),
        )
        assert all_resp.status_code == 200
        all_ids = {item["pool_id"] for item in all_resp.json()["items"]}
        assert "pool_holding_share" not in all_ids
        assert "pool_calc_nav" not in all_ids
    finally:
        _set_object_health("obj_prod_valuation", "HEALTHY")
        try:
            asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
        except Exception:  # noqa: BLE001
            pass
