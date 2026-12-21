"""Phase 3B-1 Task 5：三方言可逆变更漂移与治理闭环 10 项全栈黑盒 E2E 验收。

针对统一网关 ``http://localhost:8080`` 执行：
1. RBAC 权限守卫：mgr_a 访问治理接口 403，admin 正常访问；
2. 五级全链路血缘：重建并获取图谱，覆盖 PG / MySQL / ClickHouse 物理表与
   PHYSICAL_TABLE -> DATA_OBJECT -> FIELD_POOL -> FORMULA_POOL -> SUBSCRIPTION 完整路径；
3. 列级影响评估：模拟变更 dws_prod_val_daily.holding_share，精准命中
   pool_holding_share / 衍生公式池 / 订阅，不误报无关指标；
4. 三方言基线全量巡检：PG / MySQL / ClickHouse 全部活跃对象 HEALTHY 且列类型准确；
5. PostgreSQL 真实列漂移 -> 熔断 -> 防风暴告警 -> AI 降级 -> 自愈闭环；
6. MySQL 8.0 真实列漂移 -> 熔断 -> 还原 -> 恢复 HEALTHY；
7. ClickHouse 24.8 真实列漂移 -> 熔断 -> 还原 -> 恢复 HEALTHY；
8. 备选映射自动故障转移：主映射对象熔断后自动切换健康备选对象正常出数；
9. 定时订阅熔断保护：依赖对象 BROKEN 时 run-now 阻断并记录治理失败日志；
10. Prometheus 治理指标与 cokeai / cokesandbox 网络隔离复核。
"""

from __future__ import annotations

import json
import os
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
MYSQL_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_mysql_risk_bundle.json"
CK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"

_AUTH_TOKENS: dict[str, str] = {}
_STATE: dict[str, Any] = {"pg_sub_id": None, "ck_sub_id": None}
_CREATED_SUBSCRIPTIONS: list[str] = []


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


# ---------------------------------------------------------------------------
# 通用辅助：SSE / Mock Sink / 巡检 / 订阅 / 配置包灌入与清理
# ---------------------------------------------------------------------------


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


def _sse_post(
    client: httpx.Client,
    path: str,
    payload: dict[str, Any],
    user_id: str = "admin",
) -> list[tuple[str, Any]]:
    response = client.post(path, json=payload, headers=_auth_headers(client, user_id))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return parse_sse(response.text)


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


def _run_inspection(
    client: httpx.Client, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/governance/inspection/run",
        json=payload or {"trigger_type": "MANUAL"},
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _inspection_item(run: dict[str, Any], object_id: str) -> dict[str, Any]:
    item = next(
        (item for item in run.get("items", []) if item.get("object_id") == object_id),
        None,
    )
    assert item is not None, f"巡检批次未包含对象 {object_id}：{run.get('run_id')}"
    return item


def _create_subscription(
    client: httpx.Client,
    *,
    sub_name: str,
    question: str,
    dsl: dict[str, Any],
) -> str:
    response = client.post(
        "/api/v1/subscriptions",
        json={
            "sub_name": sub_name,
            "question": question,
            "dsl_json": dsl,
            "cron_expr": "0 9 * * *",
            "channel_type": "mock_webhook",
            "webhook_url": "https://example.com/hook/phase3b1-e2e",
            "is_enabled": True,
        },
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text
    sub_id = str(response.json()["sub_id"])
    _CREATED_SUBSCRIPTIONS.append(sub_id)
    return sub_id


def _delete_quiet(
    client: httpx.Client, path: str, headers: dict[str, str] | None = None
) -> None:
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
    """通过网关配置 API 幂等灌入专题配置包。"""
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


# ---------------------------------------------------------------------------
# 三方言数据库真实漂移辅助（均通过容器内管理员通道执行，可逆）
# ---------------------------------------------------------------------------


def _run_cmd(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def _pg_exec(sql: str) -> str:
    proc = _run_cmd(
        [
            "docker",
            "exec",
            "chatbi-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "chatbi_warehouse",
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ]
    )
    assert proc.returncode == 0, f"PG SQL 执行失败：{proc.stderr or proc.stdout}"
    return proc.stdout.strip()


def _mysql_root_password() -> str:
    proc = _run_cmd(["docker", "exec", "chatbi-mysql-risk", "printenv", "MYSQL_ROOT_PASSWORD"])
    return proc.stdout.strip() or "root"


def _mysql_query(sql: str) -> str:
    proc = _run_cmd(
        [
            "docker",
            "exec",
            "chatbi-mysql-risk",
            "mysql",
            "-uroot",
            f"-p{_mysql_root_password()}",
            "-N",
            "-B",
            "-e",
            sql,
        ]
    )
    assert proc.returncode == 0, f"MySQL SQL 执行失败：{proc.stderr or proc.stdout}"
    return proc.stdout.strip()


def _mysql_exec(sql: str) -> None:
    _mysql_query(sql)


def _ck_query(sql: str) -> str:
    proc = _run_cmd(
        [
            "docker",
            "exec",
            "chatbi-clickhouse-trade",
            "clickhouse-client",
            "--query",
            sql,
        ]
    )
    assert proc.returncode == 0, f"ClickHouse SQL 执行失败：{proc.stderr or proc.stdout}"
    return proc.stdout.strip()


def _ck_exec(sql: str) -> None:
    _ck_query(sql)


def _ensure_columns_restored() -> None:
    """模块清理兜底：确保所有真实漂移列均已还原。"""
    try:
        _pg_exec(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'dws_prod_val_daily'
                      AND column_name = 'holding_share_tmp'
                ) THEN
                    ALTER TABLE dws_prod_val_daily RENAME COLUMN holding_share_tmp TO holding_share;
                END IF;
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'dwd_prod_info'
                      AND column_name = 'prod_name_tmp'
                ) THEN
                    ALTER TABLE dwd_prod_info RENAME COLUMN prod_name_tmp TO prod_name;
                END IF;
            END $$;
            """
        )
    except Exception:  # noqa: BLE001
        pass
    try:
        cols = _mysql_query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='risk_db' AND table_name='dws_credit_exposure_daily' "
            "AND column_name='credit_exposure_tmp'"
        )
        if "credit_exposure_tmp" in cols:
            _mysql_exec(
                "ALTER TABLE risk_db.dws_credit_exposure_daily "
                "RENAME COLUMN credit_exposure_tmp TO credit_exposure"
            )
    except Exception:  # noqa: BLE001
        pass
    try:
        cols = _ck_query(
            "SELECT name FROM system.columns WHERE database='trade_ck' "
            "AND table='dws_trade_flow_daily' AND name='inflow_amount_tmp'"
        )
        if "inflow_amount_tmp" in cols:
            _ck_exec(
                "ALTER TABLE trade_ck.dws_trade_flow_daily "
                "RENAME COLUMN inflow_amount_tmp TO inflow_amount"
            )
    except Exception:  # noqa: BLE001
        pass


def _pg_formula_dsl() -> dict[str, Any]:
    return {
        "status": "READY",
        "select": [{"pool_id": "pool_calc_nav", "agg": "NONE", "alias": "推算单位净值"}],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 100,
    }


def _ck_formula_dsl() -> dict[str, Any]:
    return {
        "status": "READY",
        "select": [{"pool_id": "pool_fee_rate", "agg": "NONE", "alias": "手续费率"}],
        "time_range": {"time_pool_id": "pool_ck_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 100,
    }


@pytest.fixture(scope="module", autouse=True)
def phase3b1_packs_and_recovery(client: Any) -> Any:
    _clear_mock_sink(client)
    _provision_bundle(client, MYSQL_BUNDLE_PATH)
    _provision_bundle(client, CK_BUNDLE_PATH)
    _STATE["pg_sub_id"] = _create_subscription(
        client,
        sub_name="Phase3B1 PG 推算净值订阅",
        question="查一下各产品的推算单位净值",
        dsl=_pg_formula_dsl(),
    )
    _STATE["ck_sub_id"] = _create_subscription(
        client,
        sub_name="Phase3B1 CK 手续费率订阅",
        question="查目前各产品的总成交金额、手续费和手续费率",
        dsl=_ck_formula_dsl(),
    )
    try:
        client.post(
            "/api/v1/governance/lineage/rebuild",
            headers=_auth_headers(client, "admin"),
        )
    except Exception:  # noqa: BLE001
        pass
    yield
    _clear_mock_sink(client)
    _ensure_columns_restored()
    try:
        _run_inspection(client, {"trigger_type": "MANUAL"})
    except Exception:  # noqa: BLE001
        pass
    admin_headers = _auth_headers(client, "admin")
    for sub_id in reversed(_CREATED_SUBSCRIPTIONS):
        _delete_quiet(client, f"/api/v1/subscriptions/{sub_id}", admin_headers)
    _CREATED_SUBSCRIPTIONS.clear()
    _cleanup_bundle(client, CK_BUNDLE_PATH)
    _cleanup_bundle(client, MYSQL_BUNDLE_PATH)
    try:
        client.post("/api/v1/meta/sync-ai", headers=admin_headers)
    except Exception:  # noqa: BLE001
        pass
    try:
        client.post(
            "/api/v1/governance/lineage/rebuild", headers=admin_headers
        )
    except Exception:  # noqa: BLE001
        pass
    _clear_mock_sink(client)


def _find_path(
    edges: list[dict[str, Any]],
    start: tuple[str, str],
    end: tuple[str, str],
    node_types: list[str] | None = None,
) -> list[tuple[str, str]] | None:
    adjacency: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for edge in edges:
        adjacency.setdefault(
            (edge["source_type"], edge["source_id"]), []
        ).append((edge["target_type"], edge["target_id"]))
    if node_types is None:
        queue: deque[list[tuple[str, str]]] = deque([[start]])
        seen = {start}
        while queue:
            path = queue.popleft()
            if path[-1] == end:
                return path
            for nxt in adjacency.get(path[-1], []):
                if nxt in seen:
                    continue
                seen.add(nxt)
                queue.append([*path, nxt])
        return None
    if start[0] != node_types[0] or end[0] != node_types[-1]:
        return None
    target = [start]
    visited: set[tuple[tuple[str, str], int]] = {(start, 0)}

    def walk(node: tuple[str, str], depth: int) -> bool:
        if depth == len(node_types) - 1:
            return node == end
        for nxt in adjacency.get(node, []):
            if nxt[0] != node_types[depth + 1]:
                continue
            if (nxt, depth + 1) in visited:
                continue
            visited.add((nxt, depth + 1))
            target.append(nxt)
            if walk(nxt, depth + 1):
                return True
            target.pop()
        return False

    return list(target) if walk(start, 0) else None


# ---------------------------------------------------------------------------
# 场景 1：RBAC 权限守卫
# ---------------------------------------------------------------------------


def test_01_governance_rbac_guard(client: httpx.Client) -> None:
    mgr_headers = _auth_headers(client, "mgr_a")
    admin_headers = _auth_headers(client, "admin")
    forbidden_requests: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/v1/governance/lineage/graph", None),
        ("POST", "/api/v1/governance/lineage/rebuild", None),
        (
            "POST",
            "/api/v1/governance/lineage/impact",
            {"node_type": "DATA_OBJECT", "node_id": "obj_prod_valuation"},
        ),
        ("GET", "/api/v1/governance/inspection/summary", None),
        ("GET", "/api/v1/governance/inspection/runs", None),
        ("GET", "/api/v1/governance/alert-channels", None),
    ]
    for method, path, body in forbidden_requests:
        response = (
            client.get(path, headers=mgr_headers)
            if method == "GET"
            else client.post(path, json=body or {}, headers=mgr_headers)
        )
        assert response.status_code == 403, (path, response.status_code, response.text)

    # admin 可正常访问治理接口
    rebuild = client.post("/api/v1/governance/lineage/rebuild", headers=admin_headers)
    assert rebuild.status_code == 200, rebuild.text
    assert rebuild.json()["success"] is True
    graph = client.get("/api/v1/governance/lineage/graph", headers=admin_headers)
    assert graph.status_code == 200, graph.text
    summary = client.get("/api/v1/governance/inspection/summary", headers=admin_headers)
    assert summary.status_code == 200, summary.text
    channels = client.get("/api/v1/governance/alert-channels", headers=admin_headers)
    assert channels.status_code == 200, channels.text


# ---------------------------------------------------------------------------
# 场景 2：五级全链路血缘校验（PG / MySQL / ClickHouse + 完整路径）
# ---------------------------------------------------------------------------


def test_02_five_level_lineage_graph_across_three_dialects(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    rebuild = client.post("/api/v1/governance/lineage/rebuild", headers=admin_headers)
    assert rebuild.status_code == 200, rebuild.text
    rebuild_data = rebuild.json()
    assert rebuild_data["success"] is True
    assert rebuild_data["edge_count"] > 0
    assert rebuild_data["node_count"] > 0

    graph_resp = client.get("/api/v1/governance/lineage/graph", headers=admin_headers)
    assert graph_resp.status_code == 200, graph_resp.text
    graph = graph_resp.json()
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or []
    assert nodes and edges

    physical_ids = {
        node["node_id"]
        for node in nodes
        if node.get("node_type") == "PHYSICAL_TABLE"
    }
    # PostgreSQL 种子物理表
    assert "ds_default_pg::dws_prod_val_daily" in physical_ids
    assert "ds_default_pg::dwd_prod_info" in physical_ids
    # MySQL 8.0 专题物理表
    assert "ds_mysql_risk::dwd_issuer_info" in physical_ids
    assert "ds_mysql_risk::dws_credit_exposure_daily" in physical_ids
    # ClickHouse 24.8 专题物理表
    assert "ds_ck_trade::dwd_trade_execution" in physical_ids
    assert "ds_ck_trade::dws_trade_flow_daily" in physical_ids

    # PG 五级完整路径：物理表 -> 数据对象 -> 基础池 -> 衍生公式池 -> 订阅
    five_level_types = [
        "PHYSICAL_TABLE",
        "DATA_OBJECT",
        "FIELD_POOL",
        "FORMULA_POOL",
        "SUBSCRIPTION",
    ]
    pg_path = _find_path(
        edges,
        ("PHYSICAL_TABLE", "ds_default_pg::dws_prod_val_daily"),
        ("SUBSCRIPTION", str(_STATE["pg_sub_id"])),
        five_level_types,
    )
    assert pg_path is not None, "缺少 PG 物理表到定时订阅的五级血缘路径"
    assert [node_type for node_type, _ in pg_path] == five_level_types

    # ClickHouse 五级完整路径：逐笔成交表 -> 手续费率公式池 -> CK 订阅
    ck_path = _find_path(
        edges,
        ("PHYSICAL_TABLE", "ds_ck_trade::dwd_trade_execution"),
        ("SUBSCRIPTION", str(_STATE["ck_sub_id"])),
        five_level_types,
    )
    assert ck_path is not None, "缺少 ClickHouse 物理表到定时订阅的五级血缘路径"
    assert [node_type for node_type, _ in ck_path] == five_level_types

    # 图谱按业务域/数据源过滤
    filtered = client.get(
        "/api/v1/governance/lineage/graph",
        params={"datasource_id": "ds_ck_trade"},
        headers=admin_headers,
    )
    assert filtered.status_code == 200, filtered.text
    filtered_data = filtered.json()
    assert filtered_data["edge_count"] > 0
    assert all(
        edge["meta_json"].get("datasource_id") == "ds_ck_trade"
        for edge in filtered_data["edges"]
    )


# ---------------------------------------------------------------------------
# 场景 3：列级影响评估精准命中
# ---------------------------------------------------------------------------


def test_03_column_level_impact_assessment(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    response = client.post(
        "/api/v1/governance/lineage/impact",
        json={
            "node_type": "PHYSICAL_TABLE",
            "node_id": "dws_prod_val_daily",
            "column_name": "holding_share",
        },
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["risk_level"] == "HIGH", data
    assert data["column_name"] == "holding_share"
    assert "obj_prod_valuation" in data["affected_object_ids"]
    assert "pool_holding_share" in data["affected_field_pool_ids"]
    assert "pool_calc_nav" in data["affected_formula_pool_ids"]
    assert str(_STATE["pg_sub_id"]) in data["affected_subscription_ids"]
    assert str(_STATE["ck_sub_id"]) not in data["affected_subscription_ids"]
    for unrelated in (
        "pool_aum",
        "pool_nav",
        "pool_prod_code",
        "pool_trade_date",
        "pool_return_1m",
        "pool_max_drawdown",
        "pool_fee_rate",
    ):
        assert unrelated not in data["affected_field_pool_ids"], unrelated
    assert any(
        note for note in data["affected_field_pools"]
        if note.get("pool_id") == "pool_holding_share"
    )


# ---------------------------------------------------------------------------
# 场景 4：三方言基线全量巡检全部 HEALTHY
# ---------------------------------------------------------------------------


def test_04_baseline_full_inspection_all_healthy(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    _clear_mock_sink(client)
    run = _run_inspection(client, {"trigger_type": "MANUAL"})
    assert run["trigger_type"] == "MANUAL"
    assert run["triggered_by"] == "admin"
    assert run["broken_count"] == 0, run
    assert run["warning_count"] == 0, run
    assert run["healthy_count"] == run["total_objects"]
    assert run["total_objects"] >= 7

    items = {item["object_id"]: item for item in run.get("items", [])}
    required_objects = {
        "obj_prod_master",
        "obj_prod_valuation",
        "obj_prod_perf",
        "obj_credit_issuer",
        "obj_credit_exposure",
        "obj_trade_execution",
        "obj_trade_flow_daily",
    }
    assert required_objects <= set(items)
    assert {item["dialect"] for item in run["items"]} >= {
        "postgres",
        "mysql",
        "clickhouse",
    }
    for item in run["items"]:
        assert item["curr_status"] == "HEALTHY", item
        assert item["error_code"] == "OK", item

    # 三方言列名与归一化类型准确提取
    pg_cols = items["obj_prod_valuation"]["schema_snapshot_json"]["columns"]
    assert pg_cols["holding_share"]["type"] == "NUMERIC"
    assert pg_cols["trade_date"]["type"] == "DATE"
    assert pg_cols["prod_code"]["type"] == "STRING"
    mysql_cols = items["obj_credit_exposure"]["schema_snapshot_json"]["columns"]
    assert mysql_cols["credit_exposure"]["type"] == "NUMERIC"
    assert mysql_cols["trade_date"]["type"] == "DATE"
    assert mysql_cols["dept_code"]["type"] == "STRING"
    ck_cols = items["obj_trade_execution"]["schema_snapshot_json"]["columns"]
    assert ck_cols["trade_amount"]["type"] == "NUMERIC"
    assert ck_cols["fee_amount"]["type"] == "NUMERIC"
    assert ck_cols["trade_date"]["type"] == "DATE"
    assert ck_cols["trader_name"]["type"] == "STRING"

    summary_resp = client.get(
        "/api/v1/governance/inspection/summary", headers=admin_headers
    )
    assert summary_resp.status_code == 200, summary_resp.text
    summary = summary_resp.json()
    assert summary["total_objects"] == run["total_objects"]
    assert summary["healthy_count"] == run["healthy_count"]
    assert summary["broken_count"] == 0
    assert set(summary.get("dialects", {})) >= {"postgres", "mysql", "clickhouse"}
    assert summary.get("last_run") is not None

    runs_resp = client.get(
        "/api/v1/governance/inspection/runs",
        params={"page": 1, "page_size": 5},
        headers=admin_headers,
    )
    assert runs_resp.status_code == 200, runs_resp.text
    runs_data = runs_resp.json()
    assert runs_data["total"] >= 1
    assert any(run_item.get("run_id") == run["run_id"] for run_item in runs_data["runs"])
    # 全部健康对象巡检不应产生 IM 告警
    assert _mock_sink_messages(client) == []


# ---------------------------------------------------------------------------
# 场景 5：PostgreSQL 真实列漂移 -> 熔断 -> 防风暴 -> 降级 -> 自愈
# ---------------------------------------------------------------------------


def test_05_pg_column_drift_circuit_breaker_degrade_and_recovery(
    client: httpx.Client,
) -> None:
    admin_headers = _auth_headers(client, "admin")
    _pg_exec(
        "ALTER TABLE dws_prod_val_daily RENAME COLUMN holding_share TO holding_share_tmp"
    )
    try:
        _clear_mock_sink(client)
        drift_run = _run_inspection(client, {"trigger_type": "MANUAL"})
        item = _inspection_item(drift_run, "obj_prod_valuation")
        assert item["prev_status"] == "HEALTHY"
        assert item["curr_status"] == "BROKEN", item
        assert item["error_code"] == "MAPPED_COLUMN_MISSING", item
        assert "holding_share" in (item.get("missing_columns") or [])
        assert drift_run["broken_count"] >= 1
        assert "pool_holding_share" in json.dumps(
            item.get("affected_pools_json") or [], ensure_ascii=False
        )

        # 首次 HEALTHY -> BROKEN 跃迁推送 1 条熔断告警
        messages = _mock_sink_messages(client)
        assert len(messages) == 1, messages
        assert "紧急熔断告警卡" in str(messages[0].get("title") or "")
        assert "obj_prod_valuation" in json.dumps(messages[0], ensure_ascii=False)

        # 重复巡检不刷屏
        repeat_run = _run_inspection(client, {"trigger_type": "MANUAL"})
        repeat_item = _inspection_item(repeat_run, "obj_prod_valuation")
        assert repeat_item["prev_status"] == "BROKEN"
        assert repeat_item["curr_status"] == "BROKEN"
        assert _mock_sink_messages(client) == messages

        # 问及熔断指标：SSE 返回 maintenance_degraded 事件随后 done
        events = _sse_post(
            client,
            "/api/v1/query/ask/stream",
            {"question": "查一下目前权益类产品的持仓份额"},
            "admin",
        )
        names = [name for name, _ in events]
        assert "maintenance_degraded" in names, events
        assert "result" not in names, events
        degraded = next(data for name, data in events if name == "maintenance_degraded")
        assert degraded["trace_id"]
        assert degraded["status"] == "MAINTENANCE_DEGRADED"
        assert degraded["message"]
        assert any(
            pool.get("pool_id") == "pool_holding_share"
            for pool in degraded.get("degraded_pools", [])
        )
        done = next(data for name, data in events if name == "done")
        assert done["trace_id"] == degraded["trace_id"]
        assert done["exec_status"] == "DEGRADED"
    finally:
        _pg_exec(
            "ALTER TABLE dws_prod_val_daily RENAME COLUMN holding_share_tmp TO holding_share"
        )

    # 还原后复检恢复 HEALTHY 并推送恢复通知
    _clear_mock_sink(client)
    recovered_run = _run_inspection(client, {"trigger_type": "MANUAL"})
    recovered_item = _inspection_item(recovered_run, "obj_prod_valuation")
    assert recovered_item["prev_status"] == "BROKEN"
    assert recovered_item["curr_status"] == "HEALTHY", recovered_item
    assert recovered_item["error_code"] == "OK"
    assert recovered_run["broken_count"] == 0
    recovery_messages = _mock_sink_messages(client)
    assert len(recovery_messages) == 1, recovery_messages
    assert "恢复自愈通知卡" in str(recovery_messages[0].get("title") or "")

    # 问数恢复正常出数
    ask_resp = client.post(
        "/api/v1/query/ask",
        json={"question": "查一下目前权益类产品的持仓份额"},
        headers=admin_headers,
    )
    assert ask_resp.status_code == 200, ask_resp.text
    ask_data = ask_resp.json()
    assert ask_data["status"] == "SUCCESS", ask_data
    assert ask_data["row_count"] >= 1


# ---------------------------------------------------------------------------
# 场景 6：MySQL 8.0 真实列漂移检测与自愈
# ---------------------------------------------------------------------------


def test_06_mysql_column_drift_and_recovery(client: httpx.Client) -> None:
    _mysql_exec(
        "ALTER TABLE risk_db.dws_credit_exposure_daily "
        "RENAME COLUMN credit_exposure TO credit_exposure_tmp"
    )
    try:
        drift_run = _run_inspection(
            client, {"object_id": "obj_credit_exposure", "trigger_type": "MANUAL"}
        )
        item = _inspection_item(drift_run, "obj_credit_exposure")
        assert item["dialect"] == "mysql"
        assert item["curr_status"] == "BROKEN", item
        assert item["error_code"] == "MAPPED_COLUMN_MISSING", item
        assert "credit_exposure" in (item.get("missing_columns") or [])
    finally:
        _mysql_exec(
            "ALTER TABLE risk_db.dws_credit_exposure_daily "
            "RENAME COLUMN credit_exposure_tmp TO credit_exposure"
        )

    recovered = _run_inspection(
        client, {"object_id": "obj_credit_exposure", "trigger_type": "MANUAL"}
    )
    recovered_item = _inspection_item(recovered, "obj_credit_exposure")
    assert recovered_item["prev_status"] == "BROKEN"
    assert recovered_item["curr_status"] == "HEALTHY", recovered_item
    assert recovered_item["error_code"] == "OK"


# ---------------------------------------------------------------------------
# 场景 7：ClickHouse 24.8 真实列漂移检测与自愈
# ---------------------------------------------------------------------------


def test_07_clickhouse_column_drift_and_recovery(client: httpx.Client) -> None:
    _ck_exec(
        "ALTER TABLE trade_ck.dws_trade_flow_daily "
        "RENAME COLUMN inflow_amount TO inflow_amount_tmp"
    )
    try:
        drift_run = _run_inspection(
            client, {"object_id": "obj_trade_flow_daily", "trigger_type": "MANUAL"}
        )
        item = _inspection_item(drift_run, "obj_trade_flow_daily")
        assert item["dialect"] == "clickhouse"
        assert item["curr_status"] == "BROKEN", item
        assert item["error_code"] == "MAPPED_COLUMN_MISSING", item
        assert "inflow_amount" in (item.get("missing_columns") or [])
    finally:
        _ck_exec(
            "ALTER TABLE trade_ck.dws_trade_flow_daily "
            "RENAME COLUMN inflow_amount_tmp TO inflow_amount"
        )

    recovered = _run_inspection(
        client, {"object_id": "obj_trade_flow_daily", "trigger_type": "MANUAL"}
    )
    recovered_item = _inspection_item(recovered, "obj_trade_flow_daily")
    assert recovered_item["prev_status"] == "BROKEN"
    assert recovered_item["curr_status"] == "HEALTHY", recovered_item
    assert recovered_item["error_code"] == "OK"


# ---------------------------------------------------------------------------
# 场景 8：备选映射自动故障转移
# ---------------------------------------------------------------------------


def test_08_router_failover_to_healthy_secondary_mapping(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    _pg_exec("ALTER TABLE dwd_prod_info RENAME COLUMN prod_name TO prod_name_tmp")
    try:
        drift_run = _run_inspection(
            client, {"object_id": "obj_prod_master", "trigger_type": "MANUAL"}
        )
        item = _inspection_item(drift_run, "obj_prod_master")
        assert item["curr_status"] == "BROKEN", item
        assert item["error_code"] == "MAPPED_COLUMN_MISSING"
        assert "prod_name" in (item.get("missing_columns") or [])

        # 主映射对象熔断后：查询 pool_prod_code 自动切换至健康备选对象
        ask_resp = client.post(
            "/api/v1/query/ask",
            json={"question": "查一下目前各产品的产品代码"},
            headers=admin_headers,
        )
        assert ask_resp.status_code == 200, ask_resp.text
        data = ask_resp.json()
        assert data["status"] == "SUCCESS", data.get("error") or data
        assert data["row_count"] == 6, data
        codes = {str(row.get("产品代码")) for row in data["rows"]}
        assert {"Y001", "Y002", "Y003", "Y004", "Y005", "Y006"} <= codes
        card = data.get("caliber_card") or {}
        notes = card.get("failover_notes") or []
        assert any(
            note.get("pool_id") == "pool_prod_code"
            and note.get("from_obj_id") == "obj_prod_master"
            and note.get("to_obj_id") in {"obj_prod_valuation", "obj_prod_perf"}
            for note in notes
        ), f"未记录 pool_prod_code 故障转移 failover_notes：{notes}"
        assert "obj_prod_master" not in (card.get("source_object_ids") or [])
        assert any(
            obj_id in {"obj_prod_valuation", "obj_prod_perf"}
            for obj_id in (card.get("source_object_ids") or [])
        )
    finally:
        _pg_exec("ALTER TABLE dwd_prod_info RENAME COLUMN prod_name_tmp TO prod_name")

    recovered = _run_inspection(
        client, {"object_id": "obj_prod_master", "trigger_type": "MANUAL"}
    )
    recovered_item = _inspection_item(recovered, "obj_prod_master")
    assert recovered_item["curr_status"] == "HEALTHY", recovered_item
    assert recovered_item["error_code"] == "OK"


# ---------------------------------------------------------------------------
# 场景 9：定时订阅熔断保护
# ---------------------------------------------------------------------------


def test_09_subscription_blocked_when_dependency_broken(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    sub_id: str | None = None
    altered = False
    try:
        sub_id = _create_subscription(
            client,
            sub_name="Phase3B1 熔断阻断订阅",
            question="查一下目前各产品的持仓份额",
            dsl={
                "status": "READY",
                "select": [
                    {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"}
                ],
                "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
                "filters": {"logic": "AND", "conditions": []},
                "order_by": [],
                "limit": 100,
            },
        )
        _pg_exec(
            "ALTER TABLE dws_prod_val_daily "
            "RENAME COLUMN holding_share TO holding_share_tmp"
        )
        altered = True
        drift_run = _run_inspection(
            client, {"object_id": "obj_prod_valuation", "trigger_type": "MANUAL"}
        )
        assert _inspection_item(drift_run, "obj_prod_valuation")["curr_status"] == "BROKEN"

        _clear_mock_sink(client)
        run_resp = client.post(
            f"/api/v1/subscriptions/{sub_id}/run-now",
            headers=admin_headers,
        )
        assert run_resp.status_code == 200, run_resp.text
        run_data = run_resp.json()
        assert run_data["success"] is False
        assert run_data["push_status"] == "FAILED"
        assert run_data["error_msg"] == "依赖指标已熔断维护"
        assert run_data["row_count"] == 0
        assert run_data["snapshot_id"] is None
        assert run_data.get("rows") in ([], None)
        assert _mock_sink_messages(client) == [], "熔断阻断时不应发送任何脏数据卡片"

        logs_resp = client.get(
            f"/api/v1/subscriptions/{sub_id}/logs",
            params={"limit": 5},
            headers=admin_headers,
        )
        assert logs_resp.status_code == 200, logs_resp.text
        logs = logs_resp.json()
        assert logs
        latest = logs[0]
        assert latest["push_status"] == "FAILED"
        assert latest["error_msg"] == "依赖指标已熔断维护"
        assert latest["row_count"] == 0
        assert latest["snapshot_id"] is None
    finally:
        if altered:
            _pg_exec(
                "ALTER TABLE dws_prod_val_daily "
                "RENAME COLUMN holding_share_tmp TO holding_share"
            )
        if sub_id:
            _delete_quiet(
                client, f"/api/v1/subscriptions/{sub_id}", admin_headers
            )
        try:
            recovery = _run_inspection(
                client, {"object_id": "obj_prod_valuation", "trigger_type": "MANUAL"}
            )
            assert _inspection_item(recovery, "obj_prod_valuation")["curr_status"] == "HEALTHY"
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 场景 10：Prometheus 治理指标与隔离复核
# ---------------------------------------------------------------------------


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def test_10_prometheus_governance_metrics_and_isolation(client: httpx.Client) -> None:
    metrics_script = """
import json, urllib.request
text = urllib.request.urlopen('http://127.0.0.1:8000/metrics', timeout=10).read().decode()
lines = [
    line for line in text.splitlines()
    if 'chatbi_object_health_status' in line
    or 'chatbi_broken_objects_count' in line
    or 'chatbi_inspection_runs_total' in line
]
print(json.dumps(lines))
"""
    proc = _docker_exec("cokecatalog", metrics_script)
    assert proc.returncode == 0, proc.stderr
    lines = json.loads(proc.stdout.strip().splitlines()[-1])
    joined = "\n".join(lines)
    assert "chatbi_broken_objects_count" in joined
    assert "chatbi_object_health_status" in joined
    assert "chatbi_inspection_runs_total" in joined
    assert 'chatbi_broken_objects_count{dialect="postgres"}' in joined
    assert 'chatbi_broken_objects_count{dialect="mysql"}' in joined
    assert 'chatbi_broken_objects_count{dialect="clickhouse"}' in joined
    object_lines = [line for line in lines if line.startswith("chatbi_object_health_status{")]
    assert object_lines, lines
    assert any("ds_id=" in line and "dialect=" in line and "object_id=" in line for line in object_lines)

    # cokesandbox 仅挂 internal sandbox_net，无法解析数据库/外网
    net_proc = _run_cmd(
        ["docker", "inspect", "cokesandbox", "--format", "{{json .NetworkSettings.Networks}}"]
    )
    assert net_proc.returncode == 0, net_proc.stderr
    networks = json.loads(net_proc.stdout.strip())
    assert len(networks) == 1, networks
    net_name = next(iter(networks))
    assert net_name.endswith("sandbox_net"), net_name
    internal_proc = _run_cmd(
        ["docker", "network", "inspect", net_name, "--format", "{{.Internal}}"]
    )
    assert internal_proc.returncode == 0, internal_proc.stderr
    assert internal_proc.stdout.strip().lower() == "true"

    blocked_script = """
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
    sandbox_proc = _docker_exec("cokesandbox", blocked_script)
    assert sandbox_proc.returncode == 0, sandbox_proc.stderr
    sandbox_outcome = json.loads(sandbox_proc.stdout.strip().splitlines()[-1])
    for host in ("postgres", "mysql-risk", "clickhouse-trade", "redis", "external"):
        assert sandbox_outcome.get(host) == "blocked", sandbox_outcome

    # cokeai 环境变量不含数据库/Redis 连接配置，且无法解析任何 DB 主机
    env_proc = _docker_exec(
        "cokeai",
        """
import json, os
keys = [
    key for key in os.environ
    if key.startswith(('POSTGRES_', 'META_DB_', 'WH_', 'REDIS_URL', 'MYSQL_', 'CLICKHOUSE_'))
]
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
