"""Phase 9 Task 1：确定性 Fact Pack 统计器（零幻觉、预格式化、RLS 强制声明）。

约束：
- 输入必须是已完成 ``masking_service`` 脱敏与 ``dict_translator`` 中文回译后的结果集；
- 所有求和、均值、极值、占比与万/亿单位换算由本模块确定性完成，绝不交给 LLM；
- ``SEMI_ADDITIVE`` 仅在单日截面允许 SUM/AVG，跨多日仅保留 MIN/MAX；
- ``RATIO / FORMULA`` 绝不输出 SUM/AVG，仅保留 MIN/MAX 与正负/超限计数；
- ``rls_scope_text`` 强制生成，无行级隔离时输出全量授权口径声明。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.config import get_settings
from app.models.summary import (
    CompanionAggResult,
    FactPack,
    MetricExtreme,
    MetricProfile,
)
from app.security.auth import AuthUser, resolve_auth_user
from app.services.companion_agg_service import (
    DEFAULT_OVER_LIMIT_THRESHOLD,
    classify_additive_type,
    detect_single_day_locked,
    is_numeric_column,
    normalize_columns_meta,
    to_decimal,
)

FULL_AUTH_SCOPE_TEXT = "当前为全量授权口径（受本次筛选条件约束）"
VALID_AGGREGATION_SCOPES = {"FULL_MEMORY", "FULL_COMPANION_AGG", "SAMPLE_TOP_N"}


# ---------------------------------------------------------------------------
# RLS 强制声明
# ---------------------------------------------------------------------------


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("[") and text.endswith("]"):
            try:
                import json

                parsed = json.loads(text)
            except Exception:  # noqa: BLE001
                return [text]
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [text]
    return [str(value).strip()] if str(value).strip() else []


def _extract_in_values(expr: str, field_pattern: str) -> list[str]:
    match = re.search(
        rf"(?:{field_pattern})\s+IN\s*\(([^)]*)\)", expr or "", re.I
    )
    if not match:
        return []
    return [
        item.strip().strip("'\"")
        for item in match.group(1).split(",")
        if item.strip().strip("'\"")
    ]


def _merge_unique(target: list[str], values: list[str]) -> None:
    for value in values:
        if value and value not in target:
            target.append(value)


def _resolve_user(auth_user: Any) -> AuthUser | None:
    if auth_user is None:
        return None
    if isinstance(auth_user, AuthUser):
        return auth_user
    try:
        return resolve_auth_user(auth_user)
    except Exception:  # noqa: BLE001 - 未知用户按 Fail-Closed 口径声明
        if isinstance(auth_user, dict):
            try:
                return AuthUser.model_validate(auth_user)
            except Exception:  # noqa: BLE001
                return None
        return None


def resolve_rls_scope(
    auth_user: AuthUser | dict[str, Any] | str | None = None,
    *,
    rls_scope: str | None = None,
    rls_rules: list[dict[str, Any]] | None = None,
    caliber_card: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """解析当前用户 RLS 口径，返回 (rls_scope_text, has_row_level_rls)。"""
    _ = rls_rules
    user = _resolve_user(auth_user)
    roles = {str(role).strip().upper() for role in (user.roles if user else [])}
    is_admin = "ADMIN" in roles
    attributes = dict(user.attributes) if user is not None else {}

    expr = str(
        rls_scope
        if rls_scope is not None
        else (caliber_card or {}).get("rls_scope")
        or ""
    ).strip()
    compact_expr = expr.replace(" ", "").upper()
    has_expr_restriction = bool(expr) and compact_expr != "ALL"

    managers: list[str] = []
    desks: list[str] = []
    depts: list[str] = []

    if has_expr_restriction:
        _merge_unique(managers, _extract_in_values(expr, r"manager_id"))
        _merge_unique(desks, _extract_in_values(expr, r"desk_id"))
        _merge_unique(depts, _extract_in_values(expr, r"dept_code|dept_id|dept"))

    if not is_admin:
        _merge_unique(managers, _as_str_list(attributes.get("allowed_manager_ids")))
        _merge_unique(desks, _as_str_list(attributes.get("allowed_desk_ids")))
        _merge_unique(depts, _as_str_list(attributes.get("allowed_dept_codes")))
        if not managers and attributes.get("manager") and has_expr_restriction:
            _merge_unique(managers, _as_str_list(attributes.get("manager")))

    restricted = has_expr_restriction or (
        not is_admin and bool(managers or desks or depts)
    )
    if not restricted:
        return FULL_AUTH_SCOPE_TEXT, False

    parts: list[str] = []
    if managers:
        parts.append(f"管辖基金经理：{'、'.join(managers)}")
    if desks:
        parts.append(f"管辖交易台：{'、'.join(desks)}")
    if depts:
        parts.append(f"管辖部门：{'、'.join(depts)}")
    if compact_expr == "1=0":
        parts = ["当前授权范围内无可用数据"]
    if not parts:
        parts.append(f"数据权限：{expr or '已启用行级隔离'}")
    return f"当前数据仅包含您的权限范围（{'；'.join(parts)}）", True


def resolve_rls_scope_text(
    auth_user: AuthUser | dict[str, Any] | str | None = None,
    *,
    rls_scope: str | None = None,
    rls_rules: list[dict[str, Any]] | None = None,
    caliber_card: dict[str, Any] | None = None,
) -> str:
    """强制生成 Fact Pack 的 rls_scope_text 权限口径声明。"""
    text, _has_rls = resolve_rls_scope(
        auth_user,
        rls_scope=rls_scope,
        rls_rules=rls_rules,
        caliber_card=caliber_card,
    )
    return text


# ---------------------------------------------------------------------------
# 自动总结触发判定
# ---------------------------------------------------------------------------


def should_auto_summarize(
    rows: list[dict[str, Any]] | None,
    columns_meta: Any,
    is_truncated: bool,
) -> bool:
    """0 行或单行单标量返回 False；其余多行/多指标/对比/截断结果返回 True。"""
    safe_rows = [row for row in (rows or []) if isinstance(row, dict)]
    if not safe_rows:
        return False
    if is_truncated:
        return True
    if len(safe_rows) >= 2:
        return True
    columns = list(safe_rows[0].keys()) if safe_rows else None
    entries = normalize_columns_meta(columns_meta, columns=columns, rows=safe_rows)
    metric_count = sum(
        1 for entry in entries if is_numeric_column(entry, safe_rows)
    )
    return metric_count > 1


# ---------------------------------------------------------------------------
# 预格式化与合法数字池
# ---------------------------------------------------------------------------


def _format_decimal(
    value: Any,
    unit: Any,
    *,
    with_exact: bool = False,
    decimals: int = 2,
) -> str | None:
    dec = to_decimal(value)
    if dec is None:
        return None
    unit_text = str(unit or "").strip()
    if unit_text == "%":
        return f"{dec:,.{decimals}f}%"
    abs_value = abs(dec)
    if abs_value >= Decimal("100000000"):
        scaled = dec / Decimal("100000000")
        scaled_text = f"{scaled:,.{decimals}f}亿{unit_text}"
        if with_exact:
            exact = f"{dec:,.{decimals}f}{unit_text}"
            return f"{scaled_text}（精确值 {exact}）"
        return scaled_text
    if abs_value >= Decimal("10000"):
        scaled = dec / Decimal("10000")
        scaled_text = f"{scaled:,.{decimals}f}万{unit_text}"
        if with_exact:
            exact = f"{dec:,.{decimals}f}{unit_text}"
            return f"{scaled_text}（精确值 {exact}）"
        return scaled_text
    return f"{dec:,.{decimals}f}{unit_text}"


def _strip_trailing_zeros(text: str) -> str:
    if "." in text:
        return text.rstrip("0").rstrip(".")
    return text


class _NumberPool:
    """记录 Fact Pack 中全部合法数字字符串（去重保序）。"""

    def __init__(self) -> None:
        self._values: list[str] = []
        self._seen: set[str] = set()

    def add_text(self, text: str) -> None:
        raw = str(text or "").strip()
        if not raw or raw in self._seen:
            return
        self._seen.add(raw)
        self._values.append(raw)

    def add_int(self, value: int | None) -> None:
        if value is None:
            return
        self.add_text(str(int(value)))

    def add_decimal(self, value: Any) -> None:
        dec = to_decimal(value)
        if dec is None:
            return
        plain = format(dec, "f")
        self.add_text(_strip_trailing_zeros(plain))
        self.add_text(f"{dec:.2f}")
        self.add_text(f"{dec:.4f}" if abs(dec) < Decimal("1") else f"{dec:.2f}")
        abs_value = abs(dec)
        if abs_value >= Decimal("100000000"):
            scaled = dec / Decimal("100000000")
            self.add_text(f"{scaled:.2f}")
            self.add_text(_strip_trailing_zeros(format(scaled, "f")))
        elif abs_value >= Decimal("10000"):
            scaled = dec / Decimal("10000")
            self.add_text(f"{scaled:.2f}")
            self.add_text(_strip_trailing_zeros(format(scaled, "f")))

    def add_display_numbers(self, display: str | None) -> None:
        if not display:
            return
        for token in re.findall(r"-?\d+(?:,\d{3})*(?:\.\d+)?", display):
            self.add_text(token.replace(",", ""))

    def values(self) -> list[str]:
        return list(self._values)


def _jsonify_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _jsonify_row(row: dict[str, Any]) -> dict[str, Any]:
    return {str(key): _jsonify_value(value) for key, value in row.items()}


# ---------------------------------------------------------------------------
# 统计器内部工具
# ---------------------------------------------------------------------------


def _find_date_column(entries: list[dict[str, Any]]) -> str | None:
    for entry in entries:
        data_type = str(entry.get("data_type") or "").upper()
        if entry.get("is_time_axis") or data_type in {"DATE", "DATETIME", "TIMESTAMP", "TIMESTAMPTZ"}:
            return str(entry["column"])
    for entry in entries:
        column = str(entry.get("column") or "")
        if any(hint in column.lower() for hint in ("trade_date", "date", "日期")):
            return column
    return None


def _find_entity_column(entries: list[dict[str, Any]], rows: list[dict[str, Any]]) -> str | None:
    date_column = _find_date_column(entries)
    for entry in entries:
        column = str(entry.get("column") or "")
        if column == date_column or entry.get("is_time_axis"):
            continue
        if not is_numeric_column(entry, rows):
            return column
    return None


def _detect_single_day_bool(
    rows: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    caliber_card: dict[str, Any] | None,
    single_day_locked: bool | None,
) -> bool:
    if single_day_locked is not None:
        return bool(single_day_locked)
    date_column = _find_date_column(entries)
    if date_column:
        values: set[str] = set()
        for row in rows:
            raw = row.get(date_column)
            if raw is None:
                continue
            if isinstance(raw, (datetime, date)):
                values.add(raw.isoformat()[:10])
            else:
                text = str(raw).strip()
                if text:
                    values.add(text[:10])
        if len(values) == 1:
            return True
        if len(values) > 1:
            return False
    locked = detect_single_day_locked(caliber_card, None)
    return bool(locked) if locked is not None else False


def _stat_value(stats: dict[str, Any], key: str) -> Any:
    if key in stats:
        return stats.get(key)
    for stat_key, value in (stats or {}).items():
        match = re.search(r"__coke_m\d+_(.+)$", str(stat_key))
        if match and match.group(1) == key:
            return value
    return None


def _derive_time_basis(
    *,
    time_basis: str | None,
    rows: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    companion: CompanionAggResult | None,
    use_companion: bool,
    caliber_card: dict[str, Any] | None,
) -> str:
    if time_basis:
        return str(time_basis)
    if use_companion and companion is not None:
        min_date = companion.min_date
        max_date = companion.max_date
        if min_date or max_date:
            start = min_date or max_date
            end = max_date or min_date
            if start and end and (start == end or companion.is_single_day):
                return f"截至 {start}（单一最新交易日截面）"
            day_count = companion.day_count
            suffix = f"（共 {day_count} 个交易日）" if day_count else ""
            return f"统计区间 {start} 至 {end}{suffix}"
    date_column = _find_date_column(entries)
    if date_column:
        values: list[str] = []
        for row in rows:
            raw = row.get(date_column)
            if raw is None:
                continue
            text = (
                raw.isoformat()[:10]
                if isinstance(raw, (datetime, date))
                else str(raw).strip()[:10]
            )
            if text and text not in values:
                values.append(text)
        if values:
            ordered = sorted(values)
            if len(ordered) == 1:
                return f"截至 {ordered[0]}（单一最新交易日截面）"
            return f"统计区间 {ordered[0]} 至 {ordered[-1]}（共 {len(ordered)} 个交易日）"
    effective = str((caliber_card or {}).get("effective_date") or "").strip()
    if effective and effective != "最新交易日":
        if "~" in effective or "至" in effective:
            parts = re.split(r"\s*(?:~|至)\s*", effective)
            left = parts[0].strip()[:10] if parts else ""
            right = parts[-1].strip()[:10] if len(parts) > 1 else left
            return f"统计区间 {left} 至 {right}"
        if re.match(r"^\d{4}-\d{2}-\d{2}", effective):
            if len(effective) > 10 and ("~" in effective or "至" in effective):
                return f"统计区间 {effective}"
            return f"截至 {effective[:10]}（单一最新交易日截面）"
    return "未指定时间范围（以本次返回结果为准）"


def _compute_sample_stats(
    values: list[Decimal],
    rows: list[dict[str, Any]],
    column: str,
    entity_column: str | None,
    additive_type: str,
    *,
    allow_sum: bool,
    over_limit_threshold: float,
) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    if not values:
        return stats
    total = sum(values, Decimal("0"))
    stats["count"] = len(values)
    stats["sum"] = total if allow_sum else None
    stats["avg"] = (total / Decimal(len(values))) if allow_sum else None
    min_value = min(values)
    max_value = max(values)
    stats["min"] = min_value
    stats["max"] = max_value
    if entity_column:
        min_entity = None
        max_entity = None
        for row in rows:
            row_value = to_decimal(row.get(column))
            if row_value is None:
                continue
            if min_entity is None and row_value == min_value:
                raw_entity = row.get(entity_column)
                min_entity = None if raw_entity is None else str(raw_entity)
            if max_entity is None and row_value == max_value:
                raw_entity = row.get(entity_column)
                max_entity = None if raw_entity is None else str(raw_entity)
        stats["min_entity"] = min_entity
        stats["max_entity"] = max_entity
    if additive_type in {"RATIO", "FORMULA"}:
        threshold = Decimal(str(over_limit_threshold))
        stats["positive_count"] = sum(1 for value in values if value > 0)
        stats["negative_count"] = sum(1 for value in values if value < 0)
        stats["over_limit_count"] = sum(1 for value in values if abs(value) > threshold)
    if allow_sum:
        stats["top3_sum"] = sum(sorted(values, reverse=True)[:3], Decimal("0"))
    return stats


def _build_metric_profile(
    entry: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    companion: CompanionAggResult | None,
    use_companion: bool,
    single_day: bool,
    entity_column: str | None,
    over_limit_threshold: float,
    number_pool: _NumberPool,
) -> MetricProfile:
    column = str(entry["column"])
    unit = entry.get("unit")
    additive_type = str(entry.get("additive_type") or classify_additive_type(entry)).upper()
    if additive_type not in {"ADDITIVE", "SEMI_ADDITIVE", "RATIO", "FORMULA"}:
        additive_type = classify_additive_type(entry)
    values = [
        value
        for value in (to_decimal(row.get(column)) for row in rows)
        if value is not None
    ]

    allow_sum = additive_type == "ADDITIVE" or (
        additive_type == "SEMI_ADDITIVE" and single_day
    )
    allow_avg = allow_sum

    stats: dict[str, Any] = {}
    if use_companion and companion is not None:
        stats = dict(companion.metric_stats.get(column) or {})
        sum_value = _stat_value(stats, "sum")
        avg_value = _stat_value(stats, "avg")
        min_value = _stat_value(stats, "min")
        max_value = _stat_value(stats, "max")
        min_entity = _stat_value(stats, "min_entity")
        max_entity = _stat_value(stats, "max_entity")
        top3_sum = _stat_value(stats, "top3_sum")
        positive_count = _stat_value(stats, "positive_count")
        negative_count = _stat_value(stats, "negative_count")
        over_limit_count = _stat_value(stats, "over_limit_count")
        if additive_type == "SEMI_ADDITIVE" and not single_day:
            sum_value = None
            avg_value = None
            top3_sum = None
        if additive_type in {"RATIO", "FORMULA"}:
            sum_value = None
            avg_value = None
            top3_sum = None
    else:
        sample_stats = _compute_sample_stats(
            values,
            rows,
            column,
            entity_column,
            additive_type,
            allow_sum=allow_sum,
            over_limit_threshold=over_limit_threshold,
        )
        sum_value = sample_stats.get("sum")
        avg_value = sample_stats.get("avg")
        min_value = sample_stats.get("min")
        max_value = sample_stats.get("max")
        min_entity = sample_stats.get("min_entity")
        max_entity = sample_stats.get("max_entity")
        top3_sum = sample_stats.get("top3_sum")
        positive_count = sample_stats.get("positive_count")
        negative_count = sample_stats.get("negative_count")
        over_limit_count = sample_stats.get("over_limit_count")

    if additive_type in {"RATIO", "FORMULA"}:
        sum_value = None
        avg_value = None
        top3_sum = None
    if additive_type == "SEMI_ADDITIVE" and not single_day:
        sum_value = None
        avg_value = None
        top3_sum = None

    sum_display = (
        _format_decimal(sum_value, unit, with_exact=True)
        if sum_value is not None
        else None
    )
    avg_display = (
        _format_decimal(avg_value, unit, with_exact=False)
        if avg_value is not None
        else None
    )
    min_display = _format_decimal(min_value, unit, with_exact=False)
    max_display = _format_decimal(max_value, unit, with_exact=False)

    for value in (sum_value, avg_value, min_value, max_value, top3_sum):
        if value is not None:
            number_pool.add_decimal(value)
    for display in (sum_display, avg_display, min_display, max_display):
        number_pool.add_display_numbers(display)

    max_item: MetricExtreme | None = None
    min_item: MetricExtreme | None = None
    if max_value is not None:
        max_display_item = _format_decimal(max_value, unit, with_exact=False)
        if max_display_item:
            max_item = MetricExtreme(
                entity=None if max_entity is None else str(max_entity),
                value_display=max_display_item,
            )
    if min_value is not None:
        min_display_item = _format_decimal(min_value, unit, with_exact=False)
        if min_display_item:
            min_item = MetricExtreme(
                entity=None if min_entity is None else str(min_entity),
                value_display=min_display_item,
            )

    top3_display: str | None = None
    if allow_sum and sum_value is not None and top3_sum is not None:
        total_dec = to_decimal(sum_value)
        top3_dec = to_decimal(top3_sum)
        if total_dec is not None and top3_dec is not None and total_dec != 0:
            pct = (top3_dec / abs(total_dec)) * Decimal("100")
            top3_display = f"{pct:.2f}%"
            number_pool.add_decimal(pct)

    notes: list[str] = []
    if additive_type == "SEMI_ADDITIVE" and not single_day:
        notes.append("跨多日半可加指标，仅提供区间极值，严禁跨日累加")
    if additive_type in {"RATIO", "FORMULA"}:
        notes.append("比率/公式指标，严禁求和或简单平均，仅提供极值与分布计数")
    if use_companion:
        notes.append("统计口径来自同源 CTE 伴随全局聚合")
    elif additive_type in {"ADDITIVE", "SEMI_ADDITIVE"} and sum_display:
        notes.append("统计口径来自当前返回行集")

    return MetricProfile(
        field_name=str(entry.get("pool_name") or column),
        additive_type=additive_type,  # type: ignore[arg-type]
        sum_display=sum_display,
        avg_display=avg_display,
        min_display=min_display,
        max_display=max_display,
        max_item=max_item,
        min_item=min_item,
        top3_concentration_display=top3_display,
        positive_count=int(positive_count) if positive_count is not None else None,
        negative_count=int(negative_count) if negative_count is not None else None,
        over_limit_count=int(over_limit_count) if over_limit_count is not None else None,
        unit=None if unit is None else str(unit),
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Fact Pack 构建入口
# ---------------------------------------------------------------------------


def build_fact_pack(
    question: str,
    rows: list[dict[str, Any]] | None,
    columns_meta: Any = None,
    *,
    companion_agg: CompanionAggResult | dict[str, Any] | None = None,
    auth_user: AuthUser | dict[str, Any] | str | None = None,
    rls_scope: str | None = None,
    rls_rules: list[dict[str, Any]] | None = None,
    caliber_card: dict[str, Any] | None = None,
    is_truncated: bool = False,
    displayed_rows: int | None = None,
    total_rows: int | None = None,
    aggregation_scope: str | None = None,
    time_basis: str | None = None,
    sample_limit: int | None = None,
    columns: list[str] | None = None,
    entity_column: str | None = None,
    single_day_locked: bool | None = None,
    over_limit_thresholds: dict[str, float] | None = None,
    rls_scope_text: str | None = None,
) -> FactPack:
    """基于脱敏回译后的结果集与伴随聚合结果构建确定性 Fact Pack。"""
    safe_rows = _jsonify_samples(rows)
    display_count = (
        int(displayed_rows) if displayed_rows is not None else len(safe_rows)
    )
    normalized_rows_for_meta = [dict(row) for row in (rows or []) if isinstance(row, dict)]

    column_names = list(columns or [])
    if not column_names:
        if columns_meta:
            raw_entries = columns_meta.get("columns") if isinstance(columns_meta, dict) and isinstance(columns_meta.get("columns"), list) else columns_meta
            if isinstance(raw_entries, (list, tuple)):
                for item in raw_entries:
                    if isinstance(item, dict):
                        name = item.get("column") or item.get("name") or item.get("alias")
                        if name and str(name) not in column_names:
                            column_names.append(str(name))
                    elif isinstance(item, str) and item.strip():
                        column_names.append(item.strip())
        if not column_names and safe_rows:
            column_names = list(safe_rows[0].keys())
    entries = normalize_columns_meta(
        columns_meta, columns=column_names or None, rows=normalized_rows_for_meta
    )

    companion: CompanionAggResult | None = None
    if isinstance(companion_agg, CompanionAggResult):
        companion = companion_agg
    elif isinstance(companion_agg, dict):
        try:
            companion = CompanionAggResult.model_validate(companion_agg)
        except Exception:  # noqa: BLE001 - 非法伴随结果安全忽略回退样本口径
            companion = None

    use_companion = bool(
        companion is not None and companion.aggregation_scope == "FULL_COMPANION_AGG"
    )
    effective_truncated = bool(is_truncated) or (
        use_companion and companion is not None and companion.total_rows is not None
        and companion.total_rows > display_count
    )
    if use_companion and companion is not None:
        if companion.total_rows is not None:
            effective_truncated = bool(is_truncated or companion.total_rows > display_count)
        scope = "FULL_COMPANION_AGG"
        resolved_total = (
            companion.total_rows
            if companion.total_rows is not None
            else (int(total_rows) if total_rows is not None else display_count)
        )
        single_day = bool(companion.is_single_day)
    else:
        degraded = companion is not None
        if aggregation_scope in VALID_AGGREGATION_SCOPES:
            scope = str(aggregation_scope)
        elif effective_truncated or degraded:
            scope = "SAMPLE_TOP_N"
        else:
            scope = "FULL_MEMORY"
        resolved_total = (
            int(total_rows) if total_rows is not None else display_count
        )
        single_day = _detect_single_day_bool(
            normalized_rows_for_meta,
            entries,
            caliber_card,
            single_day_locked,
        )

    if rls_scope_text:
        effective_rls_text = str(rls_scope_text)
        has_row_level_rls = (
            effective_rls_text != FULL_AUTH_SCOPE_TEXT
            and "全量授权口径" not in effective_rls_text
        )
    else:
        effective_rls_text, has_row_level_rls = resolve_rls_scope(
            auth_user,
            rls_scope=rls_scope,
            rls_rules=rls_rules,
            caliber_card=caliber_card,
        )

    number_pool = _NumberPool()
    number_pool.add_int(resolved_total)
    number_pool.add_int(display_count)
    number_pool.add_int(len(safe_rows))

    entity_col = entity_column or _find_entity_column(entries, normalized_rows_for_meta)
    thresholds = over_limit_thresholds or {}
    metrics_profile: list[MetricProfile] = []
    for entry in entries:
        if not is_numeric_column(entry, normalized_rows_for_meta):
            continue
        column = str(entry.get("column") or "")
        threshold = float(
            thresholds.get(column, DEFAULT_OVER_LIMIT_THRESHOLD)
        )
        metrics_profile.append(
            _build_metric_profile(
                entry,
                normalized_rows_for_meta,
                companion=companion,
                use_companion=use_companion,
                single_day=single_day,
                entity_column=entity_col,
                over_limit_threshold=threshold,
                number_pool=number_pool,
            )
        )

    resolved_time_basis = _derive_time_basis(
        time_basis=time_basis,
        rows=normalized_rows_for_meta,
        entries=entries,
        companion=companion,
        use_companion=use_companion,
        caliber_card=caliber_card,
    )

    limit = (
        int(sample_limit)
        if sample_limit is not None
        else int(get_settings().SUMMARY_SAMPLE_ROWS or 10)
    )
    sample_rows = [_jsonify_row(row) for row in (rows or [])[: max(0, limit)] if isinstance(row, dict)]
    for sample in sample_rows:
        for value in sample.values():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                number_pool.add_decimal(value)

    return FactPack(
        question=str(question or ""),
        rls_scope_text=effective_rls_text,
        aggregation_scope=scope,  # type: ignore[arg-type]
        is_truncated=effective_truncated,
        displayed_rows=display_count,
        total_rows=int(resolved_total),
        time_basis=resolved_time_basis,
        metrics_profile=metrics_profile,
        valid_number_pool=number_pool.values(),
        sample_rows=sample_rows,
        has_row_level_rls=has_row_level_rls,
    )


def _jsonify_samples(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [_jsonify_row(row) for row in (rows or []) if isinstance(row, dict)]


# 语义别名（供后续编排层按需调用）
profile_result = build_fact_pack


__all__ = [
    "FULL_AUTH_SCOPE_TEXT",
    "build_fact_pack",
    "profile_result",
    "resolve_rls_scope",
    "resolve_rls_scope_text",
    "should_auto_summarize",
]
