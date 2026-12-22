"""语义字段/业务域/动态 Few-Shot 召回服务（纯内存快照，零数据库直连）。

- 快照由 ``cokecatalog`` 通过内部 HTTP 接口全量同步后调用 ``reload_snapshot``
  线程安全刷新；
- 业务域加权召回：先匹配命中的 Top 1~2 业务域，再对域内语义字段施加 1.5x 权重；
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
from app.models.dsl import RecallTracePayload
from app.services import (
    embedding_service,
    graph_completion,
    reranker_service,
    rule_matcher,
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
    """语义字段召回异常。"""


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
_FIELD_GROUPS: list[dict[str, Any]] = []
_BUSINESS_RULES: list[dict[str, Any]] = []
_NOISE_POOLS: list[dict[str, Any]] = []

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


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def is_noise_pool(pool: dict[str, Any] | None) -> bool:
    """AI 噪声列判定：ai_visible=False 或 is_join_only=True 的字段严禁进入召回与 Prompt。"""
    if not isinstance(pool, dict):
        return False
    ai_visible = _parse_bool(pool.get("ai_visible"), True)
    is_join_only = _parse_bool(pool.get("is_join_only"), False)
    return (not ai_visible) or is_join_only


def normalize_pool(raw: dict[str, Any]) -> dict[str, Any]:
    """将快照中的语义字段记录规范化为召回索引统一结构。"""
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
    is_join_only = _parse_bool(pool.get("is_join_only"), False)
    ai_visible = _parse_bool(pool.get("ai_visible"), not is_join_only)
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
        "group_id": str(pool.get("group_id") or "").strip() or None,
        "ai_visible": ai_visible,
        "is_join_only": is_join_only,
    }


def normalize_field_group(raw: dict[str, Any]) -> dict[str, Any] | None:
    """规范化字段分组（Aspect）记录。"""
    group = raw or {}
    group_id = str(group.get("group_id") or "").strip()
    if not group_id:
        return None
    try:
        sort_order = int(group.get("sort_order") or 0)
    except (TypeError, ValueError):
        sort_order = 0
    keywords = _parse_list(group.get("trigger_keywords"))
    pool_ids = _parse_list(group.get("pool_ids"))
    return {
        "group_id": group_id,
        "entity_id": str(group.get("entity_id") or "").strip(),
        "group_name": str(group.get("group_name") or "").strip(),
        "trigger_keywords": keywords,
        "sort_order": sort_order,
        "description": str(group.get("description") or "").strip(),
        "pool_ids": pool_ids,
    }


def _normalize_field_groups(
    field_groups: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in field_groups or []:
        if not isinstance(raw, dict):
            continue
        group = normalize_field_group(raw)
        if group is None or group["group_id"] in seen:
            continue
        seen.add(group["group_id"])
        result.append(group)
    result.sort(key=lambda item: (item["sort_order"], item["group_id"]))
    return result


def normalize_broken_pool(raw: dict[str, Any]) -> dict[str, Any]:
    """将熔断语义字段条目规范化为统一的降级展示结构。"""
    pool = raw or {}
    return {
        "pool_id": str(pool.get("pool_id") or "").strip(),
        "pool_name": str(pool.get("pool_name") or "").strip(),
        "pool_desc": str(pool.get("pool_desc") or ""),
        "data_type": str(pool.get("data_type") or "STRING"),
        "synonyms": _parse_list(pool.get("synonyms")),
        "domain_id": str(pool.get("domain_id") or "").strip(),
        "pool_kind": str(pool.get("pool_kind") or "BASE").upper(),
        "reason": str(pool.get("reason") or "语义字段已熔断维护"),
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
        # Phase 10A/10B 业务实体元信息（干净四件套分组渲染与规则实体命中依赖）
        "entity_id": str(entity.get("entity_id") or "").strip(),
        "entity_name": str(entity.get("entity_name") or "").strip(),
        "entity_type": str(entity.get("entity_type") or "").strip(),
        "business_key_name": str(entity.get("business_key_name") or "").strip(),
        "business_key_type": str(entity.get("business_key_type") or "").strip(),
        "display_field_name": entity.get("display_field_name"),
        "description": str(entity.get("description") or ""),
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
    field_groups: list[dict[str, Any]] | None = None,
    business_rules: list[dict[str, Any]] | None = None,
) -> int:
    """线程安全热刷新全量快照（业务域/语义字段/熔断池/实体/对象关系图/RAG 配置/值级锚定/字段分组/业务规则），返回健康语义字段数量。"""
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
    # Phase 10B：噪声列（ai_visible=False 或 is_join_only=True）硬隔离，严禁进入召回/索引/Prompt
    noise_pools = [pool for pool in normalized_pools if is_noise_pool(pool)]
    normalized_pools = [pool for pool in normalized_pools if not is_noise_pool(pool)]
    normalized_groups = _normalize_field_groups(field_groups)
    normalized_rules = [
        copy.deepcopy(raw)
        for raw in business_rules or []
        if isinstance(raw, dict)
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
        global _FIELD_GROUPS, _BUSINESS_RULES, _NOISE_POOLS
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
        _FIELD_GROUPS = normalized_groups
        _BUSINESS_RULES = normalized_rules
        _NOISE_POOLS = noise_pools

    rule_matcher.reload_snapshot(
        business_rules=normalized_rules,
        entities=normalized_entities,
    )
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
    """兼容旧接口：刷新语义字段快照（可选携带 broken_pools，清空其余快照分量）。"""
    return reload_snapshot(pools=pools, broken_pools=broken_pools)


def indexed_count() -> int:
    """当前内存索引中的健康语义字段数量。"""
    with _LOCK:
        return len(_POOLS)


def get_broken_pools() -> list[dict[str, Any]]:
    """返回当前缓存的熔断语义字段快照深拷贝。"""
    with _LOCK:
        return [copy.deepcopy(pool) for pool in _BROKEN_POOLS]


def broken_count() -> int:
    """当前内存中的熔断语义字段数量。"""
    with _LOCK:
        return len(_BROKEN_POOLS)


def match_broken_pools(question: str) -> list[dict[str, Any]]:
    """检测问句是否明确命中已熔断语义字段名称或同义词。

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
    """返回 pool_id -> 语义字段记录的字典拷贝。"""
    with _LOCK:
        return {pool["pool_id"]: copy.deepcopy(pool) for pool in _POOLS}


def get_domains() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(domain) for domain in _DOMAINS]


def get_field_groups() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(group) for group in _FIELD_GROUPS]


def get_business_rules() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(rule) for rule in _BUSINESS_RULES]


def get_noise_pools() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(pool) for pool in _NOISE_POOLS]


def noise_count() -> int:
    with _LOCK:
        return len(_NOISE_POOLS)


get_noise_count = noise_count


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
    """检查问句是否包含语义字段名称或任意同义词子串，返回 (出现位置, 命中词)。"""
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


def match_field_groups(
    question: str,
    *,
    entity_ids: list[str] | set[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """字段分组（Aspect）主题召回：问句命中 group_name 或 trigger_keywords 时返回分组及成员语义字段。"""
    q = str(question or "").strip()
    if not q:
        return []
    q_lower = q.casefold()
    allowed_entities = {
        str(item or "").strip() for item in (entity_ids or []) if str(item or "").strip()
    }
    with _LOCK:
        groups = [copy.deepcopy(group) for group in _FIELD_GROUPS]
        pools = [copy.deepcopy(pool) for pool in _POOLS if not is_noise_pool(pool)]
    if not groups:
        return []
    pools_by_group: dict[str, list[dict[str, Any]]] = {}
    for pool in pools:
        group_id = str(pool.get("group_id") or "").strip()
        if group_id:
            pools_by_group.setdefault(group_id, []).append(pool)

    matched: list[dict[str, Any]] = []
    used_terms: dict[str, str] = {}
    for group in groups:
        group_id = str(group.get("group_id") or "").strip()
        entity_id = str(group.get("entity_id") or "").strip()
        if allowed_entities and entity_id and entity_id not in allowed_entities:
            continue
        terms: list[tuple[str, str]] = []
        group_name = str(group.get("group_name") or "").strip()
        if group_name:
            terms.append((group_name, "group_name"))
        for keyword in group.get("trigger_keywords") or []:
            term = str(keyword or "").strip()
            if term and all(term != existing for existing, _ in terms):
                terms.append((term, "trigger_keyword"))
        best: tuple[int, int, str, str] | None = None
        for term, reason in terms:
            position = q_lower.find(term.casefold())
            if position < 0:
                continue
            candidate = (position, -len(term), term, reason)
            if best is None or candidate < best:
                best = candidate
        if best is None:
            continue
        matched_term, reason = best[2], best[3]
        if group_id in used_terms:
            continue
        used_terms[group_id] = matched_term
        member_pools = pools_by_group.get(group_id, [])
        member_ids: list[str] = []
        for pool in member_pools:
            pool_id = str(pool.get("pool_id") or "")
            if pool_id and pool_id not in member_ids:
                member_ids.append(pool_id)
        for explicit_id in group.get("pool_ids") or []:
            pool_id = str(explicit_id or "").strip()
            if pool_id and pool_id not in member_ids:
                member_ids.append(pool_id)
        record = copy.deepcopy(group)
        record["matched_term"] = matched_term
        record["trigger_reason"] = reason
        record["pool_ids"] = member_ids
        record["pool_names"] = [
            str(pool.get("pool_name") or pool.get("pool_id") or "")
            for pool in member_pools
            if str(pool.get("pool_id") or "") in member_ids
        ]
        matched.append(record)
    return matched


def _entity_ids_for_context(
    pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None,
) -> set[str]:
    entity_ids: set[str] = set()
    for pool in pools or []:
        if not isinstance(pool, dict):
            continue
        entity_id = str(pool.get("entity_id") or "").strip()
        if entity_id:
            entity_ids.add(entity_id)
    domain_ids = {
        str(domain.get("domain_id") or "").strip()
        for domain in domains or []
        if isinstance(domain, dict) and str(domain.get("domain_id") or "").strip()
    }
    with _LOCK:
        entities = [copy.deepcopy(entity) for entity in _ENTITIES]
    for entity in entities:
        entity_id = str(entity.get("entity_id") or "").strip()
        entity_domain = str(entity.get("domain_id") or "").strip()
        if entity_id and entity_domain and entity_domain in domain_ids:
            entity_ids.add(entity_id)
    return entity_ids


def _rule_referenced_pool_ids(triggered_rules: list[dict[str, Any]]) -> list[str]:
    pool_ids: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in pool_ids:
            pool_ids.append(text)

    constraints = rule_matcher.extract_rule_constraints(triggered_rules)
    for condition in constraints.get("conditions") or []:
        _add(condition.get("pool_id"))
    time_range = constraints.get("time_range") or {}
    if isinstance(time_range, dict):
        _add(time_range.get("time_pool_id"))
    for rule in triggered_rules or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("rule_type") or "").upper() not in {
            "NAMED_FILTER",
            "DEFAULT_SCOPE",
        }:
            continue
        expr = rule.get("filter_expr_json") if isinstance(rule, dict) else None
        if isinstance(expr, dict):
            for key in ("pool_id", "time_pool_id", "value_pool_id", "target_pool_id"):
                _add(expr.get(key))
            for item in expr.get("conditions") or []:
                if isinstance(item, dict):
                    _add(item.get("pool_id"))
    return pool_ids


def _augment_recall_context(
    question: str,
    pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """将命中的字段分组字段与规则引用字段补齐进候选集，并返回四件套上下文。"""
    base_pools = [
        copy.deepcopy(pool)
        for pool in (pools or [])
        if isinstance(pool, dict) and not is_noise_pool(pool)
    ]
    with _LOCK:
        catalog = {
            str(pool.get("pool_id") or ""): copy.deepcopy(pool)
            for pool in _POOLS
            if pool.get("pool_id") and not is_noise_pool(pool)
        }
    entity_ids = _entity_ids_for_context(base_pools, domains)
    matched_groups = match_field_groups(question, entity_ids=entity_ids or None)
    existing_ids = {
        str(pool.get("pool_id") or "") for pool in base_pools if pool.get("pool_id")
    }
    augmented = list(base_pools)
    for group in matched_groups:
        for pool_id in group.get("pool_ids") or []:
            pool_id = str(pool_id or "")
            if not pool_id or pool_id in existing_ids or pool_id not in catalog:
                continue
            added = copy.deepcopy(catalog[pool_id])
            if is_noise_pool(added):
                continue
            added["matched_by"] = "field_group"
            added["matched_group_id"] = str(group.get("group_id") or "")
            added["matched_term"] = str(group.get("matched_term") or "")
            added["score"] = float(added.get("score") or 0.0)
            augmented.append(added)
            existing_ids.add(pool_id)
    triggered_rules = rule_matcher.match_rules(
        question,
        domains=domains,
        recalled_pools=augmented,
        entity_ids=entity_ids or None,
    )
    for pool_id in _rule_referenced_pool_ids(triggered_rules):
        if not pool_id or pool_id in existing_ids or pool_id not in catalog:
            continue
        added = copy.deepcopy(catalog[pool_id])
        if is_noise_pool(added):
            continue
        added["matched_by"] = "business_rule"
        added["score"] = float(added.get("score") or 0.0)
        augmented.append(added)
        existing_ids.add(pool_id)
    if triggered_rules:
        triggered_rules = rule_matcher.match_rules(
            question,
            domains=domains,
            recalled_pools=augmented,
            entity_ids=entity_ids or None,
        )
    return {
        "pools": augmented,
        "matched_field_groups": matched_groups,
        "triggered_rules": triggered_rules,
        "filtered_noise_count": noise_count(),
    }


def resolve_quad_context(
    question: str,
    pools: list[dict[str, Any]] | None,
    domains: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """根据已召回候选计算四件套上下文（不修改候选列表）。"""
    safe_pools = [
        pool
        for pool in (pools or [])
        if isinstance(pool, dict) and not is_noise_pool(pool)
    ]
    entity_ids = _entity_ids_for_context(safe_pools, domains)
    matched_groups = match_field_groups(question, entity_ids=entity_ids or None)
    triggered_rules = rule_matcher.match_rules(
        question,
        domains=domains,
        recalled_pools=safe_pools,
        entity_ids=entity_ids or None,
    )
    return {
        "matched_field_groups": matched_groups,
        "triggered_rules": triggered_rules,
        "filtered_noise_count": noise_count(),
    }


def render_grouped_field_view(
    recalled_pools: list[dict[str, Any]] | None,
    *,
    field_groups: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
    matched_groups: list[dict[str, Any]] | None = None,
    include_details: bool = True,
) -> str:
    """将语义字段按“实体 → 字段分组”分层缩进渲染为干净四件套 Prompt 视图。"""
    pools = [
        copy.deepcopy(pool)
        for pool in (recalled_pools or [])
        if isinstance(pool, dict) and not is_noise_pool(pool)
    ]
    if not pools:
        return ""
    if field_groups is None:
        groups = get_field_groups()
    else:
        groups = [
            group
            for raw in field_groups
            if isinstance(raw, dict)
            and (group := normalize_field_group(raw)) is not None
        ]
        groups.sort(key=lambda item: (item["sort_order"], item["group_id"]))
    if entities is None:
        with _LOCK:
            entity_meta_list = [copy.deepcopy(entity) for entity in _ENTITIES]
    else:
        entity_meta_list = [copy.deepcopy(entity) for entity in entities if isinstance(entity, dict)]
    with _LOCK:
        domains = [copy.deepcopy(domain) for domain in _DOMAINS]
    entity_meta_by_id = {
        str(meta.get("entity_id") or "").strip(): meta
        for meta in entity_meta_list
        if str(meta.get("entity_id") or "").strip()
    }
    domain_entity_name = {
        str(domain.get("domain_id") or "").strip(): str(domain.get("entity_name") or "").strip()
        for domain in domains
        if str(domain.get("domain_id") or "").strip()
    }
    matched_group_ids = {
        str(group.get("group_id") or "")
        for group in matched_groups or []
        if isinstance(group, dict) and group.get("group_id")
    }
    group_by_id = {group["group_id"]: group for group in groups}

    entity_order: list[str] = []
    pools_by_entity: dict[str, list[dict[str, Any]]] = {}
    for pool in pools:
        entity_id = str(pool.get("entity_id") or "").strip()
        if not entity_id:
            group_id = str(pool.get("group_id") or "").strip()
            entity_id = (
                str((group_by_id.get(group_id) or {}).get("entity_id") or "").strip()
                or str(pool.get("domain_id") or "").strip()
                or "__default__"
            )
        if entity_id not in pools_by_entity:
            pools_by_entity[entity_id] = []
            entity_order.append(entity_id)
        pools_by_entity[entity_id].append(pool)

    lines: list[str] = []
    for entity_id in entity_order:
        entity_pools = pools_by_entity.get(entity_id) or []
        meta = entity_meta_by_id.get(entity_id) or {}
        entity_name = (
            str(meta.get("entity_name") or meta.get("display_name") or "").strip()
            or domain_entity_name.get(entity_id, "")
            or entity_id
        )
        display_entity_id = entity_id if entity_id != "__default__" else ""
        displayed_id = str(meta.get("entity_id") or display_entity_id or "").strip()
        business_key_name = str(meta.get("business_key_name") or "").strip()
        if not business_key_name:
            for pool in entity_pools:
                pool_name = str(pool.get("pool_name") or "").strip()
                if "代码" in pool_name or str(pool.get("pool_id") or "").endswith("_code"):
                    business_key_name = pool_name
                    break
        header = f"[实体: {entity_name}"
        if displayed_id:
            header += f" ({displayed_id})"
        header += "]"
        if business_key_name:
            header += f"（业务主键: {business_key_name}）"
        lines.append(header)

        grouped: dict[str, list[dict[str, Any]]] = {}
        for pool in entity_pools:
            group_id = str(pool.get("group_id") or "").strip()
            grouped.setdefault(group_id, []).append(pool)

        ordered_group_ids: list[str] = []
        for group in groups:
            group_id = group["group_id"]
            if group_id in grouped and group_id not in ordered_group_ids:
                ordered_group_ids.append(group_id)
        for group_id in grouped:
            if group_id not in ordered_group_ids:
                ordered_group_ids.append(group_id)

        for index, group_id in enumerate(ordered_group_ids):
            branch = "└─" if index == len(ordered_group_ids) - 1 else "├─"
            group_meta = group_by_id.get(group_id) or {}
            group_name = (
                str(group_meta.get("group_name") or "").strip()
                or ("其他" if not group_id else group_id)
            )
            hit_mark = "（命中主题）" if group_id and group_id in matched_group_ids else ""
            group_pools = grouped.get(group_id) or []
            if include_details:
                field_names = ", ".join(
                    str(pool.get("pool_name") or pool.get("pool_id") or "")
                    for pool in group_pools
                )
                lines.append(f"  {branch} {group_name}{hit_mark}: {field_names}")
                detail_prefix = "     " if branch == "└─" else "  │  "
                for pool in group_pools:
                    pool_id = str(pool.get("pool_id") or "")
                    pool_name = str(pool.get("pool_name") or pool_id)
                    parts = [f"{pool_name} ({pool_id})"]
                    desc = str(pool.get("pool_desc") or pool.get("column_comment") or "").strip()
                    if desc:
                        parts.append(desc)
                    parts.append(f"类型:{pool.get('data_type') or 'STRING'}")
                    if pool.get("unit"):
                        parts.append(f"单位:{pool.get('unit')}")
                    if pool.get("is_time_axis"):
                        parts.append("时间轴:是")
                    synonyms = pool.get("synonyms") or []
                    if synonyms:
                        parts.append(f"同义词:{'/'.join(str(item) for item in synonyms)}")
                    enum_values = pool.get("enum_values")
                    if isinstance(enum_values, dict) and enum_values:
                        parts.append(
                            "枚举:"
                            + json.dumps(enum_values, ensure_ascii=False, separators=(",", ":"))
                        )
                    if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA" or pool.get("formula_expr"):
                        parts.append(f"公式:{pool.get('formula_expr') or ''}")
                        deps = pool.get("formula_deps") or []
                        if deps:
                            parts.append(f"公式依赖:{'/'.join(str(item) for item in deps)}")
                    if pool.get("entity_index_key"):
                        parts.append(f"实体索引键:{pool.get('entity_index_key')}")
                    lines.append(f"{detail_prefix}- " + " | ".join(parts))
            else:
                field_names = ", ".join(
                    f"{pool.get('pool_name') or pool.get('pool_id')}({pool.get('pool_id') or ''})"
                    for pool in group_pools
                )
                lines.append(f"  {branch} {group_name}{hit_mark}: {field_names}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Phase 10C：确定性召回白盒轨迹（零额外 LLM 调用）
# ---------------------------------------------------------------------------


def _trace_metadata_snapshot() -> dict[str, Any]:
    """读取实体/分组/业务域/噪声列元数据快照（浅拷贝隔离）。"""
    with _LOCK:
        entities = copy.deepcopy(_ENTITIES)
        groups = copy.deepcopy(_FIELD_GROUPS)
        domains = copy.deepcopy(_DOMAINS)
        noise_pools = copy.deepcopy(_NOISE_POOLS)
        catalog = {
            str(pool.get("pool_id") or ""): copy.deepcopy(pool)
            for pool in _POOLS
            if pool.get("pool_id")
        }
    entity_names: dict[str, str] = {}
    for entity in entities:
        entity_id = str(entity.get("entity_id") or "").strip()
        name = str(
            entity.get("entity_name") or entity.get("display_name") or ""
        ).strip()
        if entity_id and name:
            entity_names[entity_id] = name
    domain_entity_names = {
        str(domain.get("domain_id") or "").strip(): str(
            domain.get("entity_name") or ""
        ).strip()
        for domain in domains
        if str(domain.get("domain_id") or "").strip()
    }
    domain_names = {
        str(domain.get("domain_id") or "").strip(): str(
            domain.get("domain_name") or ""
        ).strip()
        for domain in domains
        if str(domain.get("domain_id") or "").strip()
    }
    group_by_id = {
        str(group.get("group_id") or ""): group
        for group in groups
        if str(group.get("group_id") or "")
    }
    return {
        "entity_names": entity_names,
        "domain_entity_names": domain_entity_names,
        "domain_names": domain_names,
        "group_by_id": group_by_id,
        "noise_pools": noise_pools,
        "catalog": catalog,
    }


def _trace_field_role(pool: dict[str, Any]) -> str:
    """按字段元数据确定性归类语义角色：TIME / FORMULA / METRIC / DIMENSION。"""
    if _parse_bool(pool.get("is_time_axis"), False):
        return "TIME"
    if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA" or pool.get(
        "formula_expr"
    ):
        return "FORMULA"
    data_type = str(pool.get("data_type") or "STRING").upper()
    if data_type in {
        "NUMBER",
        "NUMERIC",
        "DECIMAL",
        "FLOAT",
        "DOUBLE",
        "INTEGER",
        "INT",
        "BIGINT",
    }:
        return "METRIC"
    additivity = str(pool.get("additivity") or "ADDITIVE").upper()
    if additivity in {"NON_ADDITIVE", "SEMI_ADDITIVE_LAST", "SEMI_ADDITIVE_AVG"}:
        return "METRIC"
    return "DIMENSION"


def _trace_filtered_noise(noise_pools: list[dict[str, Any]]) -> dict[str, Any]:
    samples: list[str] = []
    for pool in noise_pools[:10]:
        is_join_only = _parse_bool(pool.get("is_join_only"), False)
        ai_visible = _parse_bool(pool.get("ai_visible"), True)
        if is_join_only:
            tag = "JOIN_ONLY"
        elif not ai_visible:
            tag = "AI 不可见"
        else:
            tag = "已屏蔽"
        pool_id = str(pool.get("pool_id") or "").strip()
        pool_name = str(pool.get("pool_name") or "").strip()
        prefix = pool_name or pool_id
        if prefix and pool_id and prefix != pool_id:
            samples.append(f"{prefix}.{pool_id} ({tag})")
        else:
            samples.append(f"{pool_id or prefix} ({tag})")
    return {"count": len(noise_pools), "samples": samples}


def _trace_rule_reason(
    rule: dict[str, Any],
    *,
    entity_names: dict[str, str],
    domain_names: dict[str, str],
) -> str:
    rule_name = str(rule.get("rule_name") or rule.get("rule_id") or "").strip()
    rule_type = str(rule.get("rule_type") or "").upper()
    trigger_reason = str(rule.get("trigger_reason") or "").strip()
    matched_term = str(rule.get("matched_term") or "").strip()
    entity_id = str(rule.get("entity_id") or "").strip()
    domain_id = str(rule.get("domain_id") or "").strip()
    entity_name = entity_names.get(entity_id) or entity_id
    domain_name = domain_names.get(domain_id) or domain_id
    if trigger_reason == "entity_without_explicit_time":
        return f"命中实体「{entity_name}」默认防坑口径（问句未指定日期）"
    if trigger_reason == "domain_without_explicit_time":
        return f"命中业务域「{domain_name}」默认防坑口径（问句未指定日期）"
    if trigger_reason == "trigger_keyword":
        return f"问句命中触发词「{matched_term}」"
    if trigger_reason == "domain":
        return f"问句命中业务域「{matched_term or domain_name}」口径"
    if trigger_reason == "entity":
        return f"问句命中实体「{matched_term or entity_name}」口径"
    type_label = "默认防坑口径" if rule_type == "DEFAULT_SCOPE" else "业务口径规则"
    return f"触发「{rule_name}」{type_label}"


def _trace_master_reason(raw_text: str, matched_value: str) -> str:
    if raw_text and matched_value and raw_text != matched_value:
        return "命中主数据简称别名"
    return "命中主数据规范值锚定"


def build_recall_trace(
    question: str,
    pools: list[dict[str, Any]] | None,
    *,
    domains: list[dict[str, Any]] | None = None,
    matched_field_groups: list[dict[str, Any]] | None = None,
    triggered_rules: list[dict[str, Any]] | None = None,
    grounding: Any = None,
) -> dict[str, Any]:
    """基于实际命中的检索通道确定性生成 recall_trace（零 LLM 成本）。"""
    q = str(question or "").strip()
    meta = _trace_metadata_snapshot()
    entity_names: dict[str, str] = meta["entity_names"]
    domain_entity_names: dict[str, str] = meta["domain_entity_names"]
    domain_names: dict[str, str] = meta["domain_names"]
    group_by_id: dict[str, dict[str, Any]] = meta["group_by_id"]
    catalog: dict[str, dict[str, Any]] = meta["catalog"]

    domain_entity_names.update(
        {
            str(domain.get("domain_id") or "").strip(): str(
                domain.get("entity_name") or ""
            ).strip()
            for domain in (domains or [])
            if isinstance(domain, dict)
            and str(domain.get("domain_id") or "").strip()
            and str(domain.get("entity_name") or "").strip()
        }
    )

    safe_pools = [
        copy.deepcopy(pool)
        for pool in (pools or [])
        if isinstance(pool, dict) and not is_noise_pool(pool)
    ]
    recalled_ids = {
        str(pool.get("pool_id") or "").strip()
        for pool in safe_pools
        if str(pool.get("pool_id") or "").strip()
    }

    matched_group_by_id: dict[str, dict[str, Any]] = {}
    for group in matched_field_groups or []:
        if not isinstance(group, dict):
            continue
        gid = str(group.get("group_id") or "").strip()
        if gid:
            matched_group_by_id[gid] = group

    def _pool_name(pool_id: str, fallback_pool: dict[str, Any] | None = None) -> str:
        source = fallback_pool or {}
        name = str(source.get("pool_name") or "").strip()
        if name:
            return name
        catalog_pool = catalog.get(pool_id) or {}
        return str(catalog_pool.get("pool_name") or pool_id).strip() or pool_id

    # 1) 值级锚定命中（字典 + 主数据）
    dict_by_pool: dict[str, Any] = {}
    master_by_pool: dict[str, Any] = {}
    value_groundings: list[dict[str, Any]] = []
    seen_value_keys: set[tuple[str, str, str]] = set()
    if grounding is not None:
        raw_dict_matches = getattr(grounding, "dict_matches", None)
        if raw_dict_matches is None and isinstance(grounding, dict):
            raw_dict_matches = grounding.get("dict_matches")
        for match in raw_dict_matches or []:
            pool_id = str(getattr(match, "pool_id", "") or (match.get("pool_id") if isinstance(match, dict) else "") or "").strip()
            if not pool_id:
                continue
            dict_by_pool.setdefault(pool_id, match)
            if recalled_ids and pool_id not in recalled_ids:
                continue
            raw_text = str(getattr(match, "matched_text", "") or (match.get("matched_text") if isinstance(match, dict) else "") or "").strip()
            matched_value = str(
                getattr(match, "display_label", "")
                or getattr(match, "logical_code", "")
                or (match.get("display_label") if isinstance(match, dict) else "")
                or (match.get("logical_code") if isinstance(match, dict) else "")
                or ""
            ).strip()
            key = (pool_id, raw_text, matched_value)
            if key in seen_value_keys:
                continue
            seen_value_keys.add(key)
            value_groundings.append(
                {
                    "raw_text": raw_text,
                    "matched_value": matched_value,
                    "field_name": _pool_name(pool_id),
                    "source": "DICT_VALUE",
                    "reason": "命中标准字典值锚定",
                }
            )
        raw_master_matches = getattr(grounding, "master_matches", None)
        if raw_master_matches is None and isinstance(grounding, dict):
            raw_master_matches = grounding.get("master_matches")
        for match in raw_master_matches or []:
            pool_id = str(
                getattr(match, "resolved_pool_id", "")
                or (match.get("resolved_pool_id") if isinstance(match, dict) else "")
                or ""
            ).strip()
            if not pool_id:
                continue
            master_by_pool.setdefault(pool_id, match)
            if recalled_ids and pool_id not in recalled_ids:
                continue
            raw_text = str(getattr(match, "matched_text", "") or (match.get("matched_text") if isinstance(match, dict) else "") or "").strip()
            matched_value = str(getattr(match, "canonical_value", "") or (match.get("canonical_value") if isinstance(match, dict) else "") or "").strip()
            key = (pool_id, raw_text, matched_value)
            if key in seen_value_keys:
                continue
            seen_value_keys.add(key)
            value_groundings.append(
                {
                    "raw_text": raw_text,
                    "matched_value": matched_value,
                    "field_name": _pool_name(pool_id),
                    "source": "MASTER_VALUE",
                    "reason": _trace_master_reason(raw_text, matched_value),
                }
            )

    # 2) 规则引用字段映射（业务规则通道）
    rule_pool_map: dict[str, dict[str, Any]] = {}
    safe_rules = [rule for rule in (triggered_rules or []) if isinstance(rule, dict)]
    for rule in safe_rules:
        for pool_id in _rule_referenced_pool_ids([rule]):
            rule_pool_map.setdefault(str(pool_id), rule)

    def _entity_info(
        pool: dict[str, Any], group_id: str
    ) -> tuple[str, str, str]:
        group = group_by_id.get(group_id) or matched_group_by_id.get(group_id) or {}
        entity_id = str(pool.get("entity_id") or "").strip() or str(
            group.get("entity_id") or ""
        ).strip()
        domain_id = str(pool.get("domain_id") or "").strip()
        entity_name = (
            entity_names.get(entity_id)
            or domain_entity_names.get(domain_id)
            or entity_id
            or str(group.get("entity_name") or "").strip()
        )
        group_name = str(group.get("group_name") or "").strip()
        return entity_id, entity_name, group_name

    # 3) 实体与召回字段轨迹
    entities: list[dict[str, Any]] = []
    seen_entities: set[str] = set()

    def _add_entity(entity_id: str, entity_name: str) -> None:
        key = entity_id or entity_name
        if not key or key in seen_entities:
            return
        seen_entities.add(key)
        entities.append(
            {
                "entity_id": entity_id or key,
                "entity_name": entity_name or key,
                "reason": "命中语义字段所属主体",
            }
        )

    fields: list[dict[str, Any]] = []
    for index, pool in enumerate(safe_pools):
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id:
            continue
        pool_name = _pool_name(pool_id, pool)
        group_id = str(pool.get("group_id") or "").strip()
        if not group_id:
            for matched_gid, matched_group in matched_group_by_id.items():
                if pool_id in (matched_group.get("pool_ids") or []):
                    group_id = matched_gid
                    break
        entity_id, entity_name, group_name = _entity_info(pool, group_id)
        _add_entity(entity_id, entity_name)
        field_role = _trace_field_role(pool)
        score = _safe_float(
            pool.get("score")
            if pool.get("score") is not None
            else pool.get("rrf_score"),
            0.0,
        )
        matched_by = str(pool.get("matched_by") or "").lower()
        matched_by_parts = {
            part.strip() for part in matched_by.split(",") if part.strip()
        }
        channels = pool.get("channels") if isinstance(pool.get("channels"), dict) else {}
        has_bm25 = (
            "bm25" in channels
            or "bm25" in matched_by_parts
            or "exact" in matched_by_parts
            or pool.get("bm25_score") is not None
        )
        has_vector = (
            "vector" in channels
            or "vector" in matched_by_parts
            or pool.get("vector_score") is not None
            or pool.get("rerank_score") is not None
        )
        exact_hit = _find_exact_match(pool, q) if q else None
        matched_group = matched_group_by_id.get(group_id)
        in_matched_group = bool(
            matched_group
            and pool_id in (matched_group.get("pool_ids") or [])
            and exact_hit is None
        )

        if pool_id in dict_by_pool or pool_id in master_by_pool or pool.get("grounded"):
            match = dict_by_pool.get(pool_id) or master_by_pool.get(pool_id)
            if pool_id in master_by_pool and pool_id not in dict_by_pool:
                source_label = "主数据值"
            else:
                source_label = "标准字典值"
            match_text = ""
            if match is not None:
                match_text = str(
                    getattr(match, "matched_text", "")
                    or (match.get("matched_text") if isinstance(match, dict) else "")
                    or ""
                ).strip()
            raw_text = match_text or str(pool.get("matched_term") or "").strip()
            source_channel = "VALUE_GROUNDING"
            reason = (
                f"问句值「{raw_text}」命中{source_label}，"
                f"自动锁定过滤字段「{pool_name}」"
            )
            if not raw_text:
                reason = f"命中{source_label}锚定，自动锁定过滤字段「{pool_name}」"
        elif matched_by == "business_rule" or pool_id in rule_pool_map:
            rule = rule_pool_map.get(pool_id) or (safe_rules[0] if safe_rules else {})
            rule_name = str(rule.get("rule_name") or rule.get("rule_id") or "").strip()
            source_channel = "BUSINESS_RULE"
            reason = f"触发「{rule_name}」业务口径规则，自动引入「{pool_name}」"
        elif matched_by == "field_group" or in_matched_group:
            source_channel = "GROUP_EXPANSION"
            reason = (
                f"问句命中「{entity_name} · {group_name}」主题分组，打包带出核心字段"
                if entity_name
                else f"问句命中「{group_name or group_id}」主题分组，打包带出核心字段"
            )
        elif _parse_bool(pool.get("graph_completed"), False):
            source_channel = "GRAPH_COMPLETION"
            reason = f"为打通实体关联拓扑，自动补齐主键/关联字段「{pool_name}」"
        elif exact_hit is not None or "exact" in matched_by_parts:
            term = (
                exact_hit[1]
                if exact_hit is not None
                else str(pool.get("matched_term") or pool_name).strip() or pool_name
            )
            if pool.get("bm25_score") is not None:
                bm25_score = _safe_float(pool.get("bm25_score"), score)
            elif isinstance(channels.get("bm25"), dict):
                bm25_score = _safe_float(channels["bm25"].get("score"), score)
            else:
                bm25_score = _safe_float(pool.get("base_score"), score)
            source_channel = "BM25_EXACT"
            reason = f"问句直接命中字段名/同义词「{term}」（BM25 得分 {bm25_score:.2f}）"
        elif has_vector:
            rerank_score = _safe_float(
                pool.get("rerank_score")
                if pool.get("rerank_score") is not None
                else score,
                score,
            )
            source_channel = "VECTOR_RERANK"
            reason = (
                f"语义向量检索与重排召回（综合得分 {rerank_score:.2f}，Top {index + 1}）"
            )
        elif has_bm25:
            term = str(pool.get("matched_term") or pool_name).strip() or pool_name
            bm25_score = _safe_float(
                pool.get("bm25_score")
                if pool.get("bm25_score") is not None
                else score,
                score,
            )
            source_channel = "BM25_EXACT"
            reason = f"问句直接命中字段名/同义词「{term}」（BM25 得分 {bm25_score:.2f}）"
        else:
            if pool.get("rerank_score") is not None or pool.get("rrf_score") is not None:
                rerank_score = _safe_float(pool.get("rerank_score"), score)
                source_channel = "VECTOR_RERANK"
                reason = (
                    f"语义向量检索与重排召回（综合得分 {rerank_score:.2f}，Top {index + 1}）"
                )
            else:
                source_channel = "BM25_EXACT"
                term = str(pool.get("matched_term") or pool_name).strip() or pool_name
                reason = f"问句直接命中字段名/同义词「{term}」（BM25 得分 {score:.2f}）"

        fields.append(
            {
                "pool_id": pool_id,
                "field_name": pool_name,
                "entity_name": entity_name,
                "group_name": group_name,
                "field_role": field_role,
                "source_channel": source_channel,
                "score": round(float(score), 4),
                "reason": reason,
            }
        )

    # 4) 命中分组（含分组主体补充）
    field_groups: list[dict[str, Any]] = []
    seen_groups: set[str] = set()
    for group in matched_field_groups or []:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("group_id") or "").strip()
        if not group_id or group_id in seen_groups:
            continue
        seen_groups.add(group_id)
        meta_group = group_by_id.get(group_id) or {}
        entity_id = str(
            group.get("entity_id") or meta_group.get("entity_id") or ""
        ).strip()
        entity_name = (
            entity_names.get(entity_id)
            or domain_entity_names.get(entity_id)
            or str(group.get("entity_name") or "").strip()
            or entity_id
        )
        if entity_id or entity_name:
            _add_entity(entity_id, entity_name)
        group_name = str(
            group.get("group_name") or meta_group.get("group_name") or group_id
        ).strip()
        matched_term = str(group.get("matched_term") or group_name).strip() or group_name
        field_groups.append(
            {
                "group_id": group_id,
                "group_name": group_name,
                "entity_name": entity_name,
                "reason": f"问句命中分组触发词「{matched_term}」",
            }
        )

    # 5) 触发的业务口径规则
    business_rules: list[dict[str, Any]] = []
    seen_rules: set[str] = set()
    for rule in safe_rules:
        rule_id = str(rule.get("rule_id") or "").strip()
        if rule_id and rule_id in seen_rules:
            continue
        if rule_id:
            seen_rules.add(rule_id)
        business_rules.append(
            {
                "rule_id": rule_id,
                "rule_name": str(rule.get("rule_name") or rule_id).strip(),
                "rule_type": str(rule.get("rule_type") or "").upper(),
                "reason": _trace_rule_reason(
                    rule, entity_names=entity_names, domain_names=domain_names
                ),
            }
        )

    payload = {
        "entities": entities,
        "field_groups": field_groups,
        "fields": fields,
        "value_groundings": value_groundings,
        "business_rules": business_rules,
        "filtered_noise": _trace_filtered_noise(meta["noise_pools"]),
    }
    return RecallTracePayload(**payload).model_dump(mode="json")


def _recall_pools_legacy_base(
    question: str,
    top_k: int = 15,
    domains: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """本地内存混合召回原始实现（未做分组/规则扩充）。"""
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

    # 0. 值级锚定前置：字典精确命中 / 主数据角色锚定的目标语义字段强制置顶提权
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

    # 1. 精确同义词/名称保底命中（命中业务域内语义字段优先，其余按出现位置与词长）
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


def _recall_pools_legacy_with_context(
    question: str,
    top_k: int = 15,
    domains: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    q = str(question or "").strip()
    matched_domains = domains if domains is not None else match_domains(q)
    base_results = _recall_pools_legacy_base(q, top_k=top_k, domains=matched_domains)
    context = _augment_recall_context(q, base_results, matched_domains)
    with _LOCK:
        legacy_catalog = {
            str(pool.get("pool_id") or ""): copy.deepcopy(pool)
            for pool in _POOLS
            if pool.get("pool_id") and not is_noise_pool(pool)
        }
    legacy_grounding = value_grounding_service.ground_question(
        q, catalog=legacy_catalog
    )
    recall_trace = build_recall_trace(
        q,
        context["pools"],
        domains=matched_domains,
        matched_field_groups=context["matched_field_groups"],
        triggered_rules=context["triggered_rules"],
        grounding=legacy_grounding,
    )
    return {
        "pools": context["pools"],
        "domains": matched_domains,
        "triggered_rules": context["triggered_rules"],
        "matched_field_groups": context["matched_field_groups"],
        "filtered_noise_count": context["filtered_noise_count"],
        "recall_trace": recall_trace,
    }


def _recall_pools_legacy(
    question: str,
    top_k: int = 15,
    domains: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """兼容旧接口的本地内存混合召回：精确同义词/名称置顶 + BM25 + 域加权 + 四件套补齐。"""
    if top_k <= 0:
        return []
    return _recall_pools_legacy_with_context(
        question, top_k=top_k, domains=domains
    )["pools"]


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

    # 实体值命中：优先归属 entity_index_key 绑定的语义字段（如产品名称），并同步提权目标代码池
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
    """将值级锚定命中的语义字段构造为最高优先级的 value 分路候选。"""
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
    """确保值级锚定语义字段 100% 进入 Top K 并置于最前列。"""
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

    matched_domains = match_domains(q)
    context = _augment_recall_context(q, list(reranked), matched_domains)
    candidate_pools = context["pools"]
    matched_field_groups = context["matched_field_groups"]
    triggered_rules = context["triggered_rules"]
    filtered_noise_count = context["filtered_noise_count"]

    completed_pools = list(candidate_pools)
    graph_completed: list[dict[str, Any]] = []
    relation_hints: list[str] = []
    relation_hint = ""
    paths: list[list[str]] = []
    if candidate_pools:
        try:
            graph_result = graph_completion.complete_topology(
                candidate_pools,
                question=q,
                pool_catalog=catalog,
                broken_pool_ids=broken_ids,
            )
            completed_pools = graph_result.get("pools") or candidate_pools
            graph_completed = graph_result.get("graph_completed") or []
            relation_hints = graph_result.get("relation_hints") or []
            relation_hint = str(graph_result.get("relation_hint") or "")
            paths = graph_result.get("paths") or []
        except Exception as exc:  # noqa: BLE001 - 图补全失败不阻断召回主链路
            logger.warning("关系网图拓扑补全失败，保留精排结果：%s", exc)

    # 值级锚定语义字段强制置顶，确保目标语义字段 100% 进入 Top K
    completed_pools = _enforce_grounded_pools(
        completed_pools, anchored_ids, catalog, grounding_result
    )
    # 最终防线：任何噪声列都不得进入返回结果
    completed_pools = [
        pool for pool in completed_pools if not is_noise_pool(pool)
    ]

    recall_trace = build_recall_trace(
        q,
        completed_pools,
        domains=matched_domains,
        matched_field_groups=matched_field_groups,
        triggered_rules=triggered_rules,
        grounding=grounding_result,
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
        "matched_domains": matched_domains,
        "triggered_rules": triggered_rules,
        "matched_field_groups": matched_field_groups,
        "filtered_noise_count": filtered_noise_count,
        "recall_trace": recall_trace,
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
    return recall_with_context(question, top_k=top_k, domains=domains)["pools"]


def recall_with_context(
    question: str,
    top_k: int = 15,
    domains: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """召回候选字段并返回完整四件套上下文（实体/分组/规则/噪声过滤数）。"""
    if top_k <= 0:
        return {
            "pools": [],
            "domains": list(domains or []),
            "triggered_rules": [],
            "matched_field_groups": [],
            "filtered_noise_count": noise_count(),
            "recall_trace": build_recall_trace(
                question,
                [],
                domains=domains,
                matched_field_groups=[],
                triggered_rules=[],
                grounding=None,
            ),
        }
    try:
        diagnostics = debug_recall(question, es_index_name=None, top_k=top_k)
        final_results = (
            diagnostics.get("recommended_pools")
            or diagnostics.get("final_results")
            or []
        )
        if final_results:
            return {
                "pools": final_results,
                "domains": diagnostics.get("matched_domains") or list(domains or []),
                "triggered_rules": diagnostics.get("triggered_rules") or [],
                "matched_field_groups": diagnostics.get("matched_field_groups") or [],
                "filtered_noise_count": int(
                    diagnostics.get("filtered_noise_count") or 0
                ),
                "recall_trace": diagnostics.get("recall_trace") or {},
            }
    except Exception as exc:  # noqa: BLE001 - ES 未启用/别名缺失时保持旧召回兼容
        logger.debug("ES 混合召回不可用，回退本地 BM25：%s", exc)
    return _recall_pools_legacy_with_context(
        question, top_k=top_k, domains=domains
    )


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
