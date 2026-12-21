"""Phase 3B-2 Task 2 验收测试：cokecatalog 路由热下发、编排遥测与 SSE done 透传。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.main import app
from app.security.auth import build_auth_headers
from app.services import meta_service

PRODUCT_QUESTION = "查一下目前各产品的产品代码和持仓份额"
LIMIT_QUESTION = "查目前限额使用率大于等于80%的限额名称、占用敞口和使用率"


def _admin_headers() -> dict[str, str]:
    return build_auth_headers("admin")


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _reset_routes_in_db() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM ai_model_route WHERE route_id NOT IN ('base-27b', 'lora-finance-v1')"
        )
        conn.execute(
            "UPDATE ai_model_route SET display_name = '基座 27B（全量 Prompt 兜底）', "
            " adapter_model_name = 'base-27b', prompt_mode = 'FULL', traffic_weight = 100, "
            " domain_pinning = '{}'::TEXT[], is_fallback = TRUE, is_enabled = TRUE "
            "WHERE route_id = 'base-27b'"
        )
        conn.execute(
            "UPDATE ai_model_route SET display_name = '金融领域 LoRA v1（紧凑 Prompt）', "
            " adapter_model_name = 'lora-finance-v1', prompt_mode = 'COMPACT_LORA', "
            " traffic_weight = 0, domain_pinning = '{}'::TEXT[], is_fallback = FALSE, "
            " is_enabled = TRUE WHERE route_id = 'lora-finance-v1'"
        )
        conn.commit()
    finally:
        conn.close()
    asyncio.run(meta_service.notify_ai_index_changed())


@pytest.fixture(autouse=True)
def restore_model_routes() -> Iterator[None]:
    yield
    _reset_routes_in_db()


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
        payload: Any = None
        if raw_data and raw_data != "[DONE]":
            try:
                payload = json.loads(raw_data)
            except json.JSONDecodeError:
                payload = raw_data
        events.append((event_name, payload))
    return events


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


def test_routes_crud_validation_and_hot_sync() -> None:
    client = TestClient(app)
    admin = _admin_headers()
    mgr = build_auth_headers("mgr_a")

    assert client.get("/api/v1/modelops/routes", headers=mgr).status_code == 403

    # 快照携带 model_routes
    snapshot_resp = client.get(
        "/internal/v1/meta/snapshot", headers=_internal_headers()
    )
    assert snapshot_resp.status_code == 200
    snapshot = snapshot_resp.json()
    assert "model_routes" in snapshot
    routes_by_id = {item["route_id"]: item for item in snapshot["model_routes"]}
    assert {"base-27b", "lora-finance-v1"} <= set(routes_by_id)
    assert routes_by_id["base-27b"]["is_fallback"] is True
    assert routes_by_id["base-27b"]["traffic_weight"] == 100
    assert routes_by_id["base-27b"]["prompt_mode"] == "FULL"
    assert routes_by_id["lora-finance-v1"]["traffic_weight"] == 0
    assert routes_by_id["lora-finance-v1"]["prompt_mode"] == "COMPACT_LORA"

    # 路由列表 + 更新保存后自动热同步 cokeai
    listed = client.get("/api/v1/modelops/routes", headers=admin)
    assert listed.status_code == 200, listed.text
    assert {item["route_id"] for item in listed.json()} >= {
        "base-27b",
        "lora-finance-v1",
    }

    upd_lora = client.put(
        "/api/v1/modelops/routes/lora-finance-v1",
        headers=admin,
        json={"traffic_weight": 100, "domain_pinning": []},
    )
    assert upd_lora.status_code == 200, upd_lora.text
    upd_base = client.put(
        "/api/v1/modelops/routes/base-27b",
        headers=admin,
        json={"traffic_weight": 0},
    )
    assert upd_base.status_code == 200, upd_base.text

    ai_url = get_settings().AI_SERVICE_URL.rstrip("/")
    parse_resp = httpx.post(
        f"{ai_url}/internal/v1/semantic/parse-dsl",
        headers=_internal_headers(),
        json={
            "trace_id": "catalog-sync-1",
            "question": PRODUCT_QUESTION,
            "top_k": 15,
            "routing_key": "catalog-sync-key",
        },
        timeout=10.0,
        trust_env=False,
    )
    assert parse_resp.status_code == 200, parse_resp.text
    assert parse_resp.json()["model_version"] == "lora-finance-v1"
    assert parse_resp.json()["prompt_mode"] == "COMPACT_LORA"

    # 权重调回基座后瞬时生效
    assert (
        client.put(
            "/api/v1/modelops/routes/base-27b",
            headers=admin,
            json={"traffic_weight": 100},
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/v1/modelops/routes/lora-finance-v1",
            headers=admin,
            json={"traffic_weight": 0},
        ).status_code
        == 200
    )
    parse_resp = httpx.post(
        f"{ai_url}/internal/v1/semantic/parse-dsl",
        headers=_internal_headers(),
        json={
            "trace_id": "catalog-sync-2",
            "question": PRODUCT_QUESTION,
            "top_k": 15,
            "routing_key": "catalog-sync-key",
        },
        timeout=10.0,
        trust_env=False,
    )
    assert parse_resp.status_code == 200, parse_resp.text
    assert parse_resp.json()["model_version"] == "base-27b"

    # 至少保留一个兜底路由校验
    disable_fallback = client.put(
        "/api/v1/modelops/routes/base-27b",
        headers=admin,
        json={"is_enabled": False},
    )
    assert disable_fallback.status_code == 400
    remove_fallback = client.put(
        "/api/v1/modelops/routes/base-27b",
        headers=admin,
        json={"is_fallback": False},
    )
    assert remove_fallback.status_code == 400
    delete_fallback = client.delete(
        "/api/v1/modelops/routes/base-27b", headers=admin
    )
    assert delete_fallback.status_code == 400

    # 新增 / 查询 / 删除非兜底路由
    created = client.post(
        "/api/v1/modelops/routes",
        headers=admin,
        json={
            "route_id": "route-temp-test",
            "display_name": "临时测试路由",
            "adapter_model_name": "temp-adapter",
            "prompt_mode": "FULL",
            "traffic_weight": 0,
            "domain_pinning": [],
            "is_fallback": False,
            "is_enabled": True,
            "description": "temp",
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["route_id"] == "route-temp-test"
    assert (
        client.get(
            "/api/v1/modelops/routes/route-temp-test", headers=admin
        ).status_code
        == 200
    )
    assert (
        client.delete(
            "/api/v1/modelops/routes/route-temp-test", headers=admin
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/modelops/routes/route-temp-test", headers=admin
        ).status_code
        == 404
    )


def test_ask_and_sse_stream_persist_model_telemetry() -> None:
    client = TestClient(app)
    admin = _admin_headers()
    _reset_routes_in_db()

    base_resp = client.post(
        "/api/v1/query/ask",
        headers=admin,
        json={
            "question": PRODUCT_QUESTION,
            "force_model_version": "base-27b",
            "routing_key": "telemetry-base",
        },
    )
    assert base_resp.status_code == 200, base_resp.text
    base = base_resp.json()
    assert base["status"] == "SUCCESS"
    assert base["model_version"] == "base-27b"
    assert base["prompt_mode"] == "FULL"
    assert base["prompt_tokens"] > 0
    assert base["completion_tokens"] > 0
    base_audit = _latest_audit(base["trace_id"])
    assert base_audit["model_version"] == "base-27b"
    assert base_audit["prompt_mode"] == "FULL"
    assert int(base_audit["prompt_tokens"]) == base["prompt_tokens"]
    assert int(base_audit["completion_tokens"]) == base["completion_tokens"]

    lora_resp = client.post(
        "/api/v1/query/ask",
        headers=admin,
        json={
            "question": PRODUCT_QUESTION,
            "force_model_version": "lora-finance-v1",
            "routing_key": "telemetry-lora",
        },
    )
    assert lora_resp.status_code == 200, lora_resp.text
    lora = lora_resp.json()
    assert lora["status"] == "SUCCESS"
    assert lora["model_version"] == "lora-finance-v1"
    assert lora["adapter_model_name"] == "lora-finance-v1"
    assert lora["prompt_mode"] == "COMPACT_LORA"
    assert lora["prompt_tokens"] <= base["prompt_tokens"] * 0.6, (
        base["prompt_tokens"],
        lora["prompt_tokens"],
    )
    lora_audit = _latest_audit(lora["trace_id"])
    assert lora_audit["model_version"] == "lora-finance-v1"
    assert lora_audit["prompt_mode"] == "COMPACT_LORA"
    assert int(lora_audit["prompt_tokens"]) == lora["prompt_tokens"]
    assert int(lora_audit["completion_tokens"]) == lora["completion_tokens"]

    # SSE 流式问数：done 事件透传模型版本 / Prompt 模式 / Token
    stream_resp = client.post(
        "/api/v1/query/ask/stream",
        headers=admin,
        json={
            "question": PRODUCT_QUESTION,
            "force_model_version": "lora-finance-v1",
            "routing_key": "telemetry-stream",
        },
    )
    assert stream_resp.status_code == 200, stream_resp.text
    events = _parse_sse(stream_resp.text)
    names = [name for name, _ in events]
    assert "result" in names
    assert names[-1] in {"done", "summary_delta", "error"}, names
    done_events = [data for name, data in events if name == "done"]
    assert done_events, names
    done = done_events[-1]
    assert done["exec_status"] == "SUCCESS"
    assert done["model_version"] == "lora-finance-v1"
    assert done["adapter_model_name"] == "lora-finance-v1"
    assert done["prompt_mode"] == "COMPACT_LORA"
    assert done["prompt_tokens"] > 0
    assert done["completion_tokens"] > 0
    stream_audit = _latest_audit(done["trace_id"])
    assert stream_audit["model_version"] == "lora-finance-v1"
    assert stream_audit["prompt_mode"] == "COMPACT_LORA"
    assert int(stream_audit["prompt_tokens"]) == done["prompt_tokens"]


def test_domain_pinning_routes_limit_questions_to_lora_and_products_to_base() -> None:
    client = TestClient(app)
    admin = _admin_headers()

    conn = get_meta_conn()
    try:
        existed = conn.execute(
            "SELECT 1 FROM meta_domain WHERE domain_id = 'dom_limit'"
        ).fetchone() is not None
        if not existed:
            conn.execute(
                "INSERT INTO meta_domain "
                "(domain_id, domain_name, entity_name, description, prompt_hints, status) "
                "VALUES ('dom_limit', '合规限额监控', '限额规则', "
                "'合规限额规则与每日占用敞口监控', "
                "'超限指使用率>=100%，预警指使用率>=80%；限额使用率=占用敞口/限额上限*100。', "
                "'ACTIVE')"
            )
        conn.commit()
    finally:
        conn.close()
    asyncio.run(meta_service.notify_ai_index_changed())

    try:
        # dom_limit 绑定 lora-finance-v1，全局权重 lora=0 / base=100
        assert (
            client.put(
                "/api/v1/modelops/routes/lora-finance-v1",
                headers=admin,
                json={"traffic_weight": 0, "domain_pinning": ["dom_limit"]},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/modelops/routes/base-27b",
                headers=admin,
                json={"traffic_weight": 100, "domain_pinning": []},
            ).status_code
            == 200
        )

        limit_resp = client.post(
            "/api/v1/query/ask",
            headers=admin,
            json={
                "question": LIMIT_QUESTION,
                "routing_key": "pinning-limit-key",
            },
        )
        assert limit_resp.status_code == 200, limit_resp.text
        limit_body = limit_resp.json()
        assert limit_body["model_version"] == "lora-finance-v1"
        assert limit_body["adapter_model_name"] == "lora-finance-v1"
        assert limit_body["prompt_mode"] == "COMPACT_LORA"

        product_resp = client.post(
            "/api/v1/query/ask",
            headers=admin,
            json={
                "question": PRODUCT_QUESTION,
                "routing_key": "pinning-product-key",
            },
        )
        assert product_resp.status_code == 200, product_resp.text
        product_body = product_resp.json()
        assert product_body["model_version"] == "base-27b"
        assert product_body["prompt_mode"] == "FULL"

        limit_audit = _latest_audit(limit_body["trace_id"])
        assert limit_audit["model_version"] == "lora-finance-v1"
        product_audit = _latest_audit(product_body["trace_id"])
        assert product_audit["model_version"] == "base-27b"
    finally:
        if not existed:
            conn = get_meta_conn()
            try:
                conn.execute(
                    "DELETE FROM meta_domain WHERE domain_id = 'dom_limit'"
                )
                conn.commit()
            finally:
                conn.close()
        asyncio.run(meta_service.notify_ai_index_changed())
