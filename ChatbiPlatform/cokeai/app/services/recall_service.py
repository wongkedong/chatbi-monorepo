"""字段池/业务域/动态 Few-Shot 召回服务（纯内存快照，零数据库直连）。

- 快照由 ``cokecatalog`` 通过内部 HTTP 接口全量同步后调用 ``reload_snapshot``
  线程安全刷新；
- 业务域加权召回：先匹配命中的 Top 1~2 业务域，再对域内字段池施加 1.5x 权重；
- 动态 Few-Shot 检索：优先从命中业务域的样例中按问句相似度取 Top 3。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from typing import Any

import jieba
from elasticsearch import Elasticsearch, NotFoundError
from rank_bm25 import BM25Okapi

from app.config import get_settings
from app.services import (
    embedding_service,
    graph_completion,
    reranker_service,
    value_grounding_service,
)

logger = logging.getLogger(__name__)

DEFAULT_ACTIVE_ES_ALIAS = "coke_semantic_active"
DEFAULT_BM25_WEIGHT = 0.4
DEFAULT_VECTOR_WEIGHT = 0.6
DEFAULT_VALUE_WEIGHT = 1.0
DEFAULT_RRF_K = 60
RRF_FUSION_TOP_N = 40
RERANK_MAX_TOP = 15
HYBRID_FETCH_MIN_SIZE = 60


class RecallError(RuntimeError):
    """字段池召回异常。"""


# 内存索引状态（由 reload/reload_snapshot 原子替换）
_LOCK = threading.RLock()
_POOLS: list[dict[str, Any]] = []
_DOMAINS: list[dict[str, Any]] = []
_FEW_SHOTS: list[dict[str, Any]] = []
_ENTITIES: list[dict[str, Any]] = []
_BROKEN_POOLS: list[dict[str, Any]] = []
_BM25: BM25Okapi | None = None
_CORPUS_TOKENS: list[list[str]] = []
_RELATIONS: list[dict[str, Any]] = []
_OBJECTS: list[dict[str, Any]] = []
_ACTIVE_ES_ALIAS: str = DEFAULT_ACTIVE_ES_ALIAS
_RAG_CONFIG: dict[str, Any] = {}

# 业务域加权系数
DOMAIN_BOOST_WEIGHT = 1.5
DOMAIN_MATCH_TOP_N = 2

_STOP_TOKENS = {
    "的", "了", "和", "与", "及", "或", "在", "是", "为", "有", "个", "各", "每",
    "请", "查", "查询", "查看", "一下", "帮我", "我们", "我", "目前", "当前", "现在",
    "最新", "所有", "全部", "哪些", "哪个", "多少", "什么", "怎么", "如何", "是否",
    "可以", "情况", "数据", "结果", "一下", "看看", "看", "下", "中", "上", "内",
    "里", "等", "至", "到", "从", "对", "把", "被", "及", "并", "且", "大于",
    "等于", "小于", "大于等于", "小于等于", "大于或等于", "小于或等于", "之间",
    "这个", "那个", "这些", "那些", "吗", "呢", "啊", "吧", "啊",
}

_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def _parse_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return [item.strip() for item in value.split(",") if item.strip()]
    else:
        parsed = value
    if isinstance(parsed, (list, tuple, set)):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return []


def _parse_dict(value: Any) -> dict[str, Any] | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return None
    else:
        parsed = value
    return dict(parsed) if isinstance(parsed, dict) else None


def _parse_json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def normalize_pool(raw: dict[str, Any]) -> dict[str, Any]:
    """将快照中的字段池记录规范化为召回索引统一结构。"""
    pool = raw or {}
    raw_synonyms = pool.get("synonyms")
    if raw_synonyms is None and "synonyms_json" in pool:
        raw_synonyms = pool.get("synonyms_json")
    raw_enum = pool.get("enum_values")
    if raw_enum is None and "enum_values_json" in pool:
        raw_enum = pool.get("enum_values_json")

    is_time_axis = pool.get("is_time_axis", False)
    if isinstance(is_time_axis, str):
        is_time_axis = is_time_axis.strip().lower() in {"1", "true", "yes"}
    formula_deps = pool.get("formula_deps")
    raw_object_ids = pool.get("object_ids")
    if raw_object_ids is None:
        raw_object_ids = pool.get("object_ids_json")
    return {
        "pool_id": str(pool.get("pool_id") or ""),
        "pool_name": str(pool.get("pool_name") or ""),
        "pool_desc": str(pool.get("pool_desc") or ""),
        "data_type": str(pool.get("data_type") or "STRING"),
        "unit": pool.get("unit"),
        "lock_level": str(pool.get("lock_level") or "SOFT"),
        "is_time_axis": bool(is_time_axis),
        "synonyms": _parse_list(raw_synonyms),
        "enum_values": _parse_dict(raw_enum),
        "domain_id": str(pool.get("domain_id") or ""),
        "pool_kind": str(pool.get("pool_kind") or "BASE").upper(),
        "formula_expr": pool.get("formula_expr") or None,
        "formula_deps": _parse_list(formula_deps),
        "additivity": str(pool.get("additivity") or "ADDITIVE").upper(),
        "entity_index_key": str(pool.get("entity_index_key") or "") or None,
        "status": str(pool.get("status") or "ACTIVE").upper(),
        "scope_type": str(pool.get("scope_type") or "SHARED_POOL").upper(),
        "owner_object_id": str(pool.get("owner_object_id") or "") or None,
        "column_comment": str(pool.get("column_comment") or ""),
        "card_text": str(pool.get("card_text") or ""),
        "object_ids": _parse_list(raw_object_ids),
        "dict_id": str(pool.get("dict_id") or "").strip() or None,
        "entity_id": str(pool.get("entity_id") or "").strip() or None,
    }


def normalize_broken_pool(raw: dict[str, Any]) -> dict[str, Any]:
    """将熔断字段池条目规范化为统一的降级展示结构。"""
    pool = raw or {}
    return {
        "pool_id": str(pool.get("pool_id") or "").strip(),
        "pool_name": str(pool.get("pool_name") or "").strip(),
        "pool_desc": str(pool.get("pool_desc") or ""),
        "data_type": str(pool.get("data_type") or "STRING"),
        "synonyms": _parse_list(pool.get("synonyms")),
        "domain_id": str(pool.get("domain_id") or "").strip(),
        "pool_kind": str(pool.get("pool_kind") or "BASE").upper(),
        "reason": str(pool.get("reason") or "字段池已熔断维护"),
    }


def _normalize_broken_pools(
    broken_pools: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in broken_pools or []:
        if not isinstance(raw, dict):
            continue
        pool = normalize_broken_pool(raw)
        pool_id = pool["pool_id"]
        if not pool_id or pool_id in seen:
            continue
        seen.add(pool_id)
        normalized.append(pool)
    return normalized


def normalize_domain(raw: dict[str, Any]) -> dict[str, Any]:
    domain = raw or {}
    return {
        "domain_id": str(domain.get("domain_id") or "").strip(),
        "domain_name": str(domain.get("domain_name") or "").strip(),
        "entity_name": str(domain.get("entity_name") or "").strip(),
        "description": str(domain.get("description") or "").strip(),
        "prompt_hints": str(domain.get("prompt_hints") or "").strip(),
        "status": str(domain.get("status") or "ACTIVE").upper(),
    }


def normalize_few_shot(raw: dict[str, Any]) -> dict[str, Any]:
    shot = raw or {}
    dsl_value = shot.get("dsl_json")
    if dsl_value is None and "dsl" in shot:
        dsl_value = shot.get("dsl")
    dsl = _parse_json_object(dsl_value) or {}
    return {
        "shot_id": str(shot.get("shot_id") or "").strip(),
        "domain_id": str(shot.get("domain_id") or "").strip(),
        "question": str(shot.get("question") or "").strip(),
        "dsl_json": dsl,
        "note": str(shot.get("note") or "").strip(),
        "status": str(shot.get("status") or "ACTIVE").upper(),
    }


def normalize_entity(raw: dict[str, Any]) -> dict[str, Any]:
    entity = raw or {}
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in entity.get("records") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        records.append(
            {
                "code": code,
                "name": str(item.get("name") or code).strip() or code,
                "aliases": _parse_list(item.get("aliases")),
            }
        )
    return {
        "entity_index_key": str(entity.get("entity_index_key") or "").strip(),
        "display_name": str(entity.get("display_name") or ""),
        "domain_id": str(entity.get("domain_id") or ""),
        "source_object_id": str(entity.get("source_object_id") or ""),
        "target_code_pool_id": str(entity.get("target_code_pool_id") or ""),
        "records": records,
    }


def tokenize(text: str) -> list[str]:
    """使用 jieba 分词，过滤空白 token。"""
    if not text:
        return []
    return [token.strip() for token in jieba.lcut(text) if token and token.strip()]


def _content_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for token in tokenize(text or ""):
        token = token.strip().lower()
        if len(token) < 2 or token in _STOP_TOKENS:
            continue
        if token.isdigit():
            continue
        if not _PUNCT_RE.sub("", token):
            continue
        tokens.add(token)
    return tokens


def _char_bigrams(text: str) -> set[str]:
    cleaned = _PUNCT_RE.sub("", (text or "").lower())
    if len(cleaned) < 2:
        return set()
    return {cleaned[idx : idx + 2] for idx in range(len(cleaned) - 1)}


def _pool_search_text(pool: dict[str, Any]) -> str:
    parts = [
        str(pool.get("pool_name") or ""),
        " ".join(pool.get("synonyms") or []),
        str(pool.get("pool_desc") or ""),
    ]
    return " ".join(part for part in parts if part)


def _normalize_snapshot(
    *,
    domains: list[dict[str, Any]] | None,
    pools: list[dict[str, Any]] | None,
    few_shots: list[dict[str, Any]] | None,
    entities: list[dict[str, Any]] | None,
    relations: list[dict[str, Any]] | None = None,
    objects: list[dict[str, Any]] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    normalized_pools: list[dict[str, Any]] = []
    seen_pools: set[str] = set()
    for raw in pools or []:
        if not isinstance(raw, dict):
            continue
        status = raw.get("status")
        if status is not None and str(status).upper() != "ACTIVE":
            continue
        pool = normalize_pool(raw)
        pool_id = pool["pool_id"]
        if not pool_id or pool_id in seen_pools:
            continue
        seen_pools.add(pool_id)
        normalized_pools.append(pool)

    normalized_domains: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    for raw in domains or []:
        if not isinstance(raw, dict):
            continue
        status = raw.get("status")
        if status is not None and str(status).upper() != "ACTIVE":
            continue
        domain = normalize_domain(raw)
        domain_id = domain["domain_id"]
        if not domain_id or domain_id in seen_domains:
            continue
        seen_domains.add(domain_id)
        normalized_domains.append(domain)

    normalized_shots: list[dict[str, Any]] = []
    seen_shots: set[str] = set()
    for raw in few_shots or []:
        if not isinstance(raw, dict):
            continue
        status = raw.get("status")
        if status is not None and str(status).upper() != "ACTIVE":
            continue
        shot = normalize_few_shot(raw)
        shot_id = shot["shot_id"]
        if not shot_id or shot_id in seen_shots:
            continue
        seen_shots.add(shot_id)
        normalized_shots.append(shot)

    normalized_entities: list[dict[str, Any]] = []
    seen_entities: set[str] = set()
    for raw in entities or []:
        if not isinstance(raw, dict):
            continue
        entity = normalize_entity(raw)
        key = entity["entity_index_key"]
        if not key or key in seen_entities:
            continue
        seen_entities.add(key)
        normalized_entities.append(entity)

    normalized_relations = [
        copy.deepcopy(raw)
        for raw in relations or []
        if isinstance(raw, dict)
    ]
    normalized_objects = [
        copy.deepcopy(raw)
        for raw in objects or []
        if isinstance(raw, dict)
    ]
    return (
        normalized_pools,
        normalized_domains,
        normalized_shots,
        normalized_entities,
        normalized_relations,
        normalized_objects,
    )


def reload_snapshot(
    *,
    domains: list[dict[str, Any]] | None = None,
    pools: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
    broken_pools: list[dict[str, Any]] | None = None,
    relations: list[dict[str, Any]] | None = None,
    objects: list[dict[str, Any]] | None = None,
    active_es_alias: str | None = None,
    rag_config: dict[str, Any] | None = None,
    dictionaries: list[dict[str, Any]] | None = None,
    master_value_sources: list[dict[str, Any]] | None = None,
    master_aliases: list[dict[str, Any]] | None = None,
    entity_relations: list[dict[str, Any]] | None = None,
) -> int:
    """线程安全热刷新全量快照（业务域/字段池/熔断池/实体/对象关系图/RAG 配置/值级锚定），返回健康字段池数量。"""
    (
        normalized_pools,
        normalized_domains,
        normalized_shots,
        normalized_entities,
        normalized_relations,
        normalized_objects,
    ) = _normalize_snapshot(
        domains=domains,
        pools=pools,
        few_shots=few_shots,
        entities=entities,
        relations=relations,
        objects=objects,
    )
    normalized_broken = _normalize_broken_pools(broken_pools)
    broken_ids = {pool["pool_id"] for pool in normalized_broken}
    # 常规召回仅在健康 pools 上进行：即使上游误传重复池名也在此剔除
    normalized_pools = [
        pool for pool in normalized_pools if pool["pool_id"] not in broken_ids
    ]
    corpus = [tokenize(_pool_search_text(pool)) for pool in normalized_pools]
    bm25: BM25Okapi | None = None
    if corpus:
        try:
            bm25 = BM25Okapi(corpus)
        except ZeroDivisionError:
            bm25 = None

    resolved_rag_config = copy.deepcopy(rag_config) if isinstance(rag_config, dict) else {}
    resolved_alias = (
        str(
            active_es_alias
            or resolved_rag_config.get("active_es_alias")
            or DEFAULT_ACTIVE_ES_ALIAS
        ).strip()
        or DEFAULT_ACTIVE_ES_ALIAS
    )
    with _LOCK:
        global _POOLS, _DOMAINS, _FEW_SHOTS, _ENTITIES, _BROKEN_POOLS, _BM25, _CORPUS_TOKENS
        global _RELATIONS, _OBJECTS, _ACTIVE_ES_ALIAS, _RAG_CONFIG
        _POOLS = normalized_pools
        _DOMAINS = normalized_domains
        _FEW_SHOTS = normalized_shots
        _ENTITIES = normalized_entities
        _BROKEN_POOLS = normalized_broken
        _BM25 = bm25
        _CORPUS_TOKENS = corpus
        _RELATIONS = normalized_relations
        _OBJECTS = normalized_objects
        _ACTIVE_ES_ALIAS = resolved_alias
        _RAG_CONFIG = resolved_rag_config

    graph_completion.reload_snapshot(
        relations=normalized_relations,
        objects=normalized_objects,
        pools=normalized_pools,
        broken_pools=normalized_broken,
    )
    value_grounding_service.reload_snapshot(
        dictionaries=dictionaries or [],
        master_value_sources=master_value_sources or [],
        master_aliases=master_aliases or [],
        entity_relations=entity_relations or [],
        entities=entities or [],
        pools=normalized_pools,
    )
    return len(normalized_pools)


def reload(
    pools: list[dict[str, Any]] | None,
    broken_pools: list[dict[str, Any]] | None = None,
) -> int:
    """兼容旧接口：刷新字段池快照（可选携带 broken_pools，清空其余快照分量）。"""
    return reload_snapshot(pools=pools, broken_pools=broken_pools)


def indexed_count() -> int:
    """当前内存索引中的健康字段池数量。"""
    with _LOCK:
        return len(_POOLS)


def get_broken_pools() -> list[dict[str, Any]]:
    """返回当前缓存的熔断字段池快照深拷贝。"""
    with _LOCK:
        return [copy.deepcopy(pool) for pool in _BROKEN_POOLS]


def broken_count() -> int:
    """当前内存中的熔断字段池数量。"""
    with _LOCK:
        return len(_BROKEN_POOLS)


def match_broken_pools(question: str) -> list[dict[str, Any]]:
    """检测问句是否明确命中已熔断字段池名称或同义词。

    返回按命中位置排序的熔断池记录，附加 ``matched_term`` 字段；未命中返回空列表。
    """
    q = str(question or "").strip()
    if not q:
        return []
    with _LOCK:
        broken = [copy.deepcopy(pool) for pool in _BROKEN_POOLS]
    hits: list[tuple[int, int, str, dict[str, Any]]] = []
    for pool in broken:
        terms: list[str] = []
        pool_name = str(pool.get("pool_name") or "").strip()
        if pool_name:
            terms.append(pool_name)
        for synonym in pool.get("synonyms") or []:
            text = str(synonym).strip()
            if text and text not in terms:
                terms.append(text)
        best: tuple[int, str] | None = None
        for term in terms:
            position = q.find(term)
            if position < 0:
                continue
            if (
                best is None
                or position < best[0]
                or (position == best[0] and len(term) > len(best[1]))
            ):
                best = (position, term)
        if best is None:
            continue
        record = copy.deepcopy(pool)
        record["matched_term"] = best[1]
        hits.append((best[0], -len(best[1]), pool["pool_id"], record))
    hits.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in hits]


def get_pools() -> list[dict[str, Any]]:
    """返回当前内存快照的深拷贝列表。"""
    with _LOCK:
        return [copy.deepcopy(pool) for pool in _POOLS]


def get_catalog() -> dict[str, dict[str, Any]]:
    """返回 pool_id -> 字段池记录的字典拷贝。"""
    with _LOCK:
        return {pool["pool_id"]: copy.deepcopy(pool) for pool in _POOLS}


def get_domains() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(domain) for domain in _DOMAINS]


def get_rag_config() -> dict[str, Any]:
    with _LOCK:
        return copy.deepcopy(_RAG_CONFIG)


def get_relations() -> list[dict[str, Any]]:
    with _LOCK:
        return copy.deepcopy(_RELATIONS)


def get_objects() -> list[dict[str, Any]]:
    with _LOCK:
        return copy.deepcopy(_OBJECTS)


def get_active_es_alias() -> str:
    with _LOCK:
        return _ACTIVE_ES_ALIAS or DEFAULT_ACTIVE_ES_ALIAS


def get_few_shots() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(shot) for shot in _FEW_SHOTS]


def get_entities() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(entity) for entity in _ENTITIES]


def get_entity_records(entity_index_key: str) -> list[dict[str, Any]]:
    key = str(entity_index_key or "").strip()
    with _LOCK:
        for entity in _ENTITIES:
            if entity["entity_index_key"] == key:
                return copy.deepcopy(entity["records"])
    return []


def _domain_score(
    question: str, question_tokens: set[str], question_bigrams: set[str], domain: dict[str, Any]
) -> tuple[float, list[str]]:
    text_parts = [
        domain.get("domain_name") or "",
        domain.get("entity_name") or "",
        domain.get("description") or "",
        domain.get("prompt_hints") or "",
    ]
    domain_text = " ".join(part for part in text_parts if part)
    domain_tokens = _content_tokens(domain_text)
    overlap = sorted(question_tokens & domain_tokens)
    bigram_overlap = question_bigrams & _char_bigrams(domain_text)
    score = 2.0 * len(overlap) + 0.5 * len(bigram_overlap)
    domain_name = str(domain.get("domain_name") or "").strip()
    entity_name = str(domain.get("entity_name") or "").strip()
    if domain_name and domain_name in question:
        score += 3.0
    if entity_name and entity_name in question:
        score += 2.0
    return score, overlap


def match_domains(question: str, top_n: int = DOMAIN_MATCH_TOP_N) -> list[dict[str, Any]]:
    """根据问句识别 Top 1~2 相关业务域（仅返回有正向证据的业务域）。"""
    if top_n <= 0 or not (question or "").strip():
        return []
    with _LOCK:
        domains = [copy.deepcopy(domain) for domain in _DOMAINS]
    if not domains:
        return []

    q_tokens = _content_tokens(question)
    q_bigrams = _char_bigrams(question)
    if not q_tokens and not q_bigrams:
        return []

    scored: list[dict[str, Any]] = []
    for domain in domains:
        score, overlap = _domain_score(question, q_tokens, q_bigrams, domain)
        if score < 1.0:
            continue
        record = copy.deepcopy(domain)
        record["score"] = round(float(score), 4)
        record["matched_terms"] = overlap
        scored.append(record)
    scored.sort(key=lambda item: (-item["score"], item["domain_id"]))
    return scored[:top_n]


def _find_exact_match(pool: dict[str, Any], question: str) -> tuple[int, str] | None:
    """检查问句是否包含字段池名称或任意同义词子串，返回 (出现位置, 命中词)。"""
    terms: list[str] = []
    pool_name = str(pool.get("pool_name") or "").strip()
    if pool_name:
        terms.append(pool_name)
    for synonym in pool.get("synonyms") or []:
        text = str(synonym).strip()
        if text and text not in terms:
            terms.append(text)

    best: tuple[int, str] | None = None
    for term in terms:
        position = question.find(term)
        if position < 0:
            continue
        candidate = (position, term)
        if best is None:
            best = candidate
            continue
        # 更早出现优先；同一位置时更长（更精确）的词优先
        if position < best[0] or (position == best[0] and len(term) > len(best[1])):
            best = candidate
    return best


def _recall_pools_legacy(
    question: str,
    top_k: int = 15,
    domains: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """兼容旧接口的本地内存混合召回：精确同义词/名称置顶 + BM25 + 域加权。"""
    if top_k <= 0:
        return []
    with _LOCK:
        broken_ids = {pool["pool_id"] for pool in _BROKEN_POOLS}
        pools = [
            copy.deepcopy(pool)
            for pool in _POOLS
            if pool["pool_id"] not in broken_ids
        ]
        bm25 = _BM25

    if not pools:
        return []

    matched_domains = domains if domains is not None else match_domains(question)
    matched_domain_ids = {
        str(domain.get("domain_id"))
        for domain in matched_domains or []
        if isinstance(domain, dict) and domain.get("domain_id")
    }

    question_tokens = tokenize(question or "")
    raw_scores: list[float] = [0.0] * len(pools)
    if bm25 is not None and question_tokens:
        raw_scores = [float(score) for score in bm25.get_scores(question_tokens)]
    weights = [
        DOMAIN_BOOST_WEIGHT
        if (matched_domain_ids and pool.get("domain_id") in matched_domain_ids)
        else 1.0
        for pool in pools
    ]
    scores = [raw_scores[idx] * weights[idx] for idx in range(len(pools))]

    # 0. 值级锚定前置：字典精确命中 / 主数据角色锚定的目标字段池强制置顶提权
    pool_index = {pool["pool_id"]: idx for idx, pool in enumerate(pools)}
    catalog = {pool["pool_id"]: pool for pool in pools}
    grounding = value_grounding_service.ground_question(question or "", catalog=catalog)
    grounded_ids = [
        pool_id
        for pool_id in value_grounding_service.anchored_pool_ids(grounding, catalog)
        if pool_id in pool_index
    ]
    grounded_terms: dict[str, str] = {}
    for match in grounding.dict_matches:
        if match.pool_id:
            grounded_terms.setdefault(match.pool_id, match.matched_text)
    for match in grounding.master_matches:
        if match.resolved_pool_id:
            grounded_terms.setdefault(match.resolved_pool_id, match.matched_text)

    # 1. 精确同义词/名称保底命中（命中业务域内字段池优先，其余按出现位置与词长）
    exact_hits: list[tuple[int, int, int, str, str]] = []
    exact_term_by_pool: dict[str, str] = {}
    for idx, pool in enumerate(pools):
        hit = _find_exact_match(pool, question or "")
        if hit is None:
            continue
        position, term = hit
        domain_priority = 0 if weights[idx] > 1.0 else 1
        exact_hits.append(
            (domain_priority, position, -len(term), pool["pool_id"], term)
        )
        exact_term_by_pool[pool["pool_id"]] = term
    exact_hits.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    ordered_ids: list[str] = list(grounded_ids)
    seen: set[str] = set(grounded_ids)
    for _, _, _, pool_id, _ in exact_hits:
        if pool_id not in seen:
            seen.add(pool_id)
            ordered_ids.append(pool_id)

    # 2. BM25（含业务域 1.5x 加权）得分排序补齐
    ranked_indices = sorted(
        range(len(pools)),
        key=lambda idx: (-scores[idx], idx),
    )
    for idx in ranked_indices:
        pool_id = pools[idx]["pool_id"]
        if pool_id in seen:
            continue
        seen.add(pool_id)
        ordered_ids.append(pool_id)
        if len(ordered_ids) >= top_k:
            break

    # 3. 组装返回结果（控制总数为 top_k，精确命中/值级锚定保留在前列）
    results: list[dict[str, Any]] = []
    for pool_id in ordered_ids[:top_k]:
        idx = pool_index[pool_id]
        record = pools[idx]
        is_exact = pool_id in exact_term_by_pool
        is_grounded = pool_id in grounded_ids
        if is_grounded:
            scores[idx] = max(float(scores[idx]), 100.0)
        record["score"] = float(scores[idx])
        record["base_score"] = float(raw_scores[idx])
        record["domain_weight"] = float(weights[idx])
        record["matched_by"] = "value_grounding" if is_grounded else (
            "exact" if is_exact else "bm25"
        )
        record["matched_term"] = (
            grounded_terms.get(pool_id)
            if is_grounded
            else exact_term_by_pool.get(pool_id)
        )
        if is_grounded:
            record["grounded"] = True
        results.append(record)
    return results


# ---------------------------------------------------------------------------
# Phase 6B Task 3：三路混合召回（BM25 + Dense Vector KNN + 实体值反查）
# ---------------------------------------------------------------------------


def _create_es_client() -> Elasticsearch:
    settings = get_settings()
    url = (
        getattr(settings, "ELASTICSEARCH_URL", "")
        or "http://127.0.0.1:9200"
    ).strip()
    return Elasticsearch(
        hosts=[url],
        request_timeout=10.0,
        max_retries=0,
    )


def _safe_float(value: Any, default: float) -> float:
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _base_pool_defaults(pool: dict[str, Any] | None) -> dict[str, Any]:
    item = copy.deepcopy(pool) if isinstance(pool, dict) else {}
    pool_id = str(item.get("pool_id") or "")
    item["pool_id"] = pool_id
    item.setdefault("pool_name", pool_id)
    item.setdefault("pool_desc", "")
    item.setdefault("data_type", "STRING")
    item.setdefault("unit", None)
    item.setdefault("lock_level", "SOFT")
    item.setdefault("is_time_axis", False)
    item["synonyms"] = _parse_list(item.get("synonyms"))
    if "enum_values" not in item:
        item["enum_values"] = None
    elif isinstance(item.get("enum_values"), str):
        item["enum_values"] = _parse_dict(item.get("enum_values"))
    item.setdefault("domain_id", "")
    item.setdefault("pool_kind", "BASE")
    item.setdefault("formula_expr", None)
    item.setdefault("formula_deps", _parse_list(item.get("formula_deps")))
    item.setdefault("additivity", "ADDITIVE")
    item.setdefault("entity_index_key", None)
    item.setdefault("status", "ACTIVE")
    item.setdefault("scope_type", "SHARED_POOL")
    item.setdefault("owner_object_id", None)
    item.setdefault("column_comment", "")
    item.setdefault("object_ids", _parse_list(item.get("object_ids")))
    if not item.get("card_text"):
        parts = [
            f"字段名称：{item.get('pool_name') or pool_id}",
            f"字段说明：{item.get('pool_desc') or ''}",
        ]
        if item.get("synonyms"):
            parts.append(f"同义词：{'、'.join(item['synonyms'])}")
        if item.get("column_comment"):
            parts.append(f"字段注释：{item['column_comment']}")
        item["card_text"] = "\n".join(parts)
    return item


def _make_candidate(
    pool_id: str,
    catalog: dict[str, dict[str, Any]],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = catalog.get(pool_id) or {"pool_id": pool_id}
    candidate = _base_pool_defaults(base)
    if extra:
        for key, value in extra.items():
            if key == "embedding":
                continue
            if value is None or value == "" or value == []:
                continue
            candidate[key] = copy.deepcopy(value)
    candidate["pool_id"] = pool_id or str(candidate.get("pool_id") or "")
    return _base_pool_defaults(candidate)


def _bm25_route(
    client: Elasticsearch,
    index_name: str,
    question: str,
    size: int,
    broken_ids: set[str],
    catalog: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    if not question.strip():
        return []
    query = {
        "multi_match": {
            "query": question,
            "fields": ["pool_name^3", "synonyms^2.5", "card_text"],
            "type": "best_fields",
        }
    }
    response = client.search(index=index_name, query=query, size=size, source=True)
    hits = (response.get("hits") or {}).get("hits") or []
    results: list[dict[str, Any]] = []
    for hit in hits:
        source = hit.get("_source") or {}
        pool_id = str(source.get("pool_id") or "")
        if not pool_id or pool_id in broken_ids or pool_id not in catalog:
            continue
        score = float(hit.get("_score") or 0.0)
        candidate = _make_candidate(pool_id, catalog, source)
        candidate["score"] = score
        candidate["bm25_score"] = score
        candidate["matched_by"] = "bm25"
        results.append(candidate)
    return results


def _vector_route(
    client: Elasticsearch,
    index_name: str,
    question: str,
    size: int,
    broken_ids: set[str],
    catalog: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    vectors, _dim, _model = embedding_service.encode([question])
    if not vectors:
        return []
    query_vector = [float(value) for value in vectors[0]]
    k = max(1, int(size))
    response = client.search(
        index=index_name,
        knn={
            "field": "embedding",
            "query_vector": query_vector,
            "k": k,
            "num_candidates": max(k * 5, 100),
        },
        size=k,
        source=True,
    )
    hits = (response.get("hits") or {}).get("hits") or []
    results: list[dict[str, Any]] = []
    for hit in hits:
        source = hit.get("_source") or {}
        pool_id = str(source.get("pool_id") or "")
        if not pool_id or pool_id in broken_ids or pool_id not in catalog:
            continue
        score = float(hit.get("_score") or 0.0)
        candidate = _make_candidate(pool_id, catalog, source)
        candidate["score"] = score
        candidate["vector_score"] = score
        candidate["matched_by"] = "vector"
        results.append(candidate)
    return results


def _entity_index_name(entity_index_key: str) -> str:
    key = re.sub(
        r"[^a-z0-9_]+", "_", str(entity_index_key or "").strip().lower()
    ).strip("_")
    return f"chatbi_entity_{key}" if key else ""


def _escape_wildcard(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("*", "\\*")
        .replace("?", "\\?")
    )


def _entity_query_tokens(question: str) -> list[str]:
    tokens: set[str] = set()
    for token in re.findall(r"[A-Za-z0-9_]{2,}", question or ""):
        tokens.add(token.lower())
    for chunk in re.findall(r"[\u4e00-\u9fff]+", question or ""):
        max_len = min(len(chunk), 6)
        for length in range(2, max_len + 1):
            for start in range(0, len(chunk) - length + 1):
                tokens.add(chunk[start : start + length])
    return sorted(tokens, key=lambda item: (-len(item), item))[:80]


def _partial_entity_tokens(question: str) -> list[str]:
    """候选问句片段：优先分词结果，并补充实体检索用中文 n-gram。"""
    tokens = set(_content_tokens(question))
    for token in _entity_query_tokens(question):
        if len(token) >= 2 and token not in _STOP_TOKENS:
            tokens.add(token)
    return sorted(tokens, key=lambda item: (-len(item), item))[:120]


def _match_entity_term(
    terms: list[str],
    question_lower: str,
    partial_tokens: list[str] | None = None,
) -> str | None:
    """匹配实体记录与问句：完整名称/别名/编码优先，其次支持问句片段命中实体名。"""
    valid_terms = sorted(
        [str(item).strip() for item in terms if len(str(item).strip()) >= 2],
        key=len,
        reverse=True,
    )
    for term in valid_terms:
        if term.lower() in question_lower:
            return term
    if not partial_tokens:
        return None
    for token in sorted(
        [str(item) for item in partial_tokens if len(str(item).strip()) >= 2],
        key=len,
        reverse=True,
    ):
        token_lower = token.lower()
        if token_lower in _STOP_TOKENS:
            continue
        for term in valid_terms:
            if term and term.lower() in _STOP_TOKENS:
                continue
            if token_lower in term.lower():
                return token
    return None


def _es_entity_search(
    client: Elasticsearch,
    question: str,
    entities: list[dict[str, Any]],
    matched_terms: set[str],
) -> list[dict[str, Any]]:
    """对现有 ES 实体索引做受控模糊查询，返回命中实体记录。"""
    question_lower = question.lower()
    tokens = sorted(matched_terms, key=lambda item: (-len(item), item))[:20]
    if not tokens:
        tokens = _entity_query_tokens(question)
    if not tokens:
        return []
    should: list[dict[str, Any]] = []
    for token in tokens[:60]:
        escaped = _escape_wildcard(token)
        for field, boost in (("code", 4.0), ("name", 3.0), ("aliases", 2.5)):
            should.append(
                {
                    "wildcard": {
                        field: {
                            "value": f"*{escaped}*",
                            "case_insensitive": True,
                            "boost": boost,
                        }
                    }
                }
            )
    if not should:
        return []
    query = {"bool": {"should": should, "minimum_should_match": 1}}
    keys = [
        str(entity.get("entity_index_key") or "").strip()
        for entity in entities
        if str(entity.get("entity_index_key") or "").strip()
    ]
    indices = [_entity_index_name(key) for key in keys if _entity_index_name(key)]
    search_targets = indices if indices else ["chatbi_entity_*"]
    matches: list[dict[str, Any]] = []
    for target in search_targets:
        try:
            response = client.search(
                index=target, query=query, size=20, source=True
            )
        except NotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001 - 实体索引不可用不阻断其他分路
            logger.debug("ES 实体值反查失败（%s）：%s", target, exc)
            continue
        hits = (response.get("hits") or {}).get("hits") or []
        for hit in hits:
            source = hit.get("_source") or {}
            hit_index = str(hit.get("_index") or target)
            entity_key = hit_index
            prefix = "chatbi_entity_"
            if entity_key.startswith(prefix):
                entity_key = entity_key[len(prefix) :]
            code = str(source.get("code") or "").strip()
            name = str(source.get("name") or code).strip()
            aliases = _parse_list(source.get("aliases"))
            terms = [name, *aliases, code]
            matched_term = _match_entity_term(terms, question_lower, tokens)
            if matched_term is None:
                continue
            matches.append(
                {
                    "entity_index_key": entity_key,
                    "code": code,
                    "name": name or code,
                    "matched_term": matched_term,
                    "match_source": "es_entity_index",
                    "score": float(hit.get("_score") or 0.0),
                }
            )
    return matches


def _value_route(
    client: Elasticsearch,
    question: str,
    entities: list[dict[str, Any]],
    catalog: dict[str, dict[str, Any]],
    broken_ids: set[str],
) -> list[dict[str, Any]]:
    """路 3：实体值/枚举值反查归属语义字段，返回按提权分降序的 value_hits。"""
    question_lower = question.lower()
    partial_tokens = _partial_entity_tokens(question)
    snapshot_matches: list[dict[str, Any]] = []
    matched_terms: set[str] = set()
    for entity in entities:
        entity_key = str(entity.get("entity_index_key") or "").strip()
        if not entity_key:
            continue
        for record in entity.get("records") or []:
            if not isinstance(record, dict):
                continue
            code = str(record.get("code") or "").strip()
            name = str(record.get("name") or code).strip()
            aliases = _parse_list(record.get("aliases"))
            terms = [name, *aliases, code]
            matched_term = _match_entity_term(terms, question_lower, partial_tokens)
            if matched_term is None:
                continue
            matched_terms.add(matched_term)
            snapshot_matches.append(
                {
                    "entity_index_key": entity_key,
                    "code": code or name,
                    "name": name or code,
                    "matched_term": matched_term,
                    "match_source": "snapshot",
                    "score": float(1.0 + min(len(matched_term), 8) * 0.01),
                }
            )

    es_matches: list[dict[str, Any]] = []
    if client is not None:
        es_matches = _es_entity_search(client, question, entities, matched_terms)

    entity_meta_by_key = {
        str(entity.get("entity_index_key") or ""): entity for entity in entities
    }
    merged_matches: dict[tuple[str, str], dict[str, Any]] = {}
    for match in snapshot_matches + es_matches:
        key = (match["entity_index_key"], str(match["code"] or match["name"]))
        existing = merged_matches.get(key)
        if existing is None:
            merged_matches[key] = match
            continue
        existing["score"] = max(
            float(existing.get("score") or 0.0),
            float(match.get("score") or 0.0),
        )
        if match.get("match_source") == "es_entity_index":
            existing["match_source"] = "es_entity_index"
        if len(str(match.get("matched_term") or "")) > len(
            str(existing.get("matched_term") or "")
        ):
            existing["matched_term"] = match["matched_term"]

    value_hit_map: dict[str, dict[str, Any]] = {}

    def _add_value_hit(
        pool_id: str,
        score: float,
        match_type: str,
        matched_term: str,
        *,
        entity_key: str = "",
        entity_code: str = "",
        entity_name: str = "",
        match_source: str = "",
    ) -> None:
        if not pool_id or pool_id in broken_ids or pool_id not in catalog:
            return
        existing = value_hit_map.get(pool_id)
        if existing is not None and float(existing.get("value_score") or 0.0) >= score:
            return
        extra: dict[str, Any] = {
            "matched_term": matched_term,
            "match_type": match_type,
            "matched_by": f"value_{match_type.lower()}",
            "value_score": float(score),
            "score": float(score),
            "match_source": match_source,
        }
        if entity_key:
            extra["entity_index_key"] = entity_key
        if entity_code:
            extra["entity_code"] = entity_code
        if entity_name:
            extra["entity_name"] = entity_name
        candidate = _make_candidate(pool_id, catalog, extra)
        candidate["value_score"] = float(score)
        candidate["score"] = float(score)
        value_hit_map[pool_id] = candidate

    # 实体值命中：优先归属 entity_index_key 绑定的字段池（如产品名称），并同步提权目标代码池
    for match in merged_matches.values():
        entity_key = str(match.get("entity_index_key") or "")
        matched_term = str(match.get("matched_term") or "")
        length_bonus = min(len(matched_term), 8) * 0.01
        entity_score = 1.0 + length_bonus
        bound_pool_ids = [
            pool_id
            for pool_id, pool in catalog.items()
            if str(pool.get("entity_index_key") or "") == entity_key
        ]
        for pool_id in bound_pool_ids:
            _add_value_hit(
                pool_id,
                entity_score,
                "ENTITY",
                matched_term,
                entity_key=entity_key,
                entity_code=str(match.get("code") or ""),
                entity_name=str(match.get("name") or ""),
                match_source=str(match.get("match_source") or ""),
            )
        target_pool_id = str(
            (entity_meta_by_key.get(entity_key) or {}).get("target_code_pool_id")
            or ""
        ).strip()
        if target_pool_id and target_pool_id not in bound_pool_ids:
            score = (
                0.98
                if matched_term.lower() == str(match.get("code") or "").lower()
                else 0.86
            )
            _add_value_hit(
                target_pool_id,
                score,
                "ENTITY",
                matched_term,
                entity_key=entity_key,
                entity_code=str(match.get("code") or ""),
                entity_name=str(match.get("name") or ""),
                match_source=str(match.get("match_source") or ""),
            )

    # 低基数枚举值命中（如 权益类 / 固收类 / 混合类）
    for pool_id, pool in catalog.items():
        if pool_id in broken_ids:
            continue
        enum_values = pool.get("enum_values")
        if not isinstance(enum_values, dict):
            continue
        for label, code in enum_values.items():
            label_text = str(label or "").strip()
            code_text = str(code or "").strip()
            if len(label_text) >= 2 and label_text in question:
                _add_value_hit(
                    pool_id,
                    0.80 + min(len(label_text), 8) * 0.005,
                    "ENUM",
                    label_text,
                    entity_code=code_text,
                    match_source="enum",
                )
            elif (
                len(code_text) >= 3
                and not code_text.isdigit()
                and code_text.lower() in question_lower
            ):
                _add_value_hit(
                    pool_id,
                    0.72,
                    "ENUM",
                    code_text,
                    entity_code=code_text,
                    match_source="enum",
                )

    results = list(value_hit_map.values())
    results.sort(
        key=lambda item: (
            -float(item.get("value_score") or 0.0),
            str(item.get("pool_id") or ""),
        )
    )
    return results


def _rrf_fuse(
    *,
    bm25_hits: list[dict[str, Any]],
    vector_hits: list[dict[str, Any]],
    value_hits: list[dict[str, Any]],
    bm25_weight: float,
    vector_weight: float,
    value_weight: float,
    rrf_k: int,
    catalog: dict[str, dict[str, Any]],
    broken_ids: set[str],
    limit: int = RRF_FUSION_TOP_N,
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    channels: list[tuple[str, list[dict[str, Any]], float]] = [
        ("bm25", bm25_hits, float(bm25_weight)),
        ("vector", vector_hits, float(vector_weight)),
        ("value", value_hits, float(value_weight)),
    ]
    k = max(1, int(rrf_k))
    for channel_name, hits, weight in channels:
        if float(weight) <= 0:
            continue
        for rank, hit in enumerate(hits or [], start=1):
            pool_id = str(hit.get("pool_id") or "")
            if not pool_id or pool_id in broken_ids or pool_id not in catalog:
                continue
            item = merged.get(pool_id)
            if item is None:
                extra = {
                    key: value
                    for key, value in hit.items()
                    if key
                    not in {
                        "score",
                        "bm25_score",
                        "vector_score",
                        "value_score",
                        "channels",
                        "matched_by",
                    }
                }
                item = _make_candidate(pool_id, catalog, extra)
                merged[pool_id] = item
            else:
                for key, value in hit.items():
                    if key in {
                        "score",
                        "bm25_score",
                        "vector_score",
                        "value_score",
                        "channels",
                        "matched_by",
                    }:
                        continue
                    if key in {
                        "matched_term",
                        "match_type",
                        "entity_index_key",
                        "entity_code",
                        "entity_name",
                        "match_source",
                    }:
                        if key not in item and value not in (None, "", []):
                            item[key] = copy.deepcopy(value)
                        continue
                    if (
                        key not in item or item.get(key) in (None, "", [])
                    ) and value not in (None, "", []):
                        item[key] = copy.deepcopy(value)
            channel_meta = {
                "rank": rank,
                "score": float(hit.get("score") or 0.0),
                "weight": weight,
            }
            item.setdefault("channels", {})[channel_name] = channel_meta
            item[f"{channel_name}_rank"] = rank
            item[f"{channel_name}_score"] = float(hit.get("score") or 0.0)
            item["_rrf_total"] = float(item.get("_rrf_total", 0.0)) + (
                weight / (k + rank)
            )
    results: list[dict[str, Any]] = []
    for item in merged.values():
        rrf_score = float(item.pop("_rrf_total", 0.0))
        item["rrf_score"] = round(rrf_score, 8)
        item["score"] = float(item["rrf_score"])
        item["matched_by"] = ",".join(
            sorted((item.get("channels") or {}).keys())
        )
        results.append(item)
    results.sort(
        key=lambda item: (
            -float(item.get("rrf_score") or 0.0),
            str(item.get("pool_id") or ""),
        )
    )
    return results[: max(1, int(limit))]


def _grounding_value_hits(
    grounding: Any,
    anchored_ids: list[str],
    catalog: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """将值级锚定命中的字段池构造为最高优先级的 value 分路候选。"""
    hits: list[dict[str, Any]] = []
    for pool_id in anchored_ids:
        if pool_id not in catalog:
            continue
        matched_term = ""
        match_type = "GROUNDING"
        for match in getattr(grounding, "dict_matches", []) or []:
            if match.pool_id == pool_id:
                matched_term = match.matched_text
                match_type = "DICT"
                break
        if not matched_term:
            for match in getattr(grounding, "master_matches", []) or []:
                if match.resolved_pool_id == pool_id:
                    matched_term = match.matched_text
                    match_type = "MASTER"
                    break
        extra = {
            "matched_term": matched_term or pool_id,
            "match_type": match_type,
            "matched_by": "value_grounding",
            "value_score": 1.5,
            "score": 1.5,
            "match_source": "value_grounding",
            "grounded": True,
        }
        candidate = _make_candidate(pool_id, catalog, extra)
        candidate["value_score"] = 1.5
        candidate["score"] = 1.5
        hits.append(candidate)
    return hits


def _enforce_grounded_pools(
    completed: list[dict[str, Any]],
    anchored_ids: list[str],
    catalog: dict[str, dict[str, Any]],
    grounding: Any,
) -> list[dict[str, Any]]:
    """确保值级锚定字段池 100% 进入 Top K 并置于最前列。"""
    if not anchored_ids:
        return completed
    remaining = {
        str(item.get("pool_id") or ""): item
        for item in completed
        if isinstance(item, dict) and str(item.get("pool_id") or "")
    }
    ordered: list[dict[str, Any]] = []
    for pool_id in anchored_ids:
        if pool_id not in catalog:
            continue
        item = remaining.pop(pool_id, None)
        if item is not None:
            promoted = copy.deepcopy(item)
            promoted["grounded"] = True
            ordered.append(promoted)
            continue
        injected = _grounding_value_hits(grounding, [pool_id], catalog)[0]
        injected["rerank_score"] = injected.get("rerank_score", 1.5)
        injected["rrf_score"] = injected.get("rrf_score", 1.5)
        ordered.append(injected)
    ordered.extend(remaining.values())
    return ordered


def debug_recall(
    question: str,
    es_index_name: str | None = None,
    top_k: int = 15,
    *,
    bm25_weight: float | None = None,
    vector_weight: float | None = None,
    value_weight: float | None = None,
    rrf_k: int | None = None,
) -> dict[str, Any]:
    """执行三路混合召回 + RRF + Rerank + 图拓扑补全，返回完整分路诊断信息。"""
    started = time.perf_counter()
    q = str(question or "").strip()
    if not q:
        raise RecallError("question 不能为空")
    limit = max(1, int(top_k or 15))
    with _LOCK:
        catalog = {
            str(pool["pool_id"]): _base_pool_defaults(pool)
            for pool in _POOLS
            if pool.get("pool_id")
        }
        entities = copy.deepcopy(_ENTITIES)
        broken_ids = {str(pool["pool_id"]) for pool in _BROKEN_POOLS}
        default_alias = _ACTIVE_ES_ALIAS or DEFAULT_ACTIVE_ES_ALIAS
        rag_config = copy.deepcopy(_RAG_CONFIG)

    resolved_bm25_weight = _safe_float(
        bm25_weight if bm25_weight is not None else rag_config.get("bm25_weight"),
        DEFAULT_BM25_WEIGHT,
    )
    resolved_vector_weight = _safe_float(
        vector_weight
        if vector_weight is not None
        else rag_config.get("vector_weight"),
        DEFAULT_VECTOR_WEIGHT,
    )
    resolved_value_weight = _safe_float(
        value_weight if value_weight is not None else rag_config.get("value_weight"),
        DEFAULT_VALUE_WEIGHT,
    )
    if rrf_k is not None:
        resolved_rrf_k = max(1, int(rrf_k))
    else:
        try:
            resolved_rrf_k = max(1, int(rag_config.get("rrf_k") or DEFAULT_RRF_K))
        except (TypeError, ValueError):
            resolved_rrf_k = DEFAULT_RRF_K
    index_name = str(es_index_name or default_alias).strip() or DEFAULT_ACTIVE_ES_ALIAS
    fetch_size = max(HYBRID_FETCH_MIN_SIZE, limit * 4)

    # 值级锚定前置：字典精确命中 / 主数据角色锚定线索参与高权提分
    grounding_result = value_grounding_service.ground_question(q, catalog=catalog)
    anchored_ids = [
        pool_id
        for pool_id in value_grounding_service.anchored_pool_ids(
            grounding_result, catalog
        )
        if pool_id in catalog and pool_id not in broken_ids
    ]

    bm25_hits: list[dict[str, Any]] = []
    vector_hits: list[dict[str, Any]] = []
    value_hits: list[dict[str, Any]] = []
    errors: dict[str, Exception] = {}
    client = _create_es_client()
    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                "bm25": executor.submit(
                    _bm25_route,
                    client,
                    index_name,
                    q,
                    fetch_size,
                    broken_ids,
                    catalog,
                ),
                "vector": executor.submit(
                    _vector_route,
                    client,
                    index_name,
                    q,
                    fetch_size,
                    broken_ids,
                    catalog,
                ),
                "value": executor.submit(
                    _value_route,
                    client,
                    q,
                    entities,
                    catalog,
                    broken_ids,
                ),
            }
            for name, future in futures.items():
                try:
                    route_result = future.result()
                except Exception as exc:  # noqa: BLE001
                    errors[name] = exc
                    logger.debug("混合召回分路 %s 失败：%s", name, exc)
                    route_result = []
                if name == "bm25":
                    bm25_hits = route_result
                elif name == "vector":
                    vector_hits = route_result
                else:
                    value_hits = route_result
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass

    if any(
        isinstance(error, NotFoundError) for error in errors.values()
    ):
        raise RecallError(f"ES 语义索引或别名不存在：{index_name}")
    if "bm25" in errors and "vector" in errors:
        raise RecallError(
            f"ES 混合召回失败（bm25: {errors['bm25']}; vector: {errors['vector']}）"
        )

    grounding_hits = _grounding_value_hits(grounding_result, anchored_ids, catalog)
    if grounding_hits:
        merged_value_hits = {
            str(hit.get("pool_id") or ""): hit
            for hit in value_hits
            if str(hit.get("pool_id") or "")
            and str(hit.get("pool_id") or "") not in broken_ids
        }
        for hit in grounding_hits:
            pool_id = str(hit.get("pool_id") or "")
            existing = merged_value_hits.get(pool_id)
            if existing is None or float(hit.get("value_score") or 0.0) >= float(
                existing.get("value_score") or 0.0
            ):
                merged_value_hits[pool_id] = hit
        value_hits = sorted(
            merged_value_hits.values(),
            key=lambda item: (
                -float(item.get("value_score") or 0.0),
                str(item.get("pool_id") or ""),
            ),
        )

    rrf_fused = _rrf_fuse(
        bm25_hits=bm25_hits,
        vector_hits=vector_hits,
        value_hits=value_hits,
        bm25_weight=resolved_bm25_weight,
        vector_weight=resolved_vector_weight,
        value_weight=resolved_value_weight,
        rrf_k=resolved_rrf_k,
        catalog=catalog,
        broken_ids=broken_ids,
        limit=RRF_FUSION_TOP_N,
    )

    reranked: list[dict[str, Any]] = []
    rerank_limit = min(limit, RERANK_MAX_TOP)
    if rrf_fused and rerank_limit > 0:
        try:
            reranked = reranker_service.rerank(
                q,
                copy.deepcopy(rrf_fused[:RRF_FUSION_TOP_N]),
                top_k=rerank_limit,
            )
        except Exception as exc:  # noqa: BLE001 - Reranker 异常时退化为 RRF 排序
            logger.warning("Reranker 精排失败，回退 RRF 排序结果：%s", exc)
            reranked = []
            for item in rrf_fused[:rerank_limit]:
                degraded = copy.deepcopy(item)
                degraded["rerank_score"] = degraded.get("rrf_score", 0.0)
                degraded["rerank_error"] = str(exc)
                reranked.append(degraded)

    completed_pools = list(reranked)
    graph_completed: list[dict[str, Any]] = []
    relation_hints: list[str] = []
    relation_hint = ""
    paths: list[list[str]] = []
    if reranked:
        try:
            graph_result = graph_completion.complete_topology(
                reranked,
                question=q,
                pool_catalog=catalog,
                broken_pool_ids=broken_ids,
            )
            completed_pools = graph_result.get("pools") or reranked
            graph_completed = graph_result.get("graph_completed") or []
            relation_hints = graph_result.get("relation_hints") or []
            relation_hint = str(graph_result.get("relation_hint") or "")
            paths = graph_result.get("paths") or []
        except Exception as exc:  # noqa: BLE001 - 图补全失败不阻断召回主链路
            logger.warning("关系网图拓扑补全失败，保留精排结果：%s", exc)

    # 值级锚定字段池强制置顶，确保目标语义字段 100% 进入 Top K
    completed_pools = _enforce_grounded_pools(
        completed_pools, anchored_ids, catalog, grounding_result
    )

    total_ms = round((time.perf_counter() - started) * 1000, 2)
    return {
        "question": q,
        "es_index_name": index_name,
        "bm25_hits": bm25_hits,
        "vector_hits": vector_hits,
        "value_hits": value_hits,
        "rrf_fused": rrf_fused,
        "reranked": reranked,
        "graph_completed": graph_completed,
        "relation_hints": relation_hints,
        "relation_hint": relation_hint,
        "paths": paths,
        "final_results": completed_pools,
        "recommended_pools": completed_pools,
        "value_grounding": grounding_result.model_dump(mode="json"),
        "params": {
            "bm25_weight": resolved_bm25_weight,
            "vector_weight": resolved_vector_weight,
            "value_weight": resolved_value_weight,
            "rrf_k": resolved_rrf_k,
            "top_k": limit,
        },
        "total_ms": total_ms,
    }


hybrid_recall = debug_recall


def recall_pools(
    question: str,
    top_k: int = 15,
    domains: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """优先走 ES 三路混合召回 + RRF + Rerank + 图补全；不可用时回退本地 BM25。"""
    if top_k <= 0:
        return []
    try:
        diagnostics = debug_recall(question, es_index_name=None, top_k=top_k)
        final_results = diagnostics.get("recommended_pools") or []
        if final_results:
            return final_results
    except Exception as exc:  # noqa: BLE001 - ES 未启用/别名缺失时保持旧召回兼容
        logger.debug("ES 混合召回不可用，回退本地 BM25：%s", exc)
    return _recall_pools_legacy(question, top_k=top_k, domains=domains)


def _few_shot_similarity(question: str, shot: dict[str, Any]) -> float:
    shot_question = str(shot.get("question") or "")
    if not shot_question:
        return 0.0
    q_tokens = _content_tokens(question)
    s_tokens = _content_tokens(shot_question)
    overlap = len(q_tokens & s_tokens)
    bigram_overlap = len(_char_bigrams(question) & _char_bigrams(shot_question))
    ratio = SequenceMatcher(None, question or "", shot_question).ratio()
    return round(2.0 * overlap + 0.5 * bigram_overlap + 3.0 * ratio, 4)


def recall_few_shots(
    question: str,
    domains: list[dict[str, Any]] | None = None,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """按问句相似度检索动态 Few-Shot Top K，优先取命中业务域的样例。"""
    if top_k <= 0:
        return []
    with _LOCK:
        shots = [copy.deepcopy(shot) for shot in _FEW_SHOTS]
    if not shots:
        return []

    matched_domains = domains if domains is not None else match_domains(question)
    domain_rank = {
        str(domain.get("domain_id")): rank
        for rank, domain in enumerate(matched_domains or [])
        if isinstance(domain, dict) and domain.get("domain_id")
    }

    enriched: list[dict[str, Any]] = []
    for shot in shots:
        record = copy.deepcopy(shot)
        record["score"] = _few_shot_similarity(question, shot)
        domain_id = str(shot.get("domain_id") or "")
        record["domain_matched"] = domain_id in domain_rank
        enriched.append(record)

    def similarity_key(record: dict[str, Any]) -> tuple[float, str]:
        return (-float(record["score"]), record["shot_id"])

    if domain_rank:
        matched = [
            record
            for record in enriched
            if str(record.get("domain_id") or "") in domain_rank
        ]
        if matched:
            matched.sort(
                key=lambda record: (
                    domain_rank[str(record.get("domain_id") or "")],
                    -float(record["score"]),
                    record["shot_id"],
                )
            )
            return matched[:top_k]

    enriched.sort(key=similarity_key)
    return enriched[:top_k]


# 兼容语义化别名
recall_domains = match_domains
