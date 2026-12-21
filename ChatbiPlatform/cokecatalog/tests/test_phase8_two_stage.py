"""Phase 8 Task 1 验收测试：两段式 parse/execute、越权隔离与默认 DSL 零退化。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.main import app
from app.security.auth import build_auth_headers
from app.services import query_orchestrator

QUESTION = "查一下目前各产品的产品代码和持仓份额"


def _admin_headers() -> dict[str, str]:
    return build_auth_headers("admin")


def _mgr_a_headers() -> dict[str, str]:
    return build_auth_headers("mgr_a")


def _mgr_b_headers() -> dict[str, str]:
    return build_auth_headers("mgr_b")


def _snapshot_route(route_id: str, **updates: Any) -> None:
    conn = get_meta_conn()
    try:
        assignments = ", ".join(f"{key} = %s" for key in updates)
        conn.execute(
            f"UPDATE ai_model_route SET {assignments} WHERE route_id = %s",
            (*updates.values(), route_id),
        )
        conn.commit()
    finally:
        conn.close()


def _reset_route_flags() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE ai_model_route SET engine_mode = 'DSL', sc_votes = 1"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def restore_route_flags() -> Iterator[None]:
    yield
    _reset_route_flags()


def _parse_sse(text: str) -> list[tuple[str, Any]]:
    import json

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
        raw = "\n".join(data_lines)
        payload: Any = None
        if raw and raw != "[DONE]":
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
        events.append((event_name, payload))
    return events


def _artifact(parse_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM query_parse_artifact WHERE parse_id::text = %s",
            (parse_id,),
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _latest_audit(trace_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM query_audit_log WHERE trace_id = %s "
            "ORDER BY log_id DESC LIMIT 1",
            (trace_id,),
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def test_parse_persists_artifact_without_warehouse_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden_execute(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("parse 阶段严禁执行底层业务数仓查询")

    monkeypatch.setattr(
        query_orchestrator, "execute_compiled_sql", _forbidden_execute
    )
    client = TestClient(app)
    response = client.post(
        "/api/v1/query/parse",
        headers=_admin_headers(),
        json={"question": QUESTION},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["query_id"] and data["parse_id"]
    assert data["engine_mode"] == "DSL"
    assert data["status"] == "READY"
    assert data["physical_sql"]
    assert data["caliber_card"]
    assert data["dsl"]["status"] == "READY"
    assert data["sc_votes"] == 1
    assert "parsed_s2sql" in data and "corrected_s2sql" in data
    assert "sc_consensus_score" in data

    artifact = _artifact(data["parse_id"])
    assert artifact
    assert str(artifact["query_id"]) == data["query_id"]
    assert artifact["user_id"] == "admin"
    assert artifact["engine_mode"] == "DSL"
    assert artifact["physical_sql"] == data["physical_sql"]
    assert artifact["status"] == "READY"
    assert artifact["caliber_card_json"] is not None


def test_execute_and_cross_user_forbidden() -> None:
    with TestClient(app) as client:
        parsed_resp = client.post(
            "/api/v1/query/parse",
            headers=_mgr_a_headers(),
            json={"question": QUESTION},
        )
        assert parsed_resp.status_code == 200, parsed_resp.text
        parsed = parsed_resp.json()
        query_id = parsed["query_id"]
        parse_id = parsed["parse_id"]

        forbidden = client.post(
            "/api/v1/query/execute",
            headers=_mgr_b_headers(),
            json={"query_id": query_id, "parse_id": parse_id},
        )
        assert forbidden.status_code == 403, forbidden.text

        executed = client.post(
            "/api/v1/query/execute",
            headers=_mgr_a_headers(),
            json={"query_id": query_id, "parse_id": parse_id},
        )
        assert executed.status_code == 200, executed.text
        result = executed.json()
        assert result["status"] == "SUCCESS"
        assert result["query_id"] == query_id
        assert result["parse_id"] == parse_id
        assert result["engine_mode"] == "DSL"
        assert result["sc_votes"] == 1
        assert result["row_count"] > 0
        assert result["rows"]
        assert result["summary"]
        assert result["physical_sql"] == parsed["physical_sql"]
        assert result["caliber_card"]

        audit = _latest_audit(result["trace_id"])
        assert audit["status"] == "SUCCESS"
        assert audit["engine_mode"] == "DSL"
        assert audit["sc_votes"] == 1
        assert audit["compiled_sql"] == parsed["physical_sql"]
        assert audit["parsed_s2sql"] is None
        assert audit["corrected_s2sql"] is None
        assert _artifact(parse_id)["status"] == "EXECUTED"

        missing = client.post(
            "/api/v1/query/execute",
            headers=_mgr_a_headers(),
            json={"query_id": query_id, "parse_id": "00000000-0000-0000-0000-000000000000"},
        )
        assert missing.status_code == 404


def test_route_engine_mode_and_sc_votes_sync_snapshot() -> None:
    client = TestClient(app)
    updated = client.put(
        "/api/v1/modelops/routes/base-27b",
        headers=_admin_headers(),
        json={"engine_mode": "S2SQL", "sc_votes": 3},
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["engine_mode"] == "S2SQL"
    assert body["sc_votes"] == 3

    snapshot = client.get(
        "/internal/v1/meta/snapshot",
        headers={"X-Internal-Token": get_settings().INTERNAL_TOKEN},
    )
    assert snapshot.status_code == 200, snapshot.text
    routes = {item["route_id"]: item for item in snapshot.json()["model_routes"]}
    assert routes["base-27b"]["engine_mode"] == "S2SQL"
    assert routes["base-27b"]["sc_votes"] == 3

    invalid = client.put(
        "/api/v1/modelops/routes/base-27b",
        headers=_admin_headers(),
        json={"engine_mode": "INVALID"},
    )
    assert invalid.status_code in {400, 422}


def test_parse_uses_route_config_and_force_overrides() -> None:
    _snapshot_route("base-27b", engine_mode="S2SQL", sc_votes=3)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/query/parse",
            headers=_admin_headers(),
            json={"question": QUESTION},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["engine_mode"] == "S2SQL"
        assert data["sc_votes"] == 3
        assert data["physical_sql"]

        forced = client.post(
            "/api/v1/query/parse",
            headers=_admin_headers(),
            json={
                "question": QUESTION,
                "force_engine_mode": "DSL",
                "force_sc_votes": 1,
            },
        )
        assert forced.status_code == 200, forced.text
        assert forced.json()["engine_mode"] == "DSL"
        assert forced.json()["sc_votes"] == 1


def test_default_ask_stream_is_dsl_and_force_passthrough() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/query/ask/stream",
            headers=_admin_headers(),
            json={"question": QUESTION},
        )
        assert resp.status_code == 200, resp.text
        events = _parse_sse(resp.text)
        names = [name for name, _ in events]
        assert "error" not in names, [data for name, data in events if name == "error"]
        assert "result" in names and names[-1] == "done"
        result_payload = next(data for name, data in events if name == "result")
        done_payload = next(data for name, data in events if name == "done")
        assert result_payload["engine_mode"] == "DSL"
        assert result_payload["sc_votes"] == 1
        assert done_payload["exec_status"] == "SUCCESS"
        assert done_payload["engine_mode"] == "DSL"
        assert done_payload["sc_votes"] == 1

        audit = _latest_audit(result_payload["trace_id"])
        assert audit["engine_mode"] == "DSL"
        assert audit["sc_votes"] == 1

        forced = client.post(
            "/api/v1/query/ask/stream",
            headers=_admin_headers(),
            json={
                "question": QUESTION,
                "force_engine_mode": "S2SQL",
                "force_sc_votes": 3,
            },
        )
        assert forced.status_code == 200, forced.text
        forced_events = _parse_sse(forced.text)
        forced_done = next(data for name, data in forced_events if name == "done")
        assert forced_done["engine_mode"] == "S2SQL"
        assert forced_done["sc_votes"] == 3
