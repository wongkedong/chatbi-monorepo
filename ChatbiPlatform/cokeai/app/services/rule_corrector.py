"""sqlglot 确定性规则修正链（零 LLM 成本，S2SQL 与 DSL 共用能力）。

串联 4 个确定性修正器：
1. GrammarCorrector：剔除 Markdown 代码块包裹 / 多余分号，拦截非 SELECT 语句；
2. SchemaCorrector：将字段中文名/别名统一归一为标准 pool_id；
3. AggCorrector：存在 GROUP BY 但度量指标漏写聚合函数时补齐默认聚合（如 SUM）；
4. TimeCorrector：规范日期字面量格式、比较操作符方向与 BETWEEN 边界顺序。

本模块只依赖 sqlglot 与纯 Python，零数据库/零 Redis 直连。
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import date
from typing import Any

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

DEFAULT_AGG = "SUM"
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
_METRIC_ADDITIVITIES = {
    "ADDITIVE",
    "SEMI_ADDITIVE_LAST",
    "SEMI_ADDITIVE_AVG",
    "NON_ADDITIVE",
}
_DATE_DATA_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIMESTAMPTZ"}
_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*\s*\n?([\s\S]*?)\n?```$")
_DATE_TEXT_RE = re.compile(
    r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*$"
)
_DATE_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_AGG_FACTORY: dict[str, type[exp.AggFunc]] = {
    "SUM": exp.Sum,
    "AVG": exp.Avg,
    "MAX": exp.Max,
    "MIN": exp.Min,
    "COUNT": exp.Count,
}
_NORMALIZED_ALIAS_RE = re.compile(r"\s+")


class RuleCorrectionError(ValueError):
    """规则修正链校验失败（如非 SELECT 语句、语法完全不可解析）。"""


class RuleCorrectionResult(str):
    """修正后的 SQL 字符串（可直接当 str 使用），附带修正明细。"""

    def __new__(
        cls,
        sql: str,
        *,
        corrections: list[str] | None = None,
        applied_rules: list[str] | None = None,
    ) -> "RuleCorrectionResult":
        obj = super().__new__(cls, str(sql))
        obj.sql = str(sql)
        obj.corrected_sql = str(sql)
        obj.corrections = list(corrections or [])
        obj.rule_corrections = list(corrections or [])
        obj.applied_rules = list(applied_rules or [])
        return obj


def _to_text(value: Any) -> str:
    return _NORMALIZED_ALIAS_RE.sub(" ", str(value or "").strip())


def _parse_iso_date(raw: str) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    match = _DATE_TEXT_RE.match(text)
    if match is None:
        match = _DATE_COMPACT_RE.match(text)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _make_agg(agg: str, column: exp.Column) -> exp.AggFunc:
    name = str(agg or DEFAULT_AGG).strip().upper()
    factory = _AGG_FACTORY.get(name)
    if factory is exp.Count:
        return exp.Count(this=column.copy())
    if factory is not None:
        return factory(this=column.copy())
    return exp.Anonymous(this=name, expressions=[column.copy()])


# ---------------------------------------------------------------------------
# 1. GrammarCorrector：清洁与 SELECT 白名单
# ---------------------------------------------------------------------------


class GrammarCorrector:
    """剔除 Markdown 代码块与多余分号，解析并强校验单条 SELECT。"""

    rule_name = "GRAMMAR"

    def clean_text(self, sql: Any) -> tuple[str, list[str]]:
        notes: list[str] = []
        text = str(sql or "").strip()
        if not text:
            raise RuleCorrectionError("SQL 不能为空")
        if "```" in text:
            stripped = text.strip()
            match = _FENCE_RE.match(stripped)
            if match:
                text = match.group(1).strip()
                notes.append("剔除 Markdown 代码块包裹")
            else:
                # 兼容模型在代码块前后夹带解释文字的情况，取最后一个代码块内容
                blocks = re.findall(r"```[A-Za-z0-9_-]*\s*\n?([\s\S]*?)```", stripped)
                if blocks:
                    text = blocks[-1].strip()
                    notes.append("剔除 Markdown 代码块包裹")
        text = text.strip()
        if ";" in text:
            cleaned = text.rstrip("; \t\r\n")
            if ";" in cleaned:
                # 多语句：保留给 sqlglot 解析后由单语句校验明确拒绝
                text = cleaned
            else:
                text = cleaned
                notes.append("剔除多余分号")
        return text, notes

    def parse_select(self, sql: Any) -> tuple[exp.Expression, list[str]]:
        cleaned, notes = self.clean_text(sql)
        try:
            statements = [
                item
                for item in sqlglot.parse(cleaned, read="postgres")
                if item is not None
            ]
        except Exception as exc:  # noqa: BLE001 - sqlglot 语法错误统一包装
            raise RuleCorrectionError(f"S2SQL 语法解析失败：{exc}") from exc
        if len(statements) != 1:
            raise RuleCorrectionError("仅允许单条 SELECT 语句（含 WITH CTE）")
        tree = statements[0]
        if not isinstance(tree, (exp.Select, exp.Union)):
            raise RuleCorrectionError("仅允许 SELECT 查询语句，禁止 DML/DDL 语句")
        return tree, notes

    def apply(self, tree: exp.Expression) -> tuple[exp.Expression, list[str]]:
        # 解析阶段已完成 SELECT 白名单校验
        return tree, []

    def correct(self, sql: Any) -> RuleCorrectionResult:
        tree, notes = self.parse_select(sql)
        output = tree.sql(dialect="postgres", normalize=True)
        return RuleCorrectionResult(
            output, corrections=notes, applied_rules=[self.rule_name]
        )


# ---------------------------------------------------------------------------
# 2. SchemaCorrector：中文名/别名 -> 标准 pool_id
# ---------------------------------------------------------------------------


def _build_alias_map(
    pools: Any = None, alias_map: dict[str, str] | None = None
) -> dict[str, str]:
    mapping: dict[str, str] = {}

    def _add(alias: Any, pool_id: str) -> None:
        text = str(alias or "").strip()
        pool = str(pool_id or "").strip()
        if not text or not pool:
            return
        mapping.setdefault(text.casefold(), pool)

    if alias_map:
        for alias, pool_id in alias_map.items():
            _add(alias, pool_id)

    pool_items: list[dict[str, Any]] = []
    if isinstance(pools, dict):
        for key, value in pools.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("pool_id", key)
                pool_items.append(item)
    elif isinstance(pools, (list, tuple, set)):
        pool_items = [dict(item) for item in pools if isinstance(item, dict)]
    for pool in pool_items:
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id:
            continue
        candidates = [
            pool_id,
            pool.get("pool_name"),
            pool.get("alias"),
            pool.get("column_comment"),
        ]
        raw_synonyms = pool.get("synonyms") or []
        if isinstance(raw_synonyms, str):
            raw_synonyms = re.split(r"[,，、;；\n]+", raw_synonyms)
        if isinstance(raw_synonyms, (list, tuple, set)):
            candidates.extend(raw_synonyms)
        raw_aliases = pool.get("aliases") or []
        if isinstance(raw_aliases, (list, tuple, set)):
            candidates.extend(raw_aliases)
        for alias in candidates:
            _add(alias, pool_id)
    return mapping


class SchemaCorrector:
    """将 SELECT/WHERE/GROUP BY/ORDER BY 中的中文名或别名归一为标准 pool_id。"""

    rule_name = "SCHEMA"

    def __init__(
        self,
        *,
        pools: Any = None,
        alias_map: dict[str, str] | None = None,
    ) -> None:
        self.pools = pools
        self.alias_map = dict(alias_map or {})

    def apply(
        self,
        tree: exp.Expression,
        *,
        pools: Any = None,
        alias_map: dict[str, str] | None = None,
    ) -> tuple[exp.Expression, list[str]]:
        mapping = _build_alias_map(
            pools if pools is not None else self.pools,
            {**self.alias_map, **(alias_map or {})} or None,
        )
        if not mapping:
            return tree, []

        skip_ids: set[int] = set()
        for alias in tree.find_all(exp.Alias):
            target = alias.args.get("alias")
            if isinstance(target, exp.Identifier):
                skip_ids.add(id(target))
        for table in tree.find_all(exp.Table):
            target = table.this
            if isinstance(target, exp.Identifier):
                skip_ids.add(id(target))
            table_alias = table.args.get("alias")
            if isinstance(table_alias, exp.TableAlias):
                for node in table_alias.walk():
                    if isinstance(node, exp.Identifier):
                        skip_ids.add(id(node))
        for cte in tree.find_all(exp.CTE):
            alias_node = cte.args.get("alias")
            if alias_node is not None:
                for node in alias_node.walk():
                    if isinstance(node, exp.Identifier):
                        skip_ids.add(id(node))
        for column in tree.find_all(exp.Column):
            table_ref = column.args.get("table")
            if isinstance(table_ref, exp.Identifier):
                skip_ids.add(id(table_ref))

        notes: list[str] = []
        rewritten: Counter[str] = Counter()
        for node in list(tree.find_all(exp.Identifier)):
            if id(node) in skip_ids:
                continue
            raw_name = str(node.name or "").strip()
            if not raw_name:
                continue
            target = mapping.get(raw_name.casefold())
            if not target or raw_name == target:
                continue
            node.replace(exp.to_identifier(target))
            rewritten[f"{raw_name}->{target}"] += 1
        for item in rewritten:
            notes.append(f"字段名/别名归一：{item}")
        return tree, notes

    def correct(self, sql: Any, *, pools: Any = None, alias_map: dict[str, str] | None = None) -> RuleCorrectionResult:
        grammar = GrammarCorrector()
        tree, notes = grammar.parse_select(sql)
        tree, schema_notes = self.apply(tree, pools=pools, alias_map=alias_map)
        notes.extend(schema_notes)
        return RuleCorrectionResult(
            tree.sql(dialect="postgres", normalize=True),
            corrections=notes,
            applied_rules=[grammar.rule_name, self.rule_name],
        )


# ---------------------------------------------------------------------------
# 3. AggCorrector：GROUP BY 下漏写聚合函数自动补齐
# ---------------------------------------------------------------------------


def _build_metric_aggs(
    pools: Any = None, metric_aggs: dict[str, str] | None = None
) -> dict[str, str]:
    metrics: dict[str, str] = {}
    default_metric_agg = DEFAULT_AGG
    if isinstance(pools, dict):
        items: list[dict[str, Any]] = []
        for key, value in pools.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("pool_id", key)
                items.append(item)
    elif isinstance(pools, (list, tuple, set)):
        items = [dict(item) for item in pools if isinstance(item, dict)]
    else:
        items = []
    for pool in items:
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id:
            continue
        is_formula = str(pool.get("pool_kind") or "").upper() == "FORMULA" or bool(
            pool.get("formula_expr")
        )
        data_type = str(pool.get("data_type") or "").upper()
        additivity = str(pool.get("additivity") or "").upper()
        default_agg = str(
            pool.get("default_agg") or pool.get("agg") or default_metric_agg
        ).upper()
        if default_agg not in _AGG_FACTORY:
            default_agg = DEFAULT_AGG
        if is_formula:
            metrics[pool_id] = "NONE"
            continue
        if data_type in _METRIC_DATA_TYPES or additivity in _METRIC_ADDITIVITIES:
            if data_type in _METRIC_DATA_TYPES or pool.get("is_metric"):
                metrics[pool_id] = default_agg
        elif pool.get("is_metric"):
            metrics[pool_id] = default_agg
    if metric_aggs:
        for key, value in metric_aggs.items():
            name = str(value or DEFAULT_AGG).strip().upper()
            metrics[str(key)] = name if name else DEFAULT_AGG
    return metrics


def _column_name(expr: exp.Expression) -> str | None:
    if isinstance(expr, exp.Column):
        return str(expr.name or "").strip() or None
    if isinstance(expr, exp.Identifier):
        return str(expr.name or "").strip() or None
    return None


def _has_aggregate(expr: exp.Expression) -> bool:
    return expr.find(exp.AggFunc) is not None


def _group_key_names(group: exp.Group | None, select_expressions: list[exp.Expression]) -> tuple[set[str], set[int]]:
    names: set[str] = set()
    ordinal_positions: set[int] = set()
    if group is None:
        return names, ordinal_positions
    for expr in group.expressions or []:
        if isinstance(expr, exp.Literal) and not expr.is_string:
            try:
                ordinal = int(expr.this)
            except (TypeError, ValueError):
                continue
            if 1 <= ordinal <= len(select_expressions):
                ordinal_positions.add(ordinal - 1)
                target = select_expressions[ordinal - 1]
                if isinstance(target, exp.Alias):
                    target = target.this
                name = _column_name(target)
                if name:
                    names.add(name.casefold())
            continue
        for node in expr.walk():
            if isinstance(node, (exp.Column, exp.Identifier)):
                text = str(node.name or "").strip()
                if text:
                    names.add(text.casefold())
        name = _column_name(expr)
        if name:
            names.add(name.casefold())
    return names, ordinal_positions


class AggCorrector:
    """GROUP BY 查询中，对漏写聚合函数的度量列按默认聚合规则补齐。"""

    rule_name = "AGG"

    def __init__(
        self,
        *,
        pools: Any = None,
        metric_aggs: dict[str, str] | None = None,
        default_agg: str = DEFAULT_AGG,
    ) -> None:
        self.pools = pools
        self.metric_aggs = dict(metric_aggs or {})
        self.default_agg = str(default_agg or DEFAULT_AGG).strip().upper() or DEFAULT_AGG

    def apply(
        self,
        tree: exp.Expression,
        *,
        pools: Any = None,
        metric_aggs: dict[str, str] | None = None,
        default_agg: str | None = None,
    ) -> tuple[exp.Expression, list[str]]:
        target = tree
        if isinstance(tree, exp.Union):
            # 对 UNION 各分支分别应用
            for branch in list(tree.find_all(exp.Select)):
                self.apply(
                    branch,
                    pools=pools,
                    metric_aggs=metric_aggs,
                    default_agg=default_agg,
                )
            return tree, []

        group = target.args.get("group")
        if group is None:
            group = next(iter(target.find_all(exp.Group)), None)
        if group is None:
            return tree, []

        metrics = _build_metric_aggs(
            pools if pools is not None else self.pools,
            {**self.metric_aggs, **(metric_aggs or {})} or None,
        )
        if not any(value != "NONE" for value in metrics.values()) and metrics:
            return tree, []
        fallback_agg = str(default_agg or self.default_agg or DEFAULT_AGG).strip().upper()
        if fallback_agg not in _AGG_FACTORY:
            fallback_agg = DEFAULT_AGG

        select_node = target
        select_expressions = list(select_node.expressions or [])
        group_names, ordinal_positions = _group_key_names(group, select_expressions)
        notes: list[str] = []

        def _agg_for(column_name: str) -> str | None:
            key = column_name.casefold()
            # 优先精确名称，其次忽略大小写匹配
            if column_name in metrics:
                agg = metrics[column_name]
                return None if agg.upper() == "NONE" else agg
            for name, agg in metrics.items():
                if name.casefold() == key:
                    return None if str(agg).upper() == "NONE" else str(agg)
            # 元数据明确标注为非度量（如维度）时跳过；完全无元数据时保守补齐
            if metrics:
                return None
            return fallback_agg

        def _maybe_wrap(expr: exp.Expression) -> exp.Expression:
            if _has_aggregate(expr):
                return expr
            name = _column_name(expr)
            if not name:
                return expr
            if name.casefold() in group_names:
                return expr
            agg = _agg_for(name)
            if agg is None:
                return expr
            column = expr if isinstance(expr, exp.Column) else expr.copy()
            wrapped = _make_agg(agg, column if isinstance(column, exp.Column) else exp.column(name))
            notes.append(f"聚合补全：{name} -> {agg}({name})")
            return wrapped

        for index, select_expr in enumerate(select_expressions):
            if index in ordinal_positions:
                continue
            if isinstance(select_expr, exp.Alias):
                inner = select_expr.this
                if isinstance(inner, exp.Column) and not _has_aggregate(inner):
                    wrapped = _maybe_wrap(inner)
                    if wrapped is not inner:
                        select_expr.set("this", wrapped)
                continue
            wrapped = _maybe_wrap(select_expr)
            if wrapped is not select_expr:
                select_node.set("expressions", [
                    wrapped if item is select_expr else item
                    for item in select_node.expressions
                ])
                select_expressions = list(select_node.expressions)

        having = select_node.args.get("having")
        if having is not None:
            for node in list(having.find_all(exp.Column)):
                if _has_aggregate(node):
                    continue
                parent_agg = node.parent
                if isinstance(parent_agg, exp.AggFunc):
                    continue
                name = str(node.name or "").strip()
                if not name or name.casefold() in group_names:
                    continue
                agg = _agg_for(name)
                if agg is None:
                    continue
                node.replace(_make_agg(agg, node))
                notes.append(f"HAVING 聚合补全：{name} -> {agg}({name})")
        return target, notes

    def correct(
        self,
        sql: Any,
        *,
        pools: Any = None,
        metric_aggs: dict[str, str] | None = None,
        default_agg: str | None = None,
    ) -> RuleCorrectionResult:
        grammar = GrammarCorrector()
        tree, notes = grammar.parse_select(sql)
        tree, agg_notes = self.apply(
            tree, pools=pools, metric_aggs=metric_aggs, default_agg=default_agg
        )
        notes.extend(agg_notes)
        return RuleCorrectionResult(
            tree.sql(dialect="postgres", normalize=True),
            corrections=notes,
            applied_rules=[grammar.rule_name, self.rule_name],
        )


# ---------------------------------------------------------------------------
# 4. TimeCorrector：日期字面量与比较操作符规范化
# ---------------------------------------------------------------------------


def _build_time_columns(pools: Any = None, time_columns: Any = None) -> set[str]:
    names: set[str] = set()
    if time_columns:
        if isinstance(time_columns, str):
            time_columns = [time_columns]
        for item in time_columns:
            text = str(item or "").strip()
            if text:
                names.add(text.casefold())
    items: list[dict[str, Any]] = []
    if isinstance(pools, dict):
        for key, value in pools.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("pool_id", key)
                items.append(item)
    elif isinstance(pools, (list, tuple, set)):
        items = [dict(item) for item in pools if isinstance(item, dict)]
    for pool in items:
        pool_id = str(pool.get("pool_id") or "").strip()
        if not pool_id:
            continue
        data_type = str(pool.get("data_type") or "").upper()
        if bool(pool.get("is_time_axis")) or data_type in _DATE_DATA_TYPES:
            names.add(pool_id.casefold())
    return names


def _looks_like_date_column(name: str, known: set[str]) -> bool:
    key = str(name or "").strip().casefold()
    if not key:
        return False
    if key in known:
        return True
    return key.endswith("_date") or key.endswith("_time") or "trade_date" in key


def _extract_date_column(expr: exp.Expression, known: set[str]) -> exp.Column | None:
    if isinstance(expr, exp.Column) and _looks_like_date_column(str(expr.name or ""), known):
        return expr
    if isinstance(expr, exp.Cast) and isinstance(expr.this, exp.Column):
        if _looks_like_date_column(str(expr.this.name or ""), known):
            return expr.this
    for column in expr.find_all(exp.Column):
        if _looks_like_date_column(str(column.name or ""), known):
            return column
    return None


def _literal_date(expr: exp.Expression) -> str | None:
    if isinstance(expr, exp.Literal):
        if expr.is_string:
            return _parse_iso_date(str(expr.this or ""))
        text = str(expr.this or "").strip()
        if _DATE_COMPACT_RE.match(text):
            return _parse_iso_date(text)
    return None


class TimeCorrector:
    """规范日期字面量为 YYYY-MM-DD、修正日期比较方向与 BETWEEN 边界。"""

    rule_name = "TIME"

    def __init__(self, *, pools: Any = None, time_columns: Any = None) -> None:
        self.pools = pools
        self.time_columns = time_columns

    def apply(
        self,
        tree: exp.Expression,
        *,
        pools: Any = None,
        time_columns: Any = None,
    ) -> tuple[exp.Expression, list[str]]:
        known = _build_time_columns(
            pools if pools is not None else self.pools,
            time_columns if time_columns is not None else self.time_columns,
        )
        notes: list[str] = []

        # 1) 日期字面量格式归一（含字符串与 YYYYMMDD 数值）
        for literal in list(tree.find_all(exp.Literal)):
            raw = str(literal.this or "")
            iso = _parse_iso_date(raw) if literal.is_string else (
                _parse_iso_date(raw) if _DATE_COMPACT_RE.match(raw.strip()) else None
            )
            if not iso or iso == raw:
                continue
            literal.replace(exp.Literal.string(iso))
            notes.append(f"日期格式归一：{raw} -> {iso}")

        # 2) 字面量在左侧的日期比较交换为 列 op 字面量
        for binary in list(tree.find_all(exp.Binary)):
            if isinstance(binary, exp.Between):
                continue
            left = binary.this
            right = binary.expression
            if not isinstance(left, exp.Literal) or not isinstance(right, exp.Column):
                continue
            if not _looks_like_date_column(str(right.name or ""), known):
                continue
            if _literal_date(left) is None:
                continue
            swapped = type(binary)(this=right.copy(), expression=left.copy())
            binary.replace(swapped)
            notes.append("日期比较方向规范：字面量比较已改为 列 比较 日期")

        # 3) BETWEEN 边界顺序校验：起止颠倒时自动纠正
        for between in list(tree.find_all(exp.Between)):
            low = between.args.get("low")
            high = between.args.get("high")
            low_date = _literal_date(low) if low is not None else None
            high_date = _literal_date(high) if high is not None else None
            if low_date and high_date and low_date > high_date:
                between.set("low", exp.Literal.string(high_date))
                between.set("high", exp.Literal.string(low_date))
                notes.append(f"BETWEEN 边界纠正：{low_date}~{high_date} -> {high_date}~{low_date}")
        return tree, notes

    def correct(
        self,
        sql: Any,
        *,
        pools: Any = None,
        time_columns: Any = None,
    ) -> RuleCorrectionResult:
        grammar = GrammarCorrector()
        tree, notes = grammar.parse_select(sql)
        tree, time_notes = self.apply(tree, pools=pools, time_columns=time_columns)
        notes.extend(time_notes)
        return RuleCorrectionResult(
            tree.sql(dialect="postgres", normalize=True),
            corrections=notes,
            applied_rules=[grammar.rule_name, self.rule_name],
        )


# ---------------------------------------------------------------------------
# 统一规则修正链
# ---------------------------------------------------------------------------


class RuleCorrector:
    """sqlglot 确定性修正链门面：Grammar -> Schema -> Agg -> Time -> Grammar。"""

    def __init__(
        self,
        pools: Any = None,
        *,
        alias_map: dict[str, str] | None = None,
        metric_aggs: dict[str, str] | None = None,
        default_agg: str = DEFAULT_AGG,
        time_columns: Any = None,
    ) -> None:
        self.pools = pools
        self.alias_map = dict(alias_map or {})
        self.metric_aggs = dict(metric_aggs or {})
        self.default_agg = default_agg
        self.time_columns = time_columns
        self.grammar = GrammarCorrector()
        self.schema = SchemaCorrector(pools=pools, alias_map=self.alias_map)
        self.agg = AggCorrector(
            pools=pools, metric_aggs=self.metric_aggs, default_agg=default_agg
        )
        self.time = TimeCorrector(pools=pools, time_columns=time_columns)

    def _apply_rules(
        self,
        tree: exp.Expression,
        *,
        pools: Any = None,
        alias_map: dict[str, str] | None = None,
        metric_aggs: dict[str, str] | None = None,
        default_agg: str | None = None,
        time_columns: Any = None,
    ) -> tuple[exp.Expression, list[str], list[str]]:
        corrections: list[str] = []
        applied: list[str] = []
        tree, notes = self.schema.apply(tree, pools=pools, alias_map=alias_map)
        if notes:
            corrections.extend(notes)
            applied.append(self.schema.rule_name)
        tree, notes = self.agg.apply(
            tree,
            pools=pools,
            metric_aggs=metric_aggs,
            default_agg=default_agg,
        )
        if notes:
            corrections.extend(notes)
            applied.append(self.agg.rule_name)
        tree, notes = self.time.apply(tree, pools=pools, time_columns=time_columns)
        if notes:
            corrections.extend(notes)
            applied.append(self.time.rule_name)
        # 最终再次校验白名单，防止修正后结构被破坏
        self.grammar.parse_select(tree.sql(dialect="postgres"))
        return tree, corrections, applied

    def correct(
        self,
        sql: Any,
        *,
        pools: Any = None,
        alias_map: dict[str, str] | None = None,
        metric_aggs: dict[str, str] | None = None,
        default_agg: str | None = None,
        time_columns: Any = None,
    ) -> RuleCorrectionResult:
        tree, grammar_notes = self.grammar.parse_select(sql)
        corrections = list(grammar_notes)
        applied: list[str] = []
        if grammar_notes:
            applied.append(self.grammar.rule_name)
        tree, notes, rules = self._apply_rules(
            tree,
            pools=pools,
            alias_map=alias_map,
            metric_aggs=metric_aggs,
            default_agg=default_agg,
            time_columns=time_columns,
        )
        corrections.extend(notes)
        for rule in rules:
            if rule not in applied:
                applied.append(rule)
        output = tree.sql(dialect="postgres", normalize=True)
        return RuleCorrectionResult(
            output, corrections=corrections, applied_rules=applied
        )

    # 便于函数式调用的别名
    __call__ = correct
    apply = correct
    correct_sql = correct
    fix = correct

    def correct_sql_safe(self, sql: Any, **kwargs: Any) -> RuleCorrectionResult:
        """兼容别名：执行修正链。"""
        return self.correct(sql, **kwargs)


def correct_s2sql(
    sql: Any,
    *,
    pools: Any = None,
    alias_map: dict[str, str] | None = None,
    metric_aggs: dict[str, str] | None = None,
    default_agg: str = DEFAULT_AGG,
    time_columns: Any = None,
) -> RuleCorrectionResult:
    """便捷函数入口：执行完整确定性规则修正链。"""
    return RuleCorrector(
        pools=pools,
        alias_map=alias_map,
        metric_aggs=metric_aggs,
        default_agg=default_agg,
        time_columns=time_columns,
    ).correct(sql)


correct_sql = correct_s2sql
apply_rule_corrector = correct_s2sql


__all__ = [
    "AggCorrector",
    "DEFAULT_AGG",
    "GrammarCorrector",
    "RuleCorrectionError",
    "RuleCorrectionResult",
    "RuleCorrector",
    "SchemaCorrector",
    "TimeCorrector",
    "apply_rule_corrector",
    "correct_s2sql",
    "correct_sql",
]
