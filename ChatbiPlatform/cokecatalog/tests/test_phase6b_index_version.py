"""Phase 6B Task 1 验收测试：ES 8.x 多版本向量索引与 Alias 留优底座。

验收覆盖：
1. 连续构建 v1 / v2 两个独立 dense_vector 物理索引，文档数与活跃健康语义字段一致；
2. 激活 v1 后原子切换至 v2，Alias 严格仅指向 v2，v1 完好保留并可一键切回；
3. 禁止删除当前 is_active 版本（400），非管理员调用全部接口返回 403；
4. 最佳版本留存标记与历史废弃版本删除同步清理 ES 物理索引。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from elasticsearch import Elasticsearch
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.db.init_seed import PHASE6B_MIGRATION_SQL, init_all
from app.main import app
from app.security.auth import build_auth_headers as auth_headers
from app.services import meta_service, rag_index_service

V1 = "v1_p6bt1"
V2 = "v2_p6bt1"
INDEX_V1 = "coke_semantic_v1_p6bt1"
INDEX_V2 = "coke_semantic_v2_p6bt1"
ALIAS = "coke_semantic_active"


def _delete_es_index(es: Elasticsearch, index_name: str) -> None:
    try:
        if bool(es.indices.exists(index=index_name)):
            es.indices.delete(index=index_name)
    except Exception:  # noqa: BLE001 - 测试清理容错
        pass


def _reset_test_state(es: Elasticsearch | None = None) -> None:
    """清理本模块固定版本对应的 DB 记录与 ES 物理索引，保证测试可重复执行。"""
    if es is not None:
        _delete_es_index(es, INDEX_V1)
        _delete_es_index(es, INDEX_V2)
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM rag_index_version WHERE version_id IN (%s, %s)", (V1, V2)
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def es_client() -> Iterator[Elasticsearch]:
    settings = get_settings()
    client = Elasticsearch(hosts=[settings.ELASTICSEARCH_URL], request_timeout=10.0)
    try:
        if not bool(client.ping()):
            pytest.fail(f"Elasticsearch 不可用：{settings.ELASTICSEARCH_URL}")
        yield client
    finally:
        client.close()


@pytest.fixture(scope="module", autouse=True)
def prepared_rag_env(es_client: Elasticsearch) -> Iterator[None]:
    init_all()
    _reset_test_state(es_client)
    yield
    _reset_test_state(es_client)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(app, headers=auth_headers("admin")) as test_client:
        yield test_client


def _alias_targets(es: Elasticsearch) -> set[str]:
    try:
        response = es.indices.get_alias(name=ALIAS)
    except Exception:  # noqa: BLE001
        return set()
    return set(response.keys())


def _mapping_props(es: Elasticsearch, index_name: str) -> dict[str, Any]:
    response = es.indices.get_mapping(index=index_name)
    return response[index_name]["mappings"]["properties"]


# ---------------------------------------------------------------------------
# 0. 迁移与模型表结构
# ---------------------------------------------------------------------------


def test_phase6b_migration_tables_and_idempotency() -> None:
    conn = get_meta_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert {"rag_index_version", "rag_eval_run", "rag_eval_item"} <= tables

        columns = {
            (row["table_name"], row["column_name"])
            for row in conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name IN "
                "('rag_index_version', 'rag_eval_run', 'rag_eval_item')"
            ).fetchall()
        }
        expected_columns = {
            ("rag_index_version", "version_id"),
            ("rag_index_version", "es_index_name"),
            ("rag_index_version", "embedding_model"),
            ("rag_index_version", "embedding_dim"),
            ("rag_index_version", "bm25_weight"),
            ("rag_index_version", "vector_weight"),
            ("rag_index_version", "rrf_k"),
            ("rag_index_version", "doc_count"),
            ("rag_index_version", "status"),
            ("rag_index_version", "is_active"),
            ("rag_index_version", "is_best"),
            ("rag_index_version", "metrics_json"),
            ("rag_index_version", "notes"),
            ("rag_index_version", "created_by"),
            ("rag_index_version", "created_at"),
            ("rag_eval_run", "eval_id"),
            ("rag_eval_run", "version_id"),
            ("rag_eval_run", "dataset_tag"),
            ("rag_eval_run", "total_queries"),
            ("rag_eval_run", "recall_at_5"),
            ("rag_eval_run", "recall_at_10"),
            ("rag_eval_run", "mrr"),
            ("rag_eval_run", "ndcg_at_10"),
            ("rag_eval_run", "avg_latency_ms"),
            ("rag_eval_run", "triggered_by"),
            ("rag_eval_run", "created_at"),
            ("rag_eval_item", "item_id"),
            ("rag_eval_item", "eval_id"),
            ("rag_eval_item", "case_id"),
            ("rag_eval_item", "question"),
            ("rag_eval_item", "expected_pool_ids"),
            ("rag_eval_item", "recalled_pool_ids"),
            ("rag_eval_item", "hit_at_5"),
            ("rag_eval_item", "hit_at_10"),
            ("rag_eval_item", "reciprocal_rank"),
            ("rag_eval_item", "channel_breakdown_json"),
        }
        assert expected_columns <= columns, expected_columns - columns

        # 重复执行迁移脚本仍保持幂等
        conn.execute(PHASE6B_MIGRATION_SQL.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DoD 1：连续构建 v1 / v2 两个独立 dense_vector 物理索引
# ---------------------------------------------------------------------------


def test_01_build_two_versions_with_independent_dense_vector_indices(
    client: TestClient, es_client: Elasticsearch
) -> None:
    snapshot = meta_service.get_full_snapshot()
    expected_ids = {str(pool["pool_id"]) for pool in snapshot["pools"]}
    cards = rag_index_service.build_semantic_cards()
    assert len(cards) == len(expected_ids)
    assert {card["pool_id"] for card in cards} == expected_ids

    cards_by_id = {card["pool_id"]: card for card in cards}
    prod_type_card = cards_by_id["pool_prod_type"]
    assert prod_type_card["pool_name"] == "产品类型"
    assert prod_type_card["domain_id"] == "dom_product"
    assert "product" not in prod_type_card["card_text"].lower()  # 不泄漏无关英文域编码
    assert "产品域" in prod_type_card["card_text"]
    assert "产品主数据" in prod_type_card["card_text"]
    assert "权益类" in prod_type_card["card_text"]
    assert "同义词" in prod_type_card["card_text"]
    assert "字段角色" in prod_type_card["card_text"]
    assert prod_type_card["object_ids"] == ["obj_prod_master"]
    assert prod_type_card["field_role"] == "维度"

    build_payload_v1 = {
        "version_id": V1,
        "embedding_model": "BAAI/bge-small-zh-v1.5",
        "bm25_weight": 0.4,
        "vector_weight": 0.6,
        "rrf_k": 60,
        "notes": "Task1 v1 基线索引",
    }
    resp_v1 = client.post("/api/v1/rag/versions/build", json=build_payload_v1)
    assert resp_v1.status_code == 200, resp_v1.text
    v1_data = resp_v1.json()
    assert v1_data["version_id"] == V1
    assert v1_data["es_index_name"] == INDEX_V1
    assert v1_data["status"] == "READY"
    assert v1_data["doc_count"] == len(cards)
    assert v1_data["embedding_dim"] == 512
    assert v1_data["bm25_weight"] == pytest.approx(0.4)
    assert v1_data["vector_weight"] == pytest.approx(0.6)
    assert v1_data["is_active"] is False
    assert v1_data["created_by"] == "admin"

    resp_v2 = client.post(
        "/api/v1/rag/versions/build",
        json={
            "version_id": V2,
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "bm25_weight": 0.3,
            "vector_weight": 0.7,
            "notes": "Task1 v2 混合权重索引",
        },
    )
    assert resp_v2.status_code == 200, resp_v2.text
    v2_data = resp_v2.json()
    assert v2_data["version_id"] == V2
    assert v2_data["es_index_name"] == INDEX_V2
    assert v2_data["status"] == "READY"
    assert v2_data["doc_count"] == len(cards)
    assert v2_data["is_active"] is False

    assert INDEX_V1 != INDEX_V2
    for index_name in (INDEX_V1, INDEX_V2):
        assert bool(es_client.indices.exists(index=index_name)) is True
        props = _mapping_props(es_client, index_name)
        assert props["pool_id"]["type"] == "keyword"
        assert props["domain_id"]["type"] == "keyword"
        assert props["object_ids"]["type"] == "keyword"
        assert props["pool_name"]["type"] == "text"
        assert props["synonyms"]["type"] == "text"
        assert props["card_text"]["type"] == "text"
        embedding = props["embedding"]
        assert embedding["type"] == "dense_vector"
        assert embedding["dims"] == 512
        assert embedding["index"] is True
        assert embedding["similarity"] == "cosine"

        count_resp = es_client.count(index=index_name)
        assert int(count_resp["count"]) == len(expected_ids)

        doc = es_client.get(index=index_name, id="pool_prod_type")["_source"]
        assert doc["pool_id"] == "pool_prod_type"
        assert doc["pool_name"] == "产品类型"
        assert "权益类" in doc["card_text"]
        assert doc["object_ids"] == ["obj_prod_master"]
        assert len(doc["embedding"]) == 512
        norm = sum(float(value) ** 2 for value in doc["embedding"]) ** 0.5
        assert abs(norm - 1.0) < 1e-3

    listed = client.get("/api/v1/rag/versions")
    assert listed.status_code == 200, listed.text
    listed_versions = {item["version_id"]: item for item in listed.json()}
    assert {V1, V2} <= set(listed_versions)
    assert listed_versions[V1]["status"] == "READY"
    assert listed_versions[V2]["status"] == "READY"


# ---------------------------------------------------------------------------
# DoD 2：v1 激活后原子切换至 v2，Alias 仅指向 v2 且 v1 可秒级回滚
# ---------------------------------------------------------------------------


def test_02_alias_atomic_switch_and_rollback(
    client: TestClient, es_client: Elasticsearch
) -> None:
    expected_count = int(es_client.count(index=INDEX_V1)["count"])

    act_v1 = client.post(f"/api/v1/rag/versions/{V1}/activate")
    assert act_v1.status_code == 200, act_v1.text
    assert act_v1.json()["is_active"] is True
    assert _alias_targets(es_client) == {INDEX_V1}

    # 原子切换至 v2：同一 _aliases 请求内移除旧索引并挂载新索引
    act_v2 = client.post(f"/api/v1/rag/versions/{V2}/activate")
    assert act_v2.status_code == 200, act_v2.text
    assert act_v2.json()["is_active"] is True
    assert _alias_targets(es_client) == {INDEX_V2}

    versions = {item["version_id"]: item for item in client.get("/api/v1/rag/versions").json()}
    assert versions[V1]["is_active"] is False
    assert versions[V2]["is_active"] is True

    # 旧索引 v1 仍完好保留，文档数与内容不变
    assert bool(es_client.indices.exists(index=INDEX_V1)) is True
    assert int(es_client.count(index=INDEX_V1)["count"]) == expected_count
    old_doc = es_client.get(index=INDEX_V1, id="pool_max_drawdown")["_source"]
    assert old_doc["pool_name"] == "最大回撤"
    assert len(old_doc["embedding"]) == 512

    # 一键切回 v1：Alias 严格仅指向 v1
    rollback = client.post(f"/api/v1/rag/versions/{V1}/activate")
    assert rollback.status_code == 200, rollback.text
    assert rollback.json()["is_active"] is True
    assert _alias_targets(es_client) == {INDEX_V1}
    versions = {item["version_id"]: item for item in client.get("/api/v1/rag/versions").json()}
    assert versions[V1]["is_active"] is True
    assert versions[V2]["is_active"] is False

    # 再切回 v2，供后续活跃版本删除拦截 / RBAC 测试使用
    reactivate_v2 = client.post(f"/api/v1/rag/versions/{V2}/activate")
    assert reactivate_v2.status_code == 200, reactivate_v2.text
    assert _alias_targets(es_client) == {INDEX_V2}


# ---------------------------------------------------------------------------
# 最佳版本留存与历史废弃版本安全删除
# ---------------------------------------------------------------------------


def test_03_mark_best_and_delete_historical_version(
    client: TestClient, es_client: Elasticsearch
) -> None:
    best_v1 = client.post(f"/api/v1/rag/versions/{V1}/mark-best")
    assert best_v1.status_code == 200, best_v1.text
    assert best_v1.json()["is_best"] is True

    best_v2 = client.post(f"/api/v1/rag/versions/{V2}/mark-best")
    assert best_v2.status_code == 200, best_v2.text
    assert best_v2.json()["is_best"] is True
    versions = {item["version_id"]: item for item in client.get("/api/v1/rag/versions").json()}
    assert versions[V1]["is_best"] is False
    assert versions[V2]["is_best"] is True

    # v1 非活跃版本允许删除，且同步清理 ES 物理索引
    deleted = client.delete(f"/api/v1/rag/versions/{V1}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["success"] is True
    assert bool(es_client.indices.exists(index=INDEX_V1)) is False
    assert V1 not in {
        item["version_id"] for item in client.get("/api/v1/rag/versions").json()
    }
    # v2 线上索引与 Alias 保持完好
    assert bool(es_client.indices.exists(index=INDEX_V2)) is True
    assert _alias_targets(es_client) == {INDEX_V2}


# ---------------------------------------------------------------------------
# DoD 3：删除当前活跃版本 400 拦截 + 非管理员 403
# ---------------------------------------------------------------------------


def test_04_active_version_delete_blocked_and_rbac_enforced(
    client: TestClient, es_client: Elasticsearch
) -> None:
    blocked = client.delete(f"/api/v1/rag/versions/{V2}")
    assert blocked.status_code == 400, blocked.text
    assert "禁止删除" in blocked.json()["detail"]
    assert "is_active" in blocked.json()["detail"]

    # 拦截后线上版本、物理索引与 Alias 均保持不变
    assert bool(es_client.indices.exists(index=INDEX_V2)) is True
    assert _alias_targets(es_client) == {INDEX_V2}
    active_versions = {
        item["version_id"]: item for item in client.get("/api/v1/rag/versions").json()
    }
    assert active_versions[V2]["is_active"] is True
    assert active_versions[V2]["status"] == "READY"

    non_admin = auth_headers("mgr_a")
    forbidden_calls: list[tuple[str, str, dict[str, Any] | None]] = [
        ("get", "/api/v1/rag/versions", None),
        (
            "post",
            "/api/v1/rag/versions/build",
            {"version_id": "p6b_forbidden_build", "embedding_model": "BAAI/bge-small-zh-v1.5"},
        ),
        ("post", f"/api/v1/rag/versions/{V2}/activate", None),
        ("post", f"/api/v1/rag/versions/{V2}/mark-best", None),
        ("delete", f"/api/v1/rag/versions/{V2}", None),
    ]
    for method, path, payload in forbidden_calls:
        if payload is None:
            response = getattr(client, method)(path, headers=non_admin)
        else:
            response = getattr(client, method)(path, headers=non_admin, json=payload)
        assert response.status_code == 403, f"{method.upper()} {path}: {response.text}"

    # 非管理员构建请求不得产生任何版本或物理索引
    assert "p6b_forbidden_build" not in {
        item["version_id"] for item in client.get("/api/v1/rag/versions").json()
    }
    assert bool(es_client.indices.exists(index="coke_semantic_p6b_forbidden_build")) is False
    assert _alias_targets(es_client) == {INDEX_V2}
