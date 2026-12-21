"""Phase 3A Task 6：沙箱隔离编排与 12 项全栈黑盒 E2E 验收。

针对统一网关 ``http://localhost:8080`` 执行：
1. PG 同比/环比（MOM/YOY）对比基准日、上期值、变动额、增长率；
2. PG 分组 TopN 每类不超过 2 条且组内排名正确；
3. PG 近 5 交易日均值首日纳入历史扩展窗口；
4. MySQL 8.0 分组 TopN+MOM 与 ClickHouse 24.8 窗口/环比（缺失上月安全 null）；
5. 智能图表推荐 line/combo/pie；
6. Python 隔离沙箱净值波动率归因 + 恶意代码拒绝；
7. 问数收藏闭环；
8. admin 订阅 Webhook 加密掩码、run-now 推送 Mock Sink；
9. mgr_a 订阅 RLS 防提权；
10. IM 签名回调问数（脱敏卡片与快照深链接）与非法签名 401；
11. IM 快照深链接跨用户隔离；
12. cokesandbox 网络隔离与 cokeai 零数据库直连复核。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
MYSQL_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_mysql_risk_bundle.json"
CK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"
IM_CALLBACK_SECRET = os.getenv("IM_CALLBACK_SECRET", "dev-im-secret")

_AUTH_TOKENS: dict[str, str] = {}
_CREATED_SUBSCRIPTIONS: list[tuple[str, str]] = []
_STATE: dict[str, Any] = {}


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
        http_client.headers.update(_auth_headers(http_client, "admin"))
        yield http_client


def _delete_quiet(client: httpx.Client, path: str, headers: dict[str, str] | None = None) -> None:
    try:
        client.delete(path, headers=headers)
    except Exception:  # noqa: BLE001
        pass


def _restore_rls_desk_baseline(client: httpx.Client) -> None:
    try:
        client.put(
            "/api/v1/meta/rls-rules/rls_desk",
            json={
                "policy_name": "合规限额交易台数据权限隔离",
                "rule_name": "合规限额交易台数据权限隔离",
                "filter_expr": "desk_id IN (:allowed_values)",
                "description": "按当前登录用户可访问的交易台列表过滤 desk_id",
                "value_type": "STRING",
                "allow_bypass_roles": ["ADMIN"],
                "user_attr_key": "allowed_desk_ids",
                "status": "ACTIVE",
                "is_active": True,
            },
            headers=_auth_headers(client, "admin"),
        )
    except Exception:  # noqa: BLE001
        pass


def _cleanup_bundle(client: httpx.Client, bundle_path: Path) -> None:
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    admin_headers = _auth_headers(client, "admin")
    for shot in bundle.get("few_shots", []):
        _delete_quiet(client, f"/api/v1/meta/few-shots/{shot['shot_id']}", admin_headers)
    obj_ids = {item["obj_id"] for item in bundle.get("objects", [])}
    try:
        edges = client.get("/api/v1/meta/edges", headers=admin_headers).json()
    except Exception:  # noqa: BLE001
        edges = []
    for edge in edges:
        if {edge.get("left_obj_id"), edge.get("right_obj_id")} & obj_ids:
            _delete_quiet(client, f"/api/v1/meta/edges/{edge['edge_id']}", admin_headers)
    for obj_id in obj_ids:
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}", admin_headers)
    for pool in bundle.get("pools", []):
        _delete_quiet(client, f"/api/v1/meta/pools/{pool['pool_id']}", admin_headers)
    _delete_quiet(
        client,
        f"/api/v1/meta/domains/{bundle['domain']['domain_id']}",
        admin_headers,
    )
    for rule in bundle.get("rls_rules", []):
        if rule.get("policy_key") == "rls_desk":
            _restore_rls_desk_baseline(client)
        else:
            _delete_quiet(
                client, f"/api/v1/meta/rls-rules/{rule['policy_key']}", admin_headers
            )
    _delete_quiet(
        client,
        f"/api/v1/meta/datasources/{bundle['datasource']['ds_id']}",
        admin_headers,
    )


def _provision_bundle(client: httpx.Client, bundle_path: Path) -> dict[str, Any]:
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    admin_headers = _auth_headers(client, "admin")

    def post_checked(path: str, payload: dict[str, Any]) -> Any:
        response = client.post(path, json=payload, headers=admin_headers)
        assert response.status_code == 200, (
            f"POST {path} 失败：{response.status_code} {response.text}"
        )
        return response.json()

    def put_checked(path: str, payload: dict[str, Any]) -> Any:
        response = client.put(path, json=payload, headers=admin_headers)
        assert response.status_code == 200, (
            f"PUT {path} 失败：{response.status_code} {response.text}"
        )
        return response.json()

    datasource = bundle["datasource"]
    datasources = client.get("/api/v1/meta/datasources", headers=admin_headers).json()
    if not any(item.get("ds_id") == datasource["ds_id"] for item in datasources):
        post_checked("/api/v1/meta/datasources", datasource)

    rules = {
        item.get("policy_key"): item
        for item in client.get("/api/v1/meta/rls-rules", headers=admin_headers).json()
    }
    for rule in bundle.get("rls_rules", []):
        if rule["policy_key"] in rules:
            put_checked(f"/api/v1/meta/rls-rules/{rule['policy_key']}", rule)
        else:
            post_checked("/api/v1/meta/rls-rules", rule)

    domain = bundle["domain"]
    domains = client.get("/api/v1/meta/domains", headers=admin_headers).json()
    if not any(item.get("domain_id") == domain["domain_id"] for item in domains):
        post_checked("/api/v1/meta/domains", domain)

    existing_objs = {
        item.get("obj_id")
        for item in client.get("/api/v1/meta/objects", headers=admin_headers).json()
    }
    for obj in bundle["objects"]:
        if obj["obj_id"] not in existing_objs:
            post_checked("/api/v1/meta/objects", obj)

    existing_pools = {
        item.get("pool_id")
        for item in client.get("/api/v1/meta/pools", headers=admin_headers).json()
    }
    for pool in bundle["pools"]:
        if pool["pool_id"] not in existing_pools:
            post_checked("/api/v1/meta/pools", pool)

    existing_mappings = {
        (item.get("pool_id"), item.get("obj_id"), item.get("field_name"))
        for item in client.get("/api/v1/meta/mappings", headers=admin_headers).json()
    }
    for mapping in bundle["mappings"]:
        key = (mapping["pool_id"], mapping["obj_id"], mapping["field_name"])
        if key not in existing_mappings:
            post_checked("/api/v1/meta/mappings", mapping)

    existing_edges = {
        (item.get("left_obj_id"), item.get("right_obj_id"))
        for item in client.get("/api/v1/meta/edges", headers=admin_headers).json()
    }
    for edge in bundle["edges"]:
        if (edge["left_obj_id"], edge["right_obj_id"]) not in existing_edges:
            post_checked("/api/v1/meta/edges", edge)

    existing_shots = {
        item.get("shot_id")
        for item in client.get("/api/v1/meta/few-shots", headers=admin_headers).json()
    }
    for shot in bundle.get("few_shots", []):
        if shot["shot_id"] not in existing_shots:
            post_checked("/api/v1/meta/few-shots", shot)

    sync_resp = client.post("/api/v1/meta/sync-ai", headers=admin_headers)
    assert sync_resp.status_code == 200, sync_resp.text
    assert sync_resp.json().get("success") is True, sync_resp.text
    return bundle


@pytest.fixture(scope="module", autouse=True)
def phase3a_metadata_packs(client: httpx.Client) -> Any:
    _clear_mock_sink(client)
    yield
    _clear_mock_sink(client)
    for user_id, sub_id in reversed(_CREATED_SUBSCRIPTIONS):
        _delete_quiet(client, f"/api/v1/subscriptions/{sub_id}", _auth_headers(client, user_id))
    _cleanup_bundle(client, CK_BUNDLE_PATH)
    _cleanup_bundle(client, MYSQL_BUNDLE_PATH)
    try:
        client.post("/api/v1/meta/sync-ai", headers=_auth_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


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
        payload: Any = (
            "[DONE]"
            if raw_data == "[DONE]"
            else (json.loads(raw_data) if raw_data else None)
        )
        events.append((event_name, payload))
    return events


def _ask(
    client: httpx.Client,
    question: str,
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
    data = response.json()
    assert data["status"] == "SUCCESS", data.get("error") or data
    return data


def _stream_ask(
    client: httpx.Client,
    question: str,
    user_id: str = "admin",
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": question},
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert "result" in names, events
    assert "error" not in names, events
    return next(data for name, data in events if name == "result")


def _clear_mock_sink(client: httpx.Client) -> None:
    try:
        client.delete("/api/v1/im/mock-sink/messages")
    except Exception:  # noqa: BLE001
        pass


def _mock_sink_messages(client: httpx.Client) -> list[dict[str, Any]]:
    response = client.get("/api/v1/im/mock-sink/messages")
    assert response.status_code == 200, response.text
    data = response.json()
    assert isinstance(data, list)
    return data


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _post_im_callback(
    client: httpx.Client,
    channel: str,
    payload: dict[str, Any],
    *,
    signature: str | None = "AUTO",
) -> httpx.Response:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature == "AUTO":
        headers["X-IM-Signature"] = hmac.new(
            IM_CALLBACK_SECRET.encode("utf-8"), raw, hashlib.sha256
        ).hexdigest()
    elif signature is not None:
        headers["X-IM-Signature"] = signature
    return client.post(f"/api/v1/im/callback/{channel}", content=raw, headers=headers)


# ---------------------------------------------------------------------------
# 场景 1：YoY/MoM 同比环比
# ---------------------------------------------------------------------------


def test_01_pg_yoy_mom_comparisons(client: httpx.Client) -> None:
    data = _ask(
        client,
        "查目前权益类产品的产品名称、持仓份额及环比、同比变化",
        "admin",
    )
    columns = set(data["columns"])
    assert any("上期值" in col for col in columns), columns
    assert any("变动额" in col for col in columns), columns
    assert any("增长率" in col for col in columns), columns
    assert data["row_count"] >= 2
    for row in data["rows"]:
        assert any("上期值" in key for key in row)
        assert any("增长率" in key for key in row)
    card = data["caliber_card"]
    baseline = card.get("comparison_baseline_dates") or {}
    assert baseline.get("MOM") == "2026-11-18", card
    assert baseline.get("YOY") == "2025-12-18", card
    comparisons = card.get("comparisons") or []
    assert {item["type"] for item in comparisons} >= {"MOM", "YOY"}
    # 环比精确校验：Y001 持仓份额 122,250,000 vs 上期 116,750,000
    y001 = next(row for row in data["rows"] if row.get("产品名称") == "Y产品(稳健权益)")
    assert y001["持仓份额环比上期值"] == 116_750_000
    assert y001["持仓份额环比变动额"] == 5_500_000
    assert y001["持仓份额环比增长率"] == pytest.approx(4.71, abs=0.01)
    assert y001["持仓份额同比上期值"] == 57_000_000
    assert data["chart_spec"] is not None


# ---------------------------------------------------------------------------
# 场景 2：分组 TopN
# ---------------------------------------------------------------------------


def test_02_pg_group_topn(client: httpx.Client) -> None:
    data = _ask(
        client,
        "查每个产品类型持仓份额前 2 名的产品名称和持仓份额",
        "admin",
    )
    assert "类内排名" in data["columns"]
    assert data["row_count"] == 6
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in data["rows"]:
        groups.setdefault(str(row["产品类型"]), []).append(row)
    assert set(groups) == {"01", "02", "03"}
    for rows in groups.values():
        assert len(rows) == 2
        assert sorted(int(row["类内排名"]) for row in rows) == [1, 2]
        ordered = sorted(rows, key=lambda row: int(row["类内排名"]))
        assert float(ordered[0]["持仓份额"]) >= float(ordered[1]["持仓份额"])
    ds = data["dsl"]
    assert ds["window_rank"]["top_n"] == 2
    assert ds["window_rank"]["partition_by"] == ["pool_prod_type"]


# ---------------------------------------------------------------------------
# 场景 3：滚动 5 交易日均值
# ---------------------------------------------------------------------------


def test_03_pg_rolling_5_trading_day_average(client: httpx.Client) -> None:
    data = _ask(
        client,
        "查Y产品近 5 个交易日每日持仓份额及近 5 交易日均值",
        "admin",
    )
    assert "近5交易日均值" in data["columns"]
    assert data["row_count"] == 5
    dates = [str(row["交易日期"]) for row in data["rows"]]
    assert dates == ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
    rolling_meta = (data["caliber_card"].get("rolling") or [])[0]
    assert rolling_meta["extended_start"] == "2026-12-08"
    # 首日 12-14 窗口 = 12-08~12-14 五个交易日均值 = 120,750,000
    first = data["rows"][0]
    assert float(first["近5交易日均值"]) == pytest.approx(120_750_000.0, abs=1.0)
    assert "ROWS BETWEEN" in (data["compiled_sql"] or "").upper()
    assert data["dsl"]["rolling"][0]["window_size"] == 5


# ---------------------------------------------------------------------------
# 场景 4：MySQL 8.0 与 ClickHouse 24.8 跨方言窗口/环比
# ---------------------------------------------------------------------------


def test_04_mysql_and_clickhouse_window_comparisons(client: httpx.Client) -> None:
    _provision_bundle(client, MYSQL_BUNDLE_PATH)
    _provision_bundle(client, CK_BUNDLE_PATH)
    try:
        mysql_data = _ask(
            client,
            "查各部门信用敞口前 2 名的发行人名称和信用敞口及环比变化",
            "admin",
        )
        card = mysql_data["caliber_card"]
        assert card["datasource_id"] == "ds_mysql_risk"
        assert card["dialect"] == "mysql"
        assert card.get("comparison_baseline_dates", {}).get("MOM") == "2026-11-18"
        assert "类内排名" in mysql_data["columns"]
        by_dept: dict[str, list[dict[str, Any]]] = {}
        for row in mysql_data["rows"]:
            by_dept.setdefault(str(row["部门"]), []).append(row)
        assert set(by_dept) == {"DEPT_CREDIT", "DEPT_MARKET"}
        for rows in by_dept.values():
            assert len(rows) == 2
            assert sorted(int(r["类内排名"]) for r in rows) == [1, 2]
            ordered = sorted(rows, key=lambda r: int(r["类内排名"]))
            assert float(ordered[0]["信用敞口"]) >= float(ordered[1]["信用敞口"])
            for row in rows:
                assert row["信用敞口上期值"] is not None
                assert row["信用敞口增长率"] is not None
                assert float(row["信用敞口上期值"]) > 0

        ck_data = _ask(client, "查各交易台净流入前 2 名的产品及环比变化", "admin")
        ck_card = ck_data["caliber_card"]
        assert ck_card["datasource_id"] == "ds_ck_trade"
        assert ck_card["dialect"] == "clickhouse"
        assert ck_card.get("comparison_baseline_dates", {}).get("MOM") == "2026-11-18"
        by_desk: dict[str, list[dict[str, Any]]] = {}
        for row in ck_data["rows"]:
            by_desk.setdefault(str(row["台桌"]), []).append(row)
        assert set(by_desk) == {"DESK_A", "DESK_B"}
        missing_prev_rows: list[dict[str, Any]] = []
        for rows in by_desk.values():
            assert len(rows) == 2
            ordered = sorted(rows, key=lambda r: int(r["类内排名"]))
            assert float(ordered[0]["净流入"]) >= float(ordered[1]["净流入"])
            for row in rows:
                if row["产品代码"] == "601318.SH":
                    missing_prev_rows.append(row)
        assert missing_prev_rows, ck_data["rows"]
        for row in missing_prev_rows:
            assert row["净流入上期值"] is None
            assert row["净流入增长率"] is None
        top_row = sorted(by_desk["DESK_A"], key=lambda r: int(r["类内排名"]))[0]
        assert top_row["产品代码"] == "600519.SH"
        assert float(top_row["净流入上期值"]) == pytest.approx(688_000.0, abs=0.01)
        assert float(top_row["净流入增长率"]) == pytest.approx(-4.07, abs=0.01)
    finally:
        _cleanup_bundle(client, CK_BUNDLE_PATH)
        _cleanup_bundle(client, MYSQL_BUNDLE_PATH)
        try:
            client.post("/api/v1/meta/sync-ai", headers=_auth_headers(client, "admin"))
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 场景 5：智能图表推荐
# ---------------------------------------------------------------------------


def test_05_chart_recommendation_line_combo_pie(client: httpx.Client) -> None:
    line_data = _ask(client, "查Y产品近 5 个交易日每日持仓份额", "admin")
    assert line_data["chart_spec"]["chart_type"] == "line", line_data["chart_spec"]

    combo_data = _ask(
        client,
        "查目前权益类产品的产品名称、持仓份额及环比变化",
        "admin",
    )
    assert combo_data["chart_spec"]["chart_type"] == "combo", combo_data["chart_spec"]

    pie_data = _ask(client, "查各产品类型的持仓份额占比", "admin")
    assert pie_data["chart_spec"]["chart_type"] == "pie", pie_data["chart_spec"]


# ---------------------------------------------------------------------------
# 场景 6：Python 沙箱归因 + 安全拒绝
# ---------------------------------------------------------------------------


def test_06_python_sandbox_attribution_and_security_reject(client: httpx.Client) -> None:
    data = _ask(client, "查近 10 交易日净值波动率前 2 名", "admin")
    assert data["analysis_mode"] == "PYTHON_SANDBOX", data
    assert data.get("sandbox_code") and "def analyze" in data["sandbox_code"]
    assert data["row_count"] == 2, data["rows"]
    names = [str(row.get("产品名称")) for row in data["rows"]]
    assert names == ["蓝筹精选混合", "成长优选权益"], data["rows"]
    assert data["snapshot_id"]
    assert data["chart_spec"] is not None

    malicious_code = "import os\nos.system('id')\ndef analyze(df): return {}\n"
    script = (
        "import json\n"
        "from app.executor import run_code\n"
        f"result = run_code({malicious_code!r}, [], [], 5)\n"
        "print(json.dumps(result, ensure_ascii=False))\n"
    )
    proc = _docker_exec("cokesandbox", script)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["status"] == "SECURITY_REJECTED", result

    dunder_code = "def analyze(df):\n    return ().__class__.__base__.__subclasses__()\n"
    script2 = (
        "import json\n"
        "from app.executor import run_code\n"
        f"result = run_code({dunder_code!r}, [], [], 5)\n"
        "print(json.dumps(result, ensure_ascii=False))\n"
    )
    proc2 = _docker_exec("cokesandbox", script2)
    assert proc2.returncode == 0, proc2.stderr
    result2 = json.loads(proc2.stdout.strip().splitlines()[-1])
    assert result2["status"] == "SECURITY_REJECTED", result2


# ---------------------------------------------------------------------------
# 场景 7：问数收藏闭环
# ---------------------------------------------------------------------------


def test_07_favorites_closed_loop(client: httpx.Client) -> None:
    headers = _auth_headers(client, "admin")
    created = client.post(
        "/api/v1/favorites",
        json={
            "fav_name": "Phase3A E2E 收藏",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_prod_code", "agg": "NONE"},
                    {"pool_id": "pool_holding_share", "agg": "SUM"},
                ],
                "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            },
            "chart_spec_json": {"chart_type": "bar", "title": "持仓"},
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    fav_id = created.json()["fav_id"]
    listed = client.get("/api/v1/favorites", headers=headers)
    assert listed.status_code == 200, listed.text
    assert any(item["fav_id"] == fav_id for item in listed.json())
    deleted = client.delete(f"/api/v1/favorites/{fav_id}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    after = client.get("/api/v1/favorites", headers=headers).json()
    assert all(item["fav_id"] != fav_id for item in after)


# ---------------------------------------------------------------------------
# 场景 8：admin 订阅加密掩码与手动推数 Mock Sink
# ---------------------------------------------------------------------------


def test_08_admin_subscription_encryption_and_push(client: httpx.Client) -> None:
    _clear_mock_sink(client)
    plaintext_webhook = "https://example.com/hooks/admin?token=ADMIN-E2E-SECRET"
    plaintext_secret = "ADMIN-E2E-SIGN-SECRET"
    created = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "Phase3A admin 推数",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "cron_expr": "*/5 * * * *",
            "channel_type": "mock_webhook",
            "webhook_url": plaintext_webhook,
            "sign_secret": plaintext_secret,
        },
        headers=_auth_headers(client, "admin"),
    )
    assert created.status_code == 200, created.text
    assert plaintext_webhook not in created.text
    assert plaintext_secret not in created.text
    sub_id = created.json()["sub_id"]
    _CREATED_SUBSCRIPTIONS.append(("admin", sub_id))
    assert created.json()["webhook_url"] == "******"
    assert created.json()["sign_secret"] == "******"

    detail = client.get(
        f"/api/v1/subscriptions/{sub_id}", headers=_auth_headers(client, "admin")
    )
    assert detail.status_code == 200, detail.text
    assert plaintext_webhook not in detail.text and plaintext_secret not in detail.text
    assert detail.json()["webhook_url"] == "******"

    run = client.post(
        f"/api/v1/subscriptions/{sub_id}/run-now",
        headers=_auth_headers(client, "admin"),
    )
    assert run.status_code == 200, run.text
    run_data = run.json()
    assert run_data["success"] is True, run_data
    assert run_data["row_count"] == 6, run_data
    snapshot_id = run_data["snapshot_id"]
    assert snapshot_id

    messages = _mock_sink_messages(client)
    target = next(
        (m for m in messages if m.get("sub_id") == sub_id and m.get("snapshot_id") == snapshot_id),
        None,
    )
    assert target is not None, messages
    payload = target.get("payload") or {}
    card = payload.get("card") or target.get("card") or {}
    expected_link = f"{BASE_URL}/#/snapshots/{snapshot_id}"
    assert card.get("snapshot_url") == expected_link, card
    assert expected_link in card.get("markdown", "")
    assert card.get("rows_preview")
    logs = client.get(
        f"/api/v1/subscriptions/{sub_id}/logs", headers=_auth_headers(client, "admin")
    ).json()
    assert any(log["snapshot_id"] == snapshot_id for log in logs)


# ---------------------------------------------------------------------------
# 场景 9：mgr_a 订阅 RLS 防提权
# ---------------------------------------------------------------------------


def test_09_mgr_a_subscription_rls_no_escalation(client: httpx.Client) -> None:
    _clear_mock_sink(client)
    created = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": "Phase3A mgr_a RLS 推数",
            "question": "查一下目前各产品的产品代码和持仓份额",
            "cron_expr": "0 9 * * *",
            "channel_type": "mock_webhook",
            "webhook_url": "https://example.com/hooks/mgr-a",
        },
        headers=_auth_headers(client, "mgr_a"),
    )
    assert created.status_code == 200, created.text
    sub_id = created.json()["sub_id"]
    _CREATED_SUBSCRIPTIONS.append(("mgr_a", sub_id))
    assert created.json()["owner_user_id"] == "mgr_a"

    run = client.post(
        f"/api/v1/subscriptions/{sub_id}/run-now",
        headers=_auth_headers(client, "mgr_a"),
    )
    assert run.status_code == 200, run.text
    run_data = run.json()
    assert run_data["success"] is True, run_data
    assert run_data["row_count"] == 4, run_data
    codes = {str(row["产品代码"]) for row in run_data["rows"]}
    assert codes == {"Y001", "Y002", "Y003", "Y004"}
    assert "Y005" not in json.dumps(run_data, ensure_ascii=False)
    assert "Y006" not in json.dumps(run_data, ensure_ascii=False)

    snapshot_id = run_data["snapshot_id"]
    snapshot = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_auth_headers(client, "mgr_a")
    )
    assert snapshot.status_code == 200, snapshot.text
    snap_codes = {str(row["产品代码"]) for row in snapshot.json()["rows"]}
    assert snap_codes == {"Y001", "Y002", "Y003", "Y004"}

    messages = _mock_sink_messages(client)
    target = next(
        (m for m in messages if m.get("sub_id") == sub_id and m.get("snapshot_id") == snapshot_id),
        None,
    )
    assert target is not None, messages
    card = (target.get("payload") or {}).get("card") or {}
    assert {str(r["产品代码"]) for r in card.get("rows_preview") or []} == {
        "Y001", "Y002", "Y003", "Y004",
    }
    assert "Y005" not in json.dumps(target, ensure_ascii=False)
    assert "Y006" not in json.dumps(target, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 场景 10：IM 签名回调问数与脱敏卡片
# ---------------------------------------------------------------------------


def test_10_im_signed_callback_masked_card_and_401(client: httpx.Client) -> None:
    _provision_bundle(client, MYSQL_BUNDLE_PATH)
    try:
        payload = {
            "im_open_id": "im_mgr_a",
            "question": "查信用风险发行人的发行人名称、联系人手机号和信用敞口",
        }
        bad = _post_im_callback(client, "mock_webhook", payload, signature="bad-signature")
        assert bad.status_code == 401, bad.text

        response = _post_im_callback(client, "mock_webhook", payload)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["success"] is True, data
        assert data["bound"] is True
        assert data["platform_user_id"] == "mgr_a"
        snapshot_id = data["snapshot_id"]
        assert snapshot_id, data
        expected_link = f"{BASE_URL}/#/snapshots/{snapshot_id}"
        assert data["snapshot_url"] == expected_link
        assert expected_link in data["markdown"]
        assert expected_link in json.dumps(data["card"], ensure_ascii=False)

        rows = data["rows_preview"]
        assert len(rows) == 4, rows
        assert {str(row["发行人名称"]) for row in rows} == {
            "华信实业集团有限公司",
            "鼎盛能源股份有限公司",
            "蓝海科技集团有限公司",
            "中融建设集团有限公司",
        }
        phones = [str(row.get("联系人手机号") or "") for row in rows]
        assert all("*" in phone for phone in phones), phones
        assert "13800138001" not in response.text
        assert "13900139002" not in response.text
        assert "联系人手机号" in (data.get("masked_columns") or [])
        assert data["caliber_summary"]["effective_date"] == "2026-12-18"
        assert "数据截止日" in data["markdown"]
        _STATE["mgr_a_snapshot_id"] = snapshot_id
    finally:
        _cleanup_bundle(client, MYSQL_BUNDLE_PATH)
        try:
            client.post("/api/v1/meta/sync-ai", headers=_auth_headers(client, "admin"))
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 场景 11：IM 快照深链接隔离
# ---------------------------------------------------------------------------


def test_11_snapshot_deep_link_isolation(client: httpx.Client) -> None:
    snapshot_id = _STATE.get("mgr_a_snapshot_id")
    if not snapshot_id:
        response = _post_im_callback(
            client,
            "mock_webhook",
            {
                "im_open_id": "im_mgr_a",
                "question": "查信用风险发行人的发行人名称、联系人手机号和信用敞口",
            },
        )
        assert response.status_code == 200, response.text
        snapshot_id = response.json()["snapshot_id"]
        assert snapshot_id

    own = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_auth_headers(client, "mgr_a")
    )
    assert own.status_code == 200, own.text
    assert len(own.json()["rows"]) == 4

    other = client.get(
        f"/api/v1/snapshots/{snapshot_id}", headers=_auth_headers(client, "mgr_b")
    )
    assert other.status_code == 403, other.text


# ---------------------------------------------------------------------------
# 场景 12：网络隔离复核与 cokeai 零数据库直连
# ---------------------------------------------------------------------------


def test_12_network_isolation_and_cokeai_zero_db(client: httpx.Client) -> None:
    # cokesandbox 仅挂 sandbox_net 且 sandbox_net 为 internal
    net_proc = subprocess.run(
        ["docker", "inspect", "cokesandbox", "--format", "{{json .NetworkSettings.Networks}}"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert net_proc.returncode == 0, net_proc.stderr
    networks = json.loads(net_proc.stdout.strip())
    assert len(networks) == 1, networks
    net_name = next(iter(networks))
    assert net_name.endswith("sandbox_net"), net_name
    internal_proc = subprocess.run(
        ["docker", "network", "inspect", net_name, "--format", "{{.Internal}}"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert internal_proc.returncode == 0, internal_proc.stderr
    assert internal_proc.stdout.strip().lower() == "true"

    sandbox_script = """
import json, socket
result = {}
for host, port in [('postgres', 5432), ('mysql-risk', 3306), ('clickhouse-trade', 8123), ('redis', 6379)]:
    try:
        socket.getaddrinfo(host, port)
        result[host] = 'resolved'
    except Exception:
        result[host] = 'blocked'
try:
    conn = socket.create_connection(('1.1.1.1', 443), timeout=1)
    conn.close()
    result['external'] = 'connected'
except Exception:
    result['external'] = 'blocked'
print(json.dumps(result))
"""
    proc = _docker_exec("cokesandbox", sandbox_script)
    assert proc.returncode == 0, proc.stderr
    outcome = json.loads(proc.stdout.strip().splitlines()[-1])
    for host in ("postgres", "mysql-risk", "clickhouse-trade", "redis", "external"):
        assert outcome.get(host) == "blocked", outcome

    # cokeai 环境变量不含任何数据库/Redis 连接配置，且无法解析 DB 主机
    env_proc = _docker_exec(
        "cokeai",
        """
import json, os
keys = [k for k in os.environ if k.startswith(('POSTGRES_', 'META_DB_', 'WH_', 'REDIS_URL'))]
print(json.dumps(keys))
""",
    )
    assert env_proc.returncode == 0, env_proc.stderr
    assert json.loads(env_proc.stdout.strip().splitlines()[-1]) == []

    ai_script = """
import json, socket
result = {}
for host, port in [('postgres', 5432), ('mysql-risk', 3306), ('clickhouse-trade', 8123), ('redis', 6379)]:
    try:
        socket.getaddrinfo(host, port)
        result[host] = 'resolved'
    except Exception:
        result[host] = 'blocked'
print(json.dumps(result))
"""
    ai_proc = _docker_exec("cokeai", ai_script)
    assert ai_proc.returncode == 0, ai_proc.stderr
    ai_outcome = json.loads(ai_proc.stdout.strip().splitlines()[-1])
    for host in ("postgres", "mysql-risk", "clickhouse-trade", "redis"):
        assert ai_outcome.get(host) == "blocked", ai_outcome
