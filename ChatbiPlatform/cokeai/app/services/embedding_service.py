"""三轨 Embedding 服务：local（sentence-transformers）/ openai_api / mock。

- ``local``：惰性加载并按 ``model_name`` 缓存 ``SentenceTransformer``，支持
  ``BAAI/bge-small-zh-v1.5`` 及微调后的本地权重目录，编码时开启
  ``normalize_embeddings=True``；
- ``openai_api``：调用标准 ``/v1/embeddings`` 兼容接口并做 L2 归一化；
- ``mock``：基于字符 n-gram + 金融核心词根哈希投影生成确定性单位向量，
  保证无 GPU / 无外网 CI 环境可真实区分语义相近与无关文本。

本模块仅依赖 HTTP 与可选本地模型库，不引入任何数据库或 Redis 驱动。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from typing import Any

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_EMBEDDING_DIM = 512
DEFAULT_API_BASE = "http://127.0.0.1:8000/v1"
ALLOWED_EMBEDDING_MODES = frozenset({"local", "openai_api", "mock"})

# 金融核心词根 → (权重, 同义词/别名)。同义词映射到同一概念特征，提升 mock 语义相似度。
FINANCE_CONCEPTS: dict[str, tuple[float, tuple[str, ...]]] = {
    "drawdown": (
        6.0,
        ("最大回撤", "回撤", "抗跌", "最大回撤率", "回撤幅度", "亏损", "下行风险"),
    ),
    "volatility": (5.0, ("波动率", "波动", "震荡", "标准差", "抗跌")),
    "return": (
        5.0,
        ("收益率", "收益", "近1月收益", "近一月收益", "今年以来收益", "年化收益", "涨幅", "回报"),
    ),
    "aum": (5.0, ("资产规模", "规模", "资产管理规模", "总资产", "AUM")),
    "nav": (5.0, ("单位净值", "净值", "NAV")),
    "holding": (5.0, ("持仓份额", "份额", "持有份额", "持仓", "头寸")),
    "product": (2.0, ("产品", "基金", "理财产品")),
    "code": (4.0, ("产品代码", "代码", "编码", "编号", "产品编码")),
    "name": (4.0, ("产品名称", "名称", "产品名", "全称")),
    "type": (3.0, ("产品类型", "类型", "分类", "类别", "权益类", "固收类", "混合类")),
    "date": (4.0, ("交易日期", "日期", "交易日", "估值日期", "时间", "成立日期")),
    "risk": (4.0, ("风险等级", "风险", "评级", "风险级别", "风险评级")),
    "manager": (4.0, ("基金经理", "经理", "管理人", "负责人")),
    "limit": (5.0, ("限额", "敞口", "集中度", "预警", "超限", "合规限额")),
    "flow": (5.0, ("申购", "赎回", "申赎", "流水", "金额")),
}

_LOCAL_MODEL_CACHE: dict[str, Any] = {}
_LOCAL_MODEL_LOCK = threading.RLock()


class EmbeddingServiceError(RuntimeError):
    """Embedding 编码失败或运行模式配置错误。"""


def extract_finance_concepts(text: str) -> dict[str, float]:
    """提取文本命中的金融概念词根及权重（供 mock 向量与 mock 精排复用）。"""
    lowered = str(text or "").lower()
    matched: dict[str, float] = {}
    if not lowered:
        return matched
    for concept, (weight, terms) in FINANCE_CONCEPTS.items():
        for term in terms:
            if term.lower() in lowered:
                matched[concept] = float(weight)
                break
    return matched


def _l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0 or not math.isfinite(norm):
        return [0.0 for _ in vector]
    return [value / norm for value in vector]


def _to_float_vectors(raw_vectors: Any) -> list[list[float]]:
    """将 numpy/list 输出规范为二维 float 列表。"""
    if hasattr(raw_vectors, "tolist"):
        raw_vectors = raw_vectors.tolist()
    if not isinstance(raw_vectors, (list, tuple)):
        raise EmbeddingServiceError("Embedding 模型输出不是向量列表")
    vectors: list[list[float]] = []
    for item in raw_vectors:
        if hasattr(item, "tolist"):
            item = item.tolist()
        if not isinstance(item, (list, tuple)) or not item:
            raise EmbeddingServiceError("Embedding 模型输出包含非法向量")
        vector = [float(value) for value in item]
        if any(not math.isfinite(value) for value in vector):
            raise EmbeddingServiceError("Embedding 向量包含 NaN/Inf")
        vectors.append(vector)
    return vectors


def _resolve_model_name(model_name: str | None, settings: Settings) -> str:
    return str(model_name or "").strip() or settings.EMBEDDING_MODEL_NAME


def _mock_embedding(text: str, dim: int) -> list[float]:
    """字符 n-gram + 金融词根特征哈希投影生成确定性单位向量。"""
    dimensions = max(1, int(dim or DEFAULT_EMBEDDING_DIM))
    lowered = str(text or "").lower()
    features: dict[str, float] = {}

    def _add(key: str, weight: float) -> None:
        features[key] = features.get(key, 0.0) + float(weight)

    for token in re.findall(r"[a-z0-9]+", lowered):
        _add(f"w:{token}", 1.0)

    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", lowered))
    for index in range(len(cjk) - 1):
        _add(f"b:{cjk[index:index + 2]}", 0.6)
    for index in range(len(cjk) - 2):
        _add(f"t:{cjk[index:index + 3]}", 0.3)

    for concept, weight in extract_finance_concepts(lowered).items():
        _add(f"concept:{concept}", weight)

    vector = [0.0] * dimensions
    for key in sorted(features):
        weight = features[key]
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if (digest[4] & 1) else -1.0
        vector[bucket] += sign * weight

    if not any(vector):
        digest = hashlib.sha256((lowered or "__empty__").encode("utf-8")).digest()
        vector[int.from_bytes(digest[:4], "big") % dimensions] = 1.0
    return _l2_normalize(vector)


def _get_local_model(model_name: str) -> Any:
    """惰性加载并按模型名缓存 SentenceTransformer（支持微调权重目录多版本）。"""
    with _LOCAL_MODEL_LOCK:
        cached = _LOCAL_MODEL_CACHE.get(model_name)
        if cached is not None:
            return cached
        try:
            from sentence_transformers import SentenceTransformer
        except Exception as exc:  # noqa: BLE001 - 未安装可选本地依赖
            raise EmbeddingServiceError(
                "EMBEDDING_MODE=local 需要安装 sentence-transformers 并准备本地模型权重"
            ) from exc
        try:
            model = SentenceTransformer(model_name)
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingServiceError(
                f"加载本地 Embedding 模型失败（{model_name}）：{exc}"
            ) from exc
        _LOCAL_MODEL_CACHE[model_name] = model
        return model


def _encode_local(texts: list[str], model_name: str) -> list[list[float]]:
    model = _get_local_model(model_name)
    try:
        raw = model.encode(texts, normalize_embeddings=True)
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingServiceError(f"本地 Embedding 编码失败（{model_name}）：{exc}") from exc
    return _to_float_vectors(raw)


def _resolve_api_base(base: str) -> str:
    resolved = str(base or "").strip().rstrip("/")
    return resolved or DEFAULT_API_BASE


def _embeddings_url(base: str | None) -> str:
    resolved = _resolve_api_base(base or "")
    if resolved.endswith("/embeddings"):
        return resolved
    if resolved.endswith("/v1"):
        return f"{resolved}/embeddings"
    return f"{resolved}/v1/embeddings"


def _call_openai_embeddings(
    texts: list[str],
    model_name: str,
    settings: Settings,
) -> tuple[list[list[float]], str]:
    """调用标准 /v1/embeddings 接口并返回对齐后的向量与实际模型名。"""
    url = _embeddings_url(getattr(settings, "EMBEDDING_API_BASE", ""))
    api_key = str(getattr(settings, "EMBEDDING_API_KEY", "") or "").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {"model": model_name, "input": texts}
    try:
        with httpx.Client(timeout=60.0, trust_env=False) as client:
            response = client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPError as exc:
        raise EmbeddingServiceError(f"调用 Embedding API 失败（{url}）：{exc}") from exc
    except ValueError as exc:
        raise EmbeddingServiceError(f"Embedding API 响应不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise EmbeddingServiceError("Embedding API 响应格式非法")
    items = data.get("data")
    if not isinstance(items, list) or len(items) != len(texts):
        raise EmbeddingServiceError("Embedding API 返回向量数量与文本数量不一致")
    if all(isinstance(item, dict) and item.get("index") is not None for item in items):
        items = sorted(items, key=lambda item: int(item.get("index") or 0))
    vectors: list[list[float]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("embedding"), (list, tuple)):
            raise EmbeddingServiceError("Embedding API 返回项缺少合法 embedding")
        vector = [float(value) for value in item["embedding"]]
        if not vector or any(not math.isfinite(value) for value in vector):
            raise EmbeddingServiceError("Embedding API 返回非法向量值")
        vectors.append(_l2_normalize(vector))
    actual_model = str(data.get("model") or model_name).strip() or model_name
    return vectors, actual_model


def encode(
    texts: list[str],
    model_name: str | None = None,
) -> tuple[list[list[float]], int, str]:
    """统一编码入口，返回 ``(vectors, dim, actual_model_name)``。

    所有模式返回的向量均经过 L2 归一化，默认 mock 模式为 512 维单位向量。
    """
    settings = get_settings()
    resolved_model = _resolve_model_name(model_name, settings)
    mode = str(settings.EMBEDDING_MODE or "mock").strip().lower()
    if mode not in ALLOWED_EMBEDDING_MODES:
        raise EmbeddingServiceError(
            f"不支持的 EMBEDDING_MODE：{mode!r}（可选 local / openai_api / mock）"
        )
    normalized_texts = [str(text if text is not None else "") for text in (texts or [])]
    if not normalized_texts:
        fallback_dim = (
            int(settings.EMBEDDING_DIM)
            if mode == "mock"
            else int(getattr(settings, "EMBEDDING_DIM", DEFAULT_EMBEDDING_DIM) or DEFAULT_EMBEDDING_DIM)
        )
        return [], fallback_dim, resolved_model

    actual_model = resolved_model
    if mode == "mock":
        dim = int(settings.EMBEDDING_DIM or DEFAULT_EMBEDDING_DIM)
        vectors = [_mock_embedding(text, dim) for text in normalized_texts]
    elif mode == "local":
        vectors = [_l2_normalize(vector) for vector in _encode_local(normalized_texts, resolved_model)]
    else:
        vectors, actual_model = _call_openai_embeddings(
            normalized_texts, resolved_model, settings
        )

    if not vectors:
        raise EmbeddingServiceError("Embedding 编码返回空结果")
    dim = len(vectors[0])
    for vector in vectors:
        if len(vector) != dim:
            raise EmbeddingServiceError("Embedding 返回向量维度不一致")
    return vectors, dim, actual_model


def clear_cache() -> None:
    """清空本地模型缓存（测试或切换权重目录后使用）。"""
    with _LOCAL_MODEL_LOCK:
        _LOCAL_MODEL_CACHE.clear()


__all__ = [
    "ALLOWED_EMBEDDING_MODES",
    "DEFAULT_EMBEDDING_DIM",
    "DEFAULT_EMBEDDING_MODEL",
    "FINANCE_CONCEPTS",
    "EmbeddingServiceError",
    "extract_finance_concepts",
    "encode",
    "clear_cache",
]
