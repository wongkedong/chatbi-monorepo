"""Phase 6A Task 5：多轮改写、会话治理与语义字段建模 10 项全栈黑盒 E2E 验收。"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
MYSQL_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_mysql_risk_bundle.json"
CK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"

FIRST_QUESTION = "查一下目前各产品的产品代码和持仓份额？"
FOLLOWUP_QUESTION = "按产品类型分组查看环比变化"
NEW_TOPIC_QUESTION = "查一下昨天的成交滑点"

_AUTH_TOKENS: dict[str, str] = {}


def _auth_headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post(
            "/api/v1/auth/sso/mock-login",
            json={"user_id": user_id},
        )
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


@pytest.fixture(scope="module")
def client() -> Any:
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        yield http_client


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


def _sse(
    client: httpx.Client,
    path: str,
    payload: dict[str, Any],
    user_id: str = "admin",
) -> list[tuple[str, Any]]:
    response = client.post(path, json=payload, headers=_auth_headers(client, user_id))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return _parse_sse(response.text)


def _post_checked(
    client: httpx.Client,
    path: str,
    payload: dict[str, Any] | None = None,
    user_id: str = "admin",
) -> Any:
    response = client.post(path, json=payload or {}, headers=_auth_headers(client, user_id))
    assert response.status_code == 200, f"POST {path} 失败：{response.status_code} {response.text}"
    return response.json()


def _ask(
    client: httpx.Client,
    question: str,
    *,
    user_id: str = "admin",
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question}
    if session_id:
        payload["session_id"] = session_id
    response = client.post(
        "/api/v1/query/ask",
        json=payload,
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _create_session(client: httpx.Client, title: str, user_id: str = "admin") -> str:
    data = _post_checked(client, "/api/v1/sessions", {"title": title}, user_id)
    return str(data["session_id"])


def _list_session_ids(
    client: httpx.Client,
    *,
    status: str = "active",
    user_id: str = "admin",
) -> list[str]:
    response = client.get(
        "/api/v1/sessions",
        params={"status": status, "limit": 200},
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return [str(item["session_id"]) for item in response.json()]


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _redis_exists(key: str) -> bool:
    proc = subprocess.run(
        ["docker", "exec", "chatbi-redis", "redis-cli", "EXISTS", key],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip() == "1"


def _pg_count(sql: str) -> int:
    proc = subprocess.run(
        [
            "docker",
            "exec",
            "chatbi-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "chatbi_meta",
            "-tAc",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return int(proc.stdout.strip().splitlines()[-1] or "0")


def _ensure_external_datasources(client: httpx.Client) -> None:
    existing = {
        item["ds_id"]
        for item in client.get(
            "/api/v1/meta/datasources", headers=_auth_headers(client, "admin")
        ).json()
    }
    for bundle_path in (MYSQL_BUNDLE_PATH, CK_BUNDLE_PATH):
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        ds = bundle["datasource"]
        if ds["ds_id"] in existing:
            continue
        resp = client.post(
            "/api/v1/meta/datasources",
            json=ds,
            headers=_auth_headers(client, "admin"),
        )
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 场景 1～2：多轮上下文改写、软歧义分级与备选口径 /rerun-dsl 轻切换
# ---------------------------------------------------------------------------


def test_01_multiturn_rewrite_and_soft_ambiguity_alternatives(
    client: httpx.Client,
) -> None:
    first_events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": FIRST_QUESTION},
        "admin",
    )
    first_names = [name for name, _ in first_events]
    assert "error" not in first_names, first_events
    assert "result" in first_names
    first_stage = next(
        payload
        for name, payload in first_events
        if name == "stage"
        and payload.get("step_key") == "SEMANTIC_PARSE"
        and payload.get("status") == "done"
    )
    assert first_stage.get("rewritten_question") == FIRST_QUESTION
    first_result = next(payload for name, payload in first_events if name == "result")
    assert first_result["row_count"] > 0
    session_id = first_result["session_id"]
    assert session_id

    followup_events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": FOLLOWUP_QUESTION, "session_id": session_id},
        "admin",
    )
    followup_names = [name for name, _ in followup_events]
    assert "error" not in followup_names, followup_events
    assert "clarify" not in followup_names
    assert "result" in followup_names
    semantic_done = next(
        payload
        for name, payload in followup_events
        if name == "stage"
        and payload.get("step_key") == "SEMANTIC_PARSE"
        and payload.get("status") == "done"
    )
    rewritten = str(semantic_done.get("rewritten_question") or "")
    for keyword in ("产品类型", "产品代码", "持仓份额", "环比变化"):
        assert keyword in rewritten, rewritten
    assert "已结合上轮理解" in str(semantic_done.get("summary") or "")

    result = next(payload for name, payload in followup_events if name == "result")
    assert result["dsl_json"]["status"] == "READY"
    assert result["intent_type"] == "MODIFY_PREVIOUS"
    assert result["row_count"] > 0
    alternatives = result.get("alternative_interpretations") or []
    assert alternatives, result
    alternative = next(
        (
            item
            for item in alternatives
            if "切换为按产品类型汇总" in str(item.get("label") or "")
        ),
        None,
    )
    assert alternative is not None, alternatives
    alt_select_ids = [item["pool_id"] for item in alternative["dsl"]["select"]]
    assert "pool_prod_type" in alt_select_ids
    assert "pool_holding_share" in alt_select_ids
    assert "pool_prod_code" not in alt_select_ids


def test_02_alternative_caliber_rerun_dsl_returns_rows(client: httpx.Client) -> None:
    # 基于同一契约独立构造一轮拿到备选口径，再验证 /rerun-dsl 秒级重算
    events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": FIRST_QUESTION},
        "admin",
    )
    first_result = next(payload for name, payload in events if name == "result")
    session_id = first_result["session_id"]
    followup_events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": FOLLOWUP_QUESTION, "session_id": session_id},
        "admin",
    )
    result = next(payload for name, payload in followup_events if name == "result")
    alternative = next(
        item
        for item in (result.get("alternative_interpretations") or [])
        if "切换为按产品类型汇总" in str(item.get("label") or "")
    )
    rerun_events = _sse(
        client,
        "/api/v1/query/rerun-dsl",
        {
            "dsl": alternative["dsl"],
            "source_trace_id": result["trace_id"],
            "reason": "ALTERNATIVE_CALIBER",
            "session_id": session_id,
        },
        "admin",
    )
    rerun_names = [name for name, _ in rerun_events]
    assert "error" not in rerun_names, rerun_events
    assert "result" in rerun_names
    rerun_result = next(payload for name, payload in rerun_events if name == "result")
    assert rerun_result["row_count"] > 0
    column_ids = [str(item) for item in rerun_result["columns"]]
    assert any("产品类型" in item for item in column_ids)


# ---------------------------------------------------------------------------
# 场景 3：同一会话切换全新话题自动截断为 NEW_QUERY
# ---------------------------------------------------------------------------


def test_03_new_topic_in_same_session_is_new_query(client: httpx.Client) -> None:
    session_id = _create_session(client, "Phase6A 多轮换话题会话")
    events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": FIRST_QUESTION, "session_id": session_id},
        "admin",
    )
    assert any(name == "result" for name, _ in events), events

    new_events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": NEW_TOPIC_QUESTION, "session_id": session_id},
        "admin",
    )
    names = [name for name, _ in new_events]
    assert "error" not in names, new_events
    assert "result" not in names
    assert "clarify" in names
    semantic_done = next(
        payload
        for name, payload in new_events
        if name == "stage"
        and payload.get("step_key") == "SEMANTIC_PARSE"
        and payload.get("status") == "done"
    )
    assert semantic_done.get("rewritten_question") == NEW_TOPIC_QUESTION
    clarify = next(payload for name, payload in new_events if name == "clarify")
    assert clarify["intent_type"] == "NEW_QUERY"
    assert clarify["status"] in {"OUT_OF_SCOPE", "NEED_CLARIFICATION"}


# ---------------------------------------------------------------------------
# 场景 4～6：会话管理器批量归档 / 恢复 / 删除与数据卫生
# ---------------------------------------------------------------------------


def test_04_batch_archive_and_unarchive_cleans_redis(client: httpx.Client) -> None:
    headers = _auth_headers(client, "admin")
    session_ids = [
        _create_session(client, f"Phase6A 归档会话-{uuid.uuid4().hex[:6]}")
        for _ in range(2)
    ]
    for sid in session_ids:
        assert _redis_exists(f"chatbi:session:{sid}")

    archive_resp = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": session_ids, "action": "ARCHIVE"},
        headers=headers,
    )
    assert archive_resp.status_code == 200, archive_resp.text
    assert archive_resp.json()["updated_count"] == 2

    active_ids = _list_session_ids(client, status="active")
    assert set(session_ids).isdisjoint(active_ids)
    archived_ids = _list_session_ids(client, status="archived")
    assert set(session_ids) <= set(archived_ids)
    for sid in session_ids:
        assert not _redis_exists(f"chatbi:session:{sid}")

    unarchive_resp = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": session_ids, "action": "UNARCHIVE"},
        headers=headers,
    )
    assert unarchive_resp.status_code == 200, unarchive_resp.text
    restored = _list_session_ids(client, status="active")
    assert set(session_ids) <= set(restored)
    for sid in session_ids:
        assert _redis_exists(f"chatbi:session:{sid}")


def test_05_batch_delete_preserves_snapshot_and_audit_log(client: httpx.Client) -> None:
    headers = _auth_headers(client, "admin")
    session_id = _create_session(client, "Phase6A 待删除含快照会话")
    ask_data = _ask(client, FIRST_QUESTION, user_id="admin", session_id=session_id)
    assert ask_data["status"] == "SUCCESS", ask_data.get("error")
    snapshot_id = str(ask_data.get("snapshot_id") or "")
    trace_id = str(ask_data.get("trace_id") or "")
    assert snapshot_id and trace_id

    audit_before = _pg_count(
        f"SELECT COUNT(*) FROM query_audit_log WHERE trace_id = '{trace_id}'"
    )
    snapshot_before = _pg_count(
        f"SELECT COUNT(*) FROM query_snapshot WHERE snapshot_id = '{snapshot_id}'"
    )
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
        assert session_id not in _list_session_ids(client, status=status)
    assert not _redis_exists(f"chatbi:session:{session_id}")

    snapshot_resp = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=headers
    )
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    assert snapshot_resp.json()["snapshot_id"] == snapshot_id
    assert _pg_count(
        f"SELECT COUNT(*) FROM query_audit_log WHERE trace_id = '{trace_id}'"
    ) == audit_before
    assert _pg_count(
        f"SELECT COUNT(*) FROM query_snapshot WHERE snapshot_id = '{snapshot_id}'"
    ) == 1


def test_06_batch_cross_user_delete_forbidden(client: httpx.Client) -> None:
    session_a = _create_session(client, "Phase6A mgr_a 私有会话", "mgr_a")
    session_b = _create_session(client, "Phase6A mgr_b 私有会话", "mgr_b")
    response = client.post(
        "/api/v1/sessions/batch",
        json={"session_ids": [session_b, session_a], "action": "DELETE"},
        headers=_auth_headers(client, "mgr_b"),
    )
    assert response.status_code == 403, response.text
    assert session_a in _list_session_ids(client, status="active", user_id="mgr_a")
    assert session_b in _list_session_ids(client, status="active", user_id="mgr_b")


# ---------------------------------------------------------------------------
# 场景 7～8：禁 SELECT * 强拦截与三方言 /*注释*/ 自动展开
# ---------------------------------------------------------------------------


def test_07_select_star_save_rejected_with_400(client: httpx.Client) -> None:
    response = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": f"obj_p6a_e2e_star_{uuid.uuid4().hex[:6]}",
            "obj_name": "Phase6A SELECT * 拦截验证",
            "table_name": "dws_prod_val_daily",
            "sql_template": "SELECT * FROM dws_prod_val_daily",
            "grain": "PRODUCT_DATE",
            "datasource_id": "ds_default_pg",
        },
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 400, response.text
    detail = str(response.json().get("detail") or "")
    assert "SELECT *" in detail
    assert "自动展开" in detail or "显式字段" in detail


def test_08_three_dialect_inspect_and_expand_with_comments(client: httpx.Client) -> None:
    _ensure_external_datasources(client)
    headers = _auth_headers(client, "admin")

    pg = _post_checked(
        client,
        "/api/v1/meta/objects/inspect-and-expand-sql",
        {
            "datasource_id": "ds_default_pg",
            "sql_definition": "SELECT * FROM dws_prod_val_daily",
        },
        "admin",
    )
    assert pg["has_star"] is True
    for token in (
        "prod_code /*产品代码*/",
        "trade_date /*交易日期*/",
        "holding_share /*持仓份额*/",
    ):
        assert token in pg["expanded_sql"], pg["expanded_sql"]
    pg_cols = {item["physical_col"]: item for item in pg["columns"]}
    assert pg_cols["holding_share"]["comment"] == "持仓份额"
    assert pg_cols["holding_share"]["inferred_type"] == "NUMERIC"

    mysql = _post_checked(
        client,
        "/api/v1/meta/objects/inspect-and-expand-sql",
        {
            "datasource_id": "ds_mysql_risk",
            "sql_definition": "SELECT * FROM dwd_issuer_info",
        },
        "admin",
    )
    assert mysql["has_star"] is True
    for token in (
        "issuer_id /*发行人编号*/",
        "issuer_name /*发行人名称*/",
        "contact_phone /*联系人手机号*/",
    ):
        assert token in mysql["expanded_sql"], mysql["expanded_sql"]
    mysql_cols = {item["physical_col"]: item for item in mysql["columns"]}
    assert mysql_cols["issuer_id"]["comment"] == "发行人编号"

    ck = _post_checked(
        client,
        "/api/v1/meta/objects/inspect-and-expand-sql",
        {
            "datasource_id": "ds_ck_trade",
            "sql_definition": "SELECT * FROM dwd_trade_execution",
        },
        "admin",
    )
    assert ck["has_star"] is True
    for token in (
        "exec_id /*成交编号*/",
        "trade_amount /*成交金额*/",
        "trader_phone /*交易员手机号*/",
    ):
        assert token in ck["expanded_sql"], ck["expanded_sql"]
    ck_cols = {item["physical_col"]: item for item in ck["columns"]}
    assert ck_cols["trade_amount"]["comment"] == "成交金额"
    assert ck_cols["trade_amount"]["suggested_role"] == "METRIC"


# ---------------------------------------------------------------------------
# 场景 9：一键导入语义字段与公共池绑定
# ---------------------------------------------------------------------------


def test_09_import_semantic_fields_and_upgrade_shared_pool(client: httpx.Client) -> None:
    headers = _auth_headers(client, "admin")
    expanded = _post_checked(
        client,
        "/api/v1/meta/objects/inspect-and-expand-sql",
        {
            "datasource_id": "ds_default_pg",
            "sql_definition": "SELECT * FROM dws_prod_val_daily",
        },
        "admin",
    )
    obj_id = f"obj_p6a_e2e_semantic_{uuid.uuid4().hex[:8]}"
    created_pool_ids: list[str] = []
    try:
        created = client.post(
            "/api/v1/meta/objects",
            json={
                "obj_id": obj_id,
                "obj_name": "Phase6A E2E 语义字段对象",
                "table_name": "dws_prod_val_daily",
                "sql_template": expanded["expanded_sql"],
                "grain": "PRODUCT_DATE",
                "domain_id": "dom_product",
                "datasource_id": "ds_default_pg",
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text

        imported = _post_checked(
            client,
            f"/api/v1/meta/objects/{obj_id}/import-semantic-fields",
            {},
            "admin",
        )
        assert imported["imported_count"] == 6
        assert imported["created_pools"] == 6
        assert imported["created_mappings"] == 6

        pools = client.get("/api/v1/meta/pools", headers=headers).json()
        local_pools = [
            item for item in pools if item.get("owner_object_id") == obj_id
        ]
        assert len(local_pools) == 6
        assert all(item["scope_type"] == "LOCAL_FIELD" for item in local_pools)
        created_pool_ids = [item["pool_id"] for item in local_pools]
        by_comment = {item["column_comment"]: item for item in local_pools}
        assert "产品代码" in by_comment
        assert by_comment["产品代码"]["data_type"] == "STRING"
        assert by_comment["持仓份额"]["data_type"] == "NUMBER"

        mappings = client.get("/api/v1/meta/mappings", headers=headers).json()
        obj_mappings = [item for item in mappings if item["obj_id"] == obj_id]
        assert len(obj_mappings) == 6
        assert all(item["is_primary"] is True for item in obj_mappings)
        assert {item["field_name"] for item in obj_mappings} == {
            "prod_code",
            "trade_date",
            "holding_share",
            "nav",
            "aum",
            "manager_id",
        }

        code_pool = by_comment["产品代码"]
        upgraded = client.put(
            f"/api/v1/meta/pools/{code_pool['pool_id']}",
            json={"scope_type": "SHARED_POOL"},
            headers=headers,
        )
        assert upgraded.status_code == 200, upgraded.text
        assert upgraded.json()["scope_type"] == "SHARED_POOL"
        assert upgraded.json()["owner_object_id"] is None
    finally:
        for pool_id in created_pool_ids:
            client.delete(f"/api/v1/meta/pools/{pool_id}", headers=headers)
        client.delete(f"/api/v1/meta/objects/{obj_id}", headers=headers)


# ---------------------------------------------------------------------------
# 场景 10：隔离边界与前序回归复核
# ---------------------------------------------------------------------------


def test_10_isolation_boundaries_and_baseline_question(client: httpx.Client) -> None:
    cokeai_net = subprocess.run(
        ["docker", "inspect", "cokeai", "--format", "{{json .NetworkSettings.Networks}}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cokeai_net.returncode == 0, cokeai_net.stderr
    networks = json.loads(cokeai_net.stdout.strip())
    assert len(networks) == 1, networks
    assert next(iter(networks)).endswith("internal_ai_net")

    prohibited_script = """
import json, os, socket
keys = [
    key for key in os.environ
    if key.startswith(('POSTGRES_', 'META_DB_', 'WH_', 'REDIS_URL', 'MYSQL_', 'CLICKHOUSE_'))
]
result = {'env_keys': keys}
for host, port in [('postgres', 5432), ('redis', 6379), ('mysql-risk', 3306), ('clickhouse-trade', 8123)]:
    try:
        conn = socket.create_connection((host, port), timeout=1)
        conn.close()
        result[host] = 'connected'
    except Exception:
        result[host] = 'blocked'
print(json.dumps(result))
"""
    for container in ("cokeai", "cokesandbox"):
        proc = _docker_exec(container, prohibited_script)
        assert proc.returncode == 0, proc.stderr
        outcome = json.loads(proc.stdout.strip().splitlines()[-1])
        assert outcome.get("env_keys") == [], (container, outcome)
        for host in ("postgres", "redis", "mysql-risk", "clickhouse-trade"):
            assert outcome.get(host) == "blocked", (container, outcome)

    sandbox_net = subprocess.run(
        [
            "docker",
            "inspect",
            "cokesandbox",
            "--format",
            "{{json .NetworkSettings.Networks}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert sandbox_net.returncode == 0, sandbox_net.stderr
    sandbox_networks = json.loads(sandbox_net.stdout.strip())
    assert len(sandbox_networks) == 1, sandbox_networks
    sandbox_net_name = next(iter(sandbox_networks))
    assert sandbox_net_name.endswith("sandbox_net")
    internal = subprocess.run(
        ["docker", "network", "inspect", sandbox_net_name, "--format", "{{.Internal}}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert internal.returncode == 0, internal.stderr
    assert internal.stdout.strip().lower() == "true"

    baseline = _ask(client, "查一下目前各产品的产品代码和持仓份额")
    assert baseline["status"] == "SUCCESS", baseline.get("error")
    assert baseline["row_count"] == 6
