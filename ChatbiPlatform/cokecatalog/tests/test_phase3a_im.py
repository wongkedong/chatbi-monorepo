"""Phase 3A Task 4 验收测试：统一 IM 适配器、签名回调、绑定管理与 Mock Sink 推卡。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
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

from app.config import get_settings
from app.db import ds_manager
from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.services import ai_client, im_adapter, meta_service, subscription_service


def _headers(user_id: str) -> dict[str, str]:
    return build_auth_headers(user_id)


def _sign_body(body: bytes, secret: str | None = None) -> str:
    key = secret if secret is not None else get_settings().IM_CALLBACK_SECRET
    return hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _post_callback(
    client: TestClient,
    channel: str,
    payload: dict[str, Any],
    *,
    signature: str | None = "AUTO",
    secret: str | None = None,
) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature == "AUTO":
        headers["X-IM-Signature"] = _sign_body(body, secret)
    elif signature is not None:
        headers["X-IM-Signature"] = signature
    return client.post(f"/api/v1/im/callback/{channel}", content=body, headers=headers)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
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
    except Exception:  # noqa: BLE001
        pass
    im_adapter.clear_mock_sink_messages()
    with TestClient(app) as test_client:
        yield test_client
    im_adapter.clear_mock_sink_messages()
    ds_manager.close_all_pools()
    init_all()


def _mgr_dsl() -> dict[str, Any]:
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


def test_im_adapter_formatters_signature_and_card_contract() -> None:
    card_data = im_adapter.build_card_data(
        title="持仓日报",
        caliber_card={
            "effective_date": "2026-12-18",
            "datasource_name": "默认数据仓库 PostgreSQL",
            "rls_scope": "FUND_MANAGER:MGR_A",
        },
        columns=["产品代码", "持仓份额"],
        rows=[{"产品代码": f"Y00{idx}", "持仓份额": 100 * idx} for idx in range(1, 8)],
        summary="MGR_A 仅可见 4 只产品，持仓整体平稳。",
        snapshot_id="11111111-1111-1111-1111-111111111111",
        question="查一下我的持仓",
    )
    assert card_data["title"] == "持仓日报"
    assert "2026-12-18" in card_data["caliber_summary"]["text"]
    assert "默认数据仓库 PostgreSQL" in card_data["caliber_summary"]["text"]
    assert "MGR_A" in card_data["caliber_summary"]["text"]
    assert len(card_data["rows_preview"]) == 5
    assert "MGR_A 仅可见" in card_data["markdown"]
    link = card_data["snapshot_url"]
    assert link.endswith("/#/snapshots/11111111-1111-1111-1111-111111111111")
    assert link.startswith(get_settings().PUBLIC_WEB_URL.rstrip("/"))
    assert link in card_data["markdown"]

    wecom = im_adapter.build_card_payload("wecom", card_data)
    assert wecom["msgtype"] == "markdown"
    assert link in wecom["markdown"]["content"]

    feishu = im_adapter.build_card_payload("feishu", card_data)
    assert feishu["msg_type"] == "interactive"
    assert link in json.dumps(feishu, ensure_ascii=False)

    dingtalk = im_adapter.build_card_payload(
        "dingtalk", card_data, sign_secret="test-sign-secret"
    )
    assert dingtalk["msgtype"] == "actionCard"
    assert dingtalk["actionCard"]["singleURL"] == link
    expected_timestamp, expected_sign = im_adapter.build_dingtalk_signature(
        "test-sign-secret", int(dingtalk["timestamp"])
    )
    assert dingtalk["timestamp"] == expected_timestamp
    assert dingtalk["sign"] == expected_sign
    assert (
        hmac.new(
            b"test-sign-secret",
            f"{dingtalk['timestamp']}\ntest-sign-secret".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        == dingtalk["sign"]
    )
    signed_url = im_adapter.sign_dingtalk_url(
        "https://oapi.dingtalk.com/robot/send?access_token=abc",
        "test-sign-secret",
        timestamp_ms=1700000000000,
    )
    assert "timestamp=1700000000000" in signed_url and "sign=" in signed_url

    mock_payload = im_adapter.build_card_payload("mock_webhook", card_data)
    assert mock_payload["channel"] == "mock_webhook"
    assert mock_payload["card"]["snapshot_url"] == link
    assert len(mock_payload["rows_preview"]) == 5


def test_callback_bad_signature_401_and_unbound_rejected_without_query(
    client: TestClient,
) -> None:
    payload = {
        "im_open_id": "im_mgr_a",
        "question": "查一下目前各产品的产品代码和持仓份额",
    }
    bad = _post_callback(client, "mock_webhook", payload, signature="invalid-signature")
    assert bad.status_code == 401, bad.text
    missing = _post_callback(client, "mock_webhook", payload, signature=None)
    assert missing.status_code == 401

    conn = get_meta_conn()
    try:
        snapshots_before = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_snapshot"
        ).fetchone()["cnt"]
        audits_before = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_audit_log"
        ).fetchone()["cnt"]
    finally:
        conn.close()

    unbound = _post_callback(
        client,
        "mock_webhook",
        {
            "im_open_id": "im_not_bound_xyz",
            "question": "查一下目前各产品的产品代码、基金经理和持仓份额",
        },
    )
    assert unbound.status_code == 200, unbound.text
    body = unbound.json()
    assert body["success"] is False
    assert body["bound"] is False
    assert "绑定" in body["message"]
    assert body["snapshot_id"] if "snapshot_id" in body else None is None
    assert body.get("rows_preview") in (None, [])
    assert "Y001" not in unbound.text

    conn = get_meta_conn()
    try:
        snapshots_after = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_snapshot"
        ).fetchone()["cnt"]
        audits_after = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_audit_log"
        ).fetchone()["cnt"]
    finally:
        conn.close()
    assert snapshots_after == snapshots_before
    assert audits_after == audits_before


def test_callback_valid_im_mgr_a_returns_masked_card_and_snapshot_link(
    client: TestClient,
) -> None:
    payload = {
        "im_open_id": "im_mgr_a",
        "question": "查一下目前各产品的产品代码、产品名称、基金经理和持仓份额",
    }
    response = _post_callback(client, "mock_webhook", payload)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["success"] is True
    assert data["bound"] is True
    assert data["platform_user_id"] == "mgr_a"
    snapshot_id = data["snapshot_id"]
    assert snapshot_id
    expected_link = f"{get_settings().PUBLIC_WEB_URL.rstrip('/')}/#/snapshots/{snapshot_id}"
    assert data["snapshot_url"] == expected_link
    assert expected_link in data["markdown"]
    assert expected_link in json.dumps(data["card"], ensure_ascii=False)

    rows = data["rows_preview"]
    assert len(rows) == 4
    assert {str(row["产品代码"]) for row in rows} == {"Y001", "Y002", "Y003", "Y004"}
    assert "Y005" not in json.dumps(data, ensure_ascii=False)
    assert "Y006" not in json.dumps(data, ensure_ascii=False)
    assert "张明" not in json.dumps(data, ensure_ascii=False)
    assert all(row["基金经理"] == "张*" for row in rows)
    assert "基金经理" in (data.get("masked_columns") or [])
    assert data["caliber_summary"]["effective_date"] == "2026-12-18"
    assert data["caliber_summary"]["rls_scope"]
    assert data["summary"]
    # 顶栏口径摘要含数据截止日/数据源/RLS 范围
    assert "数据截止日" in data["markdown"]
    assert "数据源" in data["markdown"]
    assert "RLS 范围" in data["markdown"]

    snapshot_resp = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_headers("mgr_a")
    )
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    assert len(snapshot_resp.json()["rows"]) == 4
    assert "张明" not in json.dumps(snapshot_resp.json()["rows"], ensure_ascii=False)

    forbidden_snapshot = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_headers("mgr_b")
    )
    assert forbidden_snapshot.status_code == 403


def test_bindings_admin_only_crud(client: TestClient) -> None:
    assert client.get("/api/v1/im/bindings", headers=_headers("mgr_a")).status_code == 403
    admin_list = client.get("/api/v1/im/bindings", headers=_headers("admin"))
    assert admin_list.status_code == 200, admin_list.text
    bindings = admin_list.json()
    by_open = {b["im_open_id"]: b for b in bindings}
    assert by_open["im_mgr_a"]["platform_user_id"] == "mgr_a"
    assert by_open["im_mgr_b"]["platform_user_id"] == "mgr_b"

    created = client.post(
        "/api/v1/im/bindings",
        json={
            "channel_type": "mock_webhook",
            "im_open_id": "im_temp_binding",
            "platform_user_id": "mgr_b",
            "status": "ACTIVE",
        },
        headers=_headers("admin"),
    )
    assert created.status_code == 200, created.text
    temp_id = created.json()["id"]
    assert client.post(
        "/api/v1/im/bindings",
        json={
            "channel_type": "mock_webhook",
            "im_open_id": "im_x",
            "platform_user_id": "mgr_b",
        },
        headers=_headers("mgr_a"),
    ).status_code == 403
    assert any(
        b["im_open_id"] == "im_temp_binding"
        for b in client.get("/api/v1/im/bindings", headers=_headers("admin")).json()
    )
    deleted = client.delete(
        f"/api/v1/im/bindings/{temp_id}", headers=_headers("admin")
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == 1
    assert all(
        b["im_open_id"] != "im_temp_binding"
        for b in client.get("/api/v1/im/bindings", headers=_headers("admin")).json()
    )


def test_mock_sink_receiver_endpoints(client: TestClient) -> None:
    cleared = client.delete("/api/v1/im/mock-sink/messages")
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["success"] is True

    posted = client.post(
        "/api/v1/im/mock-sink",
        json={"hello": "im", "snapshot_url": "http://localhost:8080/#/snapshots/demo"},
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["success"] is True
    messages = client.get("/api/v1/im/mock-sink/messages")
    assert messages.status_code == 200, messages.text
    items = messages.json()
    assert isinstance(items, list)
    assert any(
        isinstance(item.get("payload"), dict) and item["payload"].get("hello") == "im"
        for item in items
    )
    assert client.delete("/api/v1/im/mock-sink/messages").status_code == 200
    assert client.get("/api/v1/im/mock-sink/messages").json() == []


def test_scheduled_subscription_push_to_mock_sink_with_full_card(client: TestClient) -> None:
    client.delete("/api/v1/im/mock-sink/messages")
    created = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "MGR_A 定时持仓推送",
            "question": "查一下 MGR_A 可见产品的产品代码、产品名称、基金经理和持仓份额",
            "dsl_json": _mgr_dsl(),
            "cron_expr": "15 14 * * *",
            "channel_type": "mock_webhook",
            "webhook_url": "https://example.com/mock-hook",
            "sign_secret": "mock-sign-secret",
        },
        headers=_headers("mgr_a"),
    )
    assert created.status_code == 200, created.text
    sub_id = created.json()["sub_id"]

    fixed_now = datetime(2026, 12, 20, 14, 15, 0)
    minute = fixed_now.strftime("%Y%m%d%H%M")
    lock_key = subscription_service.subscription_lock_key(sub_id, minute)
    try:
        results = asyncio.run(
            subscription_service.scan_due_subscriptions(now=fixed_now, use_lock=True)
        )
        matched = [r for r in results if r["sub_id"] == sub_id]
        assert len(matched) == 1, results
        run = matched[0]
        assert run["success"] is True, run
        assert run["trigger_type"] == "SCHEDULED"
        assert run["snapshot_id"]
        assert run["row_count"] == 4

        # 同一分钟重复扫描：Redis SETNX 锁阻止重复推送
        second = asyncio.run(
            subscription_service.scan_due_subscriptions(now=fixed_now, use_lock=True)
        )
        assert all(item["sub_id"] != sub_id for item in second)
    finally:
        try:
            from app.db import redis_client as redis_core

            redis_core.get_redis().delete(lock_key)
        except Exception:  # noqa: BLE001
            pass

    messages_resp = client.get("/api/v1/im/mock-sink/messages")
    assert messages_resp.status_code == 200, messages_resp.text
    messages = messages_resp.json()
    assert messages, "定时订阅推数必须送达 Mock Sink"
    target = next(
        (m for m in messages if m.get("sub_id") == sub_id and m.get("snapshot_id") == run["snapshot_id"]),
        None,
    )
    assert target is not None, messages
    payload = target["payload"]
    card = target.get("card") or payload.get("card")
    assert card["title"] == "MGR_A 定时持仓推送"
    expected_link = f"{get_settings().PUBLIC_WEB_URL.rstrip('/')}/#/snapshots/{run['snapshot_id']}"
    assert card["snapshot_url"] == expected_link
    assert expected_link in card["markdown"]
    assert "数据截止日" in card["caliber_summary"]["text"]
    assert len(card["rows_preview"]) == 4
    assert {str(r["产品代码"]) for r in card["rows_preview"]} == {
        "Y001", "Y002", "Y003", "Y004",
    }
    assert all(r["基金经理"] == "张*" for r in card["rows_preview"])
    assert "张明" not in json.dumps(target, ensure_ascii=False)
    assert target.get("summary")
    assert target.get("markdown") == card["markdown"]

    logs = client.get(f"/api/v1/subscriptions/{sub_id}/logs", headers=_headers("mgr_a")).json()
    assert any(log["trigger_type"] == "SCHEDULED" and log["snapshot_id"] == run["snapshot_id"] for log in logs)
