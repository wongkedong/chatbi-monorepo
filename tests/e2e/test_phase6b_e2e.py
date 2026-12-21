"""Phase 6B Task 5：混合 RAG、ES 8.x 多版本 Alias 留优与召回评测 10 项全栈黑盒 E2E。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from typing import Any, Iterator

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
FIRST_QUESTION = "查一下目前各产品的产品代码和持仓份额"
FOLLOWUP_QUESTION = "按产品类型分组查看环比变化"

PII_PHONE = "13800138000"
PII_ID_CARD = "110105199001011234"
PII_EMAIL = "e2e.pii@example.com"

_AUTH_TOKENS: dict[str, str] = {}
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


def _post_checked(
    client: httpx.Client,
    path: str,
    payload: dict[str, Any] | None = None,
    user_id: str = "admin",
) -> Any:
    response = client.post(
        path,
        json=payload or {},
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, f"POST {path} 失败：{response.status_code} {response.text}"
    return response.json()


def _get_checked(client: httpx.Client, path: str, user_id: str = "admin") -> Any:
    response = client.get(path, headers=_auth_headers(client, user_id))
    assert response.status_code == 200, f"GET {path} 失败：{response.status_code} {response.text}"
    return response.json()


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _pg_query(sql: str) -> str:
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
    return proc.stdout.strip()


def _pg_count(sql: str) -> int:
    return int(_pg_query(sql).splitlines()[-1] or "0")


def _es_alias_indices(alias: str = "coke_semantic_active") -> set[str]:
    proc = subprocess.run(
        [
            "docker",
            "exec",
            "chatbi-elasticsearch",
            "curl",
            "-sS",
            f"http://127.0.0.1:9200/{alias}/_alias",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout or "{}")
    if isinstance(data, dict) and "error" in data:
        return set()
    return set(data.keys())


def _create_golden_case(
    client: httpx.Client,
    *,
    question: str,
    expected_dsl: dict[str, Any],
    tags: list[str],
    split: str = "EVAL",
) -> str:
    created = _post_checked(
        client,
        "/api/v1/modelops/golden",
        {
            "domain_id": "dom_product",
            "question": question,
            "expected_dsl_json": expected_dsl,
            "tags": tags,
            "split": split,
            "status": "VERIFIED",
        },
        "admin",
    )
    case_id = str(created["case_id"])
    _STATE.setdefault("golden_case_ids", []).append(case_id)
    return case_id


def _weighted_dsl(select_pool_ids: list[str]) -> dict[str, Any]:
    return {
        "status": "READY",
        "select": [{"pool_id": pool_id, "agg": "NONE"} for pool_id in select_pool_ids],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 100,
    }


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    _AUTH_TOKENS.clear()
    _STATE.clear()
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        run_suffix = uuid.uuid4().hex[:6]
        _STATE["suffix"] = run_suffix
        _STATE["run_tag"] = f"phase6b_e2e_{run_suffix}"
        _STATE["pii_tag"] = f"phase6b_e2e_pii_{run_suffix}"
        existing_versions = _get_checked(http_client, "/api/v1/rag/versions", "admin")
        existing_active = next(
            (item for item in existing_versions if item.get("is_active")), None
        )
        _STATE["old_active"] = existing_active["version_id"] if existing_active else None
        # 预置 E2E 黄金用例（覆盖口语化向量召回与纯词法基线对比）
        _create_golden_case(
            http_client,
            question="抗跌",
            expected_dsl=_weighted_dsl(["pool_max_drawdown"]),
            tags=[_STATE["run_tag"]],
        )
        _create_golden_case(
            http_client,
            question="产品代码和持仓份额",
            expected_dsl=_weighted_dsl(["pool_prod_code", "pool_holding_share"]),
            tags=[_STATE["run_tag"]],
        )
        # 预置含 PII 的导出测试黄金用例
        _create_golden_case(
            http_client,
            question=f"手机号{PII_PHONE}、身份证{PII_ID_CARD}、邮箱{PII_EMAIL}的客户产品抗跌情况",
            expected_dsl=_weighted_dsl(["pool_max_drawdown"]),
            tags=[_STATE["pii_tag"]],
            split="TRAIN",
        )
        try:
            yield http_client
        finally:
            _cleanup(http_client)


def _cleanup(client: httpx.Client) -> None:
    try:
        v1 = _STATE.get("v1")
        v2 = _STATE.get("v2")
        old_active = _STATE.get("old_active")
        if old_active:
            response = client.post(
                f"/api/v1/rag/versions/{old_active}/activate",
                headers=_auth_headers(client, "admin"),
            )
            if response.status_code != 200:
                pass
        for version_id in (v1, v2):
            if not version_id:
                continue
            for _ in range(2):
                response = client.delete(
                    f"/api/v1/rag/versions/{version_id}",
                    headers=_auth_headers(client, "admin"),
                )
                if response.status_code == 200:
                    break
                if response.status_code == 400:
                    # 若仍为线上版本（无历史版本可回切），切换至另一 E2E 版本再删
                    other = v2 if version_id == v1 else v1
                    if other and other != version_id:
                        client.post(
                            f"/api/v1/rag/versions/{other}/activate",
                            headers=_auth_headers(client, "admin"),
                        )
                    continue
                break
        for case_id in _STATE.get("golden_case_ids", []):
            client.delete(
                f"/api/v1/modelops/golden/{case_id}",
                headers=_auth_headers(client, "admin"),
            )
        run_tag = _STATE.get("run_tag")
        if run_tag:
            safe_tag = str(run_tag).replace("'", "")
            _pg_query(
                "DELETE FROM rag_eval_item WHERE eval_id IN ("
                "SELECT eval_id FROM rag_eval_run "
                f"WHERE dataset_tag = '{safe_tag}'"
                "); "
                "DELETE FROM rag_eval_run "
                f"WHERE dataset_tag = '{safe_tag}';"
            )
    except Exception:  # noqa: BLE001 - 清理失败不掩盖测试结果
        pass


# ---------------------------------------------------------------------------
# 场景 1：RBAC 守卫
# ---------------------------------------------------------------------------


def test_01_rbac_guard(client: httpx.Client) -> None:
    mgr = _auth_headers(client, "mgr_a")
    admin = _auth_headers(client, "admin")

    assert client.get("/api/v1/rag/versions", headers=mgr).status_code == 403
    assert client.get("/api/v1/rag/eval/runs", headers=mgr).status_code == 403
    assert (
        client.post(
            "/api/v1/rag/versions/build",
            headers=mgr,
            json={"embedding_model": "BAAI/bge-small-zh-v1.5"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/rag/eval/run",
            headers=mgr,
            json={"version_id": "not-exist", "dataset_tag": "ALL"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/rag/debug-recall",
            headers=mgr,
            json={"question": "哪只产品最抗跌"},
        ).status_code
        == 403
    )
    assert client.get("/api/v1/rag/export-triplets", headers=mgr).status_code == 403

    versions_resp = client.get("/api/v1/rag/versions", headers=admin)
    assert versions_resp.status_code == 200, versions_resp.text
    assert isinstance(versions_resp.json(), list)
    runs_resp = client.get("/api/v1/rag/eval/runs", headers=admin)
    assert runs_resp.status_code == 200, runs_resp.text


# ---------------------------------------------------------------------------
# 场景 2：构建双版本索引（纯词法基线 v1 + 三路混合 v2）
# ---------------------------------------------------------------------------


def test_02_build_dual_version_indices(client: httpx.Client) -> None:
    suffix = _STATE["suffix"]
    v1_id = f"v1_e2e_{suffix}"
    v2_id = f"v2_e2e_{suffix}"
    v1 = _post_checked(
        client,
        "/api/v1/rag/versions/build",
        {
            "version_id": v1_id,
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "bm25_weight": 1.0,
            "vector_weight": 0.0,
            "rrf_k": 60,
            "notes": "Phase6B E2E 纯词法基线 v1",
        },
    )
    v2 = _post_checked(
        client,
        "/api/v1/rag/versions/build",
        {
            "version_id": v2_id,
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "bm25_weight": 0.4,
            "vector_weight": 0.6,
            "rrf_k": 60,
            "notes": "Phase6B E2E 三路混合 v2",
        },
    )
    assert v1["status"] == "READY", v1
    assert v2["status"] == "READY", v2
    assert v1["doc_count"] > 0
    assert v2["doc_count"] == v1["doc_count"]
    assert v1["es_index_name"] != v2["es_index_name"]
    assert v1["vector_weight"] == 0.0
    assert v2["vector_weight"] == 0.6
    _STATE["v1"] = v1_id
    _STATE["v2"] = v2_id
    _STATE["v1_index"] = v1["es_index_name"]
    _STATE["v2_index"] = v2["es_index_name"]

    listed = {item["version_id"]: item for item in _get_checked(client, "/api/v1/rag/versions")}
    assert listed[v1_id]["status"] == "READY"
    assert listed[v2_id]["status"] == "READY"


# ---------------------------------------------------------------------------
# 场景 3：离线 Recall@K 评测与报告落库
# ---------------------------------------------------------------------------


def test_03_offline_eval_for_dual_versions(client: httpx.Client) -> None:
    v1 = _STATE["v1"]
    v2 = _STATE["v2"]
    run_tag = _STATE["run_tag"]

    v1_eval = _post_checked(
        client,
        "/api/v1/rag/eval/run",
        {"version_id": v1, "dataset_tag": run_tag, "auto_mark_best": False},
    )
    v2_eval = _post_checked(
        client,
        "/api/v1/rag/eval/run",
        {"version_id": v2, "dataset_tag": run_tag, "auto_mark_best": False},
    )
    for run in (v1_eval, v2_eval):
        assert run["dataset_tag"] == run_tag
        assert run["total_queries"] == 2
        assert len(run["items"]) == 2
        assert 0.0 <= float(run["recall_at_5"]) <= 1.0
        assert 0.0 <= float(run["recall_at_10"]) <= 1.0
        assert 0.0 <= float(run["mrr"]) <= 1.0
        assert 0.0 <= float(run["ndcg_at_10"]) <= 1.0
        assert float(run["avg_latency_ms"]) >= 0.0
        assert _pg_count(
            f"SELECT COUNT(*) FROM rag_eval_run WHERE eval_id = '{run['eval_id']}'"
        ) == 1
        assert _pg_count(
            f"SELECT COUNT(*) FROM rag_eval_item WHERE eval_id = '{run['eval_id']}'"
        ) == 2
    assert float(v2_eval["recall_at_10"]) >= float(v1_eval["recall_at_10"])
    assert float(v2_eval["mrr"]) >= float(v1_eval["mrr"])
    assert float(v2_eval["recall_at_5"]) > float(v1_eval["recall_at_5"])
    assert v2_eval["auto_mark_best_applied"] is False

    runs = _get_checked(
        client, f"/api/v1/rag/eval/runs?version_id={v2}&dataset_tag={run_tag}"
    )
    assert runs["total"] >= 1
    assert any(item["eval_id"] == v2_eval["eval_id"] for item in runs["items"])
    detail = _get_checked(client, f"/api/v1/rag/eval/runs/{v2_eval['eval_id']}")
    assert detail["eval_id"] == v2_eval["eval_id"]
    assert len(detail["items"]) == 2


# ---------------------------------------------------------------------------
# 场景 4：历史最佳版本留优与原子切换线上 Alias 至 v2
# ---------------------------------------------------------------------------


def test_04_best_marking_and_atomic_alias_activation(client: httpx.Client) -> None:
    v1 = _STATE["v1"]
    v2 = _STATE["v2"]
    marked = _post_checked(
        client,
        f"/api/v1/rag/versions/{v2}/mark-best",
        {},
    )
    assert marked["is_best"] is True
    assert marked["is_active"] is False
    activated = _post_checked(
        client,
        f"/api/v1/rag/versions/{v2}/activate",
        {},
    )
    assert activated["is_active"] is True
    versions = {item["version_id"]: item for item in _get_checked(client, "/api/v1/rag/versions")}
    assert versions[v2]["is_active"] is True
    assert versions[v2]["is_best"] is True
    assert versions[v1]["is_active"] is False
    assert _es_alias_indices() == {_STATE["v2_index"]}


# ---------------------------------------------------------------------------
# 场景 5：在线秒级回滚与删除保护
# ---------------------------------------------------------------------------


def test_05_online_rollback_and_active_delete_protection(client: httpx.Client) -> None:
    v1 = _STATE["v1"]
    v2 = _STATE["v2"]
    blocked = client.delete(
        f"/api/v1/rag/versions/{v2}",
        headers=_auth_headers(client, "admin"),
    )
    assert blocked.status_code == 400, blocked.text
    assert "禁止删除" in str(blocked.json().get("detail") or "")
    assert _es_alias_indices() == {_STATE["v2_index"]}

    rollback = _post_checked(client, f"/api/v1/rag/versions/{v1}/activate", {})
    assert rollback["is_active"] is True
    assert _es_alias_indices() == {_STATE["v1_index"]}
    versions = {item["version_id"]: item for item in _get_checked(client, "/api/v1/rag/versions")}
    assert versions[v1]["is_active"] is True
    assert versions[v2]["is_active"] is False

    reactivate = _post_checked(client, f"/api/v1/rag/versions/{v2}/activate", {})
    assert reactivate["is_active"] is True
    assert _es_alias_indices() == {_STATE["v2_index"]}


# ---------------------------------------------------------------------------
# 场景 6：三路混合检索口语化命中
# ---------------------------------------------------------------------------


def test_06_hybrid_recall_for_colloquial_question(client: httpx.Client) -> None:
    data = _post_checked(
        client,
        "/api/v1/rag/debug-recall",
        {"question": "哪只产品最抗跌", "top_k": 15},
    )
    assert data["es_index_name"] == "coke_semantic_active"
    assert data["bm25_hits"] is not None
    assert data["vector_hits"], data
    assert data["value_hits"] is not None
    assert data["rrf_fused"], data
    assert data["reranked"], data
    vector_ids = [item.get("pool_id") for item in data["vector_hits"][:5]]
    assert "pool_max_drawdown" in vector_ids
    rrf_ids = [item.get("pool_id") for item in data["rrf_fused"][:5]]
    assert "pool_max_drawdown" in rrf_ids
    assert any(
        isinstance(item.get("channels"), dict) and "vector" in item["channels"]
        for item in data["rrf_fused"][:5]
    )
    final_ids = [item.get("pool_id") for item in data["final_results"][:5]]
    assert "pool_max_drawdown" in final_ids


# ---------------------------------------------------------------------------
# 场景 7：关系网图拓扑补全验证
# ---------------------------------------------------------------------------


def test_07_graph_completion_for_cross_table_question(client: httpx.Client) -> None:
    data = _post_checked(
        client,
        "/api/v1/rag/debug-recall",
        {"question": "各产品的持仓份额和最大回撤", "top_k": 15},
    )
    graph_completed = data["graph_completed"]
    assert graph_completed, data
    completed_pool_ids = [item.get("pool_id") for item in graph_completed]
    completed_fields = [item.get("field_name") for item in graph_completed]
    assert "pool_prod_code" in completed_pool_ids or "prod_code" in completed_fields
    assert "pool_trade_date" in completed_pool_ids or "trade_date" in completed_fields
    final_ids = [item.get("pool_id") for item in data["final_results"]]
    assert "pool_prod_code" in final_ids
    assert "pool_trade_date" in final_ids
    completion_by_pool = {
        item.get("pool_id"): item
        for item in graph_completed
        if item.get("pool_id")
    }
    if "pool_prod_code" in completion_by_pool:
        assert completion_by_pool["pool_prod_code"].get("completion_type") == "JOIN_KEY"
    if "pool_trade_date" in completion_by_pool:
        assert completion_by_pool["pool_trade_date"].get("completion_type") == "TIME_WATERMARK"
    for item in graph_completed:
        if item.get("already_recalled") is False and item.get("pool_id"):
            final_by_id = {row.get("pool_id"): row for row in data["final_results"]}
            assert final_by_id[item["pool_id"]].get("graph_completed") is True


# ---------------------------------------------------------------------------
# 场景 8：脱敏三元组导出验证
# ---------------------------------------------------------------------------


def test_08_redacted_triplets_export(client: httpx.Client) -> None:
    v2 = _STATE["v2"]
    pii_tag = _STATE["pii_tag"]
    response = client.get(
        "/api/v1/rag/export-triplets",
        params={"version_id": v2, "dataset_tag": pii_tag, "max_cases": 20},
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text
    raw_text = response.text
    lines = [line for line in raw_text.splitlines() if line.strip()]
    assert lines, raw_text
    phone_re = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
    id_card_re = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    for secret in (PII_PHONE, PII_ID_CARD, PII_EMAIL):
        assert secret not in raw_text, secret
    assert phone_re.search(raw_text) is None
    assert id_card_re.search(raw_text) is None
    assert email_re.search(raw_text) is None
    for line in lines:
        record = json.loads(line)
        assert {"query", "positive", "hard_negatives"} <= set(record.keys())
        assert isinstance(record["query"], str) and record["query"].strip()
        assert isinstance(record["positive"], str) and record["positive"].strip()
        assert isinstance(record["hard_negatives"], list)
        assert all(isinstance(item, str) for item in record["hard_negatives"])
    assert any("pool_max_drawdown" == (rec.get("positive_pool_ids") or [""])[0] for rec in (json.loads(line) for line in lines))


# ---------------------------------------------------------------------------
# 场景 9：端到端问数闭环（v2 混合 RAG 激活 + 多轮追问）
# ---------------------------------------------------------------------------


def test_09_end_to_end_ask_and_multiturn(client: httpx.Client) -> None:
    assert _es_alias_indices() == {_STATE["v2_index"]}
    first = _post_checked(
        client,
        "/api/v1/query/ask",
        {"question": FIRST_QUESTION},
    )
    assert first["status"] == "SUCCESS", first.get("error")
    assert first["row_count"] == 6, first
    session_id = str(first.get("session_id") or "")
    assert session_id
    columns = [str(item) for item in (first.get("columns") or [])]
    assert any("产品代码" in item for item in columns)
    assert any("持仓份额" in item for item in columns)

    followup = _post_checked(
        client,
        "/api/v1/query/ask",
        {"question": FOLLOWUP_QUESTION, "session_id": session_id},
    )
    assert followup["status"] == "SUCCESS", followup.get("error")
    assert followup["row_count"] > 0, followup
    assert followup.get("intent_type") == "MODIFY_PREVIOUS"
    assert (followup.get("dsl") or {}).get("status") == "READY"


# ---------------------------------------------------------------------------
# 场景 10：隔离边界与前序回归复核
# ---------------------------------------------------------------------------


def test_10_isolation_boundaries_and_regression(client: httpx.Client) -> None:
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

    # 前序回归复核：v2 混合 RAG 激活状态下基线问数仍准确出数
    baseline = _post_checked(
        client,
        "/api/v1/query/ask",
        {"question": FIRST_QUESTION},
    )
    assert baseline["status"] == "SUCCESS", baseline.get("error")
    assert baseline["row_count"] == 6
    # 管理接口仍受 ADMIN 角色门禁保护
    assert (
        client.get(
            "/api/v1/rag/versions",
            headers=_auth_headers(client, "mgr_a"),
        ).status_code
        == 403
    )
