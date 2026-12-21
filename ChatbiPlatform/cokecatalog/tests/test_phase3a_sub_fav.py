"""Phase 3A Task 3 验收测试：收藏、结果快照与定时推数订阅（RLS + 脱敏 + 加密）。"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db import ds_manager
from app.db import redis_client as redis_core
from app.db.database import close_pools, get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.security.crypto import decrypt_secret
from app.services import ai_client, meta_service, subscription_service


def _headers(user_id: str) -> dict[str, str]:
    return build_auth_headers(user_id)


def _sse_events(text: str) -> list[tuple[str, Any]]:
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


def _sse_post(
    client: TestClient, path: str, payload: dict[str, Any], user_id: str
) -> list[tuple[str, Any]]:
    response = client.post(path, json=payload, headers=_headers(user_id))
    assert response.status_code == 200, response.text
    return _sse_events(response.text)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    """模块级：重置基线，为 PG 基金经理字段池启用 NAME 脱敏以验证推数链路。"""
    init_all()
    ds_manager.close_all_pools()
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE meta_field_pool SET masking_rule = 'NAME', "
            "unmask_roles = ARRAY['ADMIN']::TEXT[] WHERE pool_id = 'pool_manager_name'"
        )
        conn.commit()
    finally:
        conn.close()
    try:
        asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    except Exception:  # noqa: BLE001 - 本地 cokeai 未启动时允许继续
        pass
    with TestClient(app) as test_client:
        yield test_client
    ds_manager.close_all_pools()
    init_all()


# ---------------------------------------------------------------------------
# 1. 收藏 CRUD 与跨用户归属隔离
# ---------------------------------------------------------------------------


def test_favorites_crud_and_ownership_isolation(client: TestClient) -> None:
    created = client.post(
        "/api/v1/favorites",
        json={
            "fav_name": "我的持仓收藏",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_prod_code", "agg": "NONE"},
                    {"pool_id": "pool_holding_share", "agg": "NONE"},
                ],
                "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            },
            "chart_spec_json": {"chart_type": "bar", "title": "持仓"},
        },
        headers=_headers("admin"),
    )
    assert created.status_code == 200, created.text
    fav = created.json()
    assert fav["fav_id"]
    assert fav["user_id"] == "admin"
    assert fav["fav_name"] == "我的持仓收藏"
    assert fav["chart_spec_json"]["chart_type"] == "bar"

    admin_list = client.get("/api/v1/favorites", headers=_headers("admin"))
    assert admin_list.status_code == 200
    assert any(item["fav_id"] == fav["fav_id"] for item in admin_list.json())

    other_list = client.get("/api/v1/favorites", headers=_headers("mgr_a"))
    assert other_list.status_code == 200
    assert all(item["fav_id"] != fav["fav_id"] for item in other_list.json())

    forbidden = client.delete(
        f"/api/v1/favorites/{fav['fav_id']}", headers=_headers("mgr_a")
    )
    assert forbidden.status_code == 403, forbidden.text

    deleted = client.delete(
        f"/api/v1/favorites/{fav['fav_id']}", headers=_headers("admin")
    )
    assert deleted.status_code == 200
    assert deleted.json()["success"] is True
    after = client.get("/api/v1/favorites", headers=_headers("admin")).json()
    assert all(item["fav_id"] != fav["fav_id"] for item in after)

    missing = client.delete("/api/v1/favorites/00000000-0000-0000-0000-000000000000", headers=_headers("admin"))
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 2. 结果快照：SSE 返回 snapshot_id、冻结数据与跨用户 403
# ---------------------------------------------------------------------------


def test_snapshot_created_on_success_and_cross_user_forbidden(client: TestClient) -> None:
    events = _sse_post(
        client,
        "/api/v1/query/ask/stream",
        {"question": "查一下目前各产品的产品代码、产品名称和持仓份额"},
        user_id="mgr_a",
    )
    result_payload = next(data for name, data in events if name == "result")
    snapshot_id = result_payload.get("snapshot_id")
    assert snapshot_id, "SSE result 必须返回 snapshot_id"
    assert result_payload["row_count"] == 4

    owner_view = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_headers("mgr_a")
    )
    assert owner_view.status_code == 200, owner_view.text
    data = owner_view.json()
    assert data["snapshot_id"] == snapshot_id
    assert data["owner_user_id"] == "mgr_a"
    assert len(data["rows"]) == 4
    codes = {str(row["产品代码"]) for row in data["rows"]}
    assert codes == {"Y001", "Y002", "Y003", "Y004"}
    assert data["columns"] and data["caliber_card"]
    assert "snapshot_id" in json.dumps(result_payload)

    forbidden = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_headers("mgr_b")
    )
    assert forbidden.status_code == 403, forbidden.text

    admin_view = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_headers("admin")
    )
    assert admin_view.status_code == 200

    # 同步 /query/ask 同样产出快照
    ask_resp = client.post(
        "/api/v1/query/ask",
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
        headers=_headers("mgr_a"),
    )
    assert ask_resp.status_code == 200, ask_resp.text
    ask_data = ask_resp.json()
    assert ask_data["status"] == "SUCCESS", ask_data.get("error")
    assert ask_data["snapshot_id"]
    assert ask_data["row_count"] == 4


# ---------------------------------------------------------------------------
# 3. 订阅 Webhook Fernet 加密、masking 响应、mgr_a run-now 全链路
# ---------------------------------------------------------------------------


def _mgr_a_dsl() -> dict[str, Any]:
    return {
        "status": "READY",
        "clarification_msg": None,
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_manager_name", "agg": "NONE", "alias": "基金经理"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        "limit": 100,
    }


def test_subscription_encryption_run_now_rls_masking_and_logs(client: TestClient) -> None:
    plaintext_webhook = "https://example.com/hooks/mgr-a?token=PLAIN-WEBHOOK-SECRET"
    plaintext_secret = "PLAIN-SIGN-SECRET-XYZ"
    created = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "mgr_a 持仓定时推送",
            "question": "查一下 MGR_A 可见产品的产品代码、产品名称、基金经理和持仓份额",
            "dsl_json": _mgr_a_dsl(),
            "cron_expr": "*/5 * * * *",
            "channel_type": "mock_webhook",
            "webhook_url": plaintext_webhook,
            "sign_secret": plaintext_secret,
        },
        headers=_headers("mgr_a"),
    )
    assert created.status_code == 200, created.text
    created_text = created.text
    assert plaintext_webhook not in created_text
    assert plaintext_secret not in created_text
    sub = created.json()
    sub_id = sub["sub_id"]
    assert sub["owner_user_id"] == "mgr_a"
    assert sub["channel_type"] == "mock_webhook"
    assert sub["webhook_url"] == "******"
    assert sub["webhook_url_masked"] == "******"
    assert sub["sign_secret"] == "******"
    assert "webhook_url_encrypted" not in sub
    assert "sign_secret_encrypted" not in sub

    # 落库必须为 Fernet 密文并可解密还原明文
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_subscription WHERE sub_id = %s", (sub_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["webhook_url_encrypted"] and plaintext_webhook not in row["webhook_url_encrypted"]
    assert decrypt_secret(row["webhook_url_encrypted"]) == plaintext_webhook
    assert row["sign_secret_encrypted"] and plaintext_secret not in row["sign_secret_encrypted"]
    assert decrypt_secret(row["sign_secret_encrypted"]) == plaintext_secret
    assert row["owner_user_id"] == "mgr_a"
    assert "FUND_MANAGER" in list(row["owner_roles_json"] or [])
    assert list((row["owner_attrs_json"] or {}).get("allowed_manager_ids") or []) == ["MGR_A"]

    # GET 详情/列表同样掩码且不含明文
    detail = client.get(f"/api/v1/subscriptions/{sub_id}", headers=_headers("mgr_a"))
    assert detail.status_code == 200, detail.text
    assert plaintext_webhook not in detail.text and plaintext_secret not in detail.text
    assert detail.json()["webhook_url"] == "******"
    listed = client.get("/api/v1/subscriptions", headers=_headers("mgr_a"))
    assert listed.status_code == 200
    assert plaintext_webhook not in listed.text and plaintext_secret not in listed.text
    assert any(item["sub_id"] == sub_id for item in listed.json())

    # 跨用户不可见/不可操作
    assert client.get(f"/api/v1/subscriptions/{sub_id}", headers=_headers("mgr_b")).status_code == 403
    assert client.post(f"/api/v1/subscriptions/{sub_id}/run-now", headers=_headers("mgr_b")).status_code == 403

    # run-now：严格以订阅保存的 mgr_a 身份执行，RLS 仅返回 4 只产品且基金经理已脱敏
    run = client.post(
        f"/api/v1/subscriptions/{sub_id}/run-now", headers=_headers("mgr_a")
    )
    assert run.status_code == 200, run.text
    run_data = run.json()
    assert run_data["success"] is True, run_data
    assert run_data["push_status"] == "SUCCESS"
    assert run_data["snapshot_id"]
    assert run_data["row_count"] == 4
    assert run_data["run_id"]
    codes = {str(item["产品代码"]) for item in run_data["rows"]}
    assert codes == {"Y001", "Y002", "Y003", "Y004"}
    assert "张明" not in json.dumps(run_data, ensure_ascii=False)
    assert all(item["基金经理"] == "张*" for item in run_data["rows"])
    assert "Y005" not in json.dumps(run_data["rows"], ensure_ascii=False)
    assert "Y006" not in json.dumps(run_data["rows"], ensure_ascii=False)

    # 快照冻结的也是已脱敏且 RLS 过滤后的结果
    snapshot = client.get(
        f"/api/v1/snapshots/{run_data['snapshot_id']}", headers=_headers("mgr_a")
    )
    assert snapshot.status_code == 200, snapshot.text
    snapshot_data = snapshot.json()
    assert len(snapshot_data["rows"]) == 4
    assert "张明" not in json.dumps(snapshot_data["rows"], ensure_ascii=False)
    assert {str(r["产品代码"]) for r in snapshot_data["rows"]} == {
        "Y001", "Y002", "Y003", "Y004",
    }
    assert snapshot_data["summary"]
    assert snapshot_data["analysis_mode"] == "SQL"
    assert snapshot_data["chart_spec"] is not None

    # 运行日志与订阅状态更新
    logs = client.get(f"/api/v1/subscriptions/{sub_id}/logs", headers=_headers("mgr_a"))
    assert logs.status_code == 200, logs.text
    log_items = logs.json()
    assert len(log_items) >= 1
    latest = log_items[0]
    assert latest["snapshot_id"] == run_data["snapshot_id"]
    assert latest["trigger_type"] == "MANUAL"
    assert latest["row_count"] == 4
    assert latest["push_status"] == "SUCCESS"
    assert latest["latency_ms"] is not None
    assert latest["executed_at"]

    detail_after = client.get(
        f"/api/v1/subscriptions/{sub_id}", headers=_headers("mgr_a")
    ).json()
    assert detail_after["last_status"] == "SUCCESS"
    assert detail_after["last_run_at"]


def test_subscription_crud_toggle_validation_and_scheduler_helpers(client: TestClient) -> None:
    bad_cron = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "非法 cron",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "cron_expr": "not a cron",
            "channel_type": "mock_webhook",
        },
        headers=_headers("admin"),
    )
    assert bad_cron.status_code == 400

    bad_channel = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "非法渠道",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "cron_expr": "*/5 * * * *",
            "channel_type": "unknown_im",
        },
        headers=_headers("admin"),
    )
    assert bad_channel.status_code == 400

    created = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "可启停订阅",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
                    {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
                ],
                "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            },
            "cron_expr": "0 9 * * *",
            "channel_type": "mock_webhook",
            "webhook_url": "https://example.com/hook",
        },
        headers=_headers("admin"),
    )
    assert created.status_code == 200, created.text
    sub_id = created.json()["sub_id"]
    assert created.json()["is_enabled"] is True

    toggled = client.post(
        f"/api/v1/subscriptions/{sub_id}/toggle",
        json={"is_enabled": False},
        headers=_headers("admin"),
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json()["is_enabled"] is False
    updated = client.put(
        f"/api/v1/subscriptions/{sub_id}",
        json={"sub_name": "更新后的名称", "cron_expr": "30 8 * * *"},
        headers=_headers("admin"),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["sub_name"] == "更新后的名称"
    assert updated.json()["cron_expr"] == "30 8 * * *"
    assert updated.json()["webhook_url"] == "******"
    deleted = client.delete(
        f"/api/v1/subscriptions/{sub_id}", headers=_headers("admin")
    )
    assert deleted.status_code == 200
    assert client.get(f"/api/v1/subscriptions/{sub_id}", headers=_headers("admin")).status_code == 404

    # 调度辅助：cron 匹配、Redis SETNX 锁幂等与调度器已随 lifespan 启动
    fixed = datetime(2026, 12, 20, 8, 30, 0)
    assert subscription_service.is_cron_due("30 8 * * *", fixed) is True
    assert subscription_service.is_cron_due("* * * * *", fixed) is True
    assert subscription_service.is_cron_due("5 8 * * *", fixed) is False
    assert subscription_service.scheduler_running() is True

    key_sub = "00000000-0000-0000-0000-000000000001"
    minute = "202612200830"
    lock_key = subscription_service.subscription_lock_key(key_sub, minute)
    redis_core.get_redis().delete(lock_key)
    try:
        assert subscription_service.acquire_subscription_lock(key_sub, minute) is True
        assert subscription_service.acquire_subscription_lock(key_sub, minute) is False
        assert lock_key == f"chatbi:lock:sub:{key_sub}:{minute}"
    finally:
        redis_core.get_redis().delete(lock_key)
