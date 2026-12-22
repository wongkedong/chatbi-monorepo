"""两轮 S2SQL 解析与 OnePassSC 自洽投票（SuperSonic 工程范式，纯内存/只读检索）。

- 第一轮（规则快速收敛）：复用 Phase 7B 语义字段/字典/主数据锚定元数据，按
  ``STRICT -> MODERATE -> LOOSE`` 收集高置信度语义候选，跳过 SQL 生成；
- 第二轮（LLM / Mock 生成 + OnePassSC 并发投票）：并发生成 ``sc_votes`` 路扁平
  S2SQL（不写物理表名、不写 JOIN、不写 RLS），单路语法失败且温度 0 时自动以
  0.5 温度重试一次；每路经 sqlglot AST 规范化后投票选出共识；
- 输出 ``parsed_s2sql``（原始共识）、``corrected_s2sql``（经 RuleCorrector 修正）、
  ``sc_consensus_score = max_votes / total_votes`` 与 ``rule_corrections``。

本模块只依赖 sqlglot / openai 与纯内存服务，零数据库/零 Redis 直连。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.config import get_settings
from app.services import recall_service, rule_matcher, s2sql_prompt_builder
from app.services.rule_corrector import (
    GrammarCorrector,
    RuleCorrectionError,
    RuleCorrectionResult,
    RuleCorrector,
)

logger = logging.getLogger(__name__)

LOGICAL_TABLE = "ontology"
DEFAULT_SC_VOTES = 3

# ---------------------------------------------------------------------------
# Mock 模式单测钩子：故意注入 1 路语法失败/漂移，用于验证温度重试与 2/3 共识
# ---------------------------------------------------------------------------

MOCK_FAIL_VOTE_INDEX: int | None = None
MOCK_DRIFT_VOTE_INDEX: int | None = None
MOCK_DRIFT_HOOK: Callable[[int, str], str] | None = None


def configure_mock_simulation(
    *,
    fail_vote_index: int | None = None,
    drift_vote_index: int | None = None,
    drift_hook: Callable[[int, str], str] | None = None,
) -> None:
    """配置 Mock 模式投票仿真钩子（单测/评测用）。"""
    global MOCK_FAIL_VOTE_INDEX, MOCK_DRIFT_VOTE_INDEX, MOCK_DRIFT_HOOK
    MOCK_FAIL_VOTE_INDEX = fail_vote_index
    MOCK_DRIFT_VOTE_INDEX = drift_vote_index
    MOCK_DRIFT_HOOK = drift_hook


def reset_mock_simulation() -> None:
    configure_mock_simulation()


class S2SQLParseError(ValueError):
    """S2SQL 解析/投票失败。"""


class S2SQLSyntaxError(S2SQLParseError):
    """单路 S2SQL 语法非法或非 SELECT。"""


# ---------------------------------------------------------------------------
# sqlglot AST 规范化与共识投票
# ---------------------------------------------------------------------------


def canonicalize_s2sql(sql: Any) -> str:
    """使用 sqlglot 解析并规范化 S2SQL（统一关键字大小写与空白，拒绝非 SELECT）。"""
    if sql is None:
        raise S2SQLSyntaxError("S2SQL 为空")
    text = str(sql).strip()
    if not text:
        raise S2SQLSyntaxError("S2SQL 为空")
    try:
        grammar = GrammarCorrector()
        tree, _notes = grammar.parse_select(text)
        return tree.sql(dialect="postgres", normalize=True)
    except RuleCorrectionError as exc:
        raise S2SQLSyntaxError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - sqlglot 语法错误统一为 S2SQLSyntaxError
        raise S2SQLSyntaxError(f"S2SQL 语法解析失败：{exc}") from exc


def _parse_tree(sql: str) -> Any:
    grammar = GrammarCorrector()
    try:
        tree, _notes = grammar.parse_select(sql)
    except RuleCorrectionError as exc:
        raise S2SQLSyntaxError(str(exc)) from exc
    return tree


def _canonical_vote_key(sql: str) -> tuple[str, str]:
    """返回 (投票规范化 key, 代表 SQL)。

    key 在 AST 规范化基础上对 SELECT 投影列序排序，使仅列序/空白/大小写不同的
    同语义 S2SQL 归为同一票；代表 SQL 保留第一条多数候选的投影列顺序。
    """
    tree = _parse_tree(sql)
    normalized = tree.sql(dialect="postgres", normalize=True)
    if not hasattr(tree, "expressions") or not getattr(tree, "expressions", None):
        return normalized, normalized
    try:
        ordered = copy.deepcopy(tree)
        if isinstance(ordered, tuple):  # pragma: no cover - 防御性兼容
            ordered = ordered[0]
        expressions = list(ordered.expressions or [])
        if getattr(ordered, "args", {}).get("distinct") is not None and len(expressions) > 1:
            # 带 DISTINCT 且输出顺序敏感时保持原序
            return normalized, normalized
        expressions.sort(key=lambda item: item.sql(dialect="postgres", normalize=True))
        ordered.set("expressions", expressions)
        return ordered.sql(dialect="postgres", normalize=True), normalized
    except Exception:  # noqa: BLE001 - 排序规范化失败时退化为普通规范化
        return normalized, normalized


def _extract_candidate_sql(candidate: Any) -> str | None:
    if candidate is None:
        return None
    if isinstance(candidate, str):
        return candidate
    if isinstance(candidate, dict):
        for key in ("sql", "parsed_s2sql", "corrected_s2sql", "s2sql", "raw_sql"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None
    for attr in ("parsed_s2sql", "sql", "corrected_s2sql", "s2sql"):
        value = getattr(candidate, attr, None)
        if isinstance(value, str) and value.strip():
            return value
    return None


class SCVoteResult(str):
    """OnePassSC 投票结果：本身为共识 SQL 字符串，同时带完整投票元信息。"""

    def __new__(
        cls,
        sql: str,
        *,
        consensus_score: float,
        max_votes: int,
        total_votes: int,
        vote_counts: dict[str, int] | None = None,
        candidates: list[str | None] | None = None,
        valid_votes: int = 0,
    ) -> "SCVoteResult":
        obj = super().__new__(cls, str(sql or ""))
        obj.sql = str(sql or "")
        obj.parsed_s2sql = str(sql or "")
        obj.sc_consensus_score = round(float(consensus_score or 0.0), 2)
        obj.consensus_score = obj.sc_consensus_score
        obj.max_votes = int(max_votes)
        obj.total_votes = int(total_votes)
        obj.valid_votes = int(valid_votes)
        obj.vote_counts = dict(vote_counts or {})
        obj.candidates = list(candidates or [])
        return obj

    def __getitem__(self, key: str) -> Any:
        payload = self.to_dict()
        if key == "consensus_score":
            return self.consensus_score
        if key == "votes":
            return self.candidates
        return payload.get(key)

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict() or key == "consensus_score"

    def get(self, key: str, default: Any = None) -> Any:
        value = self[key]
        return default if value is None else value

    def to_dict(self) -> dict[str, Any]:
        return {
            "sql": self.sql,
            "parsed_s2sql": self.sql,
            "sc_consensus_score": self.sc_consensus_score,
            "max_votes": self.max_votes,
            "total_votes": self.total_votes,
            "vote_counts": dict(self.vote_counts),
        }


def _vote_candidates(
    candidates: list[Any],
    *,
    expected_votes: int | None = None,
) -> SCVoteResult:
    normalized_candidates: list[str | None] = []
    valid: list[tuple[int, str, str]] = []
    for index, candidate in enumerate(candidates):
        raw = _extract_candidate_sql(candidate)
        if raw is None or not raw.strip():
            normalized_candidates.append(None)
            continue
        try:
            key, representative = _canonical_vote_key(raw)
        except S2SQLSyntaxError:
            normalized_candidates.append(raw.strip())
            continue
        normalized_candidates.append(representative)
        valid.append((index, key, representative))
    total_votes = int(expected_votes) if expected_votes is not None else len(candidates)
    total_votes = max(total_votes, len(valid), 0)
    if not valid or total_votes <= 0:
        return SCVoteResult(
            "",
            consensus_score=0.0,
            max_votes=0,
            total_votes=total_votes,
            vote_counts={},
            candidates=normalized_candidates,
            valid_votes=0,
        )
    groups: dict[str, list[tuple[int, str]]] = {}
    for index, key, representative in valid:
        groups.setdefault(key, []).append((index, representative))
    # 先按票数降序，再按首次出现序号升序，保证确定性
    winner_key = sorted(
        groups.keys(),
        key=lambda key: (-len(groups[key]), groups[key][0][0]),
    )[0]
    winner_entries = groups[winner_key]
    max_votes = len(winner_entries)
    winner_sql = winner_entries[0][1]
    counts = {key: len(entries) for key, entries in groups.items()}
    score = round(max_votes / total_votes, 2)
    return SCVoteResult(
        winner_sql,
        consensus_score=score,
        max_votes=max_votes,
        total_votes=total_votes,
        vote_counts=counts,
        candidates=normalized_candidates,
        valid_votes=len(valid),
    )


class OnePassSC:
    """OnePassSC 自洽投票器：对多路 S2SQL 做 AST 规范化并选出共识最高的一条。"""

    def __init__(
        self,
        votes: int = DEFAULT_SC_VOTES,
        *,
        temperature: float = 0.0,
    ) -> None:
        self.votes = max(1, int(votes or DEFAULT_SC_VOTES))
        self.temperature = float(temperature)

    def vote(
        self,
        candidates: list[Any],
        *,
        expected_votes: int | None = None,
    ) -> SCVoteResult:
        expected = expected_votes if expected_votes is not None else max(
            self.votes, len(candidates)
        )
        return _vote_candidates(candidates, expected_votes=expected)

    async def vote_async(
        self,
        candidates: list[Any],
        *,
        expected_votes: int | None = None,
    ) -> SCVoteResult:
        return self.vote(candidates, expected_votes=expected_votes)

    async def run(self, generators: list[Any]) -> SCVoteResult:
        """并发执行多路生成器（函数/协程/字符串）并投票。"""
        results: list[Any] = []
        for generator in generators:
            try:
                value = generator() if callable(generator) else generator
                if inspect.isawaitable(value):
                    value = await value
                results.append(value)
            except Exception as exc:  # noqa: BLE001 - 单路失败计入总票数但不产出有效票
                logger.warning("OnePassSC 单路生成失败：%s", exc)
                results.append(None)
        return self.vote(results, expected_votes=len(generators))

    __call__ = vote


def one_pass_sc_vote(
    candidates: list[Any], *, expected_votes: int | None = None
) -> SCVoteResult:
    """便捷函数：对候选 S2SQL 列表执行 OnePassSC 投票。"""
    return _vote_candidates(candidates, expected_votes=expected_votes)


def one_pass_sc(
    candidates: list[Any], *, expected_votes: int | None = None
) -> SCVoteResult:
    """别名入口。"""
    return one_pass_sc_vote(candidates, expected_votes=expected_votes)


def inject_mock_drift(
    vote_index: int = 1,
    hook: Callable[[int, str], str] | None = None,
) -> None:
    """便捷钩子：在 Mock 多路投票中注入 1 路漂移/错误。"""
    configure_mock_simulation(drift_vote_index=vote_index, drift_hook=hook)


def clear_mock_drift() -> None:
    reset_mock_simulation()


OnePassSCVoter = OnePassSC
vote_s2sql = one_pass_sc_vote


# ---------------------------------------------------------------------------
# 第一轮：规则快速收敛（STRICT -> MODERATE -> LOOSE）
# ---------------------------------------------------------------------------


def _get(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, dict):
        return entry.get(key, default)
    return getattr(entry, key, default)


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


def _pool_text_terms(pool: dict[str, Any]) -> list[str]:
    terms: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in terms:
            terms.append(text)

    _add(pool.get("pool_id"))
    _add(pool.get("pool_name"))
    _add(pool.get("column_comment"))
    for item in _as_list(pool.get("synonyms")):
        _add(item)
    return terms


def rule_round_candidates(
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
    grounding: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    """第一轮规则快速收敛：按 STRICT/MODERATE/LOOSE 收集高置信语义候选。"""
    q = str(question or "")
    lowered = q.casefold()
    buckets: dict[str, list[dict[str, Any]]] = {
        "STRICT": [],
        "MODERATE": [],
        "LOOSE": [],
    }
    seen: set[tuple[str, str, str]] = set()

    def _push(tier: str, item: dict[str, Any]) -> None:
        key = (
            tier,
            str(item.get("pool_id") or ""),
            str(item.get("matched_text") or ""),
        )
        if key in seen:
            return
        seen.add(key)
        buckets[tier].append(item)

    # 值级锚定精确命中（Phase 7B 字典 + 主数据）
    for match in _as_list(_get(grounding, "dict_matches", [])):
        pool_id = _get(match, "pool_id")
        if not pool_id:
            continue
        _push(
            "STRICT",
            {
                "pool_id": str(pool_id),
                "matched_text": str(
                    _get(match, "matched_text")
                    or _get(match, "logical_code")
                    or ""
                ),
                "kind": "DICT_EXACT",
                "logical_code": _get(match, "logical_code"),
                "dict_id": _get(match, "dict_id"),
            },
        )
    for match in _as_list(_get(grounding, "master_matches", [])):
        pool_id = _get(match, "resolved_pool_id")
        if not pool_id:
            continue
        tier = "STRICT" if _get(match, "canonical_value") else "MODERATE"
        _push(
            tier,
            {
                "pool_id": str(pool_id),
                "matched_text": str(
                    _get(match, "matched_text")
                    or _get(match, "canonical_value")
                    or ""
                ),
                "kind": "MASTER_VALUE",
                "canonical_value": _get(match, "canonical_value"),
            },
        )

    for pool in recalled_pools or []:
        if not isinstance(pool, dict):
            continue
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id:
            continue
        pool_name = str(pool.get("pool_name") or "").strip()
        synonyms = [str(item).strip() for item in _as_list(pool.get("synonyms")) if str(item).strip()]
        if (pool_id and pool_id.casefold() in lowered) or (
            pool_name and pool_name.casefold() in lowered
        ):
            _push(
                "STRICT",
                {
                    "pool_id": pool_id,
                    "matched_text": pool_name if pool_name and pool_name.casefold() in lowered else pool_id,
                    "kind": "POOL_NAME",
                },
            )
            continue
        matched_synonym = next(
            (syn for syn in synonyms if len(syn) >= 2 and syn.casefold() in lowered),
            None,
        )
        if matched_synonym:
            _push(
                "MODERATE",
                {
                    "pool_id": pool_id,
                    "matched_text": matched_synonym,
                    "kind": "SYNONYM",
                },
            )
            continue
        description = str(pool.get("pool_desc") or "")
        fragments = [frag for frag in re.findall(r"[\u4e00-\u9fff]{2,}", description)]
        matched_fragment = next(
            (frag for frag in fragments if frag.casefold() in lowered),
            None,
        )
        if matched_fragment:
            _push(
                "LOOSE",
                {
                    "pool_id": pool_id,
                    "matched_text": matched_fragment,
                    "kind": "DESC_FRAGMENT",
                },
            )
    return buckets


# ---------------------------------------------------------------------------
# 第二轮：Mock 完备仿真 S2SQL 生成
# ---------------------------------------------------------------------------


def _is_formula_pool(pool: dict[str, Any]) -> bool:
    return str(pool.get("pool_kind") or "").upper() == "FORMULA" or bool(
        pool.get("formula_expr")
    )


def _is_metric_pool(pool: dict[str, Any]) -> bool:
    if _is_formula_pool(pool):
        return True
    data_type = str(pool.get("data_type") or "").upper()
    if data_type in {
        "NUMBER",
        "NUMERIC",
        "DECIMAL",
        "DOUBLE",
        "FLOAT",
        "REAL",
        "INTEGER",
        "INT",
        "BIGINT",
    }:
        return True
    return bool(pool.get("is_metric"))


def _pool_match_score(pool: dict[str, Any], question: str) -> int:
    lowered = question.casefold()
    score = 0
    pool_name = str(pool.get("pool_name") or "").strip()
    pool_id = str(pool.get("pool_id") or "").strip()
    if pool_name and pool_name.casefold() in lowered:
        score += 20 + len(pool_name)
    if pool_id and pool_id.casefold() in lowered:
        score += 15 + len(pool_id)
    for synonym in _as_list(pool.get("synonyms")):
        text = str(synonym).strip()
        if len(text) >= 2 and text.casefold() in lowered:
            score += 10 + len(text)
    return score


def _is_group_question(question: str) -> bool:
    q = question or ""
    return any(
        keyword in q
        for keyword in ("按", "分组", "每个", "各产品", "各类", "分别", "group by", "GROUP BY")
    )


def _is_complex_metric_question(question: str) -> bool:
    q = question or ""
    lowered = q.lower()
    return any(
        keyword in lowered
        for keyword in ("超过", "大于", "高于", "低于", "小于", "having", "case when", "分层", "占比", "等级")
    )


def _extract_codes(question: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}\d{3,8})(?![A-Za-z0-9])", question or "")))


def _extract_threshold(question: str) -> int | float:
    match = re.search(
        r"(?:超过|大于|高于|低于|小于|>=|>|<=|<)\s*(\d+(?:\.\d+)?)\s*(万|亿)?",
        question or "",
    )
    if not match:
        return 1_000_000
    try:
        value = float(match.group(1))
    except ValueError:
        return 1_000_000
    unit = match.group(2)
    if unit == "万":
        value *= 10_000
    elif unit == "亿":
        value *= 100_000_000
    return int(value) if value == int(value) else value


def _pick_code_pool(pools: list[dict[str, Any]]) -> dict[str, Any] | None:
    for pool in pools:
        text = f"{pool.get('pool_id') or ''} {pool.get('pool_name') or ''} "
        terms = " ".join(_pool_text_terms(pool))
        if "代码" in terms or "_code" in text.lower():
            return pool
    return None


def _pick_time_pool(pools: list[dict[str, Any]]) -> dict[str, Any] | None:
    for pool in pools:
        if bool(pool.get("is_time_axis")) or str(pool.get("data_type") or "").upper() == "DATE":
            return pool
    return None


def _generate_mock_s2sql(
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
) -> str:
    q = str(question or "").strip()
    pools = [
        dict(pool)
        for pool in (recalled_pools or [])
        if isinstance(pool, dict) and not recall_service.is_noise_pool(pool)
    ]
    metric_pools = [pool for pool in pools if _is_metric_pool(pool)]
    dimension_pools = [pool for pool in pools if not _is_metric_pool(pool)]
    entity_ids = {
        str(pool.get("entity_id") or "").strip()
        for pool in pools
        if str(pool.get("entity_id") or "").strip()
    }
    group_pool_ids: set[str] = set()
    try:
        for group in recall_service.match_field_groups(
            q, entity_ids=entity_ids or None
        ):
            for pool_id in group.get("pool_ids") or []:
                group_pool_ids.add(str(pool_id))
    except Exception:  # noqa: BLE001 - 分组主题仿真失败不阻断 S2SQL Mock
        group_pool_ids = set()

    def _score(pool: dict[str, Any]) -> int:
        score = _pool_match_score(pool, q)
        if str(pool.get("pool_id") or "") in group_pool_ids:
            score += 5
        return score

    metrics = metric_pools
    dimensions = dimension_pools
    metrics.sort(key=lambda pool: (-_score(pool), str(pool.get("pool_id") or "")))
    dimensions.sort(key=lambda pool: (-_score(pool), str(pool.get("pool_id") or "")))

    selected_metrics = [pool for pool in metrics if _score(pool) > 0][:2]
    if not selected_metrics and metrics:
        selected_metrics = [metrics[0]]
    selected_dims = [pool for pool in dimensions if _score(pool) > 0][:2]

    group_wanted = _is_group_question(q) and bool(selected_metrics)
    if group_wanted and not selected_dims and dimensions:
        selected_dims = [dimensions[0]]

    where_parts: list[str] = []
    codes = _extract_codes(q)
    code_pool = _pick_code_pool(pools)
    if codes and code_pool is not None:
        code_col = str(code_pool.get("pool_id") or "")
        literals = ", ".join("'" + code.replace("'", "''") + "'" for code in codes)
        if len(codes) == 1:
            where_parts.append(f"{code_col} = {literals}")
        else:
            where_parts.append(f"{code_col} IN ({literals})")

    # 业务口径规则（NAMED_FILTER 等）结构化过滤落地到 S2SQL WHERE
    pool_id_set = {str(pool.get("pool_id") or "") for pool in pools}
    try:
        triggered_rules = rule_matcher.match_rules(
            q, recalled_pools=pools, entity_ids=entity_ids or None
        )
        constraints = rule_matcher.extract_rule_constraints(triggered_rules)
    except Exception:  # noqa: BLE001
        constraints = {}
    for condition in constraints.get("conditions") or []:
        pool_id = str(condition.get("pool_id") or "")
        if not pool_id or pool_id not in pool_id_set:
            continue
        op = str(condition.get("op") or "EQ").upper()
        values = condition.get("value")
        value_list = values if isinstance(values, list) else [values]
        if op == "IS_NULL":
            clause = f"{pool_id} IS NULL"
        elif not value_list:
            continue
        else:
            rendered: list[str] = []
            for value in value_list:
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    rendered.append(str(value))
                else:
                    rendered.append("'" + str(value).replace("'", "''") + "'")
            if op in {"IN", "NOT_IN"} or (op == "EQ" and len(rendered) > 1):
                keyword = "NOT IN" if op == "NOT_IN" else "IN"
                clause = f"{pool_id} {keyword} ({', '.join(rendered)})"
            elif op == "BETWEEN" and len(rendered) == 2:
                clause = f"{pool_id} BETWEEN {rendered[0]} AND {rendered[1]}"
            else:
                operator = {
                    "EQ": "=",
                    "NEQ": "<>",
                    "GT": ">",
                    "GTE": ">=",
                    "LT": "<",
                    "LTE": "<=",
                    "LIKE": "LIKE",
                }.get(op, "=")
                clause = f"{pool_id} {operator} {rendered[0]}"
        if clause not in where_parts:
            where_parts.append(clause)

    date_match = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", q)
    time_pool = _pick_time_pool(pools)
    if date_match and time_pool is not None:
        year, month, day = (int(part) for part in date_match.groups())
        date_text = f"{year:04d}-{month:02d}-{day:02d}"
        where_parts.append(
            f"{time_pool.get('pool_id')} >= '{date_text}'"
        )

    if not selected_metrics and not selected_dims:
        return f"SELECT 1 AS value FROM {LOGICAL_TABLE}"

    if group_wanted and selected_dims:
        dim_col = str(selected_dims[0].get("pool_id") or "")
        metric_col = str(selected_metrics[0].get("pool_id") or "")
        where_sql = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
        if _is_complex_metric_question(q):
            threshold = _extract_threshold(q)
            metric_expr = f"SUM({metric_col})"
            if _is_formula_pool(selected_metrics[0]):
                metric_expr = metric_col
            return (
                f"SELECT {dim_col}, "
                f"CASE WHEN {metric_expr} > {threshold} THEN 'HIGH' ELSE 'LOW' END AS tier "
                f"FROM {LOGICAL_TABLE}{where_sql} "
                f"GROUP BY {dim_col} HAVING {metric_expr} > {threshold}"
            )
        # 故意输出裸度量列，由确定性 AggCorrector 在后续自动补全 SUM(...)
        return (
            f"SELECT {dim_col}, {metric_col} FROM {LOGICAL_TABLE}{where_sql} "
            f"GROUP BY {dim_col}"
        )

    select_cols: list[str] = []
    for pool in selected_dims:
        select_cols.append(str(pool.get("pool_id") or ""))
    for pool in selected_metrics:
        select_cols.append(str(pool.get("pool_id") or ""))
    select_cols = [col for col in dict.fromkeys(select_cols) if col] or ["1"]
    where_sql = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    return f"SELECT {', '.join(select_cols)} FROM {LOGICAL_TABLE}{where_sql}"


def _effective_hook_index(attr_value: int | None, env_name: str) -> int | None:
    if attr_value is not None:
        return int(attr_value)
    raw = str(os.getenv(env_name, "") or "").strip()
    if raw.isdigit():
        return int(raw)
    return None


def _mock_drift_enabled() -> bool:
    return str(os.getenv("S2SQL_MOCK_DRIFT", "") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _drift_sql(base_sql: str) -> str:
    tables = re.search(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_]*)", base_sql, flags=re.I)
    table = tables.group(1) if tables else LOGICAL_TABLE
    return f"SELECT COUNT(*) AS drift_count FROM {table}"


async def _generate_mock_vote(
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
    *,
    vote_index: int,
    temperature: float,
) -> str:
    await asyncio.sleep(0)
    fail_index = _effective_hook_index(
        MOCK_FAIL_VOTE_INDEX, "S2SQL_MOCK_FAIL_VOTE_INDEX"
    )
    if fail_index is not None and vote_index == fail_index and float(temperature) == 0.0:
        # 故意返回语法非法语句，触发温度 0 -> 0.5 重试路径
        return "SELEC broken FROM"
    base_sql = _generate_mock_s2sql(question, recalled_pools)
    drift_index = _effective_hook_index(
        MOCK_DRIFT_VOTE_INDEX, "S2SQL_MOCK_DRIFT_VOTE_INDEX"
    )
    if drift_index is None and _mock_drift_enabled():
        drift_index = 1
    if drift_index is not None and vote_index == drift_index:
        base_sql = _drift_sql(base_sql)
    if MOCK_DRIFT_HOOK is not None and vote_index == (
        drift_index if drift_index is not None else 0
    ):
        try:
            drifted = MOCK_DRIFT_HOOK(vote_index, base_sql)
            if isinstance(drifted, str) and drifted.strip():
                base_sql = drifted.strip()
        except Exception as exc:  # noqa: BLE001 - 仿真钩子异常不阻断正常投票
            logger.warning("Mock 漂移钩子执行失败：%s", exc)
    return base_sql


async def _generate_openai_vote(
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
    *,
    vote_index: int,
    votes: int,
    temperature: float,
    few_shots: list[dict[str, Any]] | None,
    value_grounding: Any,
    previous_s2sql: str | None,
    telemetry_out: dict[str, int] | None,
) -> str:
    from openai import AsyncOpenAI

    settings = get_settings()
    prompt_payload = s2sql_prompt_builder.build_s2sql_prompt(
        question,
        recalled_pools,
        few_shots=few_shots,
        value_grounding=value_grounding,
        vote_index=vote_index,
        votes=votes,
        previous_s2sql=previous_s2sql,
    )
    try:
        from app.services import model_router

        route = model_router.select_route(question, routing_key=f"{question}:{vote_index}")
    except Exception:  # noqa: BLE001
        route = {}
    model_name = str(
        getattr(settings, "LLM_MODEL", "")
        or route.get("adapter_model_name")
        or "base-27b"
    )
    client = AsyncOpenAI(
        base_url=settings.LLM_BASE_URL,
        api_key=settings.LLM_API_KEY,
    )
    try:
        response = await client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": prompt_payload["system_prompt"]},
                {"role": "user", "content": prompt_payload["user_prompt"]},
            ],
            temperature=float(temperature),
        )
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass
    if telemetry_out is not None:
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", None)
        completion_tokens = getattr(usage, "completion_tokens", None)
        if isinstance(usage, dict):
            prompt_tokens = prompt_tokens or usage.get("prompt_tokens")
            completion_tokens = completion_tokens or usage.get("completion_tokens")
        if prompt_tokens:
            telemetry_out["prompt_tokens"] = telemetry_out.get("prompt_tokens", 0) + int(prompt_tokens)
        if completion_tokens:
            telemetry_out["completion_tokens"] = telemetry_out.get("completion_tokens", 0) + int(completion_tokens)
        else:
            content_len = len(str(response.choices[0].message.content or "")) if getattr(response, "choices", None) else 0
            telemetry_out["completion_tokens"] = telemetry_out.get("completion_tokens", 0) + max(1, content_len // 4)
    content = ""
    if getattr(response, "choices", None):
        content = str(response.choices[0].message.content or "")
    return content


# ---------------------------------------------------------------------------
# 两轮解析主入口
# ---------------------------------------------------------------------------


@dataclass
class S2SqlParseResult:
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = field(default_factory=list)
    engine_mode: str = "S2SQL"
    sc_votes: int = 1
    rule_candidates: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    votes: list[str | None] = field(default_factory=list)
    max_votes: int = 0
    retry_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def sql(self) -> str | None:
        return self.corrected_s2sql or self.parsed_s2sql

    @property
    def consensus_score(self) -> float | None:
        return self.sc_consensus_score

    def to_dict(self) -> dict[str, Any]:
        return {
            "parsed_s2sql": self.parsed_s2sql,
            "corrected_s2sql": self.corrected_s2sql,
            "sc_consensus_score": self.sc_consensus_score,
            "rule_corrections": list(self.rule_corrections),
            "engine_mode": self.engine_mode,
            "sc_votes": self.sc_votes,
            "votes": list(self.votes),
            "max_votes": self.max_votes,
            "retry_count": self.retry_count,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


async def _generate_and_normalize_vote(
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
    *,
    vote_index: int,
    votes: int,
    few_shots: list[dict[str, Any]] | None,
    value_grounding: Any,
    previous_s2sql: str | None,
    telemetry_out: dict[str, int],
) -> tuple[str | None, int]:
    """生成单路 S2SQL 并以规范化校验；语法失败且温度 0 时以 0.5 重试一次。"""
    settings = get_settings()
    retries = 0

    async def _generate(temperature: float) -> str:
        if settings.LLM_MODE == "openai":
            return await _generate_openai_vote(
                question,
                recalled_pools,
                vote_index=vote_index,
                votes=votes,
                temperature=temperature,
                few_shots=few_shots,
                value_grounding=value_grounding,
                previous_s2sql=previous_s2sql,
                telemetry_out=telemetry_out,
            )
        return await _generate_mock_vote(
            question,
            recalled_pools,
            vote_index=vote_index,
            temperature=temperature,
        )

    try:
        raw = await _generate(0.0)
        return canonicalize_s2sql(raw), retries
    except Exception as first_exc:  # noqa: BLE001 - 温度 0 失败自动升至 0.5 重试一次
        logger.debug(
            "S2SQL 第 %s 路温度 0 生成/校验失败，切换 temperature=0.5 重试：%s",
            vote_index,
            first_exc,
        )
        retries = 1
        try:
            raw = await _generate(0.5)
            return canonicalize_s2sql(raw), retries
        except Exception as second_exc:  # noqa: BLE001
            logger.warning(
                "S2SQL 第 %s 路温度 0.5 重试仍失败：%s",
                vote_index,
                second_exc,
            )
            return None, retries


async def parse_s2sql(
    question: str,
    recalled_pools: list[dict[str, Any]] | None = None,
    *,
    few_shots: list[dict[str, Any]] | None = None,
    domains: list[dict[str, Any]] | None = None,
    value_grounding: Any = None,
    sc_votes: int = 1,
    engine_mode: str = "S2SQL",
    previous_s2sql: str | None = None,
    temperature: float = 0.0,
    grounding: Any = None,
) -> S2SqlParseResult:
    """两轮解析主入口：规则快速收敛 + 并发多路 S2SQL 生成与 OnePassSC 投票。"""
    _ = domains, engine_mode
    q = str(question or "").strip()
    if not q:
        return S2SqlParseResult(sc_votes=max(1, int(sc_votes or 1)))

    pools = [
        dict(pool)
        for pool in (recalled_pools or [])
        if isinstance(pool, dict) and not recall_service.is_noise_pool(pool)
    ]
    if not pools:
        try:
            pools = recall_service.recall_pools(q, top_k=15)
        except Exception:  # noqa: BLE001
            pools = []
    grounding = value_grounding if value_grounding is not None else grounding
    if grounding is None:
        try:
            from app.services import value_grounding_service

            grounding = value_grounding_service.ground_question(q)
        except Exception:  # noqa: BLE001
            grounding = None

    # 第一轮：规则快速收敛（跳过 SQL 生成，仅收集高置信语义候选）
    candidates = rule_round_candidates(q, pools, grounding)

    # 第二轮：并发生成 sc_votes 路 S2SQL
    vote_count = max(1, min(9, int(sc_votes or 1)))
    telemetry_out: dict[str, int] = {}
    tasks = [
        asyncio.create_task(
            _generate_and_normalize_vote(
                q,
                pools,
                vote_index=index,
                votes=vote_count,
                few_shots=few_shots,
                value_grounding=grounding,
                previous_s2sql=previous_s2sql,
                telemetry_out=telemetry_out,
            )
        )
        for index in range(vote_count)
    ]
    generated = await asyncio.gather(*tasks)
    raw_candidates = [item[0] for item in generated]
    retry_count = sum(item[1] for item in generated)

    scorer = OnePassSC(votes=vote_count, temperature=temperature)
    vote_result = scorer.vote(raw_candidates, expected_votes=vote_count)
    if not vote_result.sql:
        raise S2SQLParseError("多路 S2SQL 均未产出合法 SELECT 语句")

    # 确定性规则修正链（仅修正一次，不交回 LLM 二次改写）
    corrector = RuleCorrector(pools=pools)
    corrected: RuleCorrectionResult = corrector.correct(vote_result.sql)
    return S2SqlParseResult(
        parsed_s2sql=vote_result.sql,
        corrected_s2sql=str(corrected),
        sc_consensus_score=vote_result.sc_consensus_score,
        rule_corrections=list(corrected.corrections),
        engine_mode="S2SQL",
        sc_votes=vote_count,
        rule_candidates=candidates,
        votes=raw_candidates,
        max_votes=vote_result.max_votes,
        retry_count=retry_count,
        prompt_tokens=int(telemetry_out.get("prompt_tokens") or 0),
        completion_tokens=int(telemetry_out.get("completion_tokens") or 0),
    )


__all__ = [
    "DEFAULT_SC_VOTES",
    "LOGICAL_TABLE",
    "OnePassSC",
    "OnePassSCVoter",
    "S2SQLParseError",
    "S2SQLSyntaxError",
    "S2SqlParseResult",
    "SCVoteResult",
    "canonicalize_s2sql",
    "clear_mock_drift",
    "configure_mock_simulation",
    "inject_mock_drift",
    "one_pass_sc",
    "one_pass_sc_vote",
    "parse_s2sql",
    "reset_mock_simulation",
    "rule_round_candidates",
    "vote_s2sql",
]
