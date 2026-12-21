"""Phase 6A Task 1 验收测试：编排层 SSE 透出改写句与软歧义备选口径。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db import redis_client
from app.main import app
from app.security.auth import build_auth_headers as auth_headers
from app.services import ai_client, meta_service

FIRST_QUESTION = "查一下目前各产品的产品代码和持仓份额？"
FOLLOWUP_QUESTION = "按产品类型分组查看环比变化"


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
        payload: Any = (
            "[DONE]"
            if raw_data == "[DONE]"
            else (json.loads(raw_data) if raw_data else None)
        )
        events.append((event_name, payload))
    return events


def _done_stage(events: list[tuple[str, Any]], step_key: str) -> dict[str, Any]:
    return next(
        payload
        for name, payload in events
        if name == "stage"
        and payload.get("step_key") == step_key
        and payload.get("status") == "done"
    )


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
    redis_client.clear_result_cache()
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    with TestClient(app, headers=auth_headers("admin")) as client:
        yield client


# ---------------------------------------------------------------------------
# 1. SSE stage_1 透出 rewritten_question，result 透出软歧义备选口径
# ---------------------------------------------------------------------------


def test_sse_semantic_parse_exposes_rewritten_question_and_alternatives(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    redis_client.clear_result_cache()

    first_resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": FIRST_QUESTION},
        headers=auth_headers("admin"),
    )
    assert first_resp.status_code == 200, first_resp.text
    first_events = parse_sse(first_resp.text)
    first_names = [name for name, _ in first_events]
    assert "error" not in first_names, [
        payload for name, payload in first_events if name == "error"
    ]
    assert "result" in first_names
    first_stage = _done_stage(first_events, "SEMANTIC_PARSE")
    assert first_stage["rewritten_question"] == FIRST_QUESTION
    first_result = next(
        payload for name, payload in first_events if name == "result"
    )
    assert first_result["alternative_interpretations"] == []
    session_id = first_result["session_id"]
    assert session_id

    followup_resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": FOLLOWUP_QUESTION, "session_id": session_id},
        headers=auth_headers("admin"),
    )
    assert followup_resp.status_code == 200, followup_resp.text
    followup_events = parse_sse(followup_resp.text)
    followup_names = [name for name, _ in followup_events]
    assert "error" not in followup_names, [
        payload for name, payload in followup_events if name == "error"
    ]
    assert "result" in followup_names

    semantic_done = _done_stage(followup_events, "SEMANTIC_PARSE")
    rewritten = semantic_done.get("rewritten_question") or ""
    for keyword in ("产品类型", "产品代码", "持仓份额", "环比变化"):
        assert keyword in rewritten, f"改写句缺少关键语义 {keyword}：{rewritten}"
    assert rewritten in semantic_done["summary"]
    assert "已结合上轮理解为" in semantic_done["summary"]
    assert semantic_done["branch_badge"] == "多轮继承"

    result_payload = next(
        payload for name, payload in followup_events if name == "result"
    )
    assert result_payload["intent_type"] == "MODIFY_PREVIOUS"
    assert result_payload["row_count"] > 0

    primary_select_ids = [
        item["pool_id"] for item in result_payload["dsl_json"]["select"]
    ]
    assert {"pool_prod_type", "pool_prod_code", "pool_holding_share"} <= set(
        primary_select_ids
    )
    assert any(
        item.get("type") == "MOM" and item.get("pool_id") == "pool_holding_share"
        for item in result_payload["dsl_json"].get("comparisons") or []
    )

    alternatives = result_payload.get("alternative_interpretations")
    assert isinstance(alternatives, list) and alternatives
    alternative = next(
        (
            item
            for item in alternatives
            if "切换为按产品类型汇总" in str(item.get("label") or "")
        ),
        None,
    )
    assert alternative is not None
    assert alternative["description"]
    alt_dsl = alternative["dsl"]
    assert alt_dsl["status"] == "READY"
    alt_select_ids = [item["pool_id"] for item in alt_dsl["select"]]
    assert "pool_prod_type" in alt_select_ids
    assert "pool_holding_share" in alt_select_ids
    assert "pool_prod_code" not in alt_select_ids
    assert any(
        item.get("type") == "MOM" and item.get("pool_id") == "pool_holding_share"
        for item in alt_dsl.get("comparisons") or []
    )


# ---------------------------------------------------------------------------
# 2. 全新无关话题准确判定 NEW_QUERY 且不继承上轮产品持仓条件
# ---------------------------------------------------------------------------


def test_new_topic_followup_does_not_inherit_previous_conditions(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    first_resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": FIRST_QUESTION},
        headers=auth_headers("admin"),
    )
    assert first_resp.status_code == 200, first_resp.text
    first_events = parse_sse(first_resp.text)
    session_id = next(
        payload for name, payload in first_events if name == "result"
    )["session_id"]

    new_resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下昨天的成交滑点", "session_id": session_id},
        headers=auth_headers("admin"),
    )
    assert new_resp.status_code == 200, new_resp.text
    new_events = parse_sse(new_resp.text)
    names = [name for name, _ in new_events]
    assert "error" not in names
    assert "result" not in names
    semantic_done = _done_stage(new_events, "SEMANTIC_PARSE")
    assert semantic_done["rewritten_question"] == "查一下昨天的成交滑点"
    clarify_payload = next(
        payload for name, payload in new_events if name == "clarify"
    )
    assert clarify_payload["intent_type"] == "NEW_QUERY"
    assert clarify_payload["status"] in {"OUT_OF_SCOPE", "NEED_CLARIFICATION"}


# ---------------------------------------------------------------------------
# 3. 真正的实体歧义问句依然正常触发 NEED_CLARIFICATION
# ---------------------------------------------------------------------------


def test_true_entity_ambiguity_still_needs_clarification(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    response = client.post(
        "/api/v1/query/ask",
        json={"question": "查一下稳健的持仓份额"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "NEED_CLARIFICATION"
    assert data["ambiguous_filters"], data
