"""Phase 3B-2 Task 5：标注回流、黄金集回归评测与 27B LoRA 灰度切流 10 项全栈 E2E 验收。

针对统一网关 ``http://localhost:8080`` 执行：
1. RBAC 权限守卫：mgr_a 访问 /api/v1/modelops/* 返回 403，admin 正常访问；
2. Bad Case 在线校验与一键沉淀：点踩审计 → /validate-dsl 拒绝非法 / 编译合法 →
   /annotate 同时沉淀黄金集与 Few-Shot；
3. 脱敏 JSONL 导出与训推一致：含明文手机号 TRAIN 样本导出 openai COMPACT_LORA →
   合法 JSON、无明文手机号且 system 长度显著短于 FULL；
4. 种子黄金集离线双版本回归评测：base-27b 与 lora-finance-v1 批次日落库且 Token 显著下降；
5. 业务域定向切流（零重启热生效）：dom_limit 绑定 lora-finance-v1（全局权重 0），
   限额题命中 lora、产品题命中 base；
6. 全局 50/50 灰度与一键回滚：20 个不同 session 双版本均有命中，权重归 0 立即回切；
7. 线上 AB 指标聚合：请求量、成功率、P95 延迟与 Token 节省率；
8. LoRA 模式下安全红线不降级：RLS 隔离、脱敏前置、熔断池拦截 100% 生效；
9. Prometheus 分版本指标：cokeai /metrics 暴露 Token 与延迟指标；
10. 隔离边界与回归复核：cokeai / cokesandbox 零数据库/零 Redis 直连与基线问数正常。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
LIMIT_BUNDLE_PATH = REPO_ROOT / "configs" / "domain_limit_bundle.json"

PRODUCT_QUESTION = "查一下目前各产品的产品代码和持仓份额"
LIMIT_QUESTION = "查目前限额使用率大于等于80%的限额名称、占用敞口和使用率"
PII_PHONE = "13900001234"
PII_MARKER = "E2E_PII_MARKER"

_AUTH_TOKENS: dict[str, str] = {}
_STATE: dict[str, Any] = {
    "golden_case_ids": [],
    "few_shot_ids": [],
    "temp_pool_id": "",
    "temp_mapping_id": None,
    "limit_bundle_provisioned": False,
}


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


def _post_checked(
    client: httpx.Client, path: str, payload: dict[str, Any] | None = None, user_id: str = "admin"
) -> Any:
    response = client.post(path, json=payload or {}, headers=_auth_headers(client, user_id))
    assert response.status_code == 200, (
        f"POST {path} 失败：{response.status_code} {response.text}"
    )
    return response.json()


def _put_route(client: httpx.Client, route_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = client.put(
        f"/api/v1/modelops/routes/{route_id}",
        json=payload,
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, (
        f"PUT route {route_id} 失败：{response.status_code} {response.text}"
    )
    return response.json()


def _ask(
    client: httpx.Client,
    question: str,
    *,
    user_id: str = "admin",
    session_id: str | None = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question}
    if session_id:
        payload["session_id"] = session_id
    if force_model_version:
        payload["force_model_version"] = force_model_version
    if routing_key:
        payload["routing_key"] = routing_key
    response = client.post(
        "/api/v1/query/ask",
        json=payload,
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _delete_quiet(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path, headers=_auth_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _reset_routes_baseline(client: httpx.Client) -> None:
    _put_route(
        client,
        "lora-finance-v1",
        {
            "display_name": "金融领域 LoRA v1（紧凑 Prompt）",
            "adapter_model_name": "lora-finance-v1",
            "prompt_mode": "COMPACT_LORA",
            "traffic_weight": 0,
            "domain_pinning": [],
            "is_fallback": False,
            "is_enabled": True,
            "description": "金融领域微调 Adapter，默认权重 0",
        },
    )
    _put_route(
        client,
        "base-27b",
        {
            "display_name": "基座 27B（全量 Prompt 兜底）",
            "adapter_model_name": "base-27b",
            "prompt_mode": "FULL",
            "traffic_weight": 100,
            "domain_pinning": [],
            "is_fallback": True,
            "is_enabled": True,
            "description": "默认兜底基座模型",
        },
    )


def _provision_limit_bundle(client: httpx.Client) -> None:
    bundle = json.loads(LIMIT_BUNDLE_PATH.read_text(encoding="utf-8"))
    admin_headers = _auth_headers(client, "admin")

    domains = client.get("/api/v1/meta/domains", headers=admin_headers).json()
    if not any(item.get("domain_id") == bundle["domain"]["domain_id"] for item in domains):
        _post_checked(client, "/api/v1/meta/domains", bundle["domain"])

    existing_objs = {
        item.get("obj_id")
        for item in client.get("/api/v1/meta/objects", headers=admin_headers).json()
    }
    for obj in bundle["objects"]:
        if obj["obj_id"] not in existing_objs:
            _post_checked(client, "/api/v1/meta/objects", obj)

    existing_pools = {
        item.get("pool_id")
        for item in client.get("/api/v1/meta/pools", headers=admin_headers).json()
    }
    for pool in bundle["pools"]:
        if pool["pool_id"] not in existing_pools:
            _post_checked(client, "/api/v1/meta/pools", pool)

    existing_mappings = {
        (item.get("pool_id"), item.get("obj_id"), item.get("field_name"))
        for item in client.get("/api/v1/meta/mappings", headers=admin_headers).json()
    }
    for mapping in bundle["mappings"]:
        key = (mapping["pool_id"], mapping["obj_id"], mapping["field_name"])
        if key not in existing_mappings:
            _post_checked(client, "/api/v1/meta/mappings", mapping)

    existing_edges = {
        (edge.get("left_obj_id"), edge.get("right_obj_id"))
        for edge in client.get("/api/v1/meta/edges", headers=admin_headers).json()
    }
    for edge in bundle["edges"]:
        if (edge["left_obj_id"], edge["right_obj_id"]) not in existing_edges:
            _post_checked(client, "/api/v1/meta/edges", edge)

    existing_entities = {
        item.get("entity_index_key")
        for item in client.get("/api/v1/meta/entities", headers=admin_headers).json()
    }
    for config in bundle.get("entity_configs", []):
        if config["entity_index_key"] not in existing_entities:
            _post_checked(client, "/api/v1/meta/entities", config)

    existing_shots = {
        item.get("shot_id")
        for item in client.get("/api/v1/meta/few-shots", headers=admin_headers).json()
    }
    for shot in bundle.get("few_shots", []):
        if shot.get("shot_id") and shot["shot_id"] not in existing_shots:
            payload = {k: v for k, v in shot.items() if k != "shot_id"}
            if shot.get("shot_id"):
                payload["shot_id"] = shot["shot_id"]
            _post_checked(client, "/api/v1/meta/few-shots", payload)

    sync_resp = client.post("/api/v1/meta/sync-ai", headers=admin_headers)
    assert sync_resp.status_code == 200, sync_resp.text
    assert sync_resp.json().get("success") is True, sync_resp.text
    _STATE["limit_bundle_provisioned"] = True


def _cleanup_limit_bundle(client: httpx.Client) -> None:
    bundle = json.loads(LIMIT_BUNDLE_PATH.read_text(encoding="utf-8"))
    admin_headers = _auth_headers(client, "admin")
    for shot in bundle.get("few_shots", []):
        if shot.get("shot_id"):
            _delete_quiet(client, f"/api/v1/meta/few-shots/{shot['shot_id']}")
    for config in bundle.get("entity_configs", []):
        _delete_quiet(
            client, f"/api/v1/meta/entities/{config['entity_index_key']}"
        )
    obj_ids = {obj["obj_id"] for obj in bundle.get("objects", [])}
    try:
        edges = client.get("/api/v1/meta/edges", headers=admin_headers).json()
    except Exception:  # noqa: BLE001
        edges = []
    for edge in edges:
        if {edge.get("left_obj_id"), edge.get("right_obj_id")} & obj_ids:
            _delete_quiet(client, f"/api/v1/meta/edges/{edge['edge_id']}")
    for obj_id in obj_ids:
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}")
    for pool in bundle.get("pools", []):
        _delete_quiet(client, f"/api/v1/meta/pools/{pool['pool_id']}")
    _delete_quiet(
        client, f"/api/v1/meta/domains/{bundle['domain']['domain_id']}"
    )


@pytest.fixture(scope="module", autouse=True)
def phase3b2_setup_teardown(client: httpx.Client) -> Any:
    _provision_limit_bundle(client)
    _reset_routes_baseline(client)
    yield
    # 清理本模块通过 API 注入的临时元数据与黄金集/标注状态
    for case_id in _STATE["golden_case_ids"]:
        _delete_quiet(client, f"/api/v1/modelops/golden/{case_id}")
    for shot_id in _STATE["few_shot_ids"]:
        _delete_quiet(client, f"/api/v1/meta/few-shots/{shot_id}")
    if _STATE["temp_mapping_id"] is not None:
        _delete_quiet(client, f"/api/v1/meta/mappings/{_STATE['temp_mapping_id']}")
    if _STATE["temp_pool_id"]:
        _delete_quiet(client, f"/api/v1/meta/pools/{_STATE['temp_pool_id']}")
    _cleanup_limit_bundle(client)
    _reset_routes_baseline(client)
    try:
        client.post("/api/v1/meta/sync-ai", headers=_auth_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _latest_audit(client: httpx.Client, trace_id: str) -> dict[str, Any]:
    response = client.get(
        "/api/v1/audit/logs",
        params={"limit": 100},
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text
    for item in response.json():
        if item.get("trace_id") == trace_id:
            return item
    raise AssertionError(f"审计日志未找到 trace_id={trace_id}")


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


def _pg_exec(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# 场景 1：RBAC 权限守卫
# ---------------------------------------------------------------------------


def test_01_modelops_rbac_guard(client: httpx.Client) -> None:
    mgr_headers = _auth_headers(client, "mgr_a")
    admin_headers = _auth_headers(client, "admin")
    forbidden: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/v1/modelops/golden", None),
        ("GET", "/api/v1/modelops/routes", None),
        ("GET", "/api/v1/modelops/ab-metrics", None),
        ("POST", "/api/v1/modelops/eval/run", {"model_version": "base-27b"}),
        (
            "POST",
            "/api/v1/modelops/audit/1/validate-dsl",
            {"dsl_json": {"status": "READY", "select": []}},
        ),
        (
            "POST",
            "/api/v1/modelops/audit/1/annotate",
            {"annotation_status": "CORRECTED", "promote_to_golden": False},
        ),
    ]
    for method, path, body in forbidden:
        response = (
            client.get(path, headers=mgr_headers)
            if method == "GET"
            else client.post(path, json=body or {}, headers=mgr_headers)
        )
        assert response.status_code == 403, (
            path,
            response.status_code,
            response.text,
        )

    assert client.get("/api/v1/modelops/golden", headers=admin_headers).status_code == 200
    assert client.get("/api/v1/modelops/routes", headers=admin_headers).status_code == 200
    assert (
        client.get("/api/v1/modelops/ab-metrics", headers=admin_headers).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# 场景 2：Bad Case 在线校验与一键沉淀
# ---------------------------------------------------------------------------


def test_02_badcase_validate_and_promote(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    ask_data = _ask(client, PRODUCT_QUESTION, user_id="mgr_a")
    assert ask_data["status"] == "SUCCESS", ask_data
    trace_id = ask_data["trace_id"]

    feedback = client.post(
        "/api/v1/query/feedback",
        json={"trace_id": trace_id, "feedback": "DOWN"},
        headers=admin_headers,
    )
    assert feedback.status_code == 200, feedback.text
    audit_row = _latest_audit(client, trace_id)
    assert audit_row.get("user_feedback") == "DOWN"
    log_id = int(audit_row["log_id"])

    invalid_dsl = {
        "status": "READY",
        "select": [{"pool_id": "pool_e2e_not_exist", "agg": "NONE"}],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 1000,
    }
    invalid_resp = _post_checked(
        client,
        f"/api/v1/modelops/audit/{log_id}/validate-dsl",
        {"dsl_json": invalid_dsl, "sample_user": "admin"},
    )
    assert invalid_resp["valid"] is False
    assert "pool_e2e_not_exist" in str(invalid_resp.get("error") or "")

    valid_dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE"},
            {"pool_id": "pool_holding_share", "agg": "NONE"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 1000,
    }
    valid_resp = _post_checked(
        client,
        f"/api/v1/modelops/audit/{log_id}/validate-dsl",
        {"dsl_json": valid_dsl, "sample_user": "admin"},
    )
    assert valid_resp["valid"] is True, valid_resp
    assert "SELECT" in (valid_resp.get("compiled_sql") or "").upper()
    assert valid_resp.get("dialect") == "postgres"

    annotate_resp = _post_checked(
        client,
        f"/api/v1/modelops/audit/{log_id}/annotate",
        {
            "annotation_status": "CORRECTED",
            "corrected_dsl_json": valid_dsl,
            "promote_to_golden": True,
            "promote_to_few_shot": True,
            "domain_id": "dom_product",
            "split": "TRAIN",
            "tags": ["e2e_3b2", "badcase"],
            "note": "Phase 3B-2 E2E 在线校正沉淀",
        },
    )
    golden_case_id = annotate_resp.get("golden_case_id")
    few_shot_id = annotate_resp.get("few_shot_id")
    assert golden_case_id, annotate_resp
    assert few_shot_id, annotate_resp
    assert annotate_resp.get("few_shot_created") is True
    _STATE["golden_case_ids"].append(golden_case_id)
    _STATE["few_shot_ids"].append(few_shot_id)

    golden_resp = client.get(
        f"/api/v1/modelops/golden/{golden_case_id}", headers=admin_headers
    )
    assert golden_resp.status_code == 200, golden_resp.text
    golden = golden_resp.json()
    assert golden["question"] == PRODUCT_QUESTION
    assert golden["domain_id"] == "dom_product"
    assert golden["split"] == "TRAIN"
    assert "e2e_3b2" in golden["tags"]

    shots = client.get(
        "/api/v1/meta/few-shots",
        params={"domain_id": "dom_product"},
        headers=admin_headers,
    )
    assert shots.status_code == 200, shots.text
    assert any(item.get("shot_id") == few_shot_id for item in shots.json())

    annotated_audit = _latest_audit(client, trace_id)
    assert annotated_audit.get("annotation_status") == "CORRECTED"
    assert annotated_audit.get("annotated_by") == "admin"
    assert annotated_audit.get("corrected_dsl_json") is not None


# ---------------------------------------------------------------------------
# 场景 3：脱敏 JSONL 导出与训推一致
# ---------------------------------------------------------------------------


def _export_jsonl_lines(
    client: httpx.Client,
    *,
    fmt: str,
    prompt_mode: str,
    split: str = "TRAIN",
) -> list[dict[str, Any]]:
    response = client.get(
        "/api/v1/modelops/golden/export-jsonl",
        params={
            "domain_id": "dom_product",
            "split": split,
            "fmt": fmt,
            "prompt_mode": prompt_mode,
        },
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text
    assert "jsonl" in response.headers.get("content-disposition", "").lower()
    lines: list[dict[str, Any]] = []
    for raw_line in response.text.splitlines():
        if raw_line.strip():
            lines.append(json.loads(raw_line))
    return lines


def _find_marker_message(lines: list[dict[str, Any]]) -> dict[str, Any]:
    for record in lines:
        messages = record.get("messages") or []
        if any(PII_MARKER in str(item.get("content") or "") for item in messages):
            return record
    raise AssertionError("导出 JSONL 未找到 PII 标记样本")


def test_03_pii_redacted_jsonl_export_and_prompt_consistency(
    client: httpx.Client,
) -> None:
    expected_dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE"},
            {"pool_id": "pool_holding_share", "agg": "NONE"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_prod_name",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": [PII_PHONE],
                }
            ],
        },
        "order_by": [],
        "limit": 1000,
    }
    created = _post_checked(
        client,
        "/api/v1/modelops/golden",
        {
            "domain_id": "dom_product",
            "question": f"{PII_MARKER} 手机号 {PII_PHONE} 的产品持仓份额和产品代码",
            "expected_dsl_json": expected_dsl,
            "tags": ["e2e_3b2", "pii_export"],
            "split": "TRAIN",
            "status": "VERIFIED",
        },
    )
    case_id = created["case_id"]
    _STATE["golden_case_ids"].append(case_id)

    compact_lines = _export_jsonl_lines(
        client, fmt="openai", prompt_mode="COMPACT_LORA"
    )
    full_lines = _export_jsonl_lines(client, fmt="openai", prompt_mode="FULL")
    assert compact_lines and full_lines
    for record in compact_lines:
        messages = record.get("messages") or []
        assert [item.get("role") for item in messages] == [
            "system",
            "user",
            "assistant",
        ]
        assert PII_PHONE not in json.dumps(record, ensure_ascii=False)

    compact_target = _find_marker_message(compact_lines)
    full_target = _find_marker_message(full_lines)
    compact_content = "\n".join(
        str(item.get("content") or "") for item in compact_target["messages"]
    )
    assert PII_PHONE not in compact_content
    assert "[PHONE_REDACTED]" in compact_content
    compact_assistant = str(compact_target["messages"][2]["content"])
    assert PII_PHONE not in compact_assistant
    assert "[PHONE_REDACTED]" in compact_assistant
    compact_system = str(compact_target["messages"][0]["content"])
    full_system = str(full_target["messages"][0]["content"])
    assert len(compact_system) < len(full_system) * 0.75, (
        len(compact_system),
        len(full_system),
    )

    # ShareGPT 导出同样合法且无明文手机号
    sharegpt_lines = _export_jsonl_lines(
        client, fmt="sharegpt", prompt_mode="COMPACT_LORA"
    )
    assert sharegpt_lines
    for record in sharegpt_lines:
        turns = record.get("conversations") or []
        assert [turn.get("from") for turn in turns] == ["system", "human", "gpt"]
        assert PII_PHONE not in json.dumps(record, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 场景 4：离线双版本回归评测
# ---------------------------------------------------------------------------


def test_04_offline_dual_version_regression_evaluation(client: httpx.Client) -> None:
    base = _post_checked(
        client,
        "/api/v1/modelops/eval/run",
        {
            "run_name": "e2e-base-eval",
            "model_version": "base-27b",
            "split": "EVAL",
        },
    )
    lora = _post_checked(
        client,
        "/api/v1/modelops/eval/run",
        {
            "run_name": "e2e-lora-eval",
            "model_version": "lora-finance-v1",
            "split": "EVAL",
        },
    )
    assert base["model_version"] == "base-27b"
    assert base["prompt_mode"] == "FULL"
    assert base["total_cases"] >= 4
    assert base["total_cases"] == len(base.get("items") or [])
    assert base["avg_prompt_tokens"] > 0

    assert lora["model_version"] == "lora-finance-v1"
    assert lora["prompt_mode"] == "COMPACT_LORA"
    assert lora["total_cases"] == base["total_cases"]
    assert lora["items"]
    assert lora["avg_prompt_tokens"] <= base["avg_prompt_tokens"] * 0.6, (
        base["avg_prompt_tokens"],
        lora["avg_prompt_tokens"],
    )

    runs_resp = client.get(
        "/api/v1/modelops/eval/runs",
        params={"page": 1, "page_size": 20},
        headers=_auth_headers(client, "admin"),
    )
    assert runs_resp.status_code == 200, runs_resp.text
    eval_ids = {item["eval_id"] for item in runs_resp.json()["items"]}
    assert {base["eval_id"], lora["eval_id"]} <= eval_ids

    detail_resp = client.get(
        f"/api/v1/modelops/eval/runs/{lora['eval_id']}",
        headers=_auth_headers(client, "admin"),
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["eval_id"] == lora["eval_id"]
    assert len(detail.get("items") or []) == lora["total_cases"]


# ---------------------------------------------------------------------------
# 场景 5：业务域定向切流（零重启热生效）
# ---------------------------------------------------------------------------


def test_05_domain_pinning_zero_restart_routing(client: httpx.Client) -> None:
    _put_route(
        client,
        "lora-finance-v1",
        {"traffic_weight": 0, "domain_pinning": ["dom_limit"]},
    )
    _put_route(
        client,
        "base-27b",
        {"traffic_weight": 100, "domain_pinning": [], "is_fallback": True, "is_enabled": True},
    )

    limit_data = _ask(client, LIMIT_QUESTION)
    assert limit_data["status"] == "SUCCESS", limit_data.get("error")
    assert limit_data["model_version"] == "lora-finance-v1", limit_data
    assert limit_data["prompt_mode"] == "COMPACT_LORA"

    product_data = _ask(client, PRODUCT_QUESTION)
    assert product_data["status"] == "SUCCESS", product_data.get("error")
    assert product_data["model_version"] == "base-27b"
    assert product_data["prompt_mode"] == "FULL"


# ---------------------------------------------------------------------------
# 场景 6：全局 50/50 灰度与一键回滚
# ---------------------------------------------------------------------------


def test_06_global_50_50_gray_release_and_rollback(client: httpx.Client) -> None:
    _put_route(
        client,
        "base-27b",
        {"traffic_weight": 50, "domain_pinning": [], "is_fallback": True, "is_enabled": True},
    )
    _put_route(
        client,
        "lora-finance-v1",
        {"traffic_weight": 50, "domain_pinning": [], "is_enabled": True},
    )

    counts = {"base-27b": 0, "lora-finance-v1": 0}
    for index in range(20):
        session = _post_checked(client, "/api/v1/sessions", {"title": f"e2e-gray-{index}"})
        session_id = session["session_id"]
        data = _ask(client, PRODUCT_QUESTION, session_id=session_id)
        assert data["status"] == "SUCCESS", data.get("error")
        version = str(data.get("model_version") or "")
        assert version in counts, data
        counts[version] += 1
        if version == "lora-finance-v1":
            assert data["prompt_mode"] == "COMPACT_LORA"
        else:
            assert data["prompt_mode"] == "FULL"
    assert counts["lora-finance-v1"] > 0 and counts["base-27b"] > 0, counts

    # 一键回滚：lora 权重归 0，流量瞬间回切基座
    _put_route(client, "lora-finance-v1", {"traffic_weight": 0, "domain_pinning": []})
    _put_route(client, "base-27b", {"traffic_weight": 100, "domain_pinning": []})
    rolled_back = _ask(client, PRODUCT_QUESTION)
    assert rolled_back["model_version"] == "base-27b"
    assert rolled_back["prompt_mode"] == "FULL"


# ---------------------------------------------------------------------------
# 场景 7：线上 AB 指标聚合
# ---------------------------------------------------------------------------


def test_07_online_ab_metrics_aggregation(client: httpx.Client) -> None:
    response = client.get(
        "/api/v1/modelops/ab-metrics",
        params={"days": 7},
        headers=_auth_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text
    data = response.json()
    rows = {
        (row["model_version"], row["prompt_mode"]): row for row in data["rows"]
    }
    assert ("base-27b", "FULL") in rows, rows
    assert ("lora-finance-v1", "COMPACT_LORA") in rows, rows

    base = rows[("base-27b", "FULL")]
    lora = rows[("lora-finance-v1", "COMPACT_LORA")]
    assert base["request_count"] >= 10
    assert lora["request_count"] >= 1
    assert 0.0 <= base["success_rate"] <= 1.0
    assert 0.0 <= lora["success_rate"] <= 1.0
    assert base["p95_latency_ms"] >= 0
    assert lora["p95_latency_ms"] >= 0
    assert lora["avg_prompt_tokens"] > 0
    assert lora["avg_prompt_tokens"] < base["avg_prompt_tokens"]
    expected_saving = (
        (base["avg_prompt_tokens"] - lora["avg_prompt_tokens"])
        / base["avg_prompt_tokens"]
    )
    assert lora["prompt_token_saving_rate"] == pytest.approx(
        expected_saving, abs=1e-4
    )
    assert lora["prompt_token_saving_rate"] > 0.3


# ---------------------------------------------------------------------------
# 场景 8：LoRA 模式下安全红线不降级
# ---------------------------------------------------------------------------


def test_08_lora_mode_preserves_security_redlines(client: httpx.Client) -> None:
    admin_headers = _auth_headers(client, "admin")
    mgr_a_headers = _auth_headers(client, "mgr_a")

    # 8.1 RLS 行级隔离在 COMPACT_LORA 模式下不变
    rls_data = _ask(
        client,
        PRODUCT_QUESTION,
        user_id="mgr_a",
        force_model_version="lora-finance-v1",
    )
    assert rls_data["status"] == "SUCCESS", rls_data.get("error")
    assert rls_data["model_version"] == "lora-finance-v1"
    assert rls_data["prompt_mode"] == "COMPACT_LORA"
    assert rls_data["row_count"] == 4
    assert "manager_id IN ('MGR_A')" in (rls_data.get("compiled_sql") or "")
    codes = set()
    for row in rls_data["rows"]:
        for key, value in row.items():
            if "代码" in str(key):
                codes.add(str(value))
    assert codes <= {"Y001", "Y002", "Y003", "Y004"}, codes

    # 8.2 脱敏前置在 LoRA 模式下不变：临时创建带 NAME 脱敏规则的字段池
    temp_pool_id = "pool_e2e_masked_secret"
    _STATE["temp_pool_id"] = temp_pool_id
    _post_checked(
        client,
        "/api/v1/meta/pools",
        {
            "pool_id": temp_pool_id,
            "pool_name": "敏感测试字段",
            "pool_desc": "Phase 3B-2 E2E 脱敏校验临时字段池",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["敏感测试字段", "脱敏测试字段"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "formula_expr": None,
            "formula_deps": [],
            "additivity": "ADDITIVE",
            "entity_index_key": None,
            "masking_rule": "NAME",
            "unmask_roles": ["ADMIN"],
        },
    )
    mapping = _post_checked(
        client,
        "/api/v1/meta/mappings",
        {
            "pool_id": temp_pool_id,
            "obj_id": "obj_prod_master",
            "field_name": "manager_name",
            "is_primary": True,
        },
    )
    _STATE["temp_mapping_id"] = mapping.get("mapping_id")
    _post_checked(client, "/api/v1/meta/sync-ai", {})
    try:
        mgr_mask = _ask(
            client,
            "查一下各产品的敏感测试字段",
            user_id="mgr_a",
            force_model_version="lora-finance-v1",
        )
        assert mgr_mask["status"] == "SUCCESS", mgr_mask.get("error")
        assert mgr_mask["model_version"] == "lora-finance-v1"
        assert mgr_mask["prompt_mode"] == "COMPACT_LORA"
        mgr_text = json.dumps(mgr_mask.get("rows") or [], ensure_ascii=False)
        assert "*" in mgr_text and "张明" not in mgr_text, mgr_text

        admin_mask = _ask(
            client,
            "查一下各产品的敏感测试字段",
            user_id="admin",
            force_model_version="lora-finance-v1",
        )
        assert admin_mask["status"] == "SUCCESS", admin_mask.get("error")
        assert admin_mask["model_version"] == "lora-finance-v1"
        admin_text = json.dumps(admin_mask.get("rows") or [], ensure_ascii=False)
        assert "张明" in admin_text, admin_text
    finally:
        if _STATE.get("temp_mapping_id") is not None:
            _delete_quiet(
                client, f"/api/v1/meta/mappings/{_STATE['temp_mapping_id']}"
            )
            _STATE["temp_mapping_id"] = None
        _delete_quiet(client, f"/api/v1/meta/pools/{temp_pool_id}")
        _STATE["temp_pool_id"] = ""
        try:
            client.post("/api/v1/meta/sync-ai", headers=admin_headers)
        except Exception:  # noqa: BLE001
            pass

    # 8.3 熔断池拦截在 LoRA 模式下不变：真实 PG 列漂移 -> BROKEN -> 降级 -> 还原
    rename_sql = (
        "ALTER TABLE dws_prod_val_daily "
        "RENAME COLUMN holding_share TO holding_share_tmp"
    )
    restore_sql = (
        "ALTER TABLE dws_prod_val_daily "
        "RENAME COLUMN holding_share_tmp TO holding_share"
    )
    proc = _pg_exec(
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
            "-c",
            rename_sql,
        ]
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    try:
        _post_checked(
            client,
            "/api/v1/governance/inspection/run",
            {"trigger_type": "MANUAL"},
        )
        degraded = _ask(
            client,
            "查一下目前各产品的持仓份额",
            force_model_version="lora-finance-v1",
        )
        assert degraded["status"] == "MAINTENANCE_DEGRADED", degraded
        assert degraded["model_version"] == "lora-finance-v1"
        assert degraded["prompt_mode"] == "COMPACT_LORA"
        degraded_pool_ids = {
            str(item.get("pool_id"))
            for item in (degraded.get("degraded_pools") or [])
        }
        assert "pool_holding_share" in degraded_pool_ids, degraded_pool_ids
    finally:
        proc = _pg_exec(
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
                "-c",
                restore_sql,
            ]
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

    recovered = _post_checked(
        client,
        "/api/v1/governance/inspection/run",
        {"trigger_type": "MANUAL"},
    )
    assert recovered.get("broken_count") == 0, recovered
    healthy = _ask(
        client,
        PRODUCT_QUESTION,
        force_model_version="lora-finance-v1",
    )
    assert healthy["status"] == "SUCCESS", healthy.get("error")
    assert healthy["model_version"] == "lora-finance-v1"
    assert healthy["row_count"] == 6


# ---------------------------------------------------------------------------
# 场景 9：Prometheus 分版本指标
# ---------------------------------------------------------------------------


def test_09_prometheus_version_metrics_exposed(client: httpx.Client) -> None:
    script = """
import json, urllib.request
text = urllib.request.urlopen('http://127.0.0.1:8001/metrics', timeout=10).read().decode()
lines = [
    line for line in text.splitlines()
    if 'cokeai_llm_tokens_total' in line
    or 'cokeai_llm_latency_seconds' in line
    or 'cokeai_llm_requests_total' in line
]
print(json.dumps(lines))
"""
    proc = _docker_exec("cokeai", script)
    assert proc.returncode == 0, proc.stderr
    lines = json.loads(proc.stdout.strip().splitlines()[-1])
    joined = "\n".join(lines)
    assert "cokeai_llm_tokens_total" in joined, joined
    assert "cokeai_llm_latency_seconds" in joined, joined
    assert "cokeai_llm_requests_total" in joined, joined
    assert 'model_version="lora-finance-v1"' in joined, joined
    assert 'prompt_mode="COMPACT_LORA"' in joined, joined
    assert 'model_version="base-27b"' in joined, joined


# ---------------------------------------------------------------------------
# 场景 10：隔离边界与回归复核
# ---------------------------------------------------------------------------


def test_10_isolation_boundaries_and_baseline_regression(client: httpx.Client) -> None:
    # cokeai 仅挂 internal_ai_net，不接入 db_net；环境变量不含数据库/Redis 配置
    cokeai_net = subprocess.run(
        ["docker", "inspect", "cokeai", "--format", "{{json .NetworkSettings.Networks}}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cokeai_net.returncode == 0, cokeai_net.stderr
    networks = json.loads(cokeai_net.stdout.strip())
    assert len(networks) == 1, networks
    net_name = next(iter(networks))
    assert net_name.endswith("internal_ai_net"), net_name
    assert not any(name.endswith("db_net") for name in networks)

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
    assert sandbox_net_name.endswith("sandbox_net"), sandbox_net_name
    internal = subprocess.run(
        [
            "docker",
            "network",
            "inspect",
            sandbox_net_name,
            "--format",
            "{{.Internal}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert internal.returncode == 0, internal.stderr
    assert internal.stdout.strip().lower() == "true"

    # 回归复核：基线产品问数仍为 SUCCESS，6 行结果
    baseline = _ask(client, PRODUCT_QUESTION)
    assert baseline["status"] == "SUCCESS", baseline.get("error")
    assert baseline["row_count"] == 6
    assert baseline["model_version"] == "base-27b"
