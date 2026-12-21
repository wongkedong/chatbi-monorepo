"""三轨 Reranker 服务：local（CrossEncoder）/ api / mock。

- ``local``：惰性加载并按 ``model_name`` 缓存 ``CrossEncoder``，对
  ``(query, card_text)`` 打分重排；
- ``api``：调用外部 ``/v1/rerank`` 兼容接口并按 relevance_score 排序；
- ``mock``：基于精确词覆盖率 + 同义词加权 + RRF 先验分的确定性精排，
  无 GPU / 无外网环境可稳定复现排序结果。

本模块不引入任何数据库或 Redis 驱动。
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.services.embedding_service import extract_finance_concepts

logger = logging.getLogger(__name__)

DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-base"
DEFAULT_API_BASE = "http://127.0.0.1:8000/v1"
ALLOWED_RERANKER_MODES = frozenset({"local", "api", "mock"})

_LOCAL_RERANKER_CACHE: dict[str, Any] = {}
_LOCAL_RERANKER_LOCK = threading.RLock()

_QUERY_STOP_WORDS = frozenset(
    {
        "的", "了", "和", "与", "及", "或", "在", "是", "为", "有", "个", "各", "每",
        "请", "查", "查询", "查看", "一下", "帮我", "我们", "我", "目前", "当前", "现在",
        "最新", "所有", "全部", "哪些", "哪个", "哪只", "哪家", "多少", "什么", "怎么",
        "如何", "是否", "可以", "情况", "数据", "结果", "看看", "看", "下", "中", "上",
        "内", "里", "等", "至", "到", "从", "对", "把", "被", "并", "且", "大于", "等于",
        "小于", "大于等于", "小于等于", "之间", "这个", "那个", "这些", "那些", "吗",
        "呢", "啊", "吧", "最", "比较", "更", "哪些产品", "哪个产品",
    }
)
_TERM_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9_]+")


class RerankerServiceError(RuntimeError):
    """Reranker 打分失败或运行模式配置错误。"""


def _resolve_model_name(model_name: str | None, settings: Settings) -> str:
    return str(model_name or "").strip() or settings.RERANKER_MODEL_NAME


def _parse_synonyms(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,，、;；\n]+", value) if item.strip()]
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in result:
                result.append(text)
        return result
    return []


def _candidate_name(candidate: dict[str, Any]) -> str:
    for key in ("pool_name", "name", "title"):
        value = str(candidate.get(key) or "").strip()
        if value:
            return value
    return ""


def _candidate_text(candidate: dict[str, Any]) -> str:
    explicit = (
        candidate.get("card_text")
        or candidate.get("text")
        or candidate.get("document")
        or candidate.get("content")
    )
    parts: list[str] = []
    if isinstance(explicit, str) and explicit.strip():
        parts.append(explicit.strip())
    for key in ("pool_name", "pool_desc", "column_comment", "description"):
        value = str(candidate.get(key) or "").strip()
        if value and value not in parts:
            parts.append(value)
    synonyms = _parse_synonyms(candidate.get("synonyms"))
    if synonyms:
        parts.append("、".join(synonyms))
    object_names = candidate.get("object_names")
    if isinstance(object_names, (list, tuple)):
        names = [str(item).strip() for item in object_names if str(item).strip()]
        if names:
            parts.append("、".join(names))
    for key in ("matched_term", "entity_name"):
        value = str(candidate.get(key) or "").strip()
        if value and value not in parts:
            parts.append(value)
    if not parts:
        parts.append(str(candidate))
    return "\n".join(parts)


def _query_terms(query: str) -> list[str]:
    """抽取问句中的内容词（中文分词 + 英文/数字词），去停用词并去重。"""
    text = str(query or "").strip()
    if not text:
        return []
    terms: list[str] = []
    seen: set[str] = set()

    def _push(token: str) -> None:
        word = str(token or "").strip().lower()
        if len(word) < 2 or word in _QUERY_STOP_WORDS:
            return
        if not _TERM_RE.fullmatch(word):
            return
        if word not in seen:
            seen.add(word)
            terms.append(word)

    try:
        import jieba

        for token in jieba.lcut(text):
            _push(token)
    except Exception:  # noqa: BLE001 - 分词异常时退化为正则切分
        for token in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", text):
            _push(token)
    for token in re.findall(r"[A-Za-z0-9_]{2,}", text):
        _push(token)
    if not terms:
        # 问句仅含单字/短词时保留整句作为兜底匹配项
        compact = re.sub(r"\s+", "", text.lower())
        if len(compact) >= 2:
            terms.append(compact)
    return terms


def _extract_rrf_prior(candidate: dict[str, Any]) -> float:
    for key in ("rrf_score", "rrf_fused", "hybrid_score", "retrieval_score", "score"):
        value = candidate.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return 0.0


def _mock_score(query: str, candidate: dict[str, Any]) -> float:
    """确定性 mock 精排：精确词覆盖率 + 同义词加权 + 金融词根 + RRF 先验。"""
    query_text = str(query or "").strip()
    query_lower = query_text.lower()
    terms = _query_terms(query_text)
    name_text = _candidate_name(candidate)
    name_lower = name_text.lower()
    synonyms = _parse_synonyms(candidate.get("synonyms"))
    synonyms_lower = [item.lower() for item in synonyms if item]
    card_text = _candidate_text(candidate)
    card_lower = card_text.lower()

    exact_hits = 0.0
    matched_count = 0
    for term in terms:
        if term in name_lower or any(term == synonym or term in synonym for synonym in synonyms_lower):
            exact_hits += 2.0
            matched_count += 1
        elif term in card_lower:
            exact_hits += 1.0
            matched_count += 1
    coverage = (matched_count / len(terms)) if terms else 0.0
    exact_score = 1.5 * exact_hits + 2.0 * coverage

    synonym_bonus = 0.0
    for synonym in synonyms_lower:
        if len(synonym) >= 2 and synonym in query_lower:
            synonym_bonus += 1.5
    if len(name_lower) >= 2 and name_lower in query_lower:
        synonym_bonus += 2.5

    query_concepts = extract_finance_concepts(query_text)
    candidate_concepts = extract_finance_concepts(
        " ".join([card_text, name_text, " ".join(synonyms)])
    )
    concept_bonus = 0.5 * sum(
        min(weight, candidate_concepts.get(concept, 0.0))
        for concept, weight in query_concepts.items()
        if concept in candidate_concepts
    )

    prior = _extract_rrf_prior(candidate)
    score = exact_score + synonym_bonus + concept_bonus + 0.5 * prior
    return float(score)


def _get_local_model(model_name: str) -> Any:
    with _LOCAL_RERANKER_LOCK:
        cached = _LOCAL_RERANKER_CACHE.get(model_name)
        if cached is not None:
            return cached
        try:
            from sentence_transformers import CrossEncoder
        except Exception as exc:  # noqa: BLE001 - 未安装可选本地依赖
            raise RerankerServiceError(
                "RERANKER_MODE=local 需要安装 sentence-transformers 并准备本地 CrossEncoder 权重"
            ) from exc
        try:
            model = CrossEncoder(model_name)
        except Exception as exc:  # noqa: BLE001
            raise RerankerServiceError(
                f"加载本地 Reranker 模型失败（{model_name}）：{exc}"
            ) from exc
        _LOCAL_RERANKER_CACHE[model_name] = model
        return model


def _score_local(query: str, texts: list[str], model_name: str) -> list[float]:
    model = _get_local_model(model_name)
    pairs = [[query, text] for text in texts]
    try:
        raw_scores = model.predict(pairs)
    except Exception as exc:  # noqa: BLE001
        raise RerankerServiceError(f"本地 Reranker 打分失败（{model_name}）：{exc}") from exc
    if hasattr(raw_scores, "tolist"):
        raw_scores = raw_scores.tolist()
    if isinstance(raw_scores, (int, float)):
        raw_scores = [raw_scores]
    if not isinstance(raw_scores, (list, tuple)) or len(raw_scores) != len(texts):
        raise RerankerServiceError("本地 Reranker 返回分数数量与候选数不一致")
    return [float(score) for score in raw_scores]


def _resolve_api_base(base: str | None, fallback: str) -> str:
    resolved = str(base or "").strip().rstrip("/")
    if resolved:
        return resolved
    fallback_resolved = str(fallback or "").strip().rstrip("/")
    return fallback_resolved or DEFAULT_API_BASE


def _rerank_url(base: str) -> str:
    resolved = _resolve_api_base(base, "")
    if resolved.endswith("/rerank"):
        return resolved
    if resolved.endswith("/v1"):
        return f"{resolved}/rerank"
    return f"{resolved}/v1/rerank"


def _score_api(
    query: str,
    texts: list[str],
    top_k: int,
    model_name: str,
    settings: Settings,
) -> list[tuple[int, float]]:
    url = _rerank_url(
        _resolve_api_base(
            getattr(settings, "RERANKER_API_BASE", ""),
            getattr(settings, "EMBEDDING_API_BASE", ""),
        )
    )
    api_key = str(
        getattr(settings, "RERANKER_API_KEY", "")
        or getattr(settings, "EMBEDDING_API_KEY", "")
        or ""
    ).strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model_name,
        "query": query,
        "documents": texts,
        "top_n": max(1, min(int(top_k), len(texts))),
    }
    try:
        with httpx.Client(timeout=60.0, trust_env=False) as client:
            response = client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPError as exc:
        raise RerankerServiceError(f"调用 Reranker API 失败（{url}）：{exc}") from exc
    except ValueError as exc:
        raise RerankerServiceError(f"Reranker API 响应不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise RerankerServiceError("Reranker API 响应格式非法")
    raw_results = data.get("results")
    if raw_results is None:
        raw_results = data.get("data")
    if not isinstance(raw_results, list):
        raise RerankerServiceError("Reranker API 响应缺少 results 列表")
    scored: list[tuple[int, float]] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        raw_index = item.get("index")
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            continue
        if index < 0 or index >= len(texts):
            continue
        raw_score = (
            item.get("relevance_score")
            if item.get("relevance_score") is not None
            else item.get("score")
        )
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            continue
        scored.append((index, score))
    if not scored:
        raise RerankerServiceError("Reranker API 未返回有效打分结果")
    return scored


def _decorate_candidate(candidate: dict[str, Any], score: float, mode: str) -> dict[str, Any]:
    item = dict(candidate)
    if "score" in item and "retrieval_score" not in item:
        item["retrieval_score"] = item["score"]
    rounded = round(float(score), 6)
    item["rerank_score"] = rounded
    item["score"] = rounded
    item["rerank_mode"] = mode
    return item


def rerank(
    query: str,
    candidates: list[Any],
    top_k: int = 15,
    model_name: str | None = None,
) -> list[dict[str, Any]]:
    """按相关度降序重排候选并截断 Top K。

    候选可为 dict（自动读取 ``card_text`` / ``pool_name`` / ``synonyms`` /
    ``rrf_score`` 等字段）或纯文本；返回复制后的 dict 列表，附加
    ``rerank_score`` / ``score``（以及保留原分 ``retrieval_score``）。
    """
    items_raw = list(candidates or [])
    limit = int(top_k)
    if limit <= 0 or not items_raw:
        return []
    settings = get_settings()
    mode = str(settings.RERANKER_MODE or "mock").strip().lower()
    if mode not in ALLOWED_RERANKER_MODES:
        raise RerankerServiceError(
            f"不支持的 RERANKER_MODE：{mode!r}（可选 local / api / mock）"
        )
    resolved_model = _resolve_model_name(model_name, settings)
    normalized: list[dict[str, Any]] = [
        item if isinstance(item, dict) else {"text": str(item)} for item in items_raw
    ]
    texts = [_candidate_text(candidate) for candidate in normalized]
    query_text = str(query or "")

    if mode == "mock":
        scored = [
            (index, _mock_score(query_text, candidate))
            for index, candidate in enumerate(normalized)
        ]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        selected = scored[:limit]
    elif mode == "local":
        scores = _score_local(query_text, texts, resolved_model)
        scored = list(enumerate(scores))
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        selected = scored[:limit]
    else:
        selected = _score_api(query_text, texts, limit, resolved_model, settings)
        selected.sort(key=lambda pair: (-pair[1], pair[0]))
        selected = selected[:limit]

    return [
        _decorate_candidate(normalized[index], score, mode)
        for index, score in selected
    ]


def clear_cache() -> None:
    """清空本地 CrossEncoder 缓存。"""
    with _LOCAL_RERANKER_LOCK:
        _LOCAL_RERANKER_CACHE.clear()


__all__ = [
    "ALLOWED_RERANKER_MODES",
    "DEFAULT_RERANKER_MODEL",
    "RerankerServiceError",
    "rerank",
    "clear_cache",
]
