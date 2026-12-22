"""Phase 7B 值级锚定与主数据角色消歧服务（纯内存快照 + ES 只读，零数据库直连）。

- 快照热加载：接收 ``cokecatalog`` 下发的 ``dictionaries``、``master_value_sources``、
  ``master_aliases``、``entity_relations``（可选 ``entities`` / ``pools``），
  在内存中构建按词长降序的最长匹配倒排词典；
- 低基数标准字典精确匹配：扫描字典项展示名与同义词（如 ``做多/买进/建仓`` ->
  ``dict_trade_side:BUY / 买入``），产出 ``(matched_text, dict_id, pool_id,
  logical_code, display_label)``；
- 高基数主数据别名反查 + 角色消歧：先经内存别名表 / 规范值 / 实体记录识别标准
  主体值与 ``entity_id``（必要时回退 ES 只读主数据索引），再根据主体绑定的
  ``role_pool_ids`` 与 ``entity_relations.trigger_keywords`` 在问句局部窗口内
  消歧唯一角色；零触发词且存在多角色时标记 ``ambiguous_roles`` 供上层发起
  ``NEED_ROLE_CLARIFICATION``，绝不瞎猜字段。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from typing import Any

from app.models.dsl import (
    DictMatch,
    MasterMatch,
    RoleClarifyOption,
    ValueGroundingResult,
)

logger = logging.getLogger(__name__)

# 主数据本地匹配窗口（围绕实体提及位置的字符半径）
_LOCAL_WINDOW_RADIUS = 16

_LOCK = threading.RLock()
_DICT_TERMS: list[dict[str, Any]] = []
_MASTER_TERMS: list[dict[str, Any]] = []
_ENTITY_ROLE_POOLS: dict[str, list[str]] = {}
_ENTITY_TRIGGERS: dict[str, list[dict[str, Any]]] = {}
_ENTITY_NAMES: dict[str, str] = {}
_POOLS_SNAPSHOT: list[dict[str, Any]] = []
_ENTITIES_SNAPSHOT: list[dict[str, Any]] = []
_HAS_MASTER_CONFIG: bool = False
_ES_UNAVAILABLE_UNTIL: float = 0.0
_ES_FAILURE_COOLDOWN_SECONDS = 30.0

_ASCII_TERM_RE = re.compile(r"^[A-Za-z0-9_]+$")
_CLAUSE_SEPARATORS = "，,。；;！!？?\n"


class ValueGroundingError(RuntimeError):
    """值级锚定异常。"""


# ---------------------------------------------------------------------------
# 通用解析工具
# ---------------------------------------------------------------------------


def _as_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (TypeError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [item.strip() for item in re.split(r"[,，、;；\n]+", text) if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _normalize_pool_meta(raw: dict[str, Any]) -> dict[str, Any]:
    pool = raw or {}
    return {
        "pool_id": str(pool.get("pool_id") or "").strip(),
        "pool_name": str(pool.get("pool_name") or "").strip(),
        "pool_desc": str(pool.get("pool_desc") or "").strip(),
        "synonyms": _as_list(pool.get("synonyms")),
        "column_comment": str(pool.get("column_comment") or "").strip(),
        "dict_id": str(pool.get("dict_id") or "").strip(),
        "entity_id": str(pool.get("entity_id") or "").strip(),
        "enum_values": pool.get("enum_values") if isinstance(pool.get("enum_values"), dict) else {},
    }


def _fallback_catalog_from_recall() -> list[dict[str, Any]]:
    try:
        from app.services import recall_service

        return [
            {
                "pool_id": pool.get("pool_id"),
                "pool_name": pool.get("pool_name"),
                "pool_desc": pool.get("pool_desc"),
                "synonyms": pool.get("synonyms"),
                "column_comment": pool.get("column_comment"),
                "dict_id": pool.get("dict_id"),
                "entity_id": pool.get("entity_id"),
                "enum_values": pool.get("enum_values"),
            }
            for pool in recall_service.get_pools()
        ]
    except Exception:  # noqa: BLE001 - 召回服务不可用时不影响内存锚定主链路
        return []


def _resolve_catalog(
    catalog: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    if isinstance(catalog, dict) and catalog:
        return {
            str(pool_id): _normalize_pool_meta(pool)
            for pool_id, pool in catalog.items()
            if isinstance(pool, dict)
        }
    if isinstance(catalog, list) and catalog:
        return {
            meta["pool_id"]: meta
            for meta in (_normalize_pool_meta(pool) for pool in catalog if isinstance(pool, dict))
            if meta["pool_id"]
        }
    with _LOCK:
        snapshot = list(_POOLS_SNAPSHOT)
    if snapshot:
        return {
            meta["pool_id"]: meta
            for meta in (_normalize_pool_meta(pool) for pool in snapshot if isinstance(pool, dict))
            if meta["pool_id"]
        }
    return {
        meta["pool_id"]: meta
        for meta in (_normalize_pool_meta(pool) for pool in _fallback_catalog_from_recall())
        if meta["pool_id"]
    }


def _find_term_spans(question: str, term: str) -> list[int]:
    """返回 term 在 question 中的全部非重叠出现位置（ASCII 词按词边界匹配）。"""
    if not question or not term:
        return []
    if _ASCII_TERM_RE.match(term):
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])",
            flags=re.IGNORECASE,
        )
        return [match.start() for match in pattern.finditer(question)]
    spans: list[int] = []
    lowered_q = question.lower()
    lowered_t = term.lower()
    start = 0
    while True:
        pos = lowered_q.find(lowered_t, start)
        if pos < 0:
            break
        spans.append(pos)
        start = pos + len(lowered_t)
    return spans


def _select_longest_non_overlapping(
    question: str, terms: list[dict[str, Any]]
) -> list[tuple[int, dict[str, Any]]]:
    """按词长降序执行最长匹配：先长后短、同长按出现位置，避免短词覆盖长词。"""
    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    for ordering, term_record in enumerate(terms):
        term = str(term_record.get("term") or "").strip()
        if len(term) < 2:
            continue
        for pos in _find_term_spans(question, term):
            candidates.append((-len(term), pos, str(ordering), term_record))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    occupied: list[tuple[int, int]] = []
    selected: list[tuple[int, dict[str, Any]]] = []
    for neg_len, pos, _ordering, record in candidates:
        end = pos + (-neg_len)
        if any(not (end <= start or pos >= stop) for start, stop in occupied):
            continue
        occupied.append((pos, end))
        selected.append((pos, record))
    selected.sort(key=lambda item: item[0])
    return selected


# ---------------------------------------------------------------------------
# 快照热加载
# ---------------------------------------------------------------------------


def reload_snapshot(
    *,
    dictionaries: list[dict[str, Any]] | None = None,
    master_value_sources: list[dict[str, Any]] | None = None,
    master_aliases: list[dict[str, Any]] | None = None,
    entity_relations: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
    pools: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """线程安全热刷新值级锚定内存快照，返回词条与角色配置统计。"""
    dict_terms: list[dict[str, Any]] = []
    for dictionary in dictionaries or []:
        if not isinstance(dictionary, dict):
            continue
        dict_id = str(dictionary.get("dict_id") or "").strip()
        if not dict_id:
            continue
        for item in dictionary.get("items") or []:
            if not isinstance(item, dict):
                continue
            logical_code = str(item.get("logical_code") or "").strip()
            if not logical_code:
                continue
            display_label = str(item.get("display_label") or logical_code).strip()
            terms: list[str] = []
            for candidate in [display_label, *_as_list(item.get("synonyms")), logical_code]:
                text = str(candidate or "").strip()
                if text and text not in terms:
                    terms.append(text)
            for term in terms:
                dict_terms.append(
                    {
                        "term": term,
                        "dict_id": dict_id,
                        "logical_code": logical_code,
                        "display_label": display_label,
                    }
                )

    pool_catalog = {
        meta["pool_id"]: meta
        for meta in (_normalize_pool_meta(pool) for pool in (pools or []) if isinstance(pool, dict))
        if meta["pool_id"]
    }

    entity_role_pools: dict[str, list[str]] = {}
    for source in master_value_sources or []:
        if not isinstance(source, dict):
            continue
        entity_id = str(source.get("entity_id") or "").strip()
        if not entity_id:
            continue
        bucket = entity_role_pools.setdefault(entity_id, [])
        for pool_id in _as_list(source.get("role_pool_ids")):
            if pool_id and pool_id not in bucket:
                bucket.append(pool_id)

    master_terms: list[dict[str, Any]] = []

    def _add_master_term(term: str, entity_id: str, canonical_value: str) -> None:
        text = str(term or "").strip()
        canonical = str(canonical_value or "").strip()
        if len(text) < 2 or len(canonical) < 2:
            return
        master_terms.append(
            {
                "term": text,
                "entity_id": entity_id,
                "canonical_value": canonical,
            }
        )

    for alias in master_aliases or []:
        if not isinstance(alias, dict):
            continue
        entity_id = str(alias.get("entity_id") or "").strip()
        alias_text = str(alias.get("alias_text") or "").strip()
        canonical_value = str(alias.get("canonical_value") or "").strip()
        if not alias_text or not canonical_value:
            continue
        _add_master_term(alias_text, entity_id, canonical_value)
        # 规范值本身也直接可被问句命中（如“招商银行股份有限公司”）
        _add_master_term(canonical_value, entity_id, canonical_value)

    entity_names: dict[str, str] = {}
    for entity in entities or []:
        if not isinstance(entity, dict):
            continue
        entity_id = str(
            entity.get("entity_id") or entity.get("entity_index_key") or ""
        ).strip()
        if not entity_id:
            continue
        entity_name = str(
            entity.get("entity_name") or entity.get("display_name") or ""
        ).strip()
        if entity_name:
            entity_names[entity_id] = entity_name
        for record in entity.get("records") or []:
            if not isinstance(record, dict):
                continue
            name = str(record.get("name") or "").strip()
            if not name:
                continue
            for term in [name, *_as_list(record.get("aliases"))]:
                _add_master_term(term, entity_id, name)

    entity_triggers: dict[str, list[dict[str, Any]]] = {}
    for relation in entity_relations or []:
        if not isinstance(relation, dict):
            continue
        if relation.get("is_active") is False:
            continue
        source_id = str(relation.get("source_entity_id") or "").strip()
        target_id = str(relation.get("target_entity_id") or "").strip()
        keywords = _as_list(relation.get("trigger_keywords"))
        if not keywords:
            continue
        base = {
            "relation_id": str(relation.get("relation_id") or ""),
            "relation_label": str(relation.get("relation_label") or ""),
            "cardinality": str(relation.get("cardinality") or ""),
        }
        for entity_id, side, counterpart in (
            (source_id, "source", target_id),
            (target_id, "target", source_id),
        ):
            if not entity_id:
                continue
            bucket = entity_triggers.setdefault(entity_id, [])
            for keyword in keywords:
                if not keyword:
                    continue
                bucket.append(
                    {
                        **base,
                        "keyword": keyword,
                        "side": side,
                        "counterpart_entity_id": counterpart,
                    }
                )

    for entity in entities or []:
        if isinstance(entity, dict) and entity.get("records"):
            has_entity_records = True
            break
    else:
        has_entity_records = False
    has_master_config = bool(master_aliases or master_value_sources or has_entity_records)

    with _LOCK:
        global _DICT_TERMS, _MASTER_TERMS, _ENTITY_ROLE_POOLS, _ENTITY_TRIGGERS
        global _ENTITY_NAMES, _POOLS_SNAPSHOT, _ENTITIES_SNAPSHOT, _HAS_MASTER_CONFIG
        global _ES_UNAVAILABLE_UNTIL
        _DICT_TERMS = dict_terms
        _MASTER_TERMS = master_terms
        _ENTITY_ROLE_POOLS = entity_role_pools
        _ENTITY_TRIGGERS = entity_triggers
        _ENTITY_NAMES = entity_names
        _POOLS_SNAPSHOT = [
            copy.deepcopy(pool) for pool in (pools or []) if isinstance(pool, dict)
        ]
        _ENTITIES_SNAPSHOT = [
            copy.deepcopy(entity) for entity in (entities or []) if isinstance(entity, dict)
        ]
        _HAS_MASTER_CONFIG = has_master_config
        _ES_UNAVAILABLE_UNTIL = 0.0
        if pools:
            for pool_id, meta in pool_catalog.items():
                if meta.get("entity_id") and not entity_role_pools.get(meta["entity_id"]):
                    entity_role_pools.setdefault(meta["entity_id"], []).append(pool_id)

    return {
        "dict_terms": len(dict_terms),
        "master_terms": len(master_terms),
        "role_entities": len(entity_role_pools),
        "trigger_entities": len(entity_triggers),
    }


def clear_snapshot() -> None:
    """清空值级锚定内存快照（测试隔离用）。"""
    reload_snapshot(
        dictionaries=[],
        master_value_sources=[],
        master_aliases=[],
        entity_relations=[],
        entities=[],
        pools=[],
    )


def get_snapshot_summary() -> dict[str, int]:
    with _LOCK:
        return {
            "dict_terms": len(_DICT_TERMS),
            "master_terms": len(_MASTER_TERMS),
            "role_entities": len(_ENTITY_ROLE_POOLS),
            "trigger_entities": len(_ENTITY_TRIGGERS),
        }


# ---------------------------------------------------------------------------
# 字典归属语义字段解析
# ---------------------------------------------------------------------------


def _dict_pool_ids(
    dict_id: str,
    logical_code: str,
    display_label: str,
    catalog: dict[str, dict[str, Any]],
) -> list[str]:
    """按 dict_id 绑定优先、枚举值兜底解析字典项归属的语义字段。"""
    bound = [
        pool_id
        for pool_id, pool in catalog.items()
        if pool.get("dict_id") and pool.get("dict_id") == dict_id
    ]
    if bound:
        return bound
    matched: list[str] = []
    for pool_id, pool in catalog.items():
        enum_values = pool.get("enum_values")
        if not isinstance(enum_values, dict):
            continue
        for label, code in enum_values.items():
            label_text = str(label or "").strip()
            code_text = str(code or "").strip()
            if code_text == logical_code or label_text in {display_label}:
                if pool_id not in matched:
                    matched.append(pool_id)
                break
    return matched


def _resolve_dict_pool_id(
    dict_id: str,
    logical_code: str,
    display_label: str,
    catalog: dict[str, dict[str, Any]],
) -> str:
    pool_ids = _dict_pool_ids(dict_id, logical_code, display_label, catalog)
    return pool_ids[0] if pool_ids else ""


# ---------------------------------------------------------------------------
# 低基数标准字典精确匹配
# ---------------------------------------------------------------------------


def match_dictionaries(
    question: str,
    catalog: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """扫描问句中的标准字典展示名/同义词，最长匹配产出确定性字典锚定结果。"""
    q = str(question or "").strip()
    if not q:
        return []
    with _LOCK:
        terms = copy.deepcopy(_DICT_TERMS)
    if not terms:
        return []
    resolved_catalog = _resolve_catalog(catalog)
    matches: list[dict[str, str]] = []
    seen: set[tuple[int, str, str]] = set()
    for pos, record in _select_longest_non_overlapping(q, terms):
        dict_id = str(record.get("dict_id") or "")
        logical_code = str(record.get("logical_code") or "")
        display_label = str(record.get("display_label") or logical_code)
        dedupe = (pos, dict_id, logical_code)
        if dedupe in seen:
            continue
        seen.add(dedupe)
        matched_text = q[pos : pos + len(str(record.get("term") or ""))]
        matches.append(
            {
                "matched_text": matched_text,
                "dict_id": dict_id,
                "pool_id": _resolve_dict_pool_id(
                    dict_id, logical_code, display_label, resolved_catalog
                ),
                "logical_code": logical_code,
                "display_label": display_label,
            }
        )
    return matches


# ---------------------------------------------------------------------------
# 主数据角色消歧
# ---------------------------------------------------------------------------


def _pool_role_label(pool_id: str, catalog: dict[str, dict[str, Any]]) -> str:
    pool = catalog.get(pool_id) or {}
    return str(pool.get("pool_name") or pool_id).strip() or pool_id


def _keyword_pool_score(keyword: str, pool: dict[str, Any]) -> int:
    kw = str(keyword or "").strip().lower()
    if not kw:
        return 0
    pool_name = str(pool.get("pool_name") or "").strip().lower()
    synonyms = [str(item).strip().lower() for item in pool.get("synonyms") or [] if str(item).strip()]
    desc = str(pool.get("pool_desc") or "").strip().lower()
    comment = str(pool.get("column_comment") or "").strip().lower()
    pool_id = str(pool.get("pool_id") or "").strip().lower()
    if kw == pool_name or kw in synonyms:
        return 100 + len(kw)
    if kw in pool_name:
        return 80 + len(kw)
    if len(pool_name) >= 2 and pool_name in kw:
        return 75 + len(pool_name)
    if any(kw in syn or (len(syn) >= 2 and syn in kw) for syn in synonyms):
        return 60 + len(kw)
    if kw in desc or kw in comment:
        return 40 + len(kw)
    if kw in pool_id:
        return 30 + len(kw)
    return 0


def _role_pool_for_keyword(
    keyword: str,
    role_pool_ids: list[str],
    catalog: dict[str, dict[str, Any]],
) -> str | None:
    scored: list[tuple[int, str]] = []
    for pool_id in role_pool_ids:
        pool = catalog.get(pool_id) or {"pool_id": pool_id}
        score = _keyword_pool_score(keyword, pool)
        if score > 0:
            scored.append((score, pool_id))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def _role_option(pool_id: str, catalog: dict[str, dict[str, Any]]) -> dict[str, str]:
    pool = catalog.get(pool_id) or {}
    pool_name = str(pool.get("pool_name") or pool_id).strip() or pool_id
    desc = str(pool.get("pool_desc") or "").strip()
    label = f"作为{pool_name}"
    if desc:
        label = f"{label}（{desc}）"
    return {"pool_id": pool_id, "label": label}


def _local_window(question: str, span_start: int, span_end: int) -> tuple[int, int]:
    """围绕命中位置提取局部窗口：优先按标点截取所在子句，再限制半径。"""
    clause_start = 0
    for sep in _CLAUSE_SEPARATORS:
        idx = question.rfind(sep, 0, span_start)
        if idx >= 0:
            clause_start = max(clause_start, idx + 1)
    clause_end = len(question)
    for sep in _CLAUSE_SEPARATORS:
        idx = question.find(sep, span_end)
        if idx >= 0:
            clause_end = min(clause_end, idx)
    window_start = max(clause_start, span_start - _LOCAL_WINDOW_RADIUS)
    window_end = min(clause_end, span_end + _LOCAL_WINDOW_RADIUS)
    if window_start >= window_end:
        return max(0, span_start - _LOCAL_WINDOW_RADIUS), min(
            len(question), span_end + _LOCAL_WINDOW_RADIUS
        )
    return window_start, window_end


def _resolve_roles_for_entity(
    question: str,
    span_start: int,
    span_end: int,
    entity_id: str,
    role_pool_ids: list[str],
    catalog: dict[str, dict[str, Any]],
    triggers: list[dict[str, Any]],
) -> tuple[str | None, str | None, str | None, list[dict[str, str]]]:
    """返回 (resolved_pool_id, resolved_role_label, trigger_keyword, ambiguous_roles)。"""
    if not role_pool_ids:
        return None, None, None, []
    if len(role_pool_ids) == 1:
        pool_id = role_pool_ids[0]
        return pool_id, _pool_role_label(pool_id, catalog), None, []

    all_options = [_role_option(pool_id, catalog) for pool_id in role_pool_ids]
    keyword_pool_map: dict[str, str] = {}
    for trigger in triggers:
        keyword = str(trigger.get("keyword") or "").strip()
        if not keyword or keyword in keyword_pool_map:
            continue
        pool_id = _role_pool_for_keyword(keyword, role_pool_ids, catalog)
        if pool_id:
            keyword_pool_map[keyword] = pool_id
    # 语义字段自身名称/同义词也作为直接角色线索（如“托管行/发行主体”直接出现在问句）
    for pool_id in role_pool_ids:
        pool = catalog.get(pool_id) or {}
        for cue in [pool.get("pool_name"), *_as_list(pool.get("synonyms"))]:
            text = str(cue or "").strip()
            if len(text) >= 2:
                keyword_pool_map.setdefault(text, pool_id)

    window_start, window_end = _local_window(question, span_start, span_end)
    window_text = question[window_start:window_end]
    if not window_text:
        return None, None, None, all_options

    hit_by_pool: dict[str, tuple[int, int, str]] = {}
    for keyword, pool_id in keyword_pool_map.items():
        if len(keyword) < 2:
            continue
        for local_pos in _find_term_spans(window_text, keyword):
            abs_pos = window_start + local_pos
            abs_end = abs_pos + len(keyword)
            # 触发词与实体提及重叠时不作为角色线索
            if not (abs_end <= span_start or abs_pos >= span_end):
                continue
            distance = min(abs(abs_pos - span_start), abs(abs_end - span_end))
            candidate = (distance, -len(keyword), keyword)
            existing = hit_by_pool.get(pool_id)
            if existing is None or candidate < existing:
                hit_by_pool[pool_id] = candidate
    if not hit_by_pool:
        return None, None, None, all_options

    ranked = sorted(
        ((distance, neg_len, pool_id, keyword) for pool_id, (distance, neg_len, keyword) in hit_by_pool.items()),
        key=lambda item: (item[0], item[1], item[2]),
    )
    best = ranked[0]
    if len(ranked) > 1 and ranked[1][0] == best[0] and ranked[1][1] == best[1]:
        tied_pools = {item[2] for item in ranked if item[0] == best[0] and item[1] == best[1]}
        tied_options = [
            _role_option(pool_id, catalog)
            for pool_id in role_pool_ids
            if pool_id in tied_pools
        ]
        return None, None, None, tied_options or all_options
    resolved_pool_id = best[2]
    trigger_keyword = best[3]
    return (
        resolved_pool_id,
        _pool_role_label(resolved_pool_id, catalog),
        trigger_keyword,
        [],
    )


# ---------------------------------------------------------------------------
# 高基数主数据别名反查
# ---------------------------------------------------------------------------


def _es_master_lookup(question: str) -> list[dict[str, Any]]:
    """ES 主数据索引只读兜底检索（无 ES / 索引不存在时静默返回空列表）。"""
    global _ES_UNAVAILABLE_UNTIL
    now = time.monotonic()
    with _LOCK:
        if now < _ES_UNAVAILABLE_UNTIL:
            return []
    try:
        from app.config import get_settings
        from elasticsearch import Elasticsearch, NotFoundError

        settings = get_settings()
        url = (
            getattr(settings, "ELASTICSEARCH_URL", "")
            or "http://127.0.0.1:9200"
        ).strip()
        tokens = [
            token
            for token in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", question or "")
        ]
        if not tokens:
            return []
        should: list[dict[str, Any]] = []
        for token in tokens[:12]:
            escaped = token.replace("\\", "\\\\").replace("*", "\\*").replace("?", "\\?")
            should.append(
                {
                    "wildcard": {
                        "name": {
                            "value": f"*{escaped}*",
                            "case_insensitive": True,
                            "boost": 3.0,
                        }
                    }
                }
            )
            should.append(
                {
                    "wildcard": {
                        "aliases": {
                            "value": f"*{escaped}*",
                            "case_insensitive": True,
                            "boost": 2.0,
                        }
                    }
                }
            )
        client = Elasticsearch(hosts=[url], request_timeout=1.0, max_retries=0)
        try:
            response = client.search(
                index="chatbi_master_value_*",
                query={"bool": {"should": should, "minimum_should_match": 1}},
                size=10,
                source=True,
            )
        except NotFoundError:
            with _LOCK:
                _ES_UNAVAILABLE_UNTIL = time.monotonic() + 15.0
            return []
        except Exception:  # noqa: BLE001 - ES 不可用不阻断锚定
            with _LOCK:
                _ES_UNAVAILABLE_UNTIL = time.monotonic() + _ES_FAILURE_COOLDOWN_SECONDS
            return []
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        hits = (response.get("hits") or {}).get("hits") or []
        with _LOCK:
            _ES_UNAVAILABLE_UNTIL = 0.0
        results: list[dict[str, Any]] = []
        question_lower = question.lower()
        for hit in hits:
            source = hit.get("_source") or {}
            canonical = str(
                source.get("canonical_value")
                or source.get("name")
                or source.get("value")
                or ""
            ).strip()
            if not canonical:
                continue
            terms = [canonical, *_as_list(source.get("aliases"))]
            matched_text = next(
                (
                    term
                    for term in sorted(
                        [item for item in terms if len(item) >= 2],
                        key=len,
                        reverse=True,
                    )
                    if term.lower() in question_lower
                ),
                None,
            )
            if matched_text is None:
                continue
            results.append(
                {
                    "matched_text": matched_text,
                    "entity_id": str(source.get("entity_id") or "").strip(),
                    "canonical_value": canonical,
                }
            )
        return results
    except Exception as exc:  # noqa: BLE001
        logger.debug("ES 主数据索引只读检索失败：%s", exc)
        return []


def match_master_entities(
    question: str,
    catalog: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
    *,
    enable_es: bool = True,
) -> list[dict[str, Any]]:
    """识别问句中的主数据主体值并完成角色绑定/歧义标记。"""
    q = str(question or "").strip()
    if not q:
        return []
    with _LOCK:
        terms = copy.deepcopy(_MASTER_TERMS)
        entity_role_pools = copy.deepcopy(_ENTITY_ROLE_POOLS)
        entity_triggers = copy.deepcopy(_ENTITY_TRIGGERS)
        has_master_config = _HAS_MASTER_CONFIG
    resolved_catalog = _resolve_catalog(catalog)

    candidates: list[tuple[int, str, str, str]] = []
    for pos, record in _select_longest_non_overlapping(q, terms):
        candidates.append(
            (
                pos,
                str(record.get("entity_id") or ""),
                str(record.get("canonical_value") or ""),
                q[pos : pos + len(str(record.get("term") or ""))],
            )
        )
    if not candidates and enable_es and has_master_config:
        for item in _es_master_lookup(q):
            matched_text = str(item.get("matched_text") or "")
            pos = q.lower().find(matched_text.lower()) if matched_text else -1
            candidates.append(
                (
                    pos if pos >= 0 else 0,
                    str(item.get("entity_id") or ""),
                    str(item.get("canonical_value") or ""),
                    matched_text,
                )
            )

    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for pos, entity_id, canonical_value, matched_text in sorted(
        candidates, key=lambda item: item[0]
    ):
        dedupe = (entity_id, canonical_value, matched_text)
        if dedupe in seen:
            continue
        seen.add(dedupe)
        role_pool_ids = list(entity_role_pools.get(entity_id) or [])
        triggers = list(entity_triggers.get(entity_id) or [])
        resolved_pool_id, role_label, trigger_keyword, ambiguous = (
            _resolve_roles_for_entity(
                q,
                pos,
                pos + len(matched_text),
                entity_id,
                role_pool_ids,
                resolved_catalog,
                triggers,
            )
        )
        results.append(
            {
                "matched_text": matched_text,
                "entity_id": entity_id,
                "canonical_value": canonical_value,
                "resolved_pool_id": resolved_pool_id,
                "resolved_role_label": role_label,
                "trigger_keyword": trigger_keyword,
                "ambiguous_roles": ambiguous,
            }
        )
    return results


# ---------------------------------------------------------------------------
# 上层编排辅助：统一锚定结果、澄清事件、Prompt 强提示与字段提权
# ---------------------------------------------------------------------------


def ground_question(
    question: str,
    catalog: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
    *,
    enable_es: bool = True,
) -> ValueGroundingResult:
    """执行低基数字典 + 高基数主数据完整值级锚定。"""
    dict_matches = [DictMatch(**item) for item in match_dictionaries(question, catalog)]
    master_matches = [
        MasterMatch(**item) for item in match_master_entities(question, catalog, enable_es=enable_es)
    ]
    return ValueGroundingResult(
        dict_matches=dict_matches,
        master_matches=master_matches,
    )


def ground_question_dict(
    question: str,
    catalog: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return ground_question(question, catalog).model_dump(mode="json")


def apply_history_constraints(
    grounding: ValueGroundingResult,
    previous_dsl: Any,
) -> ValueGroundingResult:
    """用多轮历史 DSL 引用字段消解角色歧义（仅当历史唯一引用某个候选角色池时）。"""
    if not grounding.master_matches or previous_dsl is None:
        return grounding
    if isinstance(previous_dsl, str):
        try:
            previous_payload = json.loads(previous_dsl)
        except json.JSONDecodeError:
            return grounding
    elif isinstance(previous_dsl, dict):
        previous_payload = previous_dsl
    else:
        return grounding
    referenced_pools: set[str] = set()

    def _collect(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("pool_id", "time_pool_id"):
                value = node.get(key)
                if isinstance(value, str) and value:
                    referenced_pools.add(value)
            for key in ("partition_by",):
                values = node.get(key)
                if isinstance(values, list):
                    for item in values:
                        if isinstance(item, str) and item:
                            referenced_pools.add(item)
            for value in node.values():
                _collect(value)
        elif isinstance(node, list):
            for item in node:
                _collect(item)

    _collect(previous_payload)
    if not referenced_pools:
        return grounding
    updated = grounding.model_copy(deep=True)
    catalog = _resolve_catalog(None)
    for match in updated.master_matches:
        if match.resolved_pool_id or not match.ambiguous_roles:
            continue
        candidates = [option.pool_id for option in match.ambiguous_roles]
        hits = [pool_id for pool_id in candidates if pool_id in referenced_pools]
        if len(hits) == 1:
            match.resolved_pool_id = hits[0]
            match.resolved_role_label = _pool_role_label(hits[0], catalog)
            match.ambiguous_roles = []
    return updated


def get_role_clarification(grounding: ValueGroundingResult | None) -> dict[str, Any] | None:
    """从锚定结果中提取角色澄清事件内容；无歧义返回 None。"""
    if grounding is None:
        return None
    ambiguous = grounding.ambiguous_master_matches()
    if not ambiguous:
        return None
    first = ambiguous[0]
    with _LOCK:
        entity_name = _ENTITY_NAMES.get(first.entity_id, "")
    prefix = f"识别到{entity_name}" if entity_name else "识别到主体"
    role_options = [
        option.model_dump(mode="json") if hasattr(option, "model_dump") else dict(option)
        for option in first.ambiguous_roles
    ]
    return {
        "status": "NEED_ROLE_CLARIFICATION",
        "entity_value": first.canonical_value,
        "message": f"{prefix}「{first.canonical_value}」，请确认您想查询的角色：",
        "role_options": role_options,
    }


def anchored_pool_ids(
    grounding: ValueGroundingResult | None,
    catalog: dict[str, dict[str, Any]] | list[dict[str, Any]] | None = None,
) -> list[str]:
    """返回值级锚定命中的全部目标语义字段 ID（供混合召回强制提权）。"""
    if grounding is None:
        return []
    resolved_catalog = _resolve_catalog(catalog)
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(pool_id: str) -> None:
        if pool_id and pool_id not in seen:
            seen.add(pool_id)
            ordered.append(pool_id)

    for match in grounding.dict_matches:
        _add(match.pool_id)
        for pool_id in _dict_pool_ids(
            match.dict_id, match.logical_code, match.display_label, resolved_catalog
        ):
            _add(pool_id)
    for match in grounding.master_matches:
        if match.resolved_pool_id:
            _add(match.resolved_pool_id)
    return ordered


def build_grounded_conditions(grounding: ValueGroundingResult | None) -> list[dict[str, Any]]:
    """将锚定结论转换为 QueryDSL filters 条件（字典写标准逻辑码，主数据写规范值）。"""
    if grounding is None:
        return []
    conditions: list[dict[str, Any]] = []
    dict_by_pool: dict[str, list[str]] = {}
    for match in grounding.dict_matches:
        if not match.pool_id:
            continue
        values = dict_by_pool.setdefault(match.pool_id, [])
        if match.logical_code and match.logical_code not in values:
            values.append(match.logical_code)
    for pool_id, values in dict_by_pool.items():
        if not values:
            continue
        conditions.append(
            {
                "pool_id": pool_id,
                "agg": "NONE",
                "op": "EQ" if len(values) == 1 else "IN",
                "value": values,
            }
        )
    for match in grounding.master_matches:
        if match.resolved_pool_id and match.canonical_value:
            conditions.append(
                {
                    "pool_id": match.resolved_pool_id,
                    "agg": "NONE",
                    "op": "EQ",
                    "value": [match.canonical_value],
                }
            )
    return conditions


def build_prompt_hint(grounding: ValueGroundingResult | None) -> str:
    """生成写入 Prompt 的高置信度值级锚定强提示。"""
    if grounding is None:
        return ""
    lines: list[str] = []
    for match in grounding.dict_matches:
        lines.append(
            f"- 标准字典锚定：问句“{match.matched_text}” -> 语义字段 {match.pool_id} = "
            f"标准逻辑码 {match.logical_code}（展示名：{match.display_label}，字典 {match.dict_id}）"
        )
    for match in grounding.master_matches:
        if match.resolved_pool_id:
            trigger = f"，触发词“{match.trigger_keyword}”" if match.trigger_keyword else ""
            lines.append(
                f"- 主数据锚定：问句“{match.matched_text}” -> 语义字段 {match.resolved_pool_id} = "
                f"规范值 “{match.canonical_value}”（实体 {match.entity_id}，角色 {match.resolved_role_label}{trigger}）"
            )
        elif match.ambiguous_roles:
            options = "、".join(f"{opt.pool_id}({opt.label})" for opt in match.ambiguous_roles)
            lines.append(
                f"- 待消歧多角色主体：“{match.matched_text}” -> {match.canonical_value}，候选角色：{options}"
            )
    if not lines:
        return ""
    return "【值级锚定高置信度线索（必须严格采用，禁止改写或忽略）】\n" + "\n".join(lines)


__all__ = [
    "ValueGroundingError",
    "reload_snapshot",
    "clear_snapshot",
    "get_snapshot_summary",
    "match_dictionaries",
    "match_master_entities",
    "ground_question",
    "ground_question_dict",
    "apply_history_constraints",
    "get_role_clarification",
    "anchored_pool_ids",
    "build_grounded_conditions",
    "build_prompt_hint",
]
