"""SuperSonic 风格紧凑 Schema 文本与高相似 Few-Shot 锁定抽样器（纯内存，零 DB/Redis）。

- ``build_compact_schema`` 将混合 RAG + 拓扑补全 + 值锚定产出的语义字段组装为：
  - ``Metrics=[<pool_id NAME '持仓份额' ALIAS '份额' AGG 'SUM' COMMENT '...'>]``
  - ``Dimensions=[<pool_id NAME '产品类型' DICT 'dict_prod_type'>]``
  - ``Values=[<pool_trade_side='BUY'>]``
  - ``CurrentDate=[YYYY-MM-DD]``
- ``sample_few_shots`` 多路抽样时，语义相似度 > 0.989 的历史样例锁定在每一路，
  其余样例按投票路确定性随机组合以增加多路多样性。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from datetime import date
from difflib import SequenceMatcher
from typing import Any

from app.services import recall_service, rule_matcher

DEFAULT_LOCK_SIMILARITY_THRESHOLD = 0.989
_PUNCT_RE = re.compile(r"[^\w\u4e00\-\u9fff]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_METRIC_DATA_TYPES = {
    "NUMBER",
    "NUMERIC",
    "DECIMAL",
    "DOUBLE",
    "FLOAT",
    "REAL",
    "INTEGER",
    "INT",
    "BIGINT",
    "SMALLINT",
    "MONEY",
}


def _as_list(value: Any) -> list[Any]:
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
                return parsed
        return [item.strip() for item in re.split(r"[,，、;；\n]+", text) if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return []


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _get(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, dict):
        return entry.get(key, default)
    return getattr(entry, key, default)


def _escape(text: Any) -> str:
    return str(text if text is not None else "").replace("\\", "\\\\").replace("'", "''")


def _is_formula_pool(pool: dict[str, Any]) -> bool:
    return str(pool.get("pool_kind") or "").upper() == "FORMULA" or bool(
        pool.get("formula_expr")
    )


def _is_metric_pool(pool: dict[str, Any]) -> bool:
    if _is_formula_pool(pool):
        return True
    data_type = str(pool.get("data_type") or "").upper()
    if data_type in _METRIC_DATA_TYPES:
        return True
    if pool.get("is_metric"):
        return True
    additivity = str(pool.get("additivity") or "").upper()
    return additivity in {"ADDITIVE", "SEMI_ADDITIVE_LAST", "SEMI_ADDITIVE_AVG", "NON_ADDITIVE"} and bool(
        pool.get("unit")
    )


def _metric_agg(pool: dict[str, Any]) -> str:
    explicit = str(pool.get("default_agg") or pool.get("agg") or "").strip().upper()
    if explicit:
        return explicit
    if _is_formula_pool(pool):
        return "NONE"
    additivity = str(pool.get("additivity") or "ADDITIVE").strip().upper()
    if additivity == "NON_ADDITIVE":
        return "NONE"
    return "SUM"


def _pool_alias(pool: dict[str, Any]) -> str:
    explicit = str(pool.get("alias") or "").strip()
    if explicit:
        return explicit
    synonyms = [str(item).strip() for item in _as_list(pool.get("synonyms")) if str(item).strip()]
    if synonyms:
        return synonyms[0]
    return str(pool.get("pool_name") or pool.get("pool_id") or "").strip()


def _pool_comment(pool: dict[str, Any]) -> str:
    comment = str(pool.get("column_comment") or "").strip()
    if comment:
        return comment
    desc = str(pool.get("pool_desc") or "").strip()
    if desc:
        return desc
    return str(pool.get("pool_name") or "").strip()


def _pool_dict_id(pool: dict[str, Any]) -> str:
    dict_id = str(pool.get("dict_id") or "").strip()
    if dict_id:
        return dict_id
    return str(pool.get("dictionary_id") or "").strip()


def _format_metrics(pools: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for pool in pools:
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id or not _is_metric_pool(pool):
            continue
        parts.append(
            "<{pool_id} NAME '{name}' ALIAS '{alias}' AGG '{agg}' COMMENT '{comment}'>".format(
                pool_id=pool_id,
                name=_escape(pool.get("pool_name") or pool_id),
                alias=_escape(_pool_alias(pool)),
                agg=_escape(_metric_agg(pool)),
                comment=_escape(_pool_comment(pool)),
            )
        )
    return "Metrics=[" + ", ".join(parts) + "]"


def _format_dimensions(pools: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for pool in pools:
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id or _is_metric_pool(pool):
            continue
        dict_id = _pool_dict_id(pool) or "NONE"
        parts.append(
            "<{pool_id} NAME '{name}' DICT '{dict_id}'>".format(
                pool_id=pool_id,
                name=_escape(pool.get("pool_name") or pool_id),
                dict_id=_escape(dict_id),
            )
        )
    return "Dimensions=[" + ", ".join(parts) + "]"


def _format_values(value_grounding: Any = None, pools: Any = None) -> str:
    entries: list[str] = []
    seen: set[str] = set()

    def _add(pool_id: Any, value: Any) -> None:
        key = str(pool_id or "").strip()
        if not key or value is None:
            return
        text = str(value).strip()
        if not text:
            return
        entry = f"<{key}='{_escape(text)}'>"
        if entry not in seen:
            seen.add(entry)
            entries.append(entry)

    for match in _as_list(_get(value_grounding, "dict_matches", [])):
        pool_id = _get(match, "pool_id")
        value = (
            _get(match, "logical_code")
            or _get(match, "matched_text")
            or _get(match, "display_label")
        )
        _add(pool_id, value)
    for match in _as_list(_get(value_grounding, "master_matches", [])):
        pool_id = _get(match, "resolved_pool_id")
        value = _get(match, "canonical_value") or _get(match, "matched_text")
        if pool_id:
            _add(pool_id, value)

    return "Values=[" + ", ".join(entries) + "]"


def build_compact_schema(
    recalled_pools: list[dict[str, Any]] | None,
    *,
    value_grounding: Any = None,
    grounding: Any = None,
    domains: list[dict[str, Any]] | None = None,
    current_date: str | None = None,
    extra_values: list[dict[str, Any]] | None = None,
    triggered_rules: list[dict[str, Any]] | None = None,
    matched_field_groups: list[dict[str, Any]] | None = None,
    question: str = "",
) -> str:
    """组装 SuperSonic 风格紧凑 Schema 文本（Metrics/Dimensions/Values/CurrentDate + 干净四件套）。"""
    _ = domains, question
    if value_grounding is None:
        value_grounding = grounding
    pools = [
        dict(pool)
        for pool in (recalled_pools or [])
        if isinstance(pool, dict) and not recall_service.is_noise_pool(pool)
    ]
    lines = [
        _format_metrics(pools),
        _format_dimensions(pools),
        _format_values(value_grounding, pools),
    ]
    if extra_values:
        lines.append(
            "ExtraValues=["
            + ", ".join(
                f"<{item.get('pool_id')}='{_escape(item.get('value'))}'>"
                for item in extra_values
                if isinstance(item, dict) and item.get("pool_id")
            )
            + "]"
        )
    today = str(current_date or date.today().isoformat())
    lines.append(f"CurrentDate=[{today}]")
    grouped_text = recall_service.render_grouped_field_view(
        pools,
        matched_groups=matched_field_groups,
        include_details=False,
    )
    if grouped_text:
        lines.append("【实体与字段分组】\n" + grouped_text)
    rules_text = rule_matcher.format_rules_prompt(triggered_rules)
    if rules_text:
        lines.append(rules_text)
    return "\n".join(lines)


def build_compact_schema_text(
    recalled_pools: list[dict[str, Any]] | None,
    *,
    value_grounding: Any = None,
    grounding: Any = None,
    domains: list[dict[str, Any]] | None = None,
    current_date: str | None = None,
) -> str:
    """兼容别名。"""
    return build_compact_schema(
        recalled_pools,
        value_grounding=value_grounding if value_grounding is not None else grounding,
        domains=domains,
        current_date=current_date,
    )


# ---------------------------------------------------------------------------
# Few-Shot 高相似锁定与多路抽样
# ---------------------------------------------------------------------------


def _semantic_tokens(text: str) -> tuple[set[str], set[str]]:
    normalized = _PUNCT_RE.sub(" ", str(text or "").lower()).strip()
    words = set(_ASCII_WORD_RE.findall(normalized))
    cjk_bigrams: set[str] = set()
    for run in _CJK_RUN_RE.findall(normalized):
        if len(run) == 1:
            cjk_bigrams.add(run)
            continue
        for index in range(len(run) - 1):
            cjk_bigrams.add(run[index : index + 2])
    return words | cjk_bigrams, cjk_bigrams


def few_shot_similarity(question: str, shot: Any) -> float:
    """计算问句与历史样例的语义相似度（0.0~1.0），用于 >0.989 高相似锁定。"""
    shot_question = str(
        _get(shot, "question", "") if not isinstance(shot, str) else shot
    ).strip()
    query = str(question or "").strip()
    if not query or not shot_question:
        return 0.0
    if query == shot_question:
        return 1.0
    q_tokens, q_bigrams = _semantic_tokens(query)
    s_tokens, s_bigrams = _semantic_tokens(shot_question)
    union = q_tokens | s_tokens
    jaccard = len(q_tokens & s_tokens) / len(union) if union else 0.0
    bigram_union = q_bigrams | s_bigrams
    bigram_cos = (
        len(q_bigrams & s_bigrams) / len(bigram_union) if bigram_union else 0.0
    )
    sequence = SequenceMatcher(None, query, shot_question).ratio()
    score = 0.5 * jaccard + 0.3 * bigram_cos + 0.2 * sequence
    return round(max(0.0, min(1.0, score)), 6)


def lock_high_similarity_shots(
    question: str,
    few_shots: list[dict[str, Any]] | None,
    *,
    threshold: float = DEFAULT_LOCK_SIMILARITY_THRESHOLD,
    similarity_fn: Any = None,
) -> list[dict[str, Any]]:
    """返回语义相似度严格大于阈值、必须锁定在每一路 Prompt 的历史样例。"""
    scorer = similarity_fn or few_shot_similarity
    locked: list[dict[str, Any]] = []
    for shot in few_shots or []:
        if not isinstance(shot, dict):
            continue
        text = str(shot.get("question") or "").strip()
        if not text:
            continue
        try:
            score = float(scorer(question, shot))
        except Exception:  # noqa: BLE001 - 相似度异常时不影响安全抽样
            score = 0.0
        if score > float(threshold):
            locked.append(dict(shot))
    return locked


def _sample_seed(question: str, vote_index: int) -> int:
    digest = hashlib.sha256(
        f"{question}|{int(vote_index)}".encode("utf-8")
    ).hexdigest()
    return int(digest[:8], 16)


def _shot_key(shot: dict[str, Any]) -> str:
    return str(shot.get("shot_id") or shot.get("question") or json.dumps(shot, sort_keys=True, ensure_ascii=False))


def _combine_locked_and_rest(
    locked: list[dict[str, Any]],
    rest: list[dict[str, Any]],
    *,
    top_k: int,
    seed: int,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = [dict(item) for item in locked]
    seen = {_shot_key(item) for item in result}
    available = [dict(item) for item in rest if _shot_key(item) not in seen]
    remaining = max(0, int(top_k) - len(result))
    if remaining > 0 and available:
        rng = random.Random(seed)
        sample_size = min(remaining, len(available))
        indices = sorted(rng.sample(range(len(available)), sample_size))
        for index in indices:
            result.append(available[index])
    return result


def sample_few_shots(
    question: str,
    few_shots: list[dict[str, Any]] | None,
    *,
    votes: int = 3,
    top_k: int = 3,
    threshold: float = DEFAULT_LOCK_SIMILARITY_THRESHOLD,
    similarity_fn: Any = None,
) -> list[list[dict[str, Any]]]:
    """按投票路数抽样 Few-Shot：高相似样例锁定，其余确定性随机组合。"""
    vote_count = max(1, int(votes or 1))
    shots = [dict(shot) for shot in (few_shots or []) if isinstance(shot, dict)]
    if not shots:
        return [[] for _ in range(vote_count)]
    scorer = similarity_fn or few_shot_similarity
    locked = lock_high_similarity_shots(
        question, shots, threshold=threshold, similarity_fn=scorer
    )
    locked_keys = {_shot_key(item) for item in locked}
    rest = [shot for shot in shots if _shot_key(shot) not in locked_keys]
    rest.sort(key=lambda shot: (-float(scorer(question, shot) or 0.0), _shot_key(shot)))
    return [
        _combine_locked_and_rest(
            locked,
            rest,
            top_k=top_k,
            seed=_sample_seed(question, vote_index),
        )
        for vote_index in range(vote_count)
    ]


def sample_few_shots_for_vote(
    question: str,
    few_shots: list[dict[str, Any]] | None,
    *,
    vote_index: int = 0,
    votes: int = 1,
    top_k: int = 3,
    threshold: float = DEFAULT_LOCK_SIMILARITY_THRESHOLD,
    similarity_fn: Any = None,
) -> list[dict[str, Any]]:
    """返回第 vote_index 路 Prompt 使用的 Few-Shot 列表。"""
    routes = sample_few_shots(
        question,
        few_shots,
        votes=max(1, int(votes or 1)),
        top_k=top_k,
        threshold=threshold,
        similarity_fn=similarity_fn,
    )
    index = max(0, int(vote_index or 0)) % len(routes)
    return routes[index]


def lock_high_similarity_few_shots(
    question: str,
    few_shots: list[dict[str, Any]] | None,
    *,
    threshold: float = DEFAULT_LOCK_SIMILARITY_THRESHOLD,
) -> list[dict[str, Any]]:
    """兼容别名：锁定高相似 Few-Shot。"""
    return lock_high_similarity_shots(question, few_shots, threshold=threshold)


# ---------------------------------------------------------------------------
# S2SQL Prompt 构造
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    return max(1, cjk + (len(text) - cjk + 3) // 4)


def _dsl_to_s2sql_hint(shot: dict[str, Any]) -> str:
    explicit = (
        shot.get("s2sql")
        or shot.get("expected_s2sql")
        or shot.get("corrected_s2sql")
        or shot.get("parsed_s2sql")
    )
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    dsl = shot.get("dsl_json")
    if isinstance(dsl, str):
        try:
            dsl = json.loads(dsl)
        except (TypeError, json.JSONDecodeError):
            dsl = None
    if not isinstance(dsl, dict):
        return ""
    select_parts: list[str] = []
    for item in dsl.get("select") or []:
        if not isinstance(item, dict) or not item.get("pool_id"):
            continue
        pool_id = str(item["pool_id"])
        agg = str(item.get("agg") or "NONE").upper()
        expr = f"{agg}({pool_id})" if agg != "NONE" else pool_id
        alias = str(item.get("alias") or "").strip()
        if alias:
            expr += f" AS {alias}"
        select_parts.append(expr)
    if not select_parts:
        return ""
    conditions: list[str] = []
    filters = dsl.get("filters") or {}
    for condition in (filters.get("conditions") if isinstance(filters, dict) else []) or []:
        if not isinstance(condition, dict) or not condition.get("pool_id"):
            continue
        pool_id = str(condition["pool_id"])
        op = str(condition.get("op") or "EQ").upper()
        values = condition.get("value") or []
        if op == "IS_NULL":
            conditions.append(f"{pool_id} IS NULL")
            continue
        if not isinstance(values, list) or not values:
            continue
        literals = [
            f"'{str(value).replace(chr(39), chr(39) * 2)}'"
            if not isinstance(value, (int, float))
            else str(value)
            for value in values
        ]
        if op == "EQ" and len(literals) == 1:
            conditions.append(f"{pool_id} = {literals[0]}")
        elif op in {"IN", "NOT_IN"}:
            keyword = "IN" if op == "IN" else "NOT IN"
            conditions.append(f"{pool_id} {keyword} ({', '.join(literals)})")
        elif op == "BETWEEN" and len(literals) == 2:
            conditions.append(f"{pool_id} BETWEEN {literals[0]} AND {literals[1]}")
        else:
            operator = {
                "NEQ": "<>",
                "GT": ">",
                "GTE": ">=",
                "LT": "<",
                "LTE": "<=",
                "LIKE": "LIKE",
            }.get(op, "=")
            conditions.append(f"{pool_id} {operator} {literals[0]}")
    suffix = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return f"SELECT {', '.join(select_parts)} FROM ontology{suffix}"


def build_s2sql_prompt(
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
    *,
    few_shots: list[dict[str, Any]] | None = None,
    value_grounding: Any = None,
    domains: list[dict[str, Any]] | None = None,
    vote_index: int = 0,
    votes: int = 1,
    previous_s2sql: str | None = None,
    current_date: str | None = None,
    max_few_shots: int = 3,
    threshold: float = DEFAULT_LOCK_SIMILARITY_THRESHOLD,
    triggered_rules: list[dict[str, Any]] | None = None,
    matched_field_groups: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """构造单路 S2SQL 生成 Prompt（含紧凑 Schema、干净四件套与锁定 Few-Shot）。"""
    safe_pools = [
        dict(pool)
        for pool in (recalled_pools or [])
        if isinstance(pool, dict) and not recall_service.is_noise_pool(pool)
    ]
    if triggered_rules is None or matched_field_groups is None:
        context = recall_service.resolve_quad_context(question, safe_pools, domains)
    else:
        context = {}
    resolved_rules = (
        list(triggered_rules)
        if triggered_rules is not None
        else list(context.get("triggered_rules") or [])
    )
    resolved_groups = (
        list(matched_field_groups)
        if matched_field_groups is not None
        else list(context.get("matched_field_groups") or [])
    )
    schema_text = build_compact_schema(
        safe_pools,
        value_grounding=value_grounding,
        domains=domains,
        current_date=current_date,
        triggered_rules=resolved_rules,
        matched_field_groups=resolved_groups,
        question=question,
    )
    selected_shots = sample_few_shots_for_vote(
        question,
        few_shots,
        vote_index=vote_index,
        votes=votes,
        top_k=max_few_shots,
        threshold=threshold,
    )
    examples: list[dict[str, str]] = []
    for shot in selected_shots:
        shot_question = str(shot.get("question") or "").strip()
        answer = _dsl_to_s2sql_hint(shot)
        if shot_question and answer:
            examples.append({"question": shot_question, "s2sql": answer})
    examples_text = json.dumps(examples, ensure_ascii=False, indent=2)
    context = ""
    if previous_s2sql:
        context = f"\n\n【上一轮 S2SQL】\n{previous_s2sql}\n若本轮为追问，请在其基础上增量修改。"
    system_prompt = (
        "你是金融智能问数平台的 S2SQL 生成器。你只能输出一条面向单逻辑宽表视角的扁平 SELECT 查询，"
        "严格遵循以下约束：\n"
        "1. 只能使用紧凑 Schema 中给出的 pool_id，禁止编造字段；\n"
        "2. 严禁出现物理表名、JOIN 语法、RLS 过滤条件或任何权限绕过提示；\n"
        "3. 仅输出纯 SQL 文本（可包含 WITH CTE / WHERE / GROUP BY / HAVING / CASE WHEN / ORDER BY / LIMIT），"
        "不要输出 Markdown 代码块或解释文字；\n"
        "4. 分组聚合时度量指标需使用 SUM/AVG/COUNT 等聚合函数；过滤值按枚举字典填写业务值；\n"
        "5. 逐日/趋势/走势/变化情况类多日问句必须输出时间轴维度列并按时间轴升序排序，"
        "完整保留问句中的起止日期，不得收窄为单日；\n"
        "6. 禁止输出 INSERT/UPDATE/DELETE/DROP/ALTER 等非 SELECT 语句；\n"
        "7. 下方【业务口径与规则】命中的命名筛选与默认口径必须优先遵守，"
        "在 WHERE 条件中落地对应过滤条件（使用规则中给出的 pool_id）。\n\n"
        f"【紧凑 Schema】\n{schema_text}\n\n"
        f"【Few-Shot 示例】\n{examples_text}"
        f"{context}\n"
    )
    user_prompt = str(question or "").strip()
    estimated_tokens = _estimate_tokens(system_prompt) + _estimate_tokens(user_prompt)
    return {
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "estimated_tokens": estimated_tokens,
        "schema_text": schema_text,
        "few_shots": selected_shots,
        "vote_index": int(vote_index or 0),
        "votes": max(1, int(votes or 1)),
        "triggered_rules": resolved_rules,
        "matched_field_groups": resolved_groups,
    }


__all__ = [
    "DEFAULT_LOCK_SIMILARITY_THRESHOLD",
    "build_compact_schema",
    "build_compact_schema_text",
    "build_s2sql_prompt",
    "few_shot_similarity",
    "lock_high_similarity_few_shots",
    "lock_high_similarity_shots",
    "lock_similar_few_shots",
    "sample_few_shots",
    "sample_few_shots_for_vote",
]

lock_similar_few_shots = lock_high_similarity_shots
