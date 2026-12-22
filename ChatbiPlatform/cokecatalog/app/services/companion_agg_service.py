"""Phase 9 Task 1：截断探测与同源 CTE 伴随全局聚合服务。

核心能力：
- ``LIMIT N`` -> ``LIMIT (N + 1)`` 精准截断探测；
- 通过 ``sqlglot`` 剥离主查询最外层 ``ORDER BY`` 与 ``LIMIT``，保留全部已注入
  RLS / 防膨胀 / 水位线条件的内层 CTE，构造单条轻量伴随全局聚合 SQL；
- 按字段语义可加性动态拼装聚合表达式（SEMI_ADDITIVE 非单日严禁 SUM，
  RATIO/FORMULA 严禁 SUM 与简单平均）；
- 独立短超时（默认 3.5 秒，可配置）执行，超时或异常时安全降级为
  ``aggregation_scope = "SAMPLE_TOP_N"``，不阻断主流程。
"""

from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import sqlglot
from sqlglot import exp

from app.config import get_settings
from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.models.summary import CompanionAggResult

logger = logging.getLogger(__name__)

DEFAULT_DIALECT = "postgres"
DEFAULT_OVER_LIMIT_THRESHOLD = 100.0
NUMERIC_DATA_TYPES = {
    "NUMBER",
    "NUMERIC",
    "DECIMAL",
    "INT",
    "INTEGER",
    "BIGINT",
    "SMALLINT",
    "FLOAT",
    "FLOAT4",
    "FLOAT8",
    "DOUBLE",
    "REAL",
}
DATE_DATA_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIMESTAMPTZ"}
DATE_COLUMN_HINTS = ("交易日期", "日期", "交易日", "trade_date", "biz_date", "cal_date", "date")


class CompanionAggError(ValueError):
    """伴随聚合 SQL 构建或解析失败。"""


@dataclass
class TruncationProbeResult:
    """截断探测执行结果（rows 已截断保留前 limit 行）。"""

    columns: list[str]
    rows: list[dict[str, Any]]
    is_truncated: bool
    limit: int
    probed_sql: str
    datasource_id: str = "ds_default_pg"
    raw_row_count: int = 0


@dataclass
class CompanionMetricSpec:
    column: str
    additive_type: str
    unit: str | None = None
    data_type: str | None = None
    allow_sum: bool = False
    allow_avg: bool = False
    allow_min_max: bool = True
    allow_sign_counts: bool = False
    semi_sum_guard: bool = False
    over_limit_threshold: float = DEFAULT_OVER_LIMIT_THRESHOLD
    fields: dict[str, str] = field(default_factory=dict)
    prefix: str = ""


@dataclass
class CompanionAggPlan:
    sql: str
    dialect: str
    metrics: list[CompanionMetricSpec]
    entity_column: str | None = None
    date_column: str | None = None
    single_day_locked: bool | None = None
    columns: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 基础类型与元数据工具
# ---------------------------------------------------------------------------


def normalize_dialect_name(dialect: str | None) -> str:
    raw = str(dialect or DEFAULT_DIALECT).strip().lower()
    if raw in ("postgresql", "pg", "postgres"):
        return "postgres"
    if raw in ("mariadb", "mysql"):
        return "mysql"
    if raw in ("ch", "clickhouse"):
        return "clickhouse"
    return raw or DEFAULT_DIALECT


def to_decimal(value: Any) -> Decimal | None:
    """将数值安全转换为有限 Decimal；空值/非法值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            dec = Decimal(text)
        except InvalidOperation:
            return None
        return dec if dec.is_finite() else None
    return None


def classify_additive_type(meta: dict[str, Any] | None) -> str:
    """按语义字段语义可加性归类为 ADDITIVE / SEMI_ADDITIVE / RATIO / FORMULA。"""
    payload = meta or {}
    explicit = str(payload.get("additive_type") or "").strip().upper()
    if explicit:
        if explicit == "SEMI_ADDITIVE" or explicit.startswith("SEMI_ADDITIVE"):
            return "SEMI_ADDITIVE"
        if explicit in {"ADDITIVE", "RATIO", "FORMULA"}:
            return explicit
        if explicit in {"NON_ADDITIVE", "NONADDITIVE"}:
            return "RATIO"
    pool_kind = str(payload.get("pool_kind") or "").strip().upper()
    if pool_kind == "FORMULA":
        return "FORMULA"
    additivity = str(
        payload.get("additivity") or payload.get("additivity_type") or ""
    ).strip().upper()
    if additivity.startswith("SEMI_ADDITIVE"):
        return "SEMI_ADDITIVE"
    if additivity in {"NON_ADDITIVE", "NONADDITIVE"}:
        return "RATIO"
    unit = str(payload.get("unit") or "").strip()
    if unit == "%":
        return "RATIO"
    name = str(
        payload.get("pool_name")
        or payload.get("field_name")
        or payload.get("column")
        or ""
    )
    if any(token in name for token in ("收益率", "回撤", "占比", "比率")):
        return "RATIO"
    if unit:
        return "ADDITIVE"
    if additivity == "ADDITIVE":
        return "ADDITIVE"
    return "ADDITIVE"


def load_pool_metadata(pool_ids: set[str] | list[str]) -> dict[str, dict[str, Any]]:
    """批量读取语义字段语义元数据（pool_id -> row），失败时安全返回空表。"""
    ids = [str(pid) for pid in (pool_ids or []) if str(pid or "").strip()]
    if not ids:
        return {}
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT pool_id, pool_name, data_type, unit, additivity, pool_kind, "
            "       is_time_axis, dict_id "
            "FROM meta_field_pool WHERE pool_id = ANY(%s)",
            (ids,),
        ).fetchall()
        return {str(row["pool_id"]): dict(row) for row in rows}
    except Exception:  # noqa: BLE001 - 元数据不可用时回退 columns_meta 已有字段
        logger.debug("读取语义字段元数据失败，回退 columns_meta 自带属性", exc_info=True)
        return {}
    finally:
        conn.close()


def normalize_columns_meta(
    columns_meta: Any,
    columns: list[str] | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """规范化列元信息并补全语义字段可加性/单位/数据类型，保持投影顺序。"""
    raw_entries: list[dict[str, Any]] = []
    if isinstance(columns_meta, dict):
        if isinstance(columns_meta.get("columns"), list):
            columns_meta = columns_meta["columns"]
        else:
            for key, value in columns_meta.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("column", str(key))
                    raw_entries.append(item)
                else:
                    raw_entries.append({"column": str(key)})
            columns_meta = None
    if isinstance(columns_meta, (list, tuple)):
        for raw in columns_meta:
            if isinstance(raw, dict):
                raw_entries.append(dict(raw))
            elif isinstance(raw, str) and raw.strip():
                raw_entries.append({"column": raw.strip()})
    if not raw_entries and columns:
        raw_entries = [{"column": str(col)} for col in columns if str(col or "").strip()]

    pool_ids = {
        str(entry.get("pool_id") or "").strip()
        for entry in raw_entries
        if str(entry.get("pool_id") or "").strip()
    }
    pool_meta = load_pool_metadata(pool_ids)

    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw_entries:
        column = str(
            entry.get("column")
            or entry.get("name")
            or entry.get("alias")
            or entry.get("field_name")
            or ""
        ).strip()
        if not column or column in seen:
            continue
        seen.add(column)
        pool_id = str(entry.get("pool_id") or "").strip()
        pool = pool_meta.get(pool_id) or {}
        merged: dict[str, Any] = {
            "column": column,
            "pool_id": pool_id or None,
            "pool_name": str(
                entry.get("pool_name")
                or pool.get("pool_name")
                or column
            ),
            "dict_id": entry.get("dict_id") or pool.get("dict_id"),
            "data_type": str(
                entry.get("data_type") or pool.get("data_type") or ""
            ).strip().upper() or None,
            "unit": entry.get("unit") if entry.get("unit") is not None else pool.get("unit"),
            "additivity": str(
                entry.get("additivity")
                or entry.get("additivity_type")
                or pool.get("additivity")
                or ""
            ).strip().upper() or None,
            "pool_kind": str(
                entry.get("pool_kind") or pool.get("pool_kind") or ""
            ).strip().upper() or None,
            "is_time_axis": bool(
                entry.get("is_time_axis", pool.get("is_time_axis", False))
            ),
        }
        if entry.get("additive_type"):
            merged["additive_type"] = str(entry["additive_type"]).strip().upper()
        else:
            merged["additive_type"] = classify_additive_type(merged)
        ordered.append(merged)

    # 若调用方额外提供了 columns 顺序，按 columns 补齐遗漏列并保持顺序
    if columns:
        ordered_by_col = {item["column"]: item for item in ordered}
        final: list[dict[str, Any]] = []
        for col in columns:
            name = str(col or "").strip()
            if not name:
                continue
            if name in ordered_by_col:
                final.append(ordered_by_col.pop(name))
            else:
                final.append(
                    {
                        "column": name,
                        "pool_id": None,
                        "pool_name": name,
                        "dict_id": None,
                        "data_type": None,
                        "unit": None,
                        "additivity": None,
                        "pool_kind": None,
                        "is_time_axis": False,
                        "additive_type": classify_additive_type({"column": name}),
                    }
                )
        final.extend(ordered_by_col.values())
        ordered = final
    return ordered


def _row_values_for_column(
    rows: list[dict[str, Any]] | None, column: str
) -> list[Any]:
    values: list[Any] = []
    for row in rows or []:
        if isinstance(row, dict) and column in row and row[column] is not None:
            values.append(row[column])
    return values


def is_numeric_column(
    meta: dict[str, Any], rows: list[dict[str, Any]] | None = None
) -> bool:
    data_type = str(meta.get("data_type") or "").strip().upper()
    if data_type:
        if data_type in NUMERIC_DATA_TYPES:
            return True
        if data_type in DATE_DATA_TYPES:
            return False
        return False
    if bool(meta.get("is_time_axis")):
        return False
    parent = str((meta.get("pool_id") or "")).lower()
    if parent in {"pool_trade_date"}:
        return False
    column = str(meta.get("column") or "")
    if any(hint in column for hint in ("日期", "时间", "代码", "名称", "类型", "等级")):
        return False
    values = _row_values_for_column(rows, column)
    if values:
        for value in values[:20]:
            if isinstance(value, bool):
                return False
            if isinstance(value, (int, float, Decimal)):
                continue
            if isinstance(value, str):
                if to_decimal(value) is None:
                    return False
                continue
            return False
        return True
    unit = str(meta.get("unit") or "").strip()
    return bool(unit) or str(meta.get("additive_type") or "") in {
        "ADDITIVE",
        "SEMI_ADDITIVE",
        "RATIO",
        "FORMULA",
    }


def detect_single_day_locked(
    caliber_card: dict[str, Any] | None, sql: str | None = None
) -> bool | None:
    """从白盒口径胶囊或主 SQL 判定是否已锁定单一交易日截面。"""
    card = caliber_card or {}
    notes = [str(item) for item in (card.get("semi_additive_notes") or [])]
    for note in notes:
        if "期末时点过滤" in note:
            return True
        if re.search(r"(?:trade_date|\"trade_date\"|date)\s*=\s*'\d{4}-\d{2}-\d{2}'", note, re.I):
            return True
    time_range = card.get("time_range")
    if isinstance(time_range, dict):
        range_type = str(time_range.get("type") or "").strip().upper()
        if range_type == "LATEST":
            return True
        if range_type == "ABSOLUTE":
            start = str(
                time_range.get("start_date") or time_range.get("start") or ""
            ).strip()[:10]
            end = str(
                time_range.get("end_date") or time_range.get("end") or ""
            ).strip()[:10]
            if start and end:
                return start == end
            if start or end:
                return True
    effective = str(card.get("effective_date") or "").strip()
    if effective and effective != "最新交易日":
        if "~" in effective or "至" in effective:
            parts = re.split(r"\s*(?:~|至)\s*", effective)
            dates = [p[:10] for p in parts if re.match(r"^\d{4}-\d{2}-\d{2}", p)]
            if len(dates) == 2:
                return dates[0] == dates[1]
        elif re.match(r"^\d{4}-\d{2}-\d{2}", effective):
            return True
    if sql:
        between = re.search(
            r"BETWEEN\s+'(\d{4}-\d{2}-\d{2})'\s+AND\s+'(\d{4}-\d{2}-\d{2})'",
            sql,
            re.I,
        )
        if between:
            return between.group(1) == between.group(2)
        if re.search(
            r"(?:trade_date|\"trade_date\"|biz_date|date)\s*=\s*'\d{4}-\d{2}-\d{2}'",
            sql,
            re.I,
        ):
            return True
    return None


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: _normalize_value(value) for key, value in row.items()}
        for row in rows
    ]


# ---------------------------------------------------------------------------
# SQL 解析、截断探测改写与只读执行
# ---------------------------------------------------------------------------


def _strip_trailing_semicolon(sql: str) -> str:
    return str(sql or "").strip().rstrip(";").strip()


def _split_clickhouse_settings(sql: str, dialect: str) -> tuple[str, str]:
    if normalize_dialect_name(dialect) != "clickhouse":
        return sql, ""
    match = re.search(r"(?im)\n\s*SETTINGS\s+", sql)
    if not match:
        return sql, ""
    return sql[: match.start()].rstrip(), sql[match.start() + 1 :].strip()


def _parse_sql_tree(sql: str, dialect: str) -> tuple[exp.Expression, str]:
    normalized = normalize_dialect_name(dialect)
    core, settings = _split_clickhouse_settings(_strip_trailing_semicolon(sql), normalized)
    suffix = f"\n{settings}" if settings else ""
    try:
        return sqlglot.parse_one(core, read=normalized), suffix
    except Exception as first_exc:  # noqa: BLE001 - 方言解析失败时回退标准 PG 解析
        if normalized != "postgres":
            try:
                return sqlglot.parse_one(core, read="postgres"), suffix
            except Exception:  # noqa: BLE001
                pass
        raise CompanionAggError(f"SQL 解析失败：{first_exc}") from first_exc


def _extract_limit_value(tree: exp.Expression) -> int | None:
    limit_node = tree.args.get("limit")
    if limit_node is None:
        return None
    expression = getattr(limit_node, "expression", None)
    candidates = [expression, getattr(expression, "this", None), limit_node]
    for candidate in candidates:
        if candidate is None:
            continue
        text = str(getattr(candidate, "this", candidate) or "").strip()
        if re.match(r"^\d+$", text):
            value = int(text)
            if value >= 1:
                return value
    return None


def _rewrite_limit_for_probe(
    sql: str,
    max_rows: int | None = None,
    dialect: str = DEFAULT_DIALECT,
) -> tuple[str, int, bool, str]:
    normalized = normalize_dialect_name(dialect)
    tree, suffix = _parse_sql_tree(sql, normalized)
    existing = _extract_limit_value(tree)
    if existing is not None:
        limit_value = existing
        had_limit = True
    else:
        default_rows = int(get_settings().SUMMARY_PREVIEW_MAX_ROWS or 1000)
        limit_value = int(max_rows) if max_rows is not None else default_rows
        had_limit = False
    limit_value = max(1, int(limit_value))
    tree.set("limit", exp.Limit(expression=exp.Literal.number(limit_value + 1)))
    probed_sql = tree.sql(dialect=normalized)
    if suffix:
        probed_sql = f"{probed_sql}{suffix}"
    return probed_sql, limit_value, had_limit, normalized


def rewrite_limit_for_probe(
    sql: str,
    max_rows: int | None = None,
    dialect: str = DEFAULT_DIALECT,
) -> tuple[str, int]:
    """将主查询外层 ``LIMIT N`` 自动改写为 ``LIMIT (N + 1)``，返回 (SQL, N)。"""
    probed_sql, limit_value, _had_limit, _dialect = _rewrite_limit_for_probe(
        sql, max_rows=max_rows, dialect=dialect
    )
    return probed_sql, limit_value


def _resolve_dialect(datasource_id: str | None, dialect: str | None) -> str:
    if dialect:
        return normalize_dialect_name(dialect)
    ds_id = str(datasource_id or "ds_default_pg")
    if ds_id == "ds_default_pg":
        return "postgres"
    try:
        from app.db import ds_manager

        config = ds_manager.load_datasource_config(ds_id)
        return normalize_dialect_name(config.dialect)
    except Exception:  # noqa: BLE001
        return "postgres"


def _execute_readonly(
    sql: str,
    datasource_id: str,
    timeout_sec: float,
    *,
    normalize_rows: bool,
) -> tuple[list[str], list[dict[str, Any]]]:
    ds_id = str(datasource_id or "ds_default_pg")
    if ds_id != "ds_default_pg":
        from app.db import ds_manager

        columns, rows = ds_manager.execute_readonly_query(
            ds_id, sql, timeout_sec=max(0.05, float(timeout_sec))
        )
        return columns, _normalize_rows(rows) if normalize_rows else [dict(r) for r in rows]
    timeout_ms = max(1, int(float(timeout_sec) * 1000))
    conn = get_warehouse_ro_conn()
    try:
        conn.execute(f"SET LOCAL statement_timeout = '{timeout_ms}'")
        cursor = conn.execute(sql)
        columns = [
            str(getattr(desc, "name", None) or desc[0])
            for desc in (cursor.description or [])
        ]
        rows = [dict(row) for row in cursor.fetchall()]
        conn.rollback()
        return columns, _normalize_rows(rows) if normalize_rows else rows
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_with_truncation_probe(
    sql: str,
    datasource_id: str = "ds_default_pg",
    max_rows: int | None = None,
    dialect: str | None = None,
    timeout_sec: float | None = None,
) -> TruncationProbeResult:
    """只读执行主查询（LIMIT N+1 探测）并返回截断后的行与截断标记。"""
    effective_dialect = _resolve_dialect(datasource_id, dialect)
    probed_sql, limit_value, _had_limit, effective_dialect = _rewrite_limit_for_probe(
        sql, max_rows=max_rows, dialect=effective_dialect
    )
    timeout = (
        float(timeout_sec)
        if timeout_sec is not None
        else max(1.0, float(get_settings().STATEMENT_TIMEOUT_MS) / 1000.0)
    )
    columns, rows = _execute_readonly(
        probed_sql, datasource_id, timeout, normalize_rows=True
    )
    raw_count = len(rows)
    is_truncated = raw_count > limit_value
    if is_truncated:
        rows = rows[:limit_value]
    return TruncationProbeResult(
        columns=columns,
        rows=rows,
        is_truncated=is_truncated,
        limit=limit_value,
        probed_sql=probed_sql,
        datasource_id=datasource_id,
        raw_row_count=raw_count,
    )


# ---------------------------------------------------------------------------
# 同源 CTE 伴随全局聚合 SQL 构建
# ---------------------------------------------------------------------------


def _quote_ident(name: str, dialect: str) -> str:
    return exp.to_identifier(str(name), quoted=True).sql(dialect=normalize_dialect_name(dialect))


def _indent_sql(sql: str, spaces: int = 4) -> str:
    prefix = " " * spaces
    return "\n".join(prefix + line if line.strip() else line for line in sql.splitlines())


def _pick_entity_column(
    entries: list[dict[str, Any]],
    entity_column: str | None,
    rows: list[dict[str, Any]] | None,
    date_column: str | None,
) -> str | None:
    names = [item["column"] for item in entries]
    if entity_column:
        if entity_column in names:
            return entity_column
    for item in entries:
        column = item["column"]
        if column == date_column:
            continue
        if item.get("is_time_axis"):
            continue
        if not is_numeric_column(item, rows):
            return column
    return None


def _pick_date_column(entries: list[dict[str, Any]]) -> str | None:
    for item in entries:
        column = item["column"]
        data_type = str(item.get("data_type") or "").strip().upper()
        if item.get("is_time_axis") or data_type in DATE_DATA_TYPES:
            return column
    for item in entries:
        column = item["column"]
        lowered = column.lower()
        if any(hint in lowered for hint in DATE_COLUMN_HINTS):
            return column
    return None


def _build_companion_plan(
    main_sql: str,
    columns_meta: list[dict[str, Any]] | None = None,
    *,
    columns: list[str] | None = None,
    rows: list[dict[str, Any]] | None = None,
    dialect: str = DEFAULT_DIALECT,
    caliber_card: dict[str, Any] | None = None,
    single_day_locked: bool | None = None,
    entity_column: str | None = None,
    over_limit_thresholds: dict[str, float] | None = None,
) -> CompanionAggPlan:
    effective_dialect = normalize_dialect_name(dialect)
    tree, suffix = _parse_sql_tree(main_sql, effective_dialect)

    original_ctes: list[str] = []
    with_node = tree.args.get("with_")
    if with_node is not None:
        for cte in with_node.expressions or []:
            original_ctes.append(cte.sql(dialect=effective_dialect))
        tree.set("with_", None)
    tree.set("order", None)
    tree.set("limit", None)
    tree.set("offset", None)
    inner_sql = tree.sql(dialect=effective_dialect)

    entries = normalize_columns_meta(columns_meta, columns=columns, rows=rows)
    column_names = [item["column"] for item in entries]
    date_column = _pick_date_column(entries)
    entity_col = _pick_entity_column(entries, entity_column, rows, date_column)
    locked = (
        bool(single_day_locked)
        if single_day_locked is not None
        else detect_single_day_locked(caliber_card, main_sql)
    )
    thresholds = over_limit_thresholds or {}

    def q(name: str) -> str:
        return _quote_ident(name, effective_dialect)

    select_exprs: list[str] = ['COUNT(*) AS "__coke_total_rows"']
    if date_column:
        day_col = q(date_column)
        select_exprs.extend(
            [
                f'COUNT(DISTINCT {day_col}) AS "__coke_day_count"',
                f'MIN({day_col}) AS "__coke_min_day"',
                f'MAX({day_col}) AS "__coke_max_day"',
            ]
        )

    metrics: list[CompanionMetricSpec] = []
    for index, meta in enumerate(entries):
        if not is_numeric_column(meta, rows):
            continue
        column = meta["column"]
        additive_type = str(meta.get("additive_type") or "RATIO").upper()
        col = q(column)
        threshold = float(
            thresholds.get(column, DEFAULT_OVER_LIMIT_THRESHOLD)
        )
        spec = CompanionMetricSpec(
            column=column,
            additive_type=additive_type,
            unit=meta.get("unit"),
            data_type=meta.get("data_type"),
            over_limit_threshold=threshold,
        )
        prefix = f"__coke_m{index}_"
        spec.prefix = prefix
        if additive_type == "ADDITIVE":
            spec.allow_sum = True
            spec.allow_avg = True
        elif additive_type == "SEMI_ADDITIVE":
            if locked is True:
                spec.allow_sum = True
                spec.allow_avg = True
            elif locked is not False and date_column:
                spec.allow_sum = True
                spec.allow_avg = True
                spec.semi_sum_guard = True
            else:
                spec.allow_sum = False
                spec.allow_avg = False
        else:
            spec.allow_sum = False
            spec.allow_avg = False
            spec.allow_sign_counts = True

        spec.allow_min_max = True
        if spec.allow_sum:
            key = f"{prefix}sum"
            if spec.semi_sum_guard and date_column:
                day_col = q(date_column)
                sum_expr = (
                    f"CASE WHEN COUNT(DISTINCT {day_col}) = 1 "
                    f"THEN SUM({col}) ELSE NULL END"
                )
            else:
                sum_expr = f"SUM({col})"
            select_exprs.append(f'{sum_expr} AS "{key}"')
            spec.fields[key] = "number"
            # TOP3 集中度分子（仅可加且允许求和时计算）
            top3_key = f"{prefix}top3_sum"
            select_exprs.append(
                f'(SELECT SUM(_t.v) FROM (SELECT {col} AS v FROM __coke_full_scope '
                f'WHERE {col} IS NOT NULL ORDER BY {col} DESC LIMIT 3) AS _t) '
                f'AS "{top3_key}"'
            )
            spec.fields[top3_key] = "number"
        if spec.allow_avg:
            key = f"{prefix}avg"
            if spec.semi_sum_guard and date_column:
                day_col = q(date_column)
                avg_expr = (
                    f"CASE WHEN COUNT(DISTINCT {day_col}) = 1 "
                    f"THEN AVG({col}) ELSE NULL END"
                )
            else:
                avg_expr = f"AVG({col})"
            select_exprs.append(f'{avg_expr} AS "{key}"')
            spec.fields[key] = "number"
        if spec.allow_min_max:
            min_key = f"{prefix}min"
            max_key = f"{prefix}max"
            count_key = f"{prefix}count"
            select_exprs.extend(
                [
                    f'MIN({col}) AS "{min_key}"',
                    f'MAX({col}) AS "{max_key}"',
                    f'COUNT({col}) AS "{count_key}"',
                ]
            )
            spec.fields[min_key] = "number"
            spec.fields[max_key] = "number"
            spec.fields[count_key] = "number"
            if entity_col:
                entity_q = q(entity_col)
                min_entity_key = f"{prefix}min_entity"
                max_entity_key = f"{prefix}max_entity"
                select_exprs.extend(
                    [
                        f'(SELECT {entity_q} FROM __coke_full_scope '
                        f'WHERE {col} IS NOT NULL ORDER BY {col} ASC LIMIT 1) '
                        f'AS "{min_entity_key}"',
                        f'(SELECT {entity_q} FROM __coke_full_scope '
                        f'WHERE {col} IS NOT NULL ORDER BY {col} DESC LIMIT 1) '
                        f'AS "{max_entity_key}"',
                    ]
                )
                spec.fields[min_entity_key] = "text"
                spec.fields[max_entity_key] = "text"
        if spec.allow_sign_counts:
            positive_key = f"{prefix}positive_count"
            negative_key = f"{prefix}negative_count"
            over_key = f"{prefix}over_limit_count"
            select_exprs.extend(
                [
                    f'COUNT(CASE WHEN {col} > 0 THEN 1 END) AS "{positive_key}"',
                    f'COUNT(CASE WHEN {col} < 0 THEN 1 END) AS "{negative_key}"',
                    f'COUNT(CASE WHEN ABS({col}) > {threshold} THEN 1 END) '
                    f'AS "{over_key}"',
                ]
            )
            spec.fields[positive_key] = "number"
            spec.fields[negative_key] = "number"
            spec.fields[over_key] = "number"
        metrics.append(spec)

    cte_parts = list(original_ctes)
    cte_parts.append(
        f"__coke_full_scope AS (\n{_indent_sql(inner_sql)}\n)"
    )
    outer_select = ",\n".join(f"    {expr}" for expr in select_exprs)
    sql = (
        "WITH\n"
        + ",\n".join(cte_parts)
        + "\nSELECT\n"
        + outer_select
        + "\nFROM __coke_full_scope"
    )
    if suffix:
        sql = f"{sql}{suffix}"
    return CompanionAggPlan(
        sql=sql,
        dialect=effective_dialect,
        metrics=metrics,
        entity_column=entity_col,
        date_column=date_column,
        single_day_locked=locked,
        columns=column_names,
    )


def build_companion_agg_sql(
    main_sql: str,
    columns_meta: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> str:
    """构建同源 CTE 伴随全局聚合单条 SQL（过滤/RLS/防膨胀完全继承主查询）。"""
    return _build_companion_plan(main_sql, columns_meta, **kwargs).sql


# ---------------------------------------------------------------------------
# 伴随全局聚合执行与短超时降级
# ---------------------------------------------------------------------------


def _get_row_value(row: dict[str, Any], key: str) -> Any:
    if not isinstance(row, dict):
        return None
    if key in row:
        return row[key]
    lowered = key.lower()
    for row_key, value in row.items():
        if str(row_key).lower() == lowered:
            return value
    return None


def _numeric_stat(value: Any) -> Any:
    dec = to_decimal(value)
    if dec is None:
        return None
    if dec == dec.to_integral_value():
        return int(dec)
    return float(dec)


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()[:10]
    text = str(value).strip()
    return text[:10] if text else None


def _degraded_result(
    reason: str,
    started: float,
    *,
    datasource_id: str,
    dialect: str,
    rls_scope_text: str | None = None,
    sql: str | None = None,
) -> CompanionAggResult:
    latency_ms = int((time.perf_counter() - started) * 1000)
    return CompanionAggResult(
        aggregation_scope="SAMPLE_TOP_N",
        total_rows=None,
        is_single_day=False,
        degraded_reason=reason,
        latency_ms=latency_ms,
        datasource_id=datasource_id,
        dialect=dialect,
        rls_scope_text=rls_scope_text,
        sql=sql,
    )


def _execute_companion_query(
    sql: str, datasource_id: str, timeout_sec: float
) -> tuple[list[str], list[dict[str, Any]]]:
    """独立短超时只读执行入口（测试可替换/模拟超时）。"""
    return _execute_readonly(
        sql, datasource_id, timeout_sec, normalize_rows=False
    )


def execute_companion_agg(
    main_sql: str,
    columns_meta: list[dict[str, Any]] | None = None,
    *,
    columns: list[str] | None = None,
    rows: list[dict[str, Any]] | None = None,
    datasource_id: str = "ds_default_pg",
    dialect: str | None = None,
    caliber_card: dict[str, Any] | None = None,
    timeout_sec: float | None = None,
    single_day_locked: bool | None = None,
    entity_column: str | None = None,
    over_limit_thresholds: dict[str, float] | None = None,
    rls_scope_text: str | None = None,
) -> CompanionAggResult:
    """执行同源 CTE 伴随全局聚合；超时/异常时降级 SAMPLE_TOP_N 不阻断主流程。"""
    started = time.perf_counter()
    ds_id = str(datasource_id or "ds_default_pg")
    effective_dialect = _resolve_dialect(ds_id, dialect or (
        str((caliber_card or {}).get("dialect") or "") or None
    ))
    if timeout_sec is not None:
        timeout = float(timeout_sec)
    else:
        configured_timeout = get_settings().COMPANION_AGG_TIMEOUT_SEC
        timeout = float(3.5 if configured_timeout is None else configured_timeout)
    if timeout <= 0:
        return _degraded_result(
            "TIMEOUT: companion aggregation timeout budget <= 0",
            started,
            datasource_id=ds_id,
            dialect=effective_dialect,
            rls_scope_text=rls_scope_text,
        )
    try:
        plan = _build_companion_plan(
            main_sql,
            columns_meta,
            columns=columns,
            rows=rows,
            dialect=effective_dialect,
            caliber_card=caliber_card,
            single_day_locked=single_day_locked,
            entity_column=entity_column,
            over_limit_thresholds=over_limit_thresholds,
        )
    except Exception as exc:  # noqa: BLE001 - 构建失败安全降级
        logger.warning("伴随全局聚合 SQL 构建失败，降级样本口径：%s", exc)
        return _degraded_result(
            f"BUILD_ERROR: {type(exc).__name__}: {exc}",
            started,
            datasource_id=ds_id,
            dialect=effective_dialect,
            rls_scope_text=rls_scope_text,
        )
    try:
        _columns, result_rows = _execute_companion_query(
            plan.sql, ds_id, timeout
        )
    except Exception as exc:  # noqa: BLE001 - 超时/异常统一安全降级
        error_text = str(exc)
        lowered = f"{type(exc).__name__} {error_text}".lower()
        if isinstance(exc, TimeoutError) or "timeout" in lowered or "canceling statement" in lowered:
            reason = f"TIMEOUT: {type(exc).__name__}: {error_text}"
        else:
            reason = f"ERROR: {type(exc).__name__}: {error_text}"
        logger.warning("伴随全局聚合执行失败，降级样本口径：%s", reason)
        return _degraded_result(
            reason,
            started,
            datasource_id=ds_id,
            dialect=plan.dialect,
            rls_scope_text=rls_scope_text,
            sql=plan.sql,
        )
    elapsed = time.perf_counter() - started
    if elapsed > timeout:
        return _degraded_result(
            f"TIMEOUT: companion aggregation elapsed {elapsed:.3f}s > {timeout:.3f}s",
            started,
            datasource_id=ds_id,
            dialect=plan.dialect,
            rls_scope_text=rls_scope_text,
            sql=plan.sql,
        )
    if not result_rows:
        return _degraded_result(
            "ERROR: companion aggregation returned no rows",
            started,
            datasource_id=ds_id,
            dialect=plan.dialect,
            rls_scope_text=rls_scope_text,
            sql=plan.sql,
        )

    raw_row = result_rows[0]
    total_rows_dec = to_decimal(_get_row_value(raw_row, "__coke_total_rows"))
    total_rows = int(total_rows_dec) if total_rows_dec is not None else 0
    day_count_dec = to_decimal(_get_row_value(raw_row, "__coke_day_count"))
    day_count = int(day_count_dec) if day_count_dec is not None else None
    min_date = _iso_date(_get_row_value(raw_row, "__coke_min_day"))
    max_date = _iso_date(_get_row_value(raw_row, "__coke_max_day"))
    if day_count is not None:
        is_single_day = day_count == 1
    elif plan.single_day_locked is not None:
        is_single_day = bool(plan.single_day_locked)
    else:
        is_single_day = False

    metric_stats: dict[str, dict[str, Any]] = {}
    for spec in plan.metrics:
        stats: dict[str, Any] = {
            "additive_type": spec.additive_type,
            "unit": spec.unit,
            "data_type": spec.data_type,
        }
        for field_name, field_kind in spec.fields.items():
            raw_value = _get_row_value(raw_row, field_name)
            short_name = (
                field_name[len(spec.prefix):]
                if spec.prefix and field_name.startswith(spec.prefix)
                else field_name
            )
            if field_kind == "text":
                stats[short_name] = None if raw_value is None else str(raw_value)
            else:
                stats[short_name] = _numeric_stat(raw_value)
        if spec.additive_type == "SEMI_ADDITIVE" and not is_single_day:
            # 双保险：即使 SQL 侧未完全拦截，跨多日半可加也绝不保留 SUM/AVG/TOP3
            for suffix_key in ("sum", "avg", "top3_sum"):
                if suffix_key in stats:
                    stats[suffix_key] = None
        metric_stats[spec.column] = stats

    return CompanionAggResult(
        aggregation_scope="FULL_COMPANION_AGG",
        total_rows=total_rows,
        is_single_day=is_single_day,
        day_count=day_count,
        min_date=min_date,
        max_date=max_date,
        metric_stats=metric_stats,
        degraded_reason=None,
        latency_ms=int(elapsed * 1000),
        datasource_id=ds_id,
        dialect=plan.dialect,
        rls_scope_text=rls_scope_text,
        sql=plan.sql,
    )


__all__ = [
    "CompanionAggError",
    "CompanionAggPlan",
    "CompanionMetricSpec",
    "TruncationProbeResult",
    "build_companion_agg_sql",
    "classify_additive_type",
    "detect_single_day_locked",
    "execute_companion_agg",
    "execute_with_truncation_probe",
    "is_numeric_column",
    "load_pool_metadata",
    "normalize_columns_meta",
    "rewrite_limit_for_probe",
    "to_decimal",
]
