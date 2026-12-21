"""Phase 2B Task 4 验收测试：Redis 多轮会话状态机、回溯/重置与热点缓存。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db import redis_client
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers

PRODUCT_QUESTION = "查一下目前各产品的产品名称、产品类型和持仓份额"


def _parse_sse(text: str) -> list[tuple[str, Any]]:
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
        payload: Any = "[DONE]" if raw_data == "[DONE]" else (
            json.loads(raw_data) if raw_data else None
        )
        events.append((event_name, payload))
    return events


def _stream_ask(
    client: TestClient,
    question: str,
    headers: dict[str, str],
    session_id: str,
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": question, "session_id": session_id},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    events = _parse_sse(response.text)
    names = [name for name, _ in events]
    assert "result" in names, events
    assert "error" not in names, events
    result = next(payload for name, payload in events if name == "result")
    assert result["session_id"] == session_id
    return result


def _sync_ask(
    client: TestClient,
    question: str,
    headers: dict[str, str],
    session_id: str,
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/ask",
        json={"question": question, "session_id": session_id},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _select_ids(dsl: dict[str, Any]) -> list[str]:
    return [str(item["pool_id"]) for item in dsl.get("select") or []]


def _condition(dsl: dict[str, Any], pool_id: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in (dsl.get("filters") or {}).get("conditions") or []
            if item.get("pool_id") == pool_id
        ),
        None,
    )


@pytest.fixture(scope="module", autouse=True)
def clean_state() -> Any:
    init_all()
    redis_client.clear_result_cache()
    yield
    redis_client.clear_result_cache()


@pytest.fixture(scope="module")
def client() -> Any:
    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 1. 会话 CRUD / 归属校验 / 24h 滑动 TTL
# ---------------------------------------------------------------------------


def test_session_crud_ownership_and_sliding_ttl(client: TestClient) -> None:
    admin_headers = build_auth_headers("admin")
    mgr_headers = build_auth_headers("mgr_a")

    created = client.post("/api/v1/sessions", json={"title": "验收会话"}, headers=admin_headers)
    assert created.status_code == 200, created.text
    session = created.json()
    session_id = session["session_id"]
    assert session["user_id"] == "admin"
    assert session["title"] == "验收会话"
    assert session["turns"] == []
    assert session["active_dsl"] is None

    listed = client.get("/api/v1/sessions", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    assert any(item["session_id"] == session_id for item in listed.json())

    detail = client.get(f"/api/v1/sessions/{session_id}", headers=admin_headers)
    assert detail.status_code == 200
    assert detail.json()["session_id"] == session_id

    turns = client.get(f"/api/v1/sessions/{session_id}/turns", headers=admin_headers)
    assert turns.status_code == 200
    assert turns.json() == []

    # 归属校验：其他用户不可读取/回溯他人会话
    assert client.get(f"/api/v1/sessions/{session_id}", headers=mgr_headers).status_code == 403
    assert client.get(
        f"/api/v1/sessions/{session_id}/turns", headers=mgr_headers
    ).status_code == 403
    assert client.post(
        f"/api/v1/sessions/{session_id}/rollback/1", headers=mgr_headers
    ).status_code == 403

    ttl = redis_client.get_redis().ttl(f"chatbi:session:{session_id}")
    assert 0 < ttl <= redis_client.SESSION_TTL_SECONDS
    assert ttl > redis_client.SESSION_TTL_SECONDS - 120

    # 读取会刷新滑动 TTL
    redis_client.get_redis().expire(f"chatbi:session:{session_id}", 30)
    client.get(f"/api/v1/sessions/{session_id}", headers=admin_headers)
    refreshed_ttl = redis_client.get_redis().ttl(f"chatbi:session:{session_id}")
    assert refreshed_ttl > 30


# ---------------------------------------------------------------------------
# 2. 连续 4 轮追问 -> rollback -> reset
# ---------------------------------------------------------------------------


def test_multiturn_rollback_and_reset(client: TestClient) -> None:
    headers = build_auth_headers("admin")
    created = client.post("/api/v1/sessions", headers=headers)
    assert created.status_code == 200, created.text
    session_id = created.json()["session_id"]

    first = _stream_ask(client, PRODUCT_QUESTION, headers, session_id)
    assert first["turn_index"] == 1
    assert first["intent_type"] == "NEW_QUERY"
    assert first["cache_hit"] is False
    first_dsl = first["dsl_json"]
    assert set(_select_ids(first_dsl)) == {
        "pool_prod_name",
        "pool_prod_type",
        "pool_holding_share",
    }

    second = _stream_ask(client, "剔除固收", headers, session_id)
    assert second["turn_index"] == 2
    assert second["intent_type"] == "MODIFY_PREVIOUS"
    second_condition = _condition(second["dsl_json"], "pool_prod_type")
    assert second_condition is not None
    assert second_condition["op"] == "NOT_IN"
    assert second_condition["value"] == ["固收类"]
    assert set(_select_ids(second["dsl_json"])) == set(_select_ids(first_dsl))

    third = _stream_ask(client, "只看前2", headers, session_id)
    assert third["turn_index"] == 3
    assert third["intent_type"] == "MODIFY_PREVIOUS"
    assert third["dsl_json"]["limit"] == 2
    assert _condition(third["dsl_json"], "pool_prod_type")["op"] == "NOT_IN"

    fourth = _stream_ask(client, "追加近一月收益率", headers, session_id)
    assert fourth["turn_index"] == 4
    assert fourth["intent_type"] == "MODIFY_PREVIOUS"
    assert "pool_return_1m" in _select_ids(fourth["dsl_json"])
    assert fourth["dsl_json"]["limit"] == 2
    assert _condition(fourth["dsl_json"], "pool_prod_type")["value"] == ["固收类"]

    turns = client.get(
        f"/api/v1/sessions/{session_id}/turns", headers=headers
    ).json()
    assert [turn["turn_index"] for turn in turns] == [1, 2, 3, 4]
    assert turns[-1]["intent_type"] == "MODIFY_PREVIOUS"

    # 回溯到第 2 轮：保留 1~2 轮，活动 DSL 恢复为第 2 轮版本
    rollback = client.post(
        f"/api/v1/sessions/{session_id}/rollback/2", headers=headers
    )
    assert rollback.status_code == 200, rollback.text
    rollback_data = rollback.json()
    assert rollback_data["success"] is True
    assert len(rollback_data["turns"]) == 2
    assert rollback_data["active_dsl"] == second["dsl_json"]
    assert rollback_data["active_question"] == "剔除固收"

    # 从第 2 轮分叉：追加列，但不继承回溯前第 3 轮的 Top2
    forked = _stream_ask(client, "追加近一月收益率", headers, session_id)
    assert forked["turn_index"] == 3
    assert forked["intent_type"] == "MODIFY_PREVIOUS"
    assert "pool_return_1m" in _select_ids(forked["dsl_json"])
    assert forked["dsl_json"].get("limit") == 1000
    assert _condition(forked["dsl_json"], "pool_prod_type")["op"] == "NOT_IN"

    # reset：清空 active_dsl，下一轮明确为 NEW_QUERY 且不继承旧条件
    reset = client.post(f"/api/v1/sessions/{session_id}/reset", headers=headers)
    assert reset.status_code == 200, reset.text
    reset_data = reset.json()
    assert reset_data["active_dsl"] is None
    assert reset_data["active_question"] is None
    # 历史轮次仍可查看
    assert len(reset_data["turns"]) == 3

    fresh = _stream_ask(client, "查一下目前各产品的产品代码和持仓份额", headers, session_id)
    assert fresh["intent_type"] == "NEW_QUERY"
    assert _condition(fresh["dsl_json"], "pool_prod_type") is None
    assert set(_select_ids(fresh["dsl_json"])) == {
        "pool_prod_code",
        "pool_holding_share",
    }


# ---------------------------------------------------------------------------
# 3. 热点缓存：重复命中且跨用户绝不串缓存
# ---------------------------------------------------------------------------


def test_hot_result_cache_hit_and_user_isolation(client: TestClient) -> None:
    redis_client.clear_result_cache()
    admin_headers = build_auth_headers("admin")
    mgr_a_headers = build_auth_headers("mgr_a")
    mgr_b_headers = build_auth_headers("mgr_b")
    question = "查一下目前各产品的产品代码和持仓份额"

    session_a = client.post("/api/v1/sessions", headers=admin_headers).json()["session_id"]
    first = _sync_ask(client, question, admin_headers, session_a)
    assert first["cache_hit"] is False
    assert first["row_count"] == 6

    session_b = client.post("/api/v1/sessions", headers=admin_headers).json()["session_id"]
    second = _sync_ask(client, question, admin_headers, session_b)
    assert second["cache_hit"] is True
    assert second["row_count"] == 6
    assert second["rows"] == first["rows"]

    # mgr_a / mgr_b 使用不同缓存键，RLS 结果严格隔离
    session_mgr_a = client.post("/api/v1/sessions", headers=mgr_a_headers).json()["session_id"]
    result_a = _sync_ask(client, question, mgr_a_headers, session_mgr_a)
    assert result_a["cache_hit"] is False
    assert result_a["row_count"] == 4
    assert {row["产品代码"] for row in result_a["rows"]} == {
        "Y001",
        "Y002",
        "Y003",
        "Y004",
    }

    session_mgr_b = client.post("/api/v1/sessions", headers=mgr_b_headers).json()["session_id"]
    result_b = _sync_ask(client, question, mgr_b_headers, session_mgr_b)
    assert result_b["cache_hit"] is False
    assert result_b["row_count"] == 2
    assert {row["产品代码"] for row in result_b["rows"]} == {"Y005", "Y006"}

    # 同一用户再次查询命中自己的缓存，不会读取其他用户结果
    result_a_again = _sync_ask(client, question, mgr_a_headers, session_mgr_a)
    assert result_a_again["cache_hit"] is True
    assert result_a_again["rows"] == result_a["rows"]
    assert {row["产品代码"] for row in result_a_again["rows"]}.isdisjoint(
        {"Y005", "Y006"}
    )


# ---------------------------------------------------------------------------
# 4. /rerun-dsl 微调结果写回会话 active_dsl
# ---------------------------------------------------------------------------


def test_rerun_dsl_writeback_is_inherited_by_next_turn(client: TestClient) -> None:
    headers = build_auth_headers("admin")
    session_id = client.post("/api/v1/sessions", headers=headers).json()["session_id"]
    first = _stream_ask(client, PRODUCT_QUESTION, headers, session_id)

    # 模拟口径胶囊微调：增加权益类筛选
    rerun_dsl = json.loads(json.dumps(first["dsl_json"]))
    rerun_dsl["filters"]["conditions"] = [
        {
            "pool_id": "pool_prod_type",
            "agg": "NONE",
            "op": "EQ",
            "value": ["权益类"],
        }
    ]
    rerun = client.post(
        "/api/v1/query/rerun-dsl",
        json={
            "dsl": rerun_dsl,
            "session_id": session_id,
            "source_trace_id": first["trace_id"],
            "reason": "CAPSULE_EDIT",
        },
        headers=headers,
    )
    assert rerun.status_code == 200, rerun.text
    rerun_events = _parse_sse(rerun.text)
    rerun_result = next(payload for name, payload in rerun_events if name == "result")
    assert rerun_result["session_id"] == session_id
    assert rerun_result["intent_type"] == "MODIFY_PREVIOUS"
    assert rerun_result["row_count"] >= 1

    context = client.get(f"/api/v1/sessions/{session_id}", headers=headers).json()
    assert context["active_dsl"]["filters"]["conditions"][0]["value"] == ["权益类"]

    # 下一轮自然语言追问从 rerun 后的 active_dsl 继承
    follow_up = _stream_ask(client, "追加近一月收益率", headers, session_id)
    assert follow_up["intent_type"] == "MODIFY_PREVIOUS"
    condition = _condition(follow_up["dsl_json"], "pool_prod_type")
    assert condition is not None
    assert condition["op"] == "EQ"
    assert condition["value"] == ["权益类"]
    assert "pool_return_1m" in _select_ids(follow_up["dsl_json"])

    # 仅传 source_trace_id 也能反查会话并写回
    trace_only = client.post(
        "/api/v1/query/rerun-dsl",
        json={
            "dsl": follow_up["dsl_json"],
            "source_trace_id": first["trace_id"],
            "reason": "CAPSULE_EDIT",
        },
        headers=headers,
    )
    assert trace_only.status_code == 200, trace_only.text
    trace_result = next(
        payload for name, payload in _parse_sse(trace_only.text) if name == "result"
    )
    assert trace_result["session_id"] == session_id
