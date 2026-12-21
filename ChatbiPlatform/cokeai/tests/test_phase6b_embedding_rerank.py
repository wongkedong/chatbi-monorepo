"""Phase 6B Task 2 验收测试：三轨 Embedding / Reranker 服务与内部编码接口。"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) in sys.path:
    sys.path.remove(str(SERVICE_ROOT))
sys.path.insert(0, str(SERVICE_ROOT))

# 兼容与 cokecatalog 测试在同一次 pytest 进程中执行：两服务顶层包名均为 app，
# 若 sys.modules 已被 cokecatalog 的 app 占用，则临时切回本服务 app 模块后再还原。
_existing_app_modules = {
    name: module
    for name, module in list(sys.modules.items())
    if name == "app" or name.startswith("app.")
}
_foreign_app_loaded = any(
    "cokeai" not in str(getattr(module, "__file__", "") or "").replace("\\", "/")
    for module in _existing_app_modules.values()
)
if _foreign_app_loaded:
    saved_foreign_modules = dict(_existing_app_modules)
    for name in list(_existing_app_modules):
        sys.modules.pop(name, None)
    from app.config import get_settings
    from app.main import app
    from app.services import embedding_service, reranker_service

    _cokeai_modules = {
        name: module
        for name, module in list(sys.modules.items())
        if name == "app" or name.startswith("app.")
    }
    for name in list(_cokeai_modules):
        sys.modules.pop(name, None)
    sys.modules.update(saved_foreign_modules)
else:
    from app.config import get_settings
    from app.main import app
    from app.services import embedding_service, reranker_service


@pytest.fixture(autouse=True)
def force_mock_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_MODE", "mock")
    monkeypatch.setenv("EMBEDDING_MODEL_NAME", "BAAI/bge-small-zh-v1.5")
    monkeypatch.setenv("EMBEDDING_DIM", "512")
    monkeypatch.setenv("RERANKER_MODE", "mock")
    monkeypatch.setenv("RERANKER_MODEL_NAME", "BAAI/bge-reranker-base")
    embedding_service.clear_cache()
    reranker_service.clear_cache()


def _norm(vector: list[float]) -> float:
    return math.sqrt(sum(float(value) ** 2 for value in vector))


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(float(a) * float(b) for a, b in zip(left, right))


# ---------------------------------------------------------------------------
# DoD 1：mock 模式 512 维单位向量，同义/相近文本显著高于无关文本
# ---------------------------------------------------------------------------


def test_mock_embedding_unit_vectors_and_semantic_similarity() -> None:
    texts = [
        "哪只产品最抗跌",
        "字段名称：最大回撤 产品区间最大回撤率（%）",
        "字段名称：产品类型 权益类 固收类 混合类",
        "字段名称：单位净值 产品最新单位净值（元）",
    ]
    vectors, dim, model_name = embedding_service.encode(texts)
    assert dim == 512
    assert model_name == "BAAI/bge-small-zh-v1.5"
    assert len(vectors) == len(texts)
    for vector in vectors:
        assert len(vector) == 512
        assert abs(_norm(vector) - 1.0) < 1e-5

    similar = _cosine(vectors[0], vectors[1])
    unrelated_type = _cosine(vectors[0], vectors[2])
    unrelated_nav = _cosine(vectors[0], vectors[3])
    assert similar > 0.5
    assert unrelated_type < 0.25
    assert unrelated_nav < 0.25
    assert similar > unrelated_type + 0.3
    assert similar > unrelated_nav + 0.3

    # 确定性：同一文本重复编码结果完全一致
    repeated, repeated_dim, _ = embedding_service.encode([texts[0]])
    assert repeated_dim == 512
    assert repeated[0] == vectors[0]

    # 支持微调后本地权重目录路径作为 model_name 透传
    _, custom_dim, custom_model = embedding_service.encode(
        ["最大回撤"], model_name="/models/bge-small-finance-v2"
    )
    assert custom_dim == 512
    assert custom_model == "/models/bge-small-finance-v2"

    # 空文本列表返回空向量列表且保持配置维度
    empty_vectors, empty_dim, _ = embedding_service.encode([])
    assert empty_vectors == []
    assert empty_dim == 512


# ---------------------------------------------------------------------------
# DoD 2：内部编码接口契约与 Reranker 降序截断 Top K
# ---------------------------------------------------------------------------


def test_rag_encode_endpoint_contract() -> None:
    headers = {"X-Internal-Token": get_settings().INTERNAL_TOKEN}
    texts = ["哪只产品最抗跌", "字段名称：最大回撤 产品区间最大回撤率（%）", "产品类型"]

    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/rag/encode",
            json={"texts": texts},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert set(payload.keys()) == {"vectors", "dim", "model_name"}
        assert payload["dim"] == 512
        assert payload["model_name"] == "BAAI/bge-small-zh-v1.5"
        assert len(payload["vectors"]) == len(texts)
        for vector in payload["vectors"]:
            assert len(vector) == 512
            assert abs(_norm(vector) - 1.0) < 1e-5
        assert _cosine(payload["vectors"][0], payload["vectors"][1]) > _cosine(
            payload["vectors"][0], payload["vectors"][2]
        )

        # 可选 model_name 透传并回显实际模型名
        custom = client.post(
            "/internal/v1/rag/encode",
            json={"texts": ["净值"], "model_name": "/models/bge-small-finance-v2"},
            headers=headers,
        )
        assert custom.status_code == 200, custom.text
        custom_payload = custom.json()
        assert custom_payload["model_name"] == "/models/bge-small-finance-v2"
        assert custom_payload["dim"] == 512
        assert len(custom_payload["vectors"]) == 1

        # 缺失内部令牌返回 401
        unauthorized = client.post("/internal/v1/rag/encode", json={"texts": ["净值"]})
        assert unauthorized.status_code == 401


def test_mock_reranker_descending_top_k_and_rrf_prior() -> None:
    candidates: list[dict[str, Any]] = [
        {
            "pool_id": "pool_prod_type",
            "pool_name": "产品类型",
            "card_text": "字段名称：产品类型\n字段说明：产品分类：权益类、固收类、混合类",
            "rrf_score": 0.030,
        },
        {
            "pool_id": "pool_max_drawdown",
            "pool_name": "最大回撤",
            "card_text": "字段名称：最大回撤\n字段说明：产品区间最大回撤（%）\n同义词：回撤、抗跌、最大回撤率",
            "synonyms": ["回撤", "抗跌", "最大回撤率"],
            "rrf_score": 0.025,
        },
        {
            "pool_id": "pool_manager_name",
            "pool_name": "基金经理",
            "card_text": "字段名称：基金经理\n字段说明：产品所属基金经理姓名",
            "rrf_score": 0.050,
        },
        {
            "pool_id": "pool_nav",
            "pool_name": "单位净值",
            "card_text": "字段名称：单位净值\n字段说明：产品最新单位净值（元）",
            "rrf_score": 0.040,
        },
    ]
    original_snapshot = [dict(item) for item in candidates]

    result = reranker_service.rerank("哪只产品最抗跌", candidates, top_k=2)
    assert len(result) == 2
    assert result[0]["pool_id"] == "pool_max_drawdown"
    scores = [item["rerank_score"] for item in result]
    assert scores == sorted(scores, reverse=True)
    assert result[0]["rerank_score"] > result[1]["rerank_score"]
    assert all(item["rerank_mode"] == "mock" for item in result)
    assert all(item["score"] == item["rerank_score"] for item in result)
    # 原始候选对象不被就地修改
    assert candidates == original_snapshot

    top_one = reranker_service.rerank("哪只产品最抗跌", candidates, top_k=1)
    assert len(top_one) == 1
    assert top_one[0]["pool_id"] == "pool_max_drawdown"

    # 语义完全并列时由 RRF 先验分决定排序
    tie_candidates = [
        {"pool_id": "low_prior", "card_text": "最大回撤", "rrf_score": 0.10},
        {"pool_id": "high_prior", "card_text": "最大回撤", "rrf_score": 0.90},
    ]
    tie_result = reranker_service.rerank("最大回撤", tie_candidates, top_k=2)
    assert [item["pool_id"] for item in tie_result] == ["high_prior", "low_prior"]
    assert tie_result[0]["rerank_score"] > tie_result[1]["rerank_score"]

    # 空候选 / 非正 top_k 安全返回
    assert reranker_service.rerank("最大回撤", [], top_k=5) == []
    assert reranker_service.rerank("最大回撤", candidates, top_k=0) == []


# ---------------------------------------------------------------------------
# 配置与安全边界
# ---------------------------------------------------------------------------


def test_phase6b_config_exposes_three_track_switches() -> None:
    settings = get_settings()
    assert settings.EMBEDDING_MODE in {"local", "openai_api", "mock"}
    assert settings.RERANKER_MODE in {"local", "api", "mock"}
    assert settings.EMBEDDING_MODEL_NAME
    assert settings.RERANKER_MODEL_NAME
    assert settings.EMBEDDING_DIM == 512
    assert hasattr(settings, "EMBEDDING_API_BASE")
    assert hasattr(settings, "EMBEDDING_API_KEY")


def test_requirements_keep_zero_database_and_redis_drivers() -> None:
    requirements = (SERVICE_ROOT / "requirements.txt").read_text(encoding="utf-8")
    lines = [
        line.strip().lower()
        for line in requirements.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    forbidden_prefixes = (
        "psycopg",
        "psycopg2",
        "asyncpg",
        "redis",
        "pymysql",
        "mysqlclient",
        "clickhouse-connect",
        "clickhouse-driver",
        "sqlalchemy",
        "pgvector",
    )
    for line in lines:
        assert not any(line.startswith(prefix) for prefix in forbidden_prefixes), (
            f"cokeai requirements 不允许引入数据库/Redis 驱动：{line}"
        )
