"""Phase 3B-2 Task 3 验收测试：DSL 语义等价、离线回归评测与线上 AB 指标聚合。"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.database import get_meta_conn
from app.main import app
from app.security.auth import build_auth_headers
from app.services import evaluation_service, model_routing_service


def _admin_headers() -> dict[str, str]:
    return build_auth_headers("admin")


def _expected_dsl() -> dict[str, Any]:
    return {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_prod_type",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": ["权益类"],
                },
                {
                    "pool_id": "pool_prod_name",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": ["Y001"],
                },
            ],
        },
        "order_by": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}
        ],
        "limit": 100,
    }


# ---------------------------------------------------------------------------
# 1. DSL 等价比对单测
# ---------------------------------------------------------------------------


def test_compare_dsl_equivalence_ignores_alias_and_and_filter_order() -> None:
    expected = _expected_dsl()
    predicted = copy.deepcopy(expected)
    predicted["select"] = list(reversed(predicted["select"]))
    predicted["select"][0]["alias"] = "展示用份额别名"
    predicted["select"][1]["alias"] = "展示用代码别名"
    predicted["filters"]["conditions"] = list(
        reversed(predicted["filters"]["conditions"])
    )

    result = evaluation_service.compare_dsl_equivalence(expected, predicted)
    assert result["dsl_exact_match"] is False
    assert result["dsl_semantic_equiv"] is True
    assert result["diff_summary"] == ""

    identical = evaluation_service.compare_dsl_equivalence(
        expected, copy.deepcopy(expected)
    )
    assert identical["dsl_exact_match"] is True
    assert identical["dsl_semantic_equiv"] is True
    assert identical["diff_summary"] == ""


def test_compare_dsl_equivalence_reports_missing_condition_agg_and_limit() -> None:
    expected = _expected_dsl()

    missing = copy.deepcopy(expected)
    missing["filters"]["conditions"] = missing["filters"]["conditions"][:1]
    result = evaluation_service.compare_dsl_equivalence(expected, missing)
    assert result["dsl_semantic_equiv"] is False
    assert "filters" in result["diff_summary"]
    assert "缺少条件" in result["diff_summary"]
    assert "pool_prod_name" in result["diff_summary"]

    wrong_agg = copy.deepcopy(expected)
    wrong_agg["select"][1]["agg"] = "AVG"
    result = evaluation_service.compare_dsl_equivalence(expected, wrong_agg)
    assert result["dsl_semantic_equiv"] is False
    assert "select" in result["diff_summary"]
    assert "pool_holding_share" in result["diff_summary"]
    assert "SUM" in result["diff_summary"]
    assert "AVG" in result["diff_summary"]

    wrong_limit = copy.deepcopy(expected)
    wrong_limit["limit"] = 50
    result = evaluation_service.compare_dsl_equivalence(expected, wrong_limit)
    assert result["dsl_semantic_equiv"] is False
    assert "limit" in result["diff_summary"]
    assert "100" in result["diff_summary"]
    assert "50" in result["diff_summary"]


# ---------------------------------------------------------------------------
# 2. 种子黄金集离线双版本回归评测
# ---------------------------------------------------------------------------


def test_run_evaluation_base_and_lora_seed_golden_set() -> None:
    client = TestClient(app)
    headers = _admin_headers()

    assert (
        client.post(
            "/api/v1/modelops/eval/run",
            headers=build_auth_headers("mgr_a"),
            json={"model_version": "base-27b", "split": "EVAL"},
        ).status_code
        == 403
    )

    base_resp = client.post(
        "/api/v1/modelops/eval/run",
        headers=headers,
        json={
            "run_name": "seed-eval-base",
            "model_version": "base-27b",
            "split": "EVAL",
        },
    )
    assert base_resp.status_code == 200, base_resp.text
    base_run = base_resp.json()
    assert base_run["eval_id"]
    assert base_run["model_version"] == "base-27b"
    assert base_run["prompt_mode"] == "FULL"
    assert base_run["total_cases"] >= 4
    assert base_run["total_cases"] == len(base_run["items"])
    assert base_run["avg_prompt_tokens"] > 0
    assert base_run["dsl_equiv_count"] == sum(
        1 for item in base_run["items"] if item["dsl_semantic_equiv"]
    )
    assert base_run["sql_compile_pass_count"] == sum(
        1 for item in base_run["items"] if item["sql_compile_ok"]
    )
    for item in base_run["items"]:
        assert item["eval_id"] == base_run["eval_id"]
        assert item["case_id"]
        assert item["question"]
        assert item["prompt_tokens"] > 0

    lora_resp = client.post(
        "/api/v1/modelops/eval/run",
        headers=headers,
        json={
            "run_name": "seed-eval-lora",
            "model_version": "lora-finance-v1",
            "split": "EVAL",
        },
    )
    assert lora_resp.status_code == 200, lora_resp.text
    lora_run = lora_resp.json()
    assert lora_run["eval_id"] != base_run["eval_id"]
    assert lora_run["model_version"] == "lora-finance-v1"
    assert lora_run["prompt_mode"] == "COMPACT_LORA"
    assert lora_run["total_cases"] == base_run["total_cases"]
    assert lora_run["avg_prompt_tokens"] <= base_run["avg_prompt_tokens"] * 0.6, (
        base_run["avg_prompt_tokens"],
        lora_run["avg_prompt_tokens"],
    )

    conn = get_meta_conn()
    try:
        for run in (base_run, lora_run):
            run_row = conn.execute(
                "SELECT * FROM ai_eval_run WHERE eval_id::text = %s",
                (run["eval_id"],),
            ).fetchone()
            assert run_row is not None
            assert int(run_row["total_cases"]) == run["total_cases"]
            assert run_row["model_version"] == run["model_version"]
            assert run_row["prompt_mode"] == run["prompt_mode"]
            assert float(run_row["avg_prompt_tokens"]) == pytest.approx(
                run["avg_prompt_tokens"]
            )
            item_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM ai_eval_item WHERE eval_id::text = %s",
                (run["eval_id"],),
            ).fetchone()
            assert int(item_count["cnt"]) == run["total_cases"]
    finally:
        conn.close()

    listed = client.get("/api/v1/modelops/eval/runs", headers=headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] >= 2
    ids = {item["eval_id"] for item in body["items"]}
    assert {base_run["eval_id"], lora_run["eval_id"]} <= ids

    detail = client.get(
        f"/api/v1/modelops/eval/runs/{lora_run['eval_id']}", headers=headers
    )
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["eval_id"] == lora_run["eval_id"]
    assert len(detail_body["items"]) == lora_run["total_cases"]
    assert all("diff_summary" in item for item in detail_body["items"])

    missing = client.get("/api/v1/modelops/eval/runs/not-exists-id", headers=headers)
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 3. 线上 AB 指标聚合
# ---------------------------------------------------------------------------


def _insert_audit_rows(rows: list[dict[str, Any]]) -> None:
    conn = get_meta_conn()
    try:
        for row in rows:
            conn.execute(
                "INSERT INTO query_audit_log "
                "(trace_id, user_id, question, status, duration_ms, "
                " model_version, prompt_mode, prompt_tokens, completion_tokens, "
                " user_feedback, recalled_pools, created_at) "
                "VALUES (%s, 'admin', 'ab测试问句', %s, %s, %s, %s, %s, %s, %s, "
                " %s::JSONB, now() - (%s * INTERVAL '1 day'))",
                (
                    row["trace_id"],
                    row["status"],
                    row["duration_ms"],
                    row["model_version"],
                    row["prompt_mode"],
                    row["prompt_tokens"],
                    row["completion_tokens"],
                    row.get("user_feedback"),
                    row.get("recalled_pools", '[{"pool_id":"pool_prod_code","domain_id":"dom_product"}]'),
                    row.get("days_ago", 0),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_ab_metrics_grouping_percentile_and_token_saving() -> None:
    conn = get_meta_conn()
    try:
        conn.execute("DELETE FROM query_audit_log WHERE trace_id LIKE 'ab-test-%'")
        conn.commit()
    finally:
        conn.close()

    rows: list[dict[str, Any]] = [
        # base-27b / FULL：4 条近期记录（3 成功 1 失败；2 赞 1 踩）
        {"trace_id": "ab-test-base-1", "model_version": "base-27b", "prompt_mode": "FULL", "status": "SUCCESS", "duration_ms": 100, "prompt_tokens": 1000, "completion_tokens": 100, "user_feedback": "UP"},
        {"trace_id": "ab-test-base-2", "model_version": "base-27b", "prompt_mode": "FULL", "status": "SUCCESS", "duration_ms": 200, "prompt_tokens": 1000, "completion_tokens": 100, "user_feedback": "UP"},
        {"trace_id": "ab-test-base-3", "model_version": "base-27b", "prompt_mode": "FULL", "status": "SUCCESS", "duration_ms": 300, "prompt_tokens": 1000, "completion_tokens": 100, "user_feedback": "DOWN"},
        {"trace_id": "ab-test-base-4", "model_version": "base-27b", "prompt_mode": "FULL", "status": "ERROR", "duration_ms": 400, "prompt_tokens": 1000, "completion_tokens": 0, "user_feedback": None},
        # lora-finance-v1 / COMPACT_LORA：4 条近期记录（全成功；3 赞 1 未评价）
        {"trace_id": "ab-test-lora-1", "model_version": "lora-finance-v1", "prompt_mode": "COMPACT_LORA", "status": "SUCCESS", "duration_ms": 50, "prompt_tokens": 400, "completion_tokens": 80, "user_feedback": "UP"},
        {"trace_id": "ab-test-lora-2", "model_version": "lora-finance-v1", "prompt_mode": "COMPACT_LORA", "status": "SUCCESS", "duration_ms": 100, "prompt_tokens": 400, "completion_tokens": 80, "user_feedback": "UP"},
        {"trace_id": "ab-test-lora-3", "model_version": "lora-finance-v1", "prompt_mode": "COMPACT_LORA", "status": "SUCCESS", "duration_ms": 150, "prompt_tokens": 400, "completion_tokens": 80, "user_feedback": "UP"},
        {"trace_id": "ab-test-lora-4", "model_version": "lora-finance-v1", "prompt_mode": "COMPACT_LORA", "status": "SUCCESS", "duration_ms": 200, "prompt_tokens": 400, "completion_tokens": 80, "user_feedback": None},
        # 超出 7 天窗口的旧记录应被排除
        {"trace_id": "ab-test-old", "model_version": "base-27b", "prompt_mode": "FULL", "status": "SUCCESS", "duration_ms": 9999, "prompt_tokens": 9999, "completion_tokens": 999, "user_feedback": "UP", "days_ago": 30},
    ]

    try:
        _insert_audit_rows(rows)

        direct = model_routing_service.get_ab_metrics(days=7)
        by_key = {
            (row["model_version"], row["prompt_mode"]): row
            for row in direct["rows"]
        }
        assert ("base-27b", "FULL") in by_key
        assert ("lora-finance-v1", "COMPACT_LORA") in by_key

        base = by_key[("base-27b", "FULL")]
        assert base["request_count"] == 4
        assert base["success_count"] == 3
        assert base["success_rate"] == pytest.approx(0.75)
        assert base["feedback_total"] == 3
        assert base["like_count"] == 2
        assert base["like_rate"] == pytest.approx(2 / 3, abs=1e-5)
        assert base["p50_latency_ms"] == pytest.approx(250.0)
        assert base["p95_latency_ms"] == pytest.approx(385.0)
        assert base["avg_latency_ms"] == pytest.approx(250.0)
        assert base["avg_prompt_tokens"] == pytest.approx(1000.0)
        assert base["avg_completion_tokens"] == pytest.approx(75.0)
        assert base["prompt_token_saving_rate"] == pytest.approx(0.0)

        lora = by_key[("lora-finance-v1", "COMPACT_LORA")]
        assert lora["request_count"] == 4
        assert lora["success_count"] == 4
        assert lora["success_rate"] == pytest.approx(1.0)
        assert lora["feedback_total"] == 3
        assert lora["like_count"] == 3
        assert lora["like_rate"] == pytest.approx(1.0)
        assert lora["p50_latency_ms"] == pytest.approx(125.0)
        assert lora["p95_latency_ms"] == pytest.approx(192.5)
        assert lora["avg_latency_ms"] == pytest.approx(125.0)
        assert lora["avg_prompt_tokens"] == pytest.approx(400.0)
        assert lora["avg_completion_tokens"] == pytest.approx(80.0)
        assert lora["prompt_token_saving_rate"] == pytest.approx(0.6)

        client = TestClient(app)
        api_resp = client.get(
            "/api/v1/modelops/ab-metrics",
            headers=_admin_headers(),
            params={"days": 7},
        )
        assert api_resp.status_code == 200, api_resp.text
        api_body = api_resp.json()
        assert api_body["days"] == 7
        api_by_key = {
            (row["model_version"], row["prompt_mode"]): row
            for row in api_body["rows"]
        }
        assert api_by_key[("base-27b", "FULL")]["request_count"] == 4
        assert api_by_key[("lora-finance-v1", "COMPACT_LORA")][
            "prompt_token_saving_rate"
        ] == pytest.approx(0.6)

        domain_resp = client.get(
            "/api/v1/modelops/ab-metrics",
            headers=_admin_headers(),
            params={"days": 7, "domain_id": "dom_product"},
        )
        assert domain_resp.status_code == 200
        assert len(domain_resp.json()["rows"]) == 2

        no_domain = client.get(
            "/api/v1/modelops/ab-metrics",
            headers=_admin_headers(),
            params={"days": 7, "domain_id": "dom_limit"},
        )
        assert no_domain.status_code == 200
        assert no_domain.json()["rows"] == []

        assert (
            client.get(
                "/api/v1/modelops/ab-metrics",
                headers=build_auth_headers("mgr_a"),
            ).status_code
            == 403
        )
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "DELETE FROM query_audit_log WHERE trace_id LIKE 'ab-test-%'"
            )
            conn.commit()
        finally:
            conn.close()
