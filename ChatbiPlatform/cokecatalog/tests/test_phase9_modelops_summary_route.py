"""Phase 9 Task 2 补充验收：cokecatalog ModelOps SUMMARY 独立模型绑定与快照下发。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.main import app
from app.security.auth import build_auth_headers
from app.services import model_routing_service


def _admin_headers() -> dict[str, str]:
    return build_auth_headers("admin")


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _delete_route(route_id: str) -> None:
    conn = get_meta_conn()
    try:
        conn.execute("DELETE FROM ai_model_route WHERE route_id = %s", (route_id,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def cleanup_route() -> Iterator[str]:
    route_id = "route-p9-summary-test"
    _delete_route(route_id)
    yield route_id
    _delete_route(route_id)


def test_summary_model_binding_crud_snapshot_and_switch(cleanup_route: str) -> None:
    route_id = cleanup_route
    client = TestClient(app)
    admin = _admin_headers()

    # Phase 9 幂等迁移已为 ai_model_route 增加 SUMMARY 专用列
    conn = get_meta_conn()
    try:
        columns = {
            str(row["column_name"])
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'ai_model_route'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert {"summary_model_version", "summary_enabled"} <= columns

    created = client.post(
        "/api/v1/modelops/routes",
        headers=admin,
        json={
            "route_id": route_id,
            "display_name": "Phase9 SUMMARY 路由",
            "adapter_model_name": "main-parse-27b",
            "prompt_mode": "FULL",
            "traffic_weight": 0,
            "domain_pinning": [],
            "is_fallback": False,
            "is_enabled": True,
            "description": "SUMMARY 独立轻快小模型绑定",
            "summary_model_version": "qwen2.5-7b-summary",
            "summary_enabled": True,
        },
    )
    assert created.status_code == 200, created.text
    created_body = created.json()
    assert created_body["adapter_model_name"] == "main-parse-27b"
    assert created_body["summary_model_version"] == "qwen2.5-7b-summary"
    assert created_body["summary_enabled"] is True

    updated = client.put(
        f"/api/v1/modelops/routes/{route_id}",
        headers=admin,
        json={
            "summary_model_version": "qwen2.5-14b-summary",
            "summary_enabled": False,
        },
    )
    assert updated.status_code == 200, updated.text
    updated_body = updated.json()
    # SUMMARY 绑定更新不得改写主解析模型与灰度权重
    assert updated_body["adapter_model_name"] == "main-parse-27b"
    assert updated_body["traffic_weight"] == 0
    assert updated_body["summary_model_version"] == "qwen2.5-14b-summary"
    assert updated_body["summary_enabled"] is False

    # 恢复启用并检查内部快照携带 SUMMARY 字段
    assert (
        client.put(
            f"/api/v1/modelops/routes/{route_id}",
            headers=admin,
            json={"summary_enabled": True},
        ).status_code
        == 200
    )
    snapshot_resp = client.get(
        "/internal/v1/meta/snapshot", headers=_internal_headers()
    )
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    routes_by_id = {
        item["route_id"]: item for item in snapshot_resp.json()["model_routes"]
    }
    assert routes_by_id[route_id]["summary_model_version"] == "qwen2.5-14b-summary"
    assert routes_by_id[route_id]["summary_enabled"] is True
    assert "summary_model_version" in routes_by_id["base-27b"]
    assert "summary_enabled" in routes_by_id["base-27b"]

    # 默认兜底路由的 SUMMARY 配置可被解析，且与主解析模型解耦
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE ai_model_route SET summary_model_version = %s, summary_enabled = TRUE "
            "WHERE route_id = 'base-27b'",
            ("qwen2.5-7b-summary-default",),
        )
        conn.commit()
    finally:
        conn.close()
    try:
        config = model_routing_service.resolve_summary_model_config()
        assert config["summary_enabled"] is True
        assert config["summary_model_version"] == "qwen2.5-7b-summary-default"
        assert config["route_id"] == "base-27b"
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "UPDATE ai_model_route SET summary_model_version = NULL, "
                " summary_enabled = TRUE WHERE route_id = 'base-27b'"
            )
            conn.commit()
        finally:
            conn.close()
