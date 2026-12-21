"""Task 3 验收：SSE 流式问数事件序列与字段池变更跨服务热同步。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.init_seed import init_all
from app.security.auth import build_auth_headers as auth_headers
from app.main import app
from app.services import ai_client, meta_service


@pytest.fixture(scope="module")
def client() -> TestClient:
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
        if raw_data == "[DONE]":
            payload: Any = "[DONE]"
        else:
            payload = json.loads(raw_data) if raw_data else None
        events.append((event_name, payload))
    return events


def test_01_stream_sse_contract_and_event_order(client: TestClient) -> None:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers.get("cache-control") == "no-cache"
    assert response.headers.get("x-accel-buffering") == "no"

    events = parse_sse(response.text)
    event_names = [name for name, _ in events]
    assert event_names[0] == "stage"
    assert event_names[-1] == "done"
    assert "result" in event_names
    assert "summary_delta" in event_names
    assert "clarify" not in event_names
    assert "error" not in event_names

    stages = [payload for name, payload in events if name == "stage"]
    stage_steps = [payload["step"] for payload in stages]
    assert stage_steps[:3] == ["PARSING_DSL", "COMPILING_SQL", "EXECUTING_SQL"]
    assert "GENERATING_SUMMARY" in stage_steps
    assert all(payload.get("message") for payload in stages)

    result_index = event_names.index("result")
    result_payload = events[result_index][1]
    assert result_payload["trace_id"]
    assert result_payload["row_count"] == 6
    assert len(result_payload["rows"]) == 6
    assert set(result_payload["columns"]) == {"产品代码", "持仓份额"}
    assert "JOIN" not in result_payload["debug_sql"].upper()
    assert result_payload["dsl_json"]["status"] == "READY"
    assert result_payload["caliber_card"]["is_downgraded"] is True
    assert result_payload["caliber_card"]["effective_date"] == "2026-12-18"

    # result 必须在 summary_delta 之前、done 在最后
    summary_indices = [i for i, name in enumerate(event_names) if name == "summary_delta"]
    assert summary_indices and all(i > result_index for i in summary_indices)
    assert max(summary_indices) < len(event_names) - 1
    deltas = [events[i][1]["delta"] for i in summary_indices]
    assert len(deltas) >= 2
    assert all(isinstance(delta, str) and delta for delta in deltas)
    summary = "".join(deltas)
    assert "本次查询共返回 6 条结果" in summary

    done_payload = events[-1][1]
    assert done_payload["trace_id"] == result_payload["trace_id"]
    assert done_payload["exec_status"] == "SUCCESS"
    assert isinstance(done_payload["latency_ms"], int) and done_payload["latency_ms"] >= 0

    # 审计日志落库校验
    logs = client.get("/api/v1/audit/logs").json()
    target = next((log for log in logs if log["trace_id"] == result_payload["trace_id"]), None)
    assert target is not None
    assert target["status"] == "SUCCESS"
    assert target["row_count"] == 6
    assert target["answer_summary"] == summary


def test_02_stream_clarify_event_for_vague_question(client: TestClient) -> None:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下Y产品的收益"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names[0] == "stage"
    assert "clarify" in names
    assert "result" not in names
    assert names[-1] == "done"
    clarify_payload = next(payload for name, payload in events if name == "clarify")
    assert clarify_payload["status"] == "NEED_CLARIFICATION"
    assert clarify_payload["message"]
    assert clarify_payload["trace_id"]


def test_03_stream_rls_isolation(client: TestClient) -> None:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
        headers=auth_headers("mgr_b"),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    result_payload = next(payload for name, payload in events if name == "result")
    assert result_payload["row_count"] == 2
    assert "manager_id IN ('MGR_B')" in result_payload["debug_sql"]
    assert {row["产品代码"] for row in result_payload["rows"]} == {"Y005", "Y006"}


def test_04_internal_snapshot_endpoint_auth_and_shape(client: TestClient) -> None:
    settings = get_settings()
    assert client.get("/internal/v1/meta/pools/snapshot").status_code == 401
    assert (
        client.get(
            "/internal/v1/meta/pools/snapshot",
            headers={"X-Internal-Token": "wrong-token"},
        ).status_code
        == 401
    )
    response = client.get(
        "/internal/v1/meta/pools/snapshot",
        headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
    )
    assert response.status_code == 200, response.text
    pools = response.json()
    assert isinstance(pools, list)
    assert len(pools) == 13
    sample = next(pool for pool in pools if pool["pool_id"] == "pool_holding_share")
    assert sample["synonyms"] == ["份额", "持有份额", "头寸"]
    assert sample["is_time_axis"] is False
    assert {"pool_id", "pool_name", "pool_desc", "data_type", "unit", "lock_level",
            "is_time_axis", "synonyms", "enum_values"} <= set(sample)


def test_05_meta_pool_synonym_update_hot_syncs_ai_service(client: TestClient) -> None:
    settings = get_settings()
    pools = client.get("/api/v1/meta/pools").json()
    holding = next(pool for pool in pools if pool["pool_id"] == "pool_holding_share")
    original_synonyms = list(holding["synonyms"])
    new_synonym = "仓位总览"

    try:
        updated = client.put(
            "/api/v1/meta/pools/pool_holding_share",
            json={"synonyms": original_synonyms + [new_synonym]},
        )
        assert updated.status_code == 200, updated.text
        assert new_synonym in updated.json()["synonyms"]

        # 立即用新同义词向 cokeai 验证召回命中（无需重启）
        ai_resp = httpx.post(
            f"{settings.AI_SERVICE_URL.rstrip('/')}/internal/v1/semantic/parse-dsl",
            json={"trace_id": "sync-test", "question": "仓位总览", "top_k": 3},
            headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
            timeout=10.0,
            trust_env=False,
        )
        assert ai_resp.status_code == 200, ai_resp.text
        recalled = ai_resp.json()["recalled_pools"]
        assert recalled[0]["pool_id"] == "pool_holding_share"
        assert recalled[0]["matched_by"] == "exact"
        assert recalled[0]["matched_term"] == new_synonym

        # 立即用新同义词发起完整问数并成功返回数据
        ask_resp = client.post(
            "/api/v1/query/ask",
            json={"question": "查一下目前各产品的产品代码和仓位总览"},
            headers=auth_headers("admin"),
        )
        assert ask_resp.status_code == 200, ask_resp.text
        ask_data = ask_resp.json()
        assert ask_data["status"] == "SUCCESS"
        assert {item["pool_id"] for item in ask_data["dsl"]["select"]} == {
            "pool_prod_code",
            "pool_holding_share",
        }
        assert ask_data["row_count"] == 6
    finally:
        restore = client.put(
            "/api/v1/meta/pools/pool_holding_share",
            json={"synonyms": original_synonyms},
        )
        assert restore.status_code == 200, restore.text
        ai_restored = httpx.post(
            f"{settings.AI_SERVICE_URL.rstrip('/')}/internal/v1/semantic/parse-dsl",
            json={"trace_id": "sync-restore", "question": new_synonym, "top_k": 3},
            headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
            timeout=10.0,
            trust_env=False,
        )
        assert ai_restored.status_code == 200
        recalled = ai_restored.json()["recalled_pools"]
        assert not (
            recalled
            and recalled[0]["pool_id"] == "pool_holding_share"
            and recalled[0]["matched_by"] == "exact"
        )
