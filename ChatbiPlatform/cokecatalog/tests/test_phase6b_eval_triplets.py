"""Phase 6B Task 4 验收测试：Recall@K 离线评测、最佳版本留优与 PII 脱敏三元组导出。"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from elasticsearch import Elasticsearch
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers as auth_headers
from app.services import ai_client, meta_service, rag_eval_service, rag_index_service

V_PURE_BM25 = "v_pure_p6b4"
V_HYBRID = "v_hybrid_p6b4"
INDEX_PURE = "coke_semantic_v_pure_p6b4"
INDEX_HYBRID = "coke_semantic_v_hybrid_p6b4"
EVAL_TAG = "p6b4_eval_test"
TRIPLET_TAG = "p6b4_triplet_test"

PURE_QUESTION = "抗跌"
PURE_DSL = {
    "status": "READY",
    "select": [{"pool_id": "pool_max_drawdown", "agg": "NONE"}],
    "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
    "filters": {"logic": "AND", "conditions": []},
    "order_by": [],
    "limit": 100,
}
BM25_OK_QUESTION = "产品代码和持仓份额"
BM25_OK_DSL = {
    "status": "READY",
    "select": [
        {"pool_id": "pool_prod_code", "agg": "NONE"},
        {"pool_id": "pool_holding_share", "agg": "SUM"},
    ],
    "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
    "filters": {"logic": "AND", "conditions": []},
    "order_by": [],
    "limit": 100,
}

CASE_IDS = [
    "4b400000-0000-4000-8000-000000000001",
    "4b400000-0000-4000-8000-000000000002",
    "4b400000-0000-4000-8000-000000000003",
]
AUDIT_TRACE_ID = "p6b4-audit-pii-001"

PII_PHONE = "13800138000"
PII_ID_CARD = "110105199001011234"
PII_EMAIL = "alice@example.com"
AUDIT_PHONE = "13912345678"
PII_GOLDEN_QUESTION = (
    f"手机号{PII_PHONE}、身份证{PII_ID_CARD}、邮箱{PII_EMAIL}的客户产品抗跌情况"
)
AUDIT_QUESTION = f"客户手机{AUDIT_PHONE}的持仓份额情况"
AUDIT_CORRECTED_DSL = {
    "status": "READY",
    "select": [{"pool_id": "pool_holding_share", "agg": "NONE"}],
    "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
    "filters": {"logic": "AND", "conditions": []},
    "order_by": [],
    "limit": 100,
}


def _delete_es_index(es: Elasticsearch, index_name: str) -> None:
    try:
        if bool(es.indices.exists(index=index_name)):
            es.indices.delete(index=index_name)
    except Exception:  # noqa: BLE001
        pass


def _cleanup_state(es: Elasticsearch | None = None) -> None:
    if es is not None:
        _delete_es_index(es, INDEX_PURE)
        _delete_es_index(es, INDEX_HYBRID)
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM rag_eval_item WHERE eval_id IN ("
            "SELECT eval_id FROM rag_eval_run WHERE version_id IN (%s, %s))",
            (V_PURE_BM25, V_HYBRID),
        )
        conn.execute(
            "DELETE FROM rag_eval_run WHERE version_id IN (%s, %s)",
            (V_PURE_BM25, V_HYBRID),
        )
        conn.execute(
            "DELETE FROM rag_index_version WHERE version_id IN (%s, %s)",
            (V_PURE_BM25, V_HYBRID),
        )
        conn.execute(
            "DELETE FROM ai_golden_dataset WHERE case_id::text = ANY(%s)",
            (list(CASE_IDS),),
        )
        conn.execute(
            "DELETE FROM query_audit_log WHERE trace_id = %s", (AUDIT_TRACE_ID,)
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def es_client() -> Iterator[Elasticsearch]:
    settings = get_settings()
    client = Elasticsearch(hosts=[settings.ELASTICSEARCH_URL], request_timeout=10.0)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if bool(client.ping()):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    else:
        pytest.fail(f"Elasticsearch 不可用：{settings.ELASTICSEARCH_URL}")
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(app, headers=auth_headers("admin")) as test_client:
        yield test_client


@pytest.fixture(scope="module", autouse=True)
def prepared_eval_env(
    es_client: Elasticsearch, client: TestClient
) -> Iterator[None]:
    init_all()
    _cleanup_state(es_client)
    # 重置并同步 cokeai 内存索引与关系图，确保离线评测走真实 debug-recall 链路
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))

    # 创建两个权重不同的索引版本
    resp_pure = client.post(
        "/api/v1/rag/versions/build",
        json={
            "version_id": V_PURE_BM25,
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "bm25_weight": 1.0,
            "vector_weight": 0.0,
            "rrf_k": 60,
            "notes": "Task4 纯 BM25 评测版本",
        },
    )
    assert resp_pure.status_code == 200, resp_pure.text
    assert resp_pure.json()["status"] == "READY"

    resp_hybrid = client.post(
        "/api/v1/rag/versions/build",
        json={
            "version_id": V_HYBRID,
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "bm25_weight": 0.4,
            "vector_weight": 0.6,
            "rrf_k": 60,
            "notes": "Task4 混合检索评测版本",
        },
    )
    assert resp_hybrid.status_code == 200, resp_hybrid.text
    assert resp_hybrid.json()["status"] == "READY"

    # 插入评测用黄金用例与含 PII 的导出测试用例 / 已校正审计日志
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO ai_golden_dataset "
            "(case_id, domain_id, question, previous_dsl_json, expected_dsl_json, "
            " tags, split, status, created_by) VALUES "
            "(%s, 'dom_product', %s, NULL, %s, %s, 'EVAL', 'VERIFIED', 'system'), "
            "(%s, 'dom_product', %s, NULL, %s, %s, 'EVAL', 'VERIFIED', 'system'), "
            "(%s, 'dom_product', %s, NULL, %s, %s, 'TRAIN', 'VERIFIED', 'system')",
            (
                CASE_IDS[0],
                PURE_QUESTION,
                Jsonb(PURE_DSL),
                [EVAL_TAG],
                CASE_IDS[1],
                BM25_OK_QUESTION,
                Jsonb(BM25_OK_DSL),
                [EVAL_TAG],
                CASE_IDS[2],
                PII_GOLDEN_QUESTION,
                Jsonb(PURE_DSL),
                [TRIPLET_TAG],
            ),
        )
        conn.execute(
            "INSERT INTO query_audit_log "
            "(trace_id, user_id, question, status, annotation_status, "
            " corrected_dsl_json, annotated_by, annotated_at) "
            "VALUES (%s, 'admin', %s, 'SUCCESS', 'CORRECTED', %s, 'admin', now())",
            (AUDIT_TRACE_ID, AUDIT_QUESTION, Jsonb(AUDIT_CORRECTED_DSL)),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        yield
    finally:
        _cleanup_state(es_client)


# ---------------------------------------------------------------------------
# 标准答案字段提取与指标单测
# ---------------------------------------------------------------------------


def test_extract_expected_pool_ids_covers_all_dsl_sections() -> None:
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_a", "agg": "NONE"},
            {"pool_id": "pool_b", "agg": "SUM"},
        ],
        "filters": {
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_c", "op": "EQ", "value": ["x"]},
                {
                    "logic": "OR",
                    "conditions": [{"pool_id": "pool_d", "op": "GT", "value": [1]}],
                },
            ],
        },
        "order_by": [{"pool_id": "pool_e", "agg": "SUM", "direction": "DESC"}],
        "comparisons": [
            {"type": "MOM", "pool_id": "pool_f", "agg": "SUM"},
            {"type": "YOY", "pool_id": "pool_g", "agg": "SUM"},
        ],
        "window_rank": {
            "partition_by": ["pool_h", {"pool_id": "pool_i"}],
            "order_by_pool_id": "pool_j",
            "agg": "SUM",
            "direction": "DESC",
            "top_n": 3,
        },
        "rolling": [
            {"pool_id": "pool_k", "agg": "AVG", "window_size": 5},
        ],
    }
    expected = rag_eval_service.extract_expected_pool_ids(dsl)
    assert expected == [
        "pool_a",
        "pool_b",
        "pool_c",
        "pool_d",
        "pool_e",
        "pool_f",
        "pool_g",
        "pool_h",
        "pool_i",
        "pool_j",
        "pool_k",
    ]
    # JSON 字符串输入与空 DSL 容错
    assert rag_eval_service.extract_expected_pool_ids(json.dumps(dsl)) == expected
    assert rag_eval_service.extract_expected_pool_ids({}) == []
    assert rag_eval_service.extract_expected_pool_ids("not-json") == []


def test_compute_case_metrics_standard_recall_mrr_and_ndcg() -> None:
    metrics = rag_eval_service.compute_case_metrics(
        ["pool_a", "pool_b"], ["pool_c", "pool_a", "pool_b"]
    )
    assert metrics["hit_at_5"] is True
    assert metrics["hit_at_10"] is True
    assert metrics["recall_at_5"] == pytest.approx(1.0)
    assert metrics["recall_at_10"] == pytest.approx(1.0)
    assert metrics["reciprocal_rank"] == pytest.approx(0.5)
    assert metrics["ndcg_at_10"] == pytest.approx(
        (1 / 1.5849625 + 1 / 2.0) / (1.0 + 1 / 1.5849625)
    )

    missed = rag_eval_service.compute_case_metrics(
        ["pool_a"], ["pool_b", "pool_c", "pool_d", "pool_e", "pool_f", "pool_a"]
    )
    assert missed["hit_at_5"] is False
    assert missed["hit_at_10"] is True
    assert missed["recall_at_5"] == pytest.approx(0.0)
    assert missed["recall_at_10"] == pytest.approx(1.0)
    assert missed["reciprocal_rank"] == pytest.approx(1 / 6)


# ---------------------------------------------------------------------------
# DoD 1：两个不同权重版本离线评测并准确落库
# ---------------------------------------------------------------------------


def test_01_run_offline_evaluation_for_two_weight_versions(
    client: TestClient,
) -> None:
    admin = auth_headers("admin")
    mgr = auth_headers("mgr_a")

    # 非管理员 403
    assert (
        client.post(
            "/api/v1/rag/eval/run",
            headers=mgr,
            json={"version_id": V_PURE_BM25, "dataset_tag": EVAL_TAG},
        ).status_code
        == 403
    )
    assert client.get("/api/v1/rag/eval/runs", headers=mgr).status_code == 403

    pure_resp = client.post(
        "/api/v1/rag/eval/run",
        headers=admin,
        json={
            "version_id": V_PURE_BM25,
            "dataset_tag": EVAL_TAG,
            "auto_mark_best": False,
        },
    )
    assert pure_resp.status_code == 200, pure_resp.text
    pure_run = pure_resp.json()
    assert pure_run["eval_id"]
    assert pure_run["version_id"] == V_PURE_BM25
    assert pure_run["dataset_tag"] == EVAL_TAG
    assert pure_run["total_queries"] == 2
    assert len(pure_run["items"]) == 2
    assert pure_run["triggered_by"] == "admin"
    assert pure_run["auto_mark_best_applied"] is False
    for key in ("recall_at_5", "recall_at_10", "mrr", "ndcg_at_10", "avg_latency_ms"):
        assert key in pure_run
        assert pure_run[key] >= 0

    pure_items = {item["question"]: item for item in pure_run["items"]}
    assert pure_items[PURE_QUESTION]["expected_pool_ids"] == ["pool_max_drawdown"]
    assert pure_items[PURE_QUESTION]["hit_at_5"] is False
    assert pure_items[PURE_QUESTION]["hit_at_10"] is False
    assert pure_items[PURE_QUESTION]["reciprocal_rank"] == 0.0
    assert pure_items[BM25_OK_QUESTION]["expected_pool_ids"] == [
        "pool_prod_code",
        "pool_holding_share",
    ]
    assert pure_items[BM25_OK_QUESTION]["hit_at_5"] is True
    assert (
        pure_items[BM25_OK_QUESTION]["channel_breakdown_json"]["bm25_pool_ids"][0]
        in {"pool_prod_code", "pool_holding_share"}
    )

    hybrid_resp = client.post(
        "/api/v1/rag/eval/run",
        headers=admin,
        json={
            "version_id": V_HYBRID,
            "dataset_tag": EVAL_TAG,
            "auto_mark_best": True,
        },
    )
    assert hybrid_resp.status_code == 200, hybrid_resp.text
    hybrid_run = hybrid_resp.json()
    assert hybrid_run["eval_id"] != pure_run["eval_id"]
    assert hybrid_run["version_id"] == V_HYBRID
    assert hybrid_run["total_queries"] == 2
    assert hybrid_run["auto_mark_best_applied"] is True
    hybrid_items = {item["question"]: item for item in hybrid_run["items"]}
    assert hybrid_items[PURE_QUESTION]["hit_at_5"] is True
    assert "pool_max_drawdown" in hybrid_items[PURE_QUESTION]["recalled_pool_ids"][:5]
    assert (
        hybrid_run["recall_at_5"] > pure_run["recall_at_5"]
    ), (pure_run, hybrid_run)
    assert hybrid_run["recall_at_10"] > pure_run["recall_at_10"]
    assert hybrid_run["mrr"] > pure_run["mrr"]
    assert hybrid_run["ndcg_at_10"] > pure_run["ndcg_at_10"]
    assert hybrid_run["recall_at_5"] == pytest.approx(1.0)
    assert hybrid_run["recall_at_10"] == pytest.approx(1.0)
    assert hybrid_run["mrr"] == pytest.approx(1.0)

    # 验证落库
    conn = get_meta_conn()
    try:
        for run in (pure_run, hybrid_run):
            run_row = conn.execute(
                "SELECT * FROM rag_eval_run WHERE eval_id::text = %s",
                (run["eval_id"],),
            ).fetchone()
            assert run_row is not None
            assert run_row["version_id"] == run["version_id"]
            assert run_row["dataset_tag"] == EVAL_TAG
            assert int(run_row["total_queries"]) == 2
            assert float(run_row["recall_at_5"]) == pytest.approx(run["recall_at_5"])
            assert float(run_row["recall_at_10"]) == pytest.approx(run["recall_at_10"])
            assert float(run_row["mrr"]) == pytest.approx(run["mrr"])
            assert float(run_row["ndcg_at_10"]) == pytest.approx(run["ndcg_at_10"])
            item_rows = conn.execute(
                "SELECT * FROM rag_eval_item WHERE eval_id::text = %s",
                (run["eval_id"],),
            ).fetchall()
            assert len(item_rows) == 2
            for row in item_rows:
                assert list(row["expected_pool_ids"])
                assert row["channel_breakdown_json"]
                assert row["eval_id"]
        pure_version = conn.execute(
            "SELECT * FROM rag_index_version WHERE version_id = %s", (V_PURE_BM25,)
        ).fetchone()
        hybrid_version = conn.execute(
            "SELECT * FROM rag_index_version WHERE version_id = %s", (V_HYBRID,)
        ).fetchone()
    finally:
        conn.close()

    pure_metrics = (
        pure_version["metrics_json"]
        if isinstance(pure_version["metrics_json"], dict)
        else json.loads(pure_version["metrics_json"] or "{}")
    )
    hybrid_metrics = (
        hybrid_version["metrics_json"]
        if isinstance(hybrid_version["metrics_json"], dict)
        else json.loads(hybrid_version["metrics_json"] or "{}")
    )
    assert pure_metrics["recall_at_5"] == pytest.approx(pure_run["recall_at_5"])
    assert hybrid_metrics["recall_at_5"] == pytest.approx(hybrid_run["recall_at_5"])
    assert hybrid_metrics["mrr"] == pytest.approx(hybrid_run["mrr"])
    assert pure_version["is_best"] is False
    assert hybrid_version["is_best"] is True

    # 列表 / 详情 / 404
    runs_resp = client.get(
        f"/api/v1/rag/eval/runs?version_id={V_HYBRID}&page=1&page_size=10",
        headers=admin,
    )
    assert runs_resp.status_code == 200, runs_resp.text
    runs_data = runs_resp.json()
    assert runs_data["total"] >= 1
    assert any(item["eval_id"] == hybrid_run["eval_id"] for item in runs_data["items"])

    detail_resp = client.get(
        f"/api/v1/rag/eval/runs/{hybrid_run['eval_id']}", headers=admin
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["eval_id"] == hybrid_run["eval_id"]
    assert len(detail["items"]) == 2

    assert (
        client.get("/api/v1/rag/eval/runs/00000000-0000-0000-0000-000000000000", headers=admin).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/rag/eval/run",
            headers=admin,
            json={"version_id": "no_such_version", "dataset_tag": EVAL_TAG},
        ).status_code
        == 404
    )

    # 历史较差版本即使 auto_mark_best=True 也不能抢走最佳标记
    pure_again = client.post(
        "/api/v1/rag/eval/run",
        headers=admin,
        json={
            "version_id": V_PURE_BM25,
            "dataset_tag": EVAL_TAG,
            "auto_mark_best": True,
        },
    )
    assert pure_again.status_code == 200, pure_again.text
    assert pure_again.json()["auto_mark_best_applied"] is False
    versions = {item["version_id"]: item for item in client.get("/api/v1/rag/versions").json()}
    assert versions[V_HYBRID]["is_best"] is True
    assert versions[V_PURE_BM25]["is_best"] is False


# ---------------------------------------------------------------------------
# DoD 2：三元组 JSONL 导出结构合法且无明文 PII
# ---------------------------------------------------------------------------


def test_02_export_triplets_redacted_and_pii_free(client: TestClient) -> None:
    admin = auth_headers("admin")
    mgr = auth_headers("mgr_a")

    assert (
        client.get("/api/v1/rag/export-triplets", headers=mgr).status_code == 403
    )

    response = client.get(
        f"/api/v1/rag/export-triplets?version_id={V_HYBRID}"
        f"&dataset_tag={TRIPLET_TAG}&max_cases=50",
        headers=admin,
    )
    assert response.status_code == 200, response.text
    assert "application/x-ndjson" in response.headers.get("content-type", "")
    assert ".jsonl" in response.headers.get("content-disposition", "")

    raw_text = response.text
    lines = [line for line in raw_text.splitlines() if line.strip()]
    assert len(lines) >= 2, raw_text

    phone_re = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
    id_card_re = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    for secret in (PII_PHONE, PII_ID_CARD, PII_EMAIL, AUDIT_PHONE):
        assert secret not in raw_text, f"导出内容包含明文 PII：{secret}"
    assert phone_re.search(raw_text) is None
    assert id_card_re.search(raw_text) is None
    assert email_re.search(raw_text) is None
    assert "[PHONE_REDACTED]" in raw_text
    assert "[ID_REDACTED]" in raw_text
    assert "[EMAIL_REDACTED]" in raw_text

    parsed: list[dict[str, Any]] = []
    has_non_empty_hard_negatives = False
    for line in lines:
        record = json.loads(line)
        assert isinstance(record, dict)
        assert {"query", "positive", "hard_negatives"} <= set(record.keys())
        assert isinstance(record["query"], str) and record["query"].strip()
        assert isinstance(record["positive"], str) and record["positive"].strip()
        assert isinstance(record["hard_negatives"], list)
        assert all(isinstance(item, str) and item.strip() for item in record["hard_negatives"])
        if record["hard_negatives"]:
            has_non_empty_hard_negatives = True
        parsed.append(record)
    assert has_non_empty_hard_negatives, parsed
    positive_pool_ids = {
        pool_id
        for record in parsed
        for pool_id in (record.get("positive_pool_ids") or [])
    }
    assert "pool_max_drawdown" in positive_pool_ids
    assert "pool_holding_share" in positive_pool_ids
    assert any(
        "[PHONE_REDACTED]" in record["query"] for record in parsed
    )

    # 仅导出含 PII 黄金用例的直接服务调用也逐行有效
    direct_lines = list(
        rag_eval_service.export_embedding_triplets(
            version_id=V_HYBRID,
            dataset_tag=TRIPLET_TAG,
            max_cases=50,
            admin_user="admin",
        )
    )
    assert direct_lines
    for line in direct_lines:
        record = json.loads(line)
        assert record["positive"]
        assert isinstance(record["hard_negatives"], list)
        assert PII_PHONE not in line and PII_ID_CARD not in line and PII_EMAIL not in line


def test_03_debug_recall_proxy_route(client: TestClient) -> None:
    admin = auth_headers("admin")
    mgr = auth_headers("mgr_a")
    payload = {
        "question": "哪只产品最抗跌",
        "es_index_name": INDEX_HYBRID,
        "top_k": 15,
    }
    assert (
        client.post("/api/v1/rag/debug-recall", headers=mgr, json=payload).status_code
        == 403
    )
    response = client.post("/api/v1/rag/debug-recall", headers=admin, json=payload)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["es_index_name"] == INDEX_HYBRID
    assert all(
        key in data
        for key in (
            "bm25_hits",
            "vector_hits",
            "value_hits",
            "rrf_fused",
            "reranked",
            "graph_completed",
            "final_results",
        )
    )
    assert data["final_results"]
    assert any(
        item.get("pool_id") == "pool_max_drawdown" for item in data["final_results"][:5]
    )
