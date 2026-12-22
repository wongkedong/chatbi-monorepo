"""Phase 10B Task 1：业务口径规则匹配器（纯内存快照，零数据库/Redis 直连）。

支持三类规则的精准触发：
- NAMED_FILTER：问句命中 trigger_keywords 时触发命名筛选；
- DEFAULT_SCOPE：召回命中对应业务实体且问句未指定显式时间条件时触发默认防坑口径；
- TERM_CONVENTION：命中 trigger_keywords 或所属业务域命中时注入口径说明。

仅匹配 ``is_active == True`` 的规则。
"""

from __future__ import annotations

import copy
import json
import re
import threading
from typing import Any

_LOCK = threading.RLock()
_RULES: list[dict[str, Any]] = []
_ENTITIES: list[dict[str, Any]] = []

RULE_TYPE_ORDER = ("NAMED_FILTER", "DEFAULT_SCOPE", "TERM_CONVENTION")
RULE_TYPE_LABELS = {
    "NAMED_FILTER": "命名筛选",
    "DEFAULT_SCOPE": "默认防坑",
    "TERM_CONVENTION": "术语口径",
}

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
    "YTD",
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
            parsed = [item.strip() for item in re.split(r"[,，、;；\n]+", text) if item.strip()]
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
    """规范化单条业务口径规则。"""
    rule = raw or {}
    rule_id = str(rule.get("rule_id") or "").strip()
    rule_type = str(rule.get("rule_type") or "").strip().upper()
    if not rule_id or rule_type not in RULE_TYPE_ORDER:
        return None
    entity_id = str(rule.get("entity_id") or "").strip() or None
    domain_id = str(rule.get("domain_id") or "").strip() or None
    return {
        "rule_id": rule_id,
        "rule_name": str(rule.get("rule_name") or "").strip(),
        "rule_type": rule_type,
        "type_label": RULE_TYPE_LABELS.get(rule_type, rule_type),
        "domain_id": domain_id,
        "entity_id": entity_id,
        "trigger_keywords": _parse_keywords(rule.get("trigger_keywords")),
        "filter_expr_json": _parse_expr(rule.get("filter_expr_json")),
        "rule_prompt_text": str(rule.get("rule_prompt_text") or "").strip(),
        "is_active": _as_bool(rule.get("is_active"), True),
    }


def reload_snapshot(
    *,
    business_rules: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
) -> int:
    """线程安全刷新业务口径规则快照，返回有效规则数。"""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in business_rules or []:
        if not isinstance(raw, dict):
            continue
        rule = normalize_rule(raw)
        if rule is None or rule["rule_id"] in seen:
            continue
        seen.add(rule["rule_id"])
        normalized.append(rule)
    normalized.sort(
        key=lambda item: (
            RULE_TYPE_ORDER.index(item["rule_type"])
            if item["rule_type"] in RULE_TYPE_ORDER
            else len(RULE_TYPE_ORDER),
            item["rule_id"],
        )
    )
    normalized_entities = [
        copy.deepcopy(item) for item in (entities or []) if isinstance(item, dict)
    ]
    with _LOCK:
        global _RULES, _ENTITIES
        _RULES = normalized
        _ENTITIES = normalized_entities
    return len(normalized)


def get_business_rules(*, active_only: bool = False) -> list[dict[str, Any]]:
    with _LOCK:
        rules = [copy.deepcopy(rule) for rule in _RULES]
    if active_only:
        rules = [rule for rule in rules if rule.get("is_active", True)]
    return rules


def has_explicit_time_condition(question: str) -> bool:
    """检测问句是否包含显式日期或时间范围（“最新/目前”不属于显式时间条件）。"""
    q = str(question or "").strip()
    if not q:
        return False
    if _EXPLICIT_DATE_RE.search(q):
        return True
    if _RELATIVE_TIME_RE.search(q):
        return True
    lowered = q.lower()
    for cue in _EXPLICIT_TIME_CUES:
        if cue.lower() in lowered:
            return True
    return False


def _matched_domains(question: str, domains: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if domains is not None:
        return [item for item in domains if isinstance(item, dict)]
    try:
        from app.services import recall_service

        return recall_service.match_domains(question)
    except Exception:  # noqa: BLE001 - 域识别缺失不影响规则匹配
        return []


def _resolve_entity_ids(
    question: str,
    domains: list[dict[str, Any]],
    recalled_pools: list[dict[str, Any]] | None,
    entity_ids: list[str] | set[str] | tuple[str, ...] | None,
) -> set[str]:
    resolved: set[str] = set()
    for item in entity_ids or []:
        text = str(item or "").strip()
        if text:
            resolved.add(text)
    top_recalled_domains = {
        str(pool.get("domain_id") or "").strip()
        for pool in (recalled_pools or [])[:5]
        if isinstance(pool, dict) and str(pool.get("domain_id") or "").strip()
    }
    for pool in recalled_pools or []:
        if not isinstance(pool, dict):
            continue
        text = str(pool.get("entity_id") or "").strip()
        if not text:
            continue
        pool_domain = str(pool.get("domain_id") or "").strip()
        if top_recalled_domains and pool_domain and pool_domain not in top_recalled_domains:
            continue
        resolved.add(text)
    domain_ids = {
        str(domain.get("domain_id") or "").strip()
        for domain in domains
        if str(domain.get("domain_id") or "").strip()
    }
    with _LOCK:
        entities = [copy.deepcopy(entity) for entity in _ENTITIES]
    for entity in entities:
        entity_id = str(entity.get("entity_id") or "").strip()
        if not entity_id:
            continue
        entity_domain = str(entity.get("domain_id") or "").strip()
        if not entity_domain or entity_domain not in domain_ids:
            continue
        if top_recalled_domains and entity_domain not in top_recalled_domains:
            continue
        domain_hit = True
        name_hit = False
        for key in ("entity_name", "display_name"):
            name = str(entity.get(key) or "").strip()
            if name and name in question:
                name_hit = True
                break
        if domain_hit or name_hit:
            resolved.add(entity_id)
    return resolved


def _find_keyword(question: str, keywords: list[str]) -> str | None:
    q = str(question or "")
    q_lower = q.casefold()
    best: tuple[int, int, str] | None = None
    for keyword in keywords:
        term = str(keyword or "").strip()
        if not term:
            continue
        lowered = term.casefold()
        position = q_lower.find(lowered)
        if position < 0:
            continue
        candidate = (position, -len(term), term)
        if best is None or candidate < best:
            best = candidate
    return best[2] if best else None


def match_rules(
    question: str,
    *,
    domains: list[dict[str, Any]] | None = None,
    recalled_pools: list[dict[str, Any]] | None = None,
    entity_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    has_explicit_time: bool | None = None,
    business_rules: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """匹配当前问句应触发的有效业务口径规则（仅 is_active == True）。"""
    q = str(question or "").strip()
    if not q:
        return []
    if business_rules is None:
        rules = get_business_rules()
    else:
        rules = [
            rule
            for raw in business_rules
            if isinstance(raw, dict) and (rule := normalize_rule(raw)) is not None
        ]
        rules.sort(
            key=lambda item: (
                RULE_TYPE_ORDER.index(item["rule_type"]),
                item["rule_id"],
            )
        )
    rules = [rule for rule in rules if rule.get("is_active", True)]
    if not rules:
        return []

    matched_domains = _matched_domains(q, domains)
    matched_domain_ids = {
        str(domain.get("domain_id") or "").strip()
        for domain in matched_domains
        if str(domain.get("domain_id") or "").strip()
    }
    # 以实际召回 Top 语义字段所属业务域收敛规则域，避免跨库混合召回时
    # 产品域默认口径误命中 ClickHouse / 其他业务域查询并引入跨库语义字段。
    top_recalled_domains = {
        str(pool.get("domain_id") or "").strip()
        for pool in (recalled_pools or [])[:5]
        if isinstance(pool, dict) and str(pool.get("domain_id") or "").strip()
    }
    if top_recalled_domains and matched_domain_ids:
        scoped = matched_domain_ids & top_recalled_domains
        if scoped:
            matched_domain_ids = scoped
        else:
            matched_domain_ids = set()
    matched_entity_ids = _resolve_entity_ids(q, matched_domains, recalled_pools, entity_ids)
    explicit_time = (
        bool(has_explicit_time)
        if has_explicit_time is not None
        else has_explicit_time_condition(q)
    )

    triggered: list[dict[str, Any]] = []
    for rule in rules:
        rule_type = str(rule.get("rule_type") or "").upper()
        rule_domain = str(rule.get("domain_id") or "").strip()
        rule_entity = str(rule.get("entity_id") or "").strip()
        keyword = _find_keyword(q, rule.get("trigger_keywords") or [])
        trigger_reason: str | None = None
        matched_term: str = ""

        if rule_type == "NAMED_FILTER":
            if keyword:
                trigger_reason = "trigger_keyword"
                matched_term = keyword
        elif rule_type == "DEFAULT_SCOPE":
            if explicit_time:
                continue
            entity_hit = bool(rule_entity and rule_entity in matched_entity_ids)
            domain_hit = bool(rule_domain and rule_domain in matched_domain_ids)
            if entity_hit:
                trigger_reason = "entity_without_explicit_time"
                matched_term = rule_entity
            elif not matched_entity_ids and domain_hit:
                trigger_reason = "domain_without_explicit_time"
                matched_term = rule_domain
        elif rule_type == "TERM_CONVENTION":
            if keyword:
                trigger_reason = "trigger_keyword"
                matched_term = keyword
            elif rule_domain and rule_domain in matched_domain_ids:
                trigger_reason = "domain"
                matched_term = rule_domain
            elif not rule_domain and rule_entity and rule_entity in matched_entity_ids:
                trigger_reason = "entity"
                matched_term = rule_entity

        if trigger_reason is None:
            continue
        record = copy.deepcopy(rule)
        record["type_label"] = RULE_TYPE_LABELS.get(rule_type, rule_type)
        record["matched_term"] = matched_term
        record["trigger_reason"] = trigger_reason
        triggered.append(record)
    return triggered


# 兼容语义化别名
match_business_rules = match_rules
select_triggered_rules = match_rules


def match_named_filters(question: str, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        rule
        for rule in match_rules(question, **kwargs)
        if rule.get("rule_type") == "NAMED_FILTER"
    ]


def match_default_scopes(question: str, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        rule
        for rule in match_rules(question, **kwargs)
        if rule.get("rule_type") == "DEFAULT_SCOPE"
    ]


def match_term_conventions(question: str, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        rule
        for rule in match_rules(question, **kwargs)
        if rule.get("rule_type") == "TERM_CONVENTION"
    ]


def _normalize_condition(raw: dict[str, Any]) -> dict[str, Any] | None:
    pool_id = str(raw.get("pool_id") or raw.get("field") or "").strip()
    if not pool_id:
        return None
    op = str(raw.get("op") or raw.get("operator") or "EQ").strip().upper()
    if op == "=":
        op = "EQ"
    elif op == "!=":
        op = "NEQ"
    elif op == ">":
        op = "GT"
    elif op == ">=":
        op = "GTE"
    elif op == "<":
        op = "LT"
    elif op == "<=":
        op = "LTE"
    raw_value = raw.get("value")
    if raw_value is None:
        raw_value = raw.get("values")
    if raw_value is None:
        values: list[Any] = []
    elif isinstance(raw_value, (list, tuple, set)):
        values = [item for item in raw_value]
    else:
        values = [raw_value]
    if op == "IN" and len(values) == 1:
        op = "EQ"
    return {"pool_id": pool_id, "agg": "NONE", "op": op, "value": values}


def extract_rule_constraints(
    triggered_rules: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """将命中规则的 filter_expr_json 转换为 QueryDSL 可用的结构化过滤/时间范围。"""
    conditions: list[dict[str, Any]] = []
    time_range: dict[str, Any] | None = None
    seen_conditions: set[tuple[str, str, str]] = set()

    def _add_condition(raw: dict[str, Any]) -> None:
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

    for rule in triggered_rules or []:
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
        if isinstance(expr.get("conditions"), list):
            for item in expr.get("conditions") or []:
                if isinstance(item, dict):
                    _add_condition(item)
        if isinstance(expr.get("filters"), dict):
            nested = expr["filters"]
            for item in nested.get("conditions") or []:
                if isinstance(item, dict):
                    _add_condition(item)
        if expr.get("pool_id"):
            _add_condition(expr)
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


def _format_condition_expr(expr: dict[str, Any]) -> str:
    parts: list[str] = []
    if isinstance(expr.get("conditions"), list):
        for item in expr.get("conditions") or []:
            if not isinstance(item, dict):
                continue
            pool_id = str(item.get("pool_id") or "").strip()
            if not pool_id:
                continue
            op = str(item.get("op") or "EQ").upper()
            raw_value = item.get("value")
            values = raw_value if isinstance(raw_value, list) else [raw_value]
            rendered = ", ".join(
                json.dumps(value, ensure_ascii=False)
                if not isinstance(value, str)
                else value
                for value in values
            )
            parts.append(f"{pool_id} {op} [{rendered}]")
    elif expr.get("pool_id"):
        pool_id = str(expr.get("pool_id"))
        op = str(expr.get("op") or "EQ").upper()
        raw_value = expr.get("value")
        values = raw_value if isinstance(raw_value, list) else [raw_value]
        rendered = ", ".join(str(value) for value in values)
        parts.append(f"{pool_id} {op} [{rendered}]")
    time_pool_id = str(expr.get("time_pool_id") or "").strip()
    time_type = str(expr.get("type") or "").strip().upper()
    if time_pool_id and time_type:
        parts.append(f"{time_pool_id} {time_type}")
    return "; ".join(parts)


def format_rule_line(rule: dict[str, Any]) -> str:
    rule_type = str(rule.get("rule_type") or "").upper()
    label = RULE_TYPE_LABELS.get(rule_type, rule_type)
    name = str(rule.get("rule_name") or rule.get("rule_id") or "").strip()
    prompt_text = str(rule.get("rule_prompt_text") or "").strip()
    expr_text = _format_condition_expr(_parse_expr(rule.get("filter_expr_json")))
    line = f"  - [{label}] {name}: {prompt_text}"
    if expr_text:
        line += f" ｜结构化口径: {expr_text}"
    return line


def format_rules_prompt(rules: list[dict[str, Any]] | None) -> str:
    """渲染独立业务口径与规则 Prompt 区块；无规则时返回空串。"""
    valid = [rule for rule in (rules or []) if isinstance(rule, dict)]
    if not valid:
        return ""
    lines = ["【Business Rules / 业务口径与规则】"]
    lines.extend(format_rule_line(rule) for rule in valid)
    return "\n".join(lines)


__all__ = [
    "RULE_TYPE_LABELS",
    "RULE_TYPE_ORDER",
    "extract_rule_constraints",
    "format_rule_line",
    "format_rules_prompt",
    "get_business_rules",
    "has_explicit_time_condition",
    "match_business_rules",
    "match_default_scopes",
    "match_named_filters",
    "match_rules",
    "match_term_conventions",
    "normalize_rule",
    "reload_snapshot",
    "select_triggered_rules",
]
