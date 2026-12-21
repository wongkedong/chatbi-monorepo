"""Task 3 验收：cokecatalog FastAPI 接口冒烟与元数据 CRUD（PostgreSQL + cokeai）。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.init_seed import init_all
from app.security.auth import build_auth_headers as auth_headers
from app.main import app
from app.services import ai_client, meta_service


@pytest.fixture(scope="module")
def client() -> TestClient:
    """每个测试模块使用干净的双库与同步后的 cokeai 索引。"""
    init_all()
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    with TestClient(app, headers=auth_headers("admin")) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def scenario1_result(client: TestClient) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/ask",
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_01_ask_success_returns_rows_caliber_and_trace_id(
    scenario1_result: dict[str, Any],
) -> None:
    data = scenario1_result
    assert data["status"] == "SUCCESS"
    assert data["trace_id"]
    assert data["user_id"] == "admin"
    assert data["row_count"] == 6
    assert len(data["rows"]) == 6
    assert set(data["columns"]) == {"产品代码", "持仓份额"}
    assert data["caliber_card"]["is_downgraded"] is True
    assert data["caliber_card"]["effective_date"] == "2026-12-18"
    assert data["compiled_sql"] and "JOIN" not in data["compiled_sql"].upper()
    assert data["dsl"]["status"] == "READY"
    assert data["summary"]
    assert "pool_holding_share" in data["recalled_pool_ids"]

    by_code = {row["产品代码"]: row["持仓份额"] for row in data["rows"]}
    assert by_code["Y001"] == 122_250_000


def test_02_rls_header_switch_returns_different_row_counts(client: TestClient) -> None:
    question = "查一下目前各产品的产品代码和持仓份额"
    resp_a = client.post(
        "/api/v1/query/ask", json={"question": question}, headers=auth_headers("mgr_a")
    )
    resp_b = client.post(
        "/api/v1/query/ask", json={"question": question}, headers=auth_headers("mgr_b")
    )
    assert resp_a.status_code == 200 and resp_b.status_code == 200
    data_a, data_b = resp_a.json(), resp_b.json()
    assert data_a["status"] == "SUCCESS" and data_b["status"] == "SUCCESS"
    assert data_a["row_count"] == 4
    assert data_b["row_count"] == 2
    codes_a = {row["产品代码"] for row in data_a["rows"]}
    codes_b = {row["产品代码"] for row in data_b["rows"]}
    assert codes_a == {"Y001", "Y002", "Y003", "Y004"}
    assert codes_b == {"Y005", "Y006"}
    assert codes_a.isdisjoint(codes_b)
    assert data_a["caliber_card"]["rls_scope"] == "manager_id IN ('MGR_A')"
    assert data_b["caliber_card"]["rls_scope"] == "manager_id IN ('MGR_B')"


def test_03_feedback_updates_audit_log(
    client: TestClient, scenario1_result: dict[str, Any]
) -> None:
    trace_id = scenario1_result["trace_id"]
    response = client.post(
        "/api/v1/query/feedback",
        json={"trace_id": trace_id, "feedback": "UP"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["trace_id"] == trace_id
    assert body["user_feedback"] == "UP"

    logs_resp = client.get("/api/v1/audit/logs")
    assert logs_resp.status_code == 200
    logs = logs_resp.json()
    assert isinstance(logs, list) and len(logs) <= 20
    target = next((log for log in logs if log["trace_id"] == trace_id), None)
    assert target is not None
    assert target["user_feedback"] == "UP"
    assert target["status"] == "SUCCESS"
    assert target["compiled_sql"] == scenario1_result["compiled_sql"]
    assert target["dsl"]["status"] == "READY"
    assert target["caliber_card"]["is_downgraded"] is True

    not_found = client.post(
        "/api/v1/query/feedback",
        json={"trace_id": "not-exist-trace", "feedback": "UP"},
    )
    assert not_found.status_code == 404


def test_04_dry_run_rejects_invalid_sql_and_returns_columns_for_valid(
    client: TestClient,
) -> None:
    bad = client.post(
        "/api/v1/meta/objects/dry-run",
        json={"sql_template": "SELECT FROM WHERE"},
    )
    assert bad.status_code == 200
    bad_data = bad.json()
    assert bad_data["valid"] is False
    assert bad_data["columns"] == []
    assert bad_data["error"]

    good = client.post(
        "/api/v1/meta/objects/dry-run",
        json={"sql_template": "SELECT * FROM dws_prod_val_daily"},
    )
    assert good.status_code == 200
    good_data = good.json()
    assert good_data["valid"] is True
    assert good_data["error"] is None
    assert {"prod_code", "trade_date", "holding_share", "nav", "aum", "manager_id"} <= set(
        good_data["columns"]
    )

    create_bad = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": "obj_bad_sql_test",
            "obj_name": "非法 SQL 对象",
            "table_name": "not_exist_table",
            "sql_template": "SELECT * FROM not_exist_table",
            "grain": "CUSTOM",
        },
    )
    assert create_bad.status_code == 400
    assert "Dry-Run" in create_bad.json()["detail"]


def test_05_non_ready_responses_and_users(client: TestClient) -> None:
    vague = client.post("/api/v1/query/ask", json={"question": "查一下Y产品的收益"})
    assert vague.status_code == 200
    vague_data = vague.json()
    assert vague_data["status"] == "NEED_CLARIFICATION"
    assert vague_data["clarification_msg"]
    assert vague_data["row_count"] == 0
    assert vague_data["compiled_sql"] is None

    out_scope = client.post("/api/v1/query/ask", json={"question": "帮我查一下明天上海的天气"})
    assert out_scope.status_code == 200
    out_data = out_scope.json()
    assert out_data["status"] == "OUT_OF_SCOPE"
    assert out_data["clarification_msg"]
    assert out_data["compiled_sql"] is None

    users_resp = client.get("/api/v1/users")
    assert users_resp.status_code == 200
    users = users_resp.json()
    assert [u["user_id"] for u in users] == ["admin", "mgr_a", "mgr_b"]
    assert all(u["description"] for u in users)


def test_06_meta_crud_and_hot_refresh(client: TestClient) -> None:
    assert len(client.get("/api/v1/meta/pools").json()) == 13
    assert len(client.get("/api/v1/meta/objects").json()) == 3
    assert len(client.get("/api/v1/meta/mappings").json()) == 15
    assert len(client.get("/api/v1/meta/edges").json()) == 3

    # ---- 字段池 CRUD：自动同步 cokeai ----
    created_pool = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_tmp_test",
            "pool_name": "临时测试指标",
            "pool_desc": "仅用于接口冒烟测试",
            "data_type": "NUMBER",
            "unit": "个",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["临时指标别名"],
            "enum_values": None,
        },
    )
    assert created_pool.status_code == 200, created_pool.text
    assert created_pool.json()["synonyms"] == ["临时指标别名"]
    assert _recall_top_pool("临时指标别名") == "pool_tmp_test"

    updated_pool = client.put(
        "/api/v1/meta/pools/pool_tmp_test",
        json={"pool_name": "临时测试指标(已更新)", "synonyms": ["更新后的别名"]},
    )
    assert updated_pool.status_code == 200, updated_pool.text
    assert updated_pool.json()["pool_name"] == "临时测试指标(已更新)"
    assert _recall_top_pool("更新后的别名") == "pool_tmp_test"

    # ---- 数据对象 CRUD（含 EXPLAIN / Dry-Run 校验） ----
    created_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": "obj_tmp_test",
            "obj_name": "临时测试对象",
            "obj_desc": "仅用于接口冒烟测试",
            "table_name": "dwd_prod_info",
            "sql_template": "SELECT prod_code, prod_name, prod_type, risk_level, manager_id, manager_name, setup_date FROM dwd_prod_info",
            "grain": "PRODUCT",
            "layer_weight": 99,
        },
    )
    assert created_obj.status_code == 200, created_obj.text
    updated_obj = client.put(
        "/api/v1/meta/objects/obj_tmp_test",
        json={"sql_template": "SELECT prod_code, prod_name FROM dwd_prod_info"},
    )
    assert updated_obj.status_code == 200, updated_obj.text
    assert updated_obj.json()["sql_template"] == "SELECT prod_code, prod_name FROM dwd_prod_info"

    # ---- 映射 CRUD + 主映射唯一性校验 ----
    created_mapping = client.post(
        "/api/v1/meta/mappings",
        json={
            "pool_id": "pool_tmp_test",
            "obj_id": "obj_prod_master",
            "field_name": "prod_name",
            "is_primary": True,
        },
    )
    assert created_mapping.status_code == 200, created_mapping.text
    mapping_id = created_mapping.json()["mapping_id"]
    assert created_mapping.json()["is_primary"] is True

    duplicate_primary = client.post(
        "/api/v1/meta/mappings",
        json={
            "pool_id": "pool_tmp_test",
            "obj_id": "obj_prod_valuation",
            "field_name": "prod_code",
            "is_primary": True,
        },
    )
    assert duplicate_primary.status_code == 400
    assert "主映射" in duplicate_primary.json()["detail"]

    delete_mapping = client.delete(f"/api/v1/meta/mappings/{mapping_id}")
    assert delete_mapping.status_code == 200

    # ---- 关联边 CRUD ----
    created_edge = client.post(
        "/api/v1/meta/edges",
        json={
            "left_obj_id": "obj_tmp_test",
            "right_obj_id": "obj_prod_master",
            "cardinality": "1:1",
            "description": "临时测试边",
            "join_keys": [{"left_field": "prod_code", "right_field": "prod_code"}],
        },
    )
    assert created_edge.status_code == 200, created_edge.text
    edge_id = created_edge.json()["edge_id"]
    assert created_edge.json()["join_keys"] == [
        {"left_field": "prod_code", "right_field": "prod_code"}
    ]
    assert client.delete(f"/api/v1/meta/edges/{edge_id}").status_code == 200

    # ---- 清理临时对象与临时字段池 ----
    assert client.delete("/api/v1/meta/objects/obj_tmp_test").status_code == 200
    assert client.delete("/api/v1/meta/pools/pool_tmp_test").status_code == 200

    assert len(client.get("/api/v1/meta/pools").json()) == 13
    assert len(client.get("/api/v1/meta/objects").json()) == 3
    assert len(client.get("/api/v1/meta/mappings").json()) == 15
    assert len(client.get("/api/v1/meta/edges").json()) == 3
    assert _recall_top_pool("更新后的别名") != "pool_tmp_test"


def _recall_top_pool(question: str) -> str | None:
    """直接调用本地 cokeai 召回接口验证热同步是否生效。"""
    import httpx

    from app.config import get_settings

    settings = get_settings()
    response = httpx.post(
        f"{settings.AI_SERVICE_URL.rstrip('/')}/internal/v1/semantic/parse-dsl",
        json={"trace_id": "sync-check", "question": question, "top_k": 15},
        headers={"X-Internal-Token": settings.INTERNAL_TOKEN},
        timeout=10.0,
        trust_env=False,
    )
    response.raise_for_status()
    recalled = response.json().get("recalled_pools") or []
    return recalled[0]["pool_id"] if recalled else None
