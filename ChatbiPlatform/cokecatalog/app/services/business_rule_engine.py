"""Phase 10B Task 2：业务口径规则引擎（元数据侧确定性匹配与强制执行辅助）。

- 复用 meta_business_rule 快照，支持 NAMED_FILTER / DEFAULT_SCOPE / TERM_CONVENTION；
- 提供规则匹配、结构化过滤/时间范围抽取、缺失条件判定与 CaliberCard 透出载荷；
- 纯内存计算，不直连业务数仓执行 SQL。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

RULE_TYPE_LABELS = {
    "NAMED_FILTER": "命名筛选",
    "DEFAULT_SCOPE": "默认防坑",
    "TERM_CONVENTION": "术语口径",
}
RULE_TYPE_ORDER = ("NAMED_FILTER", "DEFAULT_SCOPE", "TERM_CONVENTION")

_DATE_PART = r"(?<!\d)\d{4}[-/.年]\d{1,2}(?:[-/.月]\d{1,2})?"
_MONTH_DAY = r"(?<!\d)\d{1,2}月\d{1,2}[日号]"
_EXPLICIT_DATE_RE = re.compile(rf"{_DATE_PART}|{_MONTH_DAY}")
_RELATIVE_TIME_RE = re.compile(
    r"(?:近|最近|过去|前)\s*[一二三四五六七八九十两\d]+\s*个?\s*(?:交易)?(?:日|天|周|月|季|年)"
)
_EXPLICIT_TIME_CUES = (
    "今天",
    "今日",
    "昨天",
    "昨日",
    "前天",
    "明天",
    "本周",
    "上周",
    "下周",
    "本月",
    "上月",
    "下月",
    "本季度",
    "上季度",
    "下季度",
    "本年度",
    "上年度",
    "今年",
    "去年",
    "明年",
    "年初至今",
    "今年以来",
    "截至",
    "截止",
    "以来",
    "上半年",
    "下半年",
    "ytd",
)


def _as_bool(value: Any, default: bool = False) -> bool:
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


def _parse_keywords(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            parsed = [
                item.strip()
                for item in re.split(r"[,，、;；\n]+", text)
                if item.strip()
            ]
        value = parsed if isinstance(parsed, list) else []
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    for item in value:
        word = str(item).strip()
        if word and word not in result:
            result.append(word)
    return result


def _parse_expr(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def normalize_rule(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    rule_id = str(raw.get("rule_id") or "").strip()
    rule_type = str(raw.get("rule_type") or "").strip().upper()
    if not rule_id or rule_type not in RULE_TYPE_ORDER:
        return None
    record = {
        "rule_id": rule_id,
        "rule_name": str(raw.get("rule_name") or "").strip(),
        "rule_type": rule_type,
        "type_label": RULE_TYPE_LABELS.get(rule_type, rule_type),
        "domain_id": str(raw.get("domain_id") or "").strip() or None,
        "entity_id": str(raw.get("entity_id") or "").strip() or None,
        "trigger_keywords": _parse_keywords(raw.get("trigger_keywords")),
        "filter_expr_json": _parse_expr(raw.get("filter_expr_json")),
        "rule_prompt_text": str(raw.get("rule_prompt_text") or "").strip(),
        "is_active": _as_bool(raw.get("is_active"), True),
    }
    for extra in ("matched_term", "trigger_reason"):
        if raw.get(extra):
            record[extra] = raw[extra]
    return record


def normalize_rules(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in rows or []:
        rule = normalize_rule(raw)
        if rule is None or rule["rule_id"] in seen:
            continue
        seen.add(rule["rule_id"])
        result.append(rule)
    result.sort(
        key=lambda item: (
            RULE_TYPE_ORDER.index(item["rule_type"])
            if item["rule_type"] in RULE_TYPE_ORDER
            else 99,
            item["rule_id"],
        )
    )
    return result


def has_explicit_time_condition(question: str) -> bool:
    q = str(question or "").strip()
    if not q:
        return False
    if _EXPLICIT_DATE_RE.search(q):
        return True
    if _RELATIVE_TIME_RE.search(q):
        return True
    lowered = q.lower()
    return any(cue.lower() in lowered for cue in _EXPLICIT_TIME_CUES)


def _find_keyword(question: str, keywords: list[str]) -> str | None:
    q_lower = str(question or "").casefold()
    best: tuple[int, int, str] | None = None
    for keyword in keywords:
        term = str(keyword or "").strip()
        if not term:
            continue
        position = q_lower.find(term.casefold())
        if position < 0:
            continue
        candidate = (position, -len(term), term)
        if best is None or candidate < best:
            best = candidate
    return best[2] if best else None


def match_rules(
    question: str,
    rules: list[dict[str, Any]] | None,
    *,
    pools: dict[str, dict[str, Any]] | None = None,
    entity_ids: set[str] | list[str] | None = None,
    domains: list[dict[str, Any]] | None = None,
    explicit_time: bool | None = None,
) -> list[dict[str, Any]]:
    q = str(question or "").strip()
    normalized = normalize_rules(rules)
    if not q or not normalized:
        return []
    pool_rows = list((pools or {}).values())
    matched_entities = {
        str(item or "").strip() for item in (entity_ids or []) if str(item or "").strip()
    }
    matched_domains = {
        str((domain or {}).get("domain_id") or "").strip()
        for domain in (domains or [])
        if isinstance(domain, dict) and str(domain.get("domain_id") or "").strip()
    }
    for pool in pool_rows:
        entity_id = str(pool.get("entity_id") or "").strip()
        if entity_id:
            matched_entities.add(entity_id)
        domain_id = str(pool.get("domain_id") or "").strip()
        if domain_id:
            matched_domains.add(domain_id)
    is_explicit_time = (
        bool(explicit_time)
        if explicit_time is not None
        else has_explicit_time_condition(q)
    )
    triggered: list[dict[str, Any]] = []
    for rule in normalized:
        if not rule.get("is_active", True):
            continue
        rule_type = rule["rule_type"]
        rule_domain = rule.get("domain_id")
        rule_entity = rule.get("entity_id")
        keyword = _find_keyword(q, rule.get("trigger_keywords") or [])
        reason: str | None = None
        term = ""
        if rule_type == "NAMED_FILTER":
            if keyword:
                reason, term = "trigger_keyword", keyword
        elif rule_type == "DEFAULT_SCOPE":
            if not is_explicit_time:
                if rule_entity and rule_entity in matched_entities:
                    reason, term = "entity_without_explicit_time", str(rule_entity)
                elif rule_domain and rule_domain in matched_domains and not matched_entities:
                    reason, term = "domain_without_explicit_time", str(rule_domain)
        elif rule_type == "TERM_CONVENTION":
            if keyword:
                reason, term = "trigger_keyword", keyword
            elif rule_domain and rule_domain in matched_domains:
                reason, term = "domain", str(rule_domain)
            elif not rule_domain and rule_entity and rule_entity in matched_entities:
                reason, term = "entity", str(rule_entity)
        if reason is None:
            continue
        record = copy.deepcopy(rule)
        record["matched_term"] = term
        record["trigger_reason"] = reason
        triggered.append(record)
    return triggered


def resolve_triggered_rules(
    raw_rules: Any = None,
    db_rules: list[dict[str, Any]] | None = None,
    *,
    question: str = "",
    pools: dict[str, dict[str, Any]] | None = None,
    entity_ids: set[str] | list[str] | None = None,
    domains: list[dict[str, Any]] | None = None,
    explicit_time: bool | None = None,
    scope_pool_ids: list[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """合并解析调用方显式传入的触发规则与 meta 规则快照；raw_rules=None 时可按问句匹配。"""
    normalized_db = normalize_rules(db_rules)
    if raw_rules is None:
        if not str(question or "").strip():
            return []
        result = match_rules(
            question,
            normalized_db,
            pools=pools,
            entity_ids=entity_ids,
            domains=domains,
            explicit_time=explicit_time,
        )
    else:
        db_by_id = {item["rule_id"]: item for item in normalized_db}
        result = []
        seen: set[str] = set()
        for item in raw_rules or []:
            base: dict[str, Any] | None = None
            extras: dict[str, Any] = {}
            if isinstance(item, str):
                base = copy.deepcopy(db_by_id.get(item.strip()))
            elif isinstance(item, dict):
                rule_id = str(item.get("rule_id") or "").strip()
                db_item = db_by_id.get(rule_id) if rule_id else None
                if db_item is not None:
                    merged = copy.deepcopy(db_item)
                    merged.update({k: v for k, v in item.items() if v is not None})
                    base = normalize_rule(merged)
                    for key in ("matched_term", "trigger_reason"):
                        if item.get(key):
                            extras[key] = item[key]
                else:
                    base = normalize_rule(item)
                    for key in ("matched_term", "trigger_reason"):
                        if item.get(key):
                            extras[key] = item[key]
            if base is None:
                continue
            rule_id = base["rule_id"]
            if rule_id in seen:
                continue
            seen.add(rule_id)
            base.update(extras)
            result.append(base)
        result.sort(
            key=lambda item: (
                RULE_TYPE_ORDER.index(item["rule_type"])
                if item["rule_type"] in RULE_TYPE_ORDER
                else 99,
                item["rule_id"],
            )
        )
    if scope_pool_ids is not None and pools:
        scoped_domains = {
            str((pools.get(pool_id) or {}).get("domain_id") or "").strip()
            for pool_id in scope_pool_ids
            if pool_id in pools
            and str((pools.get(pool_id) or {}).get("domain_id") or "").strip()
        }
        if scoped_domains:
            result = [
                rule
                for rule in result
                if not rule.get("domain_id")
                or str(rule.get("domain_id")) in scoped_domains
            ]
    return result


def _normalize_condition(raw: dict[str, Any]) -> dict[str, Any] | None:
    pool_id = str(raw.get("pool_id") or raw.get("field") or "").strip()
    if not pool_id:
        return None
    op = str(raw.get("op") or raw.get("operator") or "EQ").strip().upper()
    op = {
        "=": "EQ",
        "!=": "NEQ",
        ">": "GT",
        ">=": "GTE",
        "<": "LT",
        "<=": "LTE",
    }.get(op, op)
    raw_value = raw.get("value")
    if raw_value is None:
        raw_value = raw.get("values")
    if raw_value is None:
        values: list[Any] = []
    elif isinstance(raw_value, (list, tuple, set)):
        values = list(raw_value)
    else:
        values = [raw_value]
    if op == "IN" and len(values) == 1:
        op = "EQ"
    return {"pool_id": pool_id, "agg": "NONE", "op": op, "value": values}


def extract_rule_constraints(rules: list[dict[str, Any]] | None) -> dict[str, Any]:
    conditions: list[dict[str, Any]] = []
    time_range: dict[str, Any] | None = None
    seen_conditions: set[tuple[str, str, str]] = set()

    def _add(raw: dict[str, Any]) -> None:
        condition = _normalize_condition(raw)
        if condition is None:
            return
        key = (
            condition["pool_id"],
            condition["op"],
            json.dumps(condition["value"], ensure_ascii=False, sort_keys=True, default=str),
        )
        if key in seen_conditions:
            return
        seen_conditions.add(key)
        conditions.append(condition)

    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        rule_type = str(rule.get("rule_type") or "").upper()
        if rule_type not in {"NAMED_FILTER", "DEFAULT_SCOPE"}:
            continue
        expr = _parse_expr(rule.get("filter_expr_json"))
        if not expr:
            continue
        if isinstance(expr.get("conditions"), list):
            for item in expr.get("conditions") or []:
                if isinstance(item, dict):
                    _add(item)
        if isinstance(expr.get("filters"), dict):
            for item in expr["filters"].get("conditions") or []:
                if isinstance(item, dict):
                    _add(item)
        if expr.get("pool_id"):
            _add(expr)
        time_pool_id = str(
            expr.get("time_pool_id") or expr.get("timePoolId") or ""
        ).strip()
        time_type = str(expr.get("type") or expr.get("range_type") or "").strip().upper()
        if time_pool_id and time_type:
            payload: dict[str, Any] = {
                "time_pool_id": time_pool_id,
                "type": time_type,
            }
            for key in ("relative_unit", "relative_value", "start_date", "end_date"):
                if expr.get(key) not in (None, ""):
                    payload[key] = expr[key]
            if expr.get("unit") and "relative_unit" not in payload:
                payload["relative_unit"] = expr["unit"]
            if expr.get("value") is not None and "relative_value" not in payload:
                payload["relative_value"] = expr["value"]
            time_range = payload
    return {"conditions": conditions, "time_range": time_range}


def referenced_pool_ids(rules: list[dict[str, Any]] | None) -> list[str]:
    pool_ids: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in pool_ids:
            pool_ids.append(text)

    constraints = extract_rule_constraints(rules)
    for condition in constraints.get("conditions") or []:
        _add(condition.get("pool_id"))
    time_range = constraints.get("time_range") or {}
    if isinstance(time_range, dict):
        _add(time_range.get("time_pool_id"))
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("rule_type") or "").upper() not in {
            "NAMED_FILTER",
            "DEFAULT_SCOPE",
        }:
            continue
        expr = _parse_expr(rule.get("filter_expr_json"))
        if not expr:
            continue
        for key in ("pool_id", "time_pool_id", "value_pool_id", "target_pool_id"):
            _add(expr.get(key))
        for item in expr.get("conditions") or []:
            if isinstance(item, dict):
                _add(item.get("pool_id"))
        if isinstance(expr.get("filters"), dict):
            for item in expr["filters"].get("conditions") or []:
                if isinstance(item, dict):
                    _add(item.get("pool_id"))
    return pool_ids


def _normalized_values(values: Any) -> tuple[str, ...]:
    if values is None:
        items: list[Any] = []
    elif isinstance(values, (list, tuple, set)):
        items = list(values)
    else:
        items = [values]
    return tuple(sorted({str(item) for item in items}))


def condition_is_present(
    required: dict[str, Any],
    existing_conditions: list[Any] | None,
) -> bool:
    req = _normalize_condition(required) or {}
    pool_id = str(req.get("pool_id") or "")
    if not pool_id:
        return True
    req_op = str(req.get("op") or "EQ")
    req_values = _normalized_values(req.get("value"))
    for condition in existing_conditions or []:
        if isinstance(condition, dict):
            pool = str(condition.get("pool_id") or "")
            op = str(condition.get("op") or "EQ").upper()
            values = _normalized_values(condition.get("value"))
        else:
            pool = str(getattr(condition, "pool_id", "") or "")
            op = str(getattr(condition, "op", "EQ") or "EQ").upper()
            values = _normalized_values(getattr(condition, "value", None))
        if pool != pool_id:
            continue
        if op != req_op:
            if {op, req_op} <= {"EQ", "IN"} and req_values and values == req_values:
                return True
            continue
        if values == req_values:
            return True
    return False


def matched_condition_present(
    required: dict[str, Any],
    existing_conditions: list[Any] | None,
) -> bool:
    return condition_is_present(required, existing_conditions)


def missing_conditions(
    required_conditions: list[dict[str, Any]],
    existing_conditions: list[Any] | None,
) -> list[dict[str, Any]]:
    return [
        condition
        for condition in required_conditions or []
        if not condition_is_present(condition, existing_conditions)
    ]


def triggered_rules_payload(rules: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        rule_type = str(rule.get("rule_type") or "").upper()
        item: dict[str, Any] = {
            "rule_id": str(rule.get("rule_id") or ""),
            "rule_name": str(rule.get("rule_name") or ""),
            "rule_type": rule_type,
            "type_label": RULE_TYPE_LABELS.get(
                rule_type, str(rule.get("type_label") or rule_type)
            ),
            "rule_prompt_text": str(rule.get("rule_prompt_text") or ""),
            "filter_expr_json": _parse_expr(rule.get("filter_expr_json")),
        }
        for key in ("matched_term", "trigger_reason", "entity_id", "domain_id"):
            if rule.get(key) is not None:
                item[key] = rule.get(key)
        payload.append(item)
    return payload


def merge_rules_by_id(
    primary: list[dict[str, Any]] | None,
    fallback: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    by_id = {
        str(rule.get("rule_id")): normalize_rule(rule)
        for rule in (fallback or [])
        if isinstance(rule, dict) and normalize_rule(rule) is not None
    }
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in primary or []:
        rule = normalize_rule(raw)
        if rule is None:
            continue
        base = by_id.get(rule["rule_id"])
        if base is not None:
            combined = copy.deepcopy(base)
            combined.update({k: v for k, v in rule.items() if v not in (None, "", [])})
            for key in ("matched_term", "trigger_reason"):
                if raw.get(key):
                    combined[key] = raw.get(key)
            rule = combined
        if rule["rule_id"] in seen:
            continue
        seen.add(rule["rule_id"])
        merged.append(rule)
    return merged


__all__ = [
    "RULE_TYPE_LABELS",
    "RULE_TYPE_ORDER",
    "condition_is_present",
    "extract_rule_constraints",
    "has_explicit_time_condition",
    "match_rules",
    "matched_condition_present",
    "merge_rules_by_id",
    "missing_conditions",
    "normalize_rule",
    "normalize_rules",
    "referenced_pool_ids",
    "resolve_triggered_rules",
    "triggered_rules_payload",
]
