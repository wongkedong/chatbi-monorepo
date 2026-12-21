"""Phase 6A Task 2 验收测试：历史会话归档、置顶、搜索与批量治理。"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db import redis_client
from app.db.database import get_meta_conn
from app.db.init_seed import apply_phase6a_migration, init_all
from app.main import app
from app.security.auth import build_auth_headers as auth_headers
from app.services import session_service


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
    init_all()
    redis_client.clear_result_cache()
    with TestClient(app, headers=auth_headers("admin")) as client:
        yield client


def _create(client: TestClient, headers: dict[str, str], title: str) -> str:
    response = client.post("/api/v1/sessions", json={"title": title}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


def _list_ids(
    client: TestClient,
    headers: dict[str, str],
    **params: Any,
) -> list[str]:
    response = client.get("/api/v1/sessions", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return [item["session_id"] for item in response.json()]


def _append_context_turn(
    session_id: str, user_id: str, question: str
) -> None:
    session_service.append_turn(
        session_id,
        user_id,
        question=question,
        dsl={
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_code", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "SUM"},
            ],
            "filters": {"logic": "AND", "conditions": []},
            "limit": 100,
        },
        intent_type="NEW_QUERY",
    )


# ---------------------------------------------------------------------------
# 存量兼容：旧版本仅存在于 Redis 的历史会话自动回填并在列表可见
# ---------------------------------------------------------------------------


def test_legacy_redis_only_session_is_backfilled_on_list(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")
    legacy_id = "legacy6a000000000000000000000001"
    redis_client.save_session(
        {
            "session_id": legacy_id,
            "user_id": "admin",
            "title": "旧版本 Redis 历史会话",
            "active_dsl": None,
            "active_question": None,
            "active_turn_index": None,
            "turns": [
                {
                    "turn_index": 1,
                    "question": "旧版本首轮问题",
                    "dsl": {"status": "READY", "select": []},
                    "intent_type": "NEW_QUERY",
                    "change_notes": [],
                    "summary": "旧摘要",
                    "trace_id": "",
                    "cache_hit": False,
                    "created_at": "2026-12-20T10:00:00+00:00",
                }
            ],
            "created_at": "2026-12-20T10:00:00+00:00",
            "updated_at": "2026-12-20T10:00:00+00:00",
        }
    )
    try:
        active_resp = client.get(
            "/api/v1/sessions",
            params={"status": "active", "q": "旧版本 Redis", "limit": 200},
            headers=headers,
        )
        assert active_resp.status_code == 200, active_resp.text
        matched = {
            item["session_id"]: item for item in active_resp.json()
        }
        assert legacy_id in matched
        item = matched[legacy_id]
        assert item["first_question"] == "旧版本首轮问题"
        assert item["turn_count"] == 1
        assert item["is_archived"] is False
        conn = get_meta_conn()
        try:
            row = conn.execute(
                "SELECT session_id, turn_count, first_question FROM chat_session "
                "WHERE session_id = %s",
                (legacy_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["turn_count"] == 1
        assert row["first_question"] == "旧版本首轮问题"
    finally:
        redis_client.delete_session(legacy_id, "admin")


# ---------------------------------------------------------------------------
# 1. 幂等迁移脚本：chat_session 治理列与 meta_field_pool 预留列
# ---------------------------------------------------------------------------


def test_phase6a_migration_is_idempotent_and_adds_columns() -> None:
    conn = get_meta_conn()
    try:
        apply_phase6a_migration(conn)
        apply_phase6a_migration(conn)
        session_columns = {
            row["column_name"]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'chat_session'"
            ).fetchall()
        }
        assert {
            "session_id",
            "user_id",
            "title",
            "is_archived",
            "archived_at",
            "is_pinned",
            "deleted_at",
            "turn_count",
            "first_question",
        } <= session_columns

        pool_columns = {
            row["column_name"]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'meta_field_pool'"
            ).fetchall()
        }
        assert {"scope_type", "owner_object_id", "column_comment"} <= pool_columns
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DoD 1：批量归档 3 条会话 -> active 不返回 / archived 可查回 / Redis Key 清理
# ---------------------------------------------------------------------------


def test_batch_archive_unarchive_flow_and_redis_cleanup(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")
    session_ids = [
        _create(client, headers, f"批量归档会话-{index}") for index in range(3)
    ]
    for index, session_id in enumerate(session_ids):
        _append_context_turn(session_id, "admin", f"归档前首轮问题-{index}")
        assert redis_client.get_redis().exists(f"chatbi:session:{session_id}") == 1

    archive_resp = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": session_ids, "action": "ARCHIVE"},
        headers=headers,
    )
    assert archive_resp.status_code == 200, archive_resp.text
    archive_data = archive_resp.json()
    assert archive_data["success"] is True
    assert archive_data["action"] == "ARCHIVE"
    assert archive_data["updated_count"] == 3

    active_ids = _list_ids(client, headers, status="active", limit=200)
    assert set(session_ids).isdisjoint(active_ids)

    archived_resp = client.get(
        "/api/v1/sessions", params={"status": "archived", "limit": 200}, headers=headers
    )
    assert archived_resp.status_code == 200, archived_resp.text
    archived_map = {
        item["session_id"]: item for item in archived_resp.json()
    }
    assert set(session_ids) <= set(archived_map)
    for session_id in session_ids:
        item = archived_map[session_id]
        assert item["is_archived"] is True
        assert item["archived_at"]
        assert item["turn_count"] == 1
        assert "归档前首轮问题" in str(item["first_question"])
        # 归档后 Redis 活跃上下文 Key 必须清理
        assert redis_client.get_redis().exists(f"chatbi:session:{session_id}") == 0
        with pytest.raises(session_service.SessionNotFoundError):
            session_service.get_active_context(session_id, "admin")

    # status=all 返回全部未删除会话（含已归档）
    all_ids = _list_ids(client, headers, status="all", limit=200)
    assert set(session_ids) <= set(all_ids)

    unarchive_resp = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": session_ids, "action": "UNARCHIVE"},
        headers=headers,
    )
    assert unarchive_resp.status_code == 200, unarchive_resp.text
    assert unarchive_resp.json()["updated_count"] == 3

    restored_active = _list_ids(client, headers, status="active", limit=200)
    assert set(session_ids) <= set(restored_active)
    archived_after = _list_ids(client, headers, status="archived", limit=200)
    assert set(session_ids).isdisjoint(archived_after)
    for session_id in session_ids:
        assert redis_client.get_redis().exists(f"chatbi:session:{session_id}") == 1


# ---------------------------------------------------------------------------
# 2. 单条治理：重命名、置顶、归档切换、搜索与分页
# ---------------------------------------------------------------------------


def test_update_session_pin_rename_search_and_pagination(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")

    s1 = _create(client, headers, "旧标题-季度持仓分析")
    _append_context_turn(s1, "admin", "首轮搜索词-季度持仓分析")
    s2 = _create(client, headers, "固收专题会话")
    _append_context_turn(s2, "admin", "普通首轮问题")
    page_tag = f"分页专用会话-{uuid.uuid4().hex[:8]}"
    for index in range(3):
        _create(client, headers, f"{page_tag}-{index}")

    renamed = client.patch(
        f"/api/v1/sessions/{s1}", json={"title": "季度持仓分析重命名"}, headers=headers
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "季度持仓分析重命名"

    pinned = client.patch(
        f"/api/v1/sessions/{s2}", json={"is_pinned": True}, headers=headers
    )
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["is_pinned"] is True

    # 按标题和 first_question 模糊检索
    title_hits = _list_ids(client, headers, q="季度持仓", limit=200)
    assert s1 in title_hits
    first_q_hits = _list_ids(client, headers, q="首轮搜索词", limit=200)
    assert s1 in first_q_hits

    # 置顶会话排在未置顶会话之前
    active_ids = _list_ids(client, headers, status="active", limit=200)
    assert active_ids.index(s2) < active_ids.index(s1)

    # 分页 limit / offset
    page1 = _list_ids(client, headers, q=page_tag, limit=2, offset=0)
    page2 = _list_ids(client, headers, q=page_tag, limit=2, offset=2)
    assert len(page1) == 2
    assert len(page2) == 1
    assert set(page1).isdisjoint(page2)

    # 单条归档清理 Redis，取消归档恢复
    archived = client.patch(
        f"/api/v1/sessions/{s1}", json={"is_archived": True}, headers=headers
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["is_archived"] is True
    assert s1 not in _list_ids(client, headers, status="active", limit=200)
    assert s1 in _list_ids(client, headers, status="archived", limit=200)
    assert redis_client.get_redis().exists(f"chatbi:session:{s1}") == 0

    restored = client.patch(
        f"/api/v1/sessions/{s1}", json={"is_archived": False}, headers=headers
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["is_archived"] is False
    assert s1 in _list_ids(client, headers, status="active", limit=200)
    assert s1 not in _list_ids(client, headers, status="archived", limit=200)

    # 非法状态参数返回 400
    invalid = client.get(
        "/api/v1/sessions", params={"status": "unknown"}, headers=headers
    )
    assert invalid.status_code == 400


# ---------------------------------------------------------------------------
# DoD 2：批量软删除会话不得级联删除 query_snapshot / query_audit_log
# ---------------------------------------------------------------------------


def test_batch_delete_preserves_snapshot_and_audit_log(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")
    session_id = _create(client, headers, "待删除含快照会话")

    ask_resp = client.post(
        "/api/v1/query/ask",
        json={
            "question": "查一下目前各产品的产品代码和持仓份额",
            "session_id": session_id,
        },
        headers=headers,
    )
    assert ask_resp.status_code == 200, ask_resp.text
    ask_data = ask_resp.json()
    assert ask_data["status"] == "SUCCESS", ask_data.get("error")
    snapshot_id = ask_data.get("snapshot_id")
    trace_id = ask_data["trace_id"]
    assert snapshot_id, ask_data

    conn = get_meta_conn()
    try:
        audit_before = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_audit_log WHERE trace_id = %s",
            (trace_id,),
        ).fetchone()["cnt"]
        snapshot_before = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_snapshot WHERE snapshot_id = %s",
            (snapshot_id,),
        ).fetchone()["cnt"]
    finally:
        conn.close()
    assert audit_before >= 1
    assert snapshot_before == 1

    delete_resp = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": [session_id], "action": "DELETE"},
        headers=headers,
    )
    assert delete_resp.status_code == 200, delete_resp.text
    assert delete_resp.json()["updated_count"] == 1

    for status in ("active", "archived", "all"):
        assert session_id not in _list_ids(client, headers, status=status, limit=200)
    assert client.get(f"/api/v1/sessions/{session_id}", headers=headers).status_code == 404
    assert redis_client.get_redis().exists(f"chatbi:session:{session_id}") == 0

    # 快照仍可访问
    snapshot_resp = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=headers
    )
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    snapshot_data = snapshot_resp.json()
    assert snapshot_data["snapshot_id"] == snapshot_id
    assert len(snapshot_data["rows"]) > 0

    # 审计日志与快照记录完整保留
    conn = get_meta_conn()
    try:
        audit_after = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_audit_log WHERE trace_id = %s",
            (trace_id,),
        ).fetchone()["cnt"]
        snapshot_after = conn.execute(
            "SELECT COUNT(*) AS cnt FROM query_snapshot WHERE snapshot_id = %s",
            (snapshot_id,),
        ).fetchone()["cnt"]
    finally:
        conn.close()
    assert audit_after == audit_before >= 1
    assert snapshot_after == 1


# ---------------------------------------------------------------------------
# DoD 3：批量接口混入他人会话必须 403，且不得部分生效
# ---------------------------------------------------------------------------


def test_batch_manage_cross_user_returns_403_without_partial_mutation(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers_a = auth_headers("mgr_a")
    headers_b = auth_headers("mgr_b")
    session_a = _create(client, headers_a, "mgr_a 私有会话")
    session_b = _create(client, headers_b, "mgr_b 私有会话")
    _append_context_turn(session_a, "mgr_a", "mgr_a 首轮问题")
    _append_context_turn(session_b, "mgr_b", "mgr_b 首轮问题")

    forbidden = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": [session_b, session_a], "action": "ARCHIVE"},
        headers=headers_b,
    )
    assert forbidden.status_code == 403, forbidden.text

    # 本人会话与越权会话均不应被归档
    assert session_b in _list_ids(client, headers_b, status="active", limit=200)
    assert session_a in _list_ids(client, headers_a, status="active", limit=200)
    assert session_a not in _list_ids(client, headers_a, status="archived", limit=200)
    assert session_b not in _list_ids(client, headers_b, status="archived", limit=200)

    patch_forbidden = client.patch(
        f"/api/v1/sessions/{session_a}",
        json={"title": "越权改名"},
        headers=headers_b,
    )
    assert patch_forbidden.status_code == 403
