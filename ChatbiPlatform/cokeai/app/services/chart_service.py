"""规则优先的智能图表推荐服务（确定性规则 + 可选 27B 标题润色）。"""

from __future__ import annotations

import logging
import math
import re
from decimal import Decimal
from typing import Any

from openai import AsyncOpenAI

from app.config import get_settings

logger = logging.getLogger(__name__)

CHART_TYPES = ("line", "bar", "pie", "combo", "kpi", "table_only")

_TIME_NAME_HINTS = (
    "date", "time", "日期", "时间", "交易日", "月份", "月度", "年度", "季度", "周", "day", "month", "year", "week",
)
_DATE_VALUE_RE = re.compile(r"^\s*\d{4}[-/.年]\d{1,2}([-/.月]\d{1,2})?")


def _normalize_rows(columns: list[str], rows: list[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for row in rows or []:
        if isinstance(row, dict):
            normalized.append(dict(row))
        elif isinstance(row, (list, tuple)):
            normalized.append(
                {
                    str(columns[idx]) if idx < len(columns) else str(idx): value
                    for idx, value in enumerate(row)
                }
            )
        else:
            normalized.append({"value": row})
    return normalized


def _is_numeric_value(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return False
        return True
    return False


def _is_numeric_column(column: str, rows: list[dict[str, Any]]) -> bool:
    values = [row.get(column) for row in rows if row.get(column) is not None]
    if not values:
        return False
    return all(_is_numeric_value(value) for value in values)


def _is_time_column(column: str, rows: list[dict[str, Any]]) -> bool:
    lower = str(column or "").lower()
    if any(hint in lower for hint in _TIME_NAME_HINTS):
        return True
    samples = [
        str(row.get(column))
        for row in rows
        if row.get(column) not in (None, "")
    ][:5]
    if samples and all(_DATE_VALUE_RE.match(sample) for sample in samples):
        return True
    return False


def _is_percentage_or_growth_column(column: str) -> bool:
    name = str(column or "")
    lower = name.lower()
    # 波动率/标准差/回撤等属于数值指标而非双轴百分比辅助列
    for exclude in ("波动", "标准差", "回撤"):
        if exclude in name:
            return False
    keywords = (
        "增长率", "增长", "增速", "占比", "百分比", "百分率",
        "比例", "收益率", "率", "%", "rate", "growth", "ratio", "pct", "change",
    )
    if any(keyword in lower for keyword in keywords):
        return True
    if ("环比" in name or "同比" in name) and not any(
        exclude in name for exclude in ("上期", "基期", "变动额", "变动值", "差值")
    ):
        return True
    return False


def _numeric_values(column: str, rows: list[dict[str, Any]]) -> list[float]:
    values: list[float] = []
    for row in rows:
        value = row.get(column)
        if value is None:
            continue
        try:
            values.append(float(value))
        except (TypeError, ValueError):
            continue
    return values


def _all_positive(column: str, rows: list[dict[str, Any]]) -> bool:
    values = [
        row.get(column)
        for row in rows
        if row.get(column) is not None
    ]
    if not values:
        return False
    try:
        return all(float(value) > 0 for value in values)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _series(name: str, series_type: str, y_axis_index: int = 0) -> dict[str, Any]:
    return {
        "name": name,
        "data_key": name,
        "type": series_type,
        "y_axis_index": y_axis_index,
    }


def _default_title(question: str, chart_type: str, x_axis: str | None, series: list[dict[str, Any]]) -> str:
    question_text = (question or "").strip()
    if question_text:
        return question_text[:60]
    if chart_type == "kpi":
        return "核心指标概览"
    if chart_type == "table_only":
        return "查询结果明细"
    if chart_type == "pie":
        return f"{x_axis or '分类'}构成分布"
    if chart_type == "line":
        return f"{x_axis or '时间'}趋势分析"
    if chart_type == "combo":
        names = "、".join(item["name"] for item in series[:2])
        return f"{x_axis or '维度'}与{names}对比"
    names = "、".join(item["name"] for item in series[:2])
    return f"{x_axis or '分类'}{names}对比"


def recommend_chart(
    question: str = "",
    columns: list[str] | None = None,
    rows: list[Any] | None = None,
    caliber_card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """基于结果形状与问句语义执行确定性图表推荐，返回 ChartSpec。"""
    normalized_rows = _normalize_rows(list(columns or []), list(rows or []))
    column_names: list[str] = [str(item) for item in (columns or [])]
    if not column_names and normalized_rows:
        column_names = [str(key) for key in normalized_rows[0].keys()]
    q = str(question or "")

    if not normalized_rows or not column_names:
        return {
            "chart_type": "table_only",
            "title": _default_title(q, "table_only", None, []),
            "x_axis": None,
            "series": [],
            "y_axes": [],
            "reason": "查询结果为空，无法推断图表形态，回退为表格展示",
        }

    numeric_columns = [
        column for column in column_names if _is_numeric_column(column, normalized_rows)
    ]
    time_columns = [
        column
        for column in column_names
        if column not in numeric_columns and _is_time_column(column, normalized_rows)
    ]
    category_columns = [
        column
        for column in column_names
        if column not in numeric_columns and column not in time_columns
    ]

    # 1. 单行且全部为数值 → KPI
    if len(normalized_rows) == 1 and numeric_columns and len(numeric_columns) == len(column_names):
        series = [_series(column, "kpi", 0) for column in numeric_columns]
        return {
            "chart_type": "kpi",
            "title": _default_title(q, "kpi", None, series),
            "x_axis": None,
            "series": series,
            "y_axes": [{"index": 0, "name": "指标值", "position": "left", "type": "value"}],
            "reason": "结果仅 1 行且所有列均为数值，推荐 KPI 指标卡",
        }

    # 2. 时间列 + 数值列 → 折线图
    if time_columns and numeric_columns:
        x_axis = time_columns[0]
        series = [_series(column, "line", 0) for column in numeric_columns]
        return {
            "chart_type": "line",
            "title": _default_title(q, "line", x_axis, series),
            "x_axis": x_axis,
            "series": series,
            "y_axes": [{"index": 0, "name": "数值", "position": "left", "type": "value"}],
            "reason": "存在时间列与数值列，适合用折线图展示趋势变化",
        }

    # 3. 维度 + 数值 + 百分比/增长率 → 双轴组合图
    secondary_columns = [
        column for column in numeric_columns if _is_percentage_or_growth_column(column)
    ]
    primary_columns = [column for column in numeric_columns if column not in secondary_columns]
    if category_columns and primary_columns and secondary_columns:
        x_axis = category_columns[0]
        series: list[dict[str, Any]] = []
        for column in primary_columns:
            series.append(_series(column, "bar", 0))
        for column in secondary_columns:
            series.append(_series(column, "line", 1))
        return {
            "chart_type": "combo",
            "title": _default_title(q, "combo", x_axis, series),
            "x_axis": x_axis,
            "series": series,
            "y_axes": [
                {"index": 0, "name": "数值", "position": "left", "type": "value"},
                {"index": 1, "name": "百分比/增长率", "position": "right", "type": "value"},
            ],
            "reason": "维度列结合主数值与百分比/增长率指标，推荐双 Y 轴柱线组合图",
        }

    # 4. 分类 + 正数值（2~8 行且问句含占比/分布/构成）→ 饼图
    if (
        category_columns
        and numeric_columns
        and 2 <= len(normalized_rows) <= 8
        and any(keyword in q for keyword in ("占比", "分布", "构成"))
    ):
        positive_columns = [
            column for column in numeric_columns if _all_positive(column, normalized_rows)
        ]
        if positive_columns:
            x_axis = category_columns[0]
            value_column = positive_columns[0]
            series = [_series(value_column, "pie", 0)]
            return {
                "chart_type": "pie",
                "title": _default_title(q, "pie", x_axis, series),
                "x_axis": x_axis,
                "series": series,
                "y_axes": [],
                "reason": "分类维度搭配 2~8 行正数值且问句关注占比/分布/构成，推荐饼图",
            }

    # 5. 分类 + 1~2 个数值（2~20 行）→ 柱状图
    if (
        category_columns
        and 1 <= len(numeric_columns) <= 2
        and 2 <= len(normalized_rows) <= 20
    ):
        x_axis = category_columns[0]
        series = [_series(column, "bar", 0) for column in numeric_columns]
        return {
            "chart_type": "bar",
            "title": _default_title(q, "bar", x_axis, series),
            "x_axis": x_axis,
            "series": series,
            "y_axes": [{"index": 0, "name": "数值", "position": "left", "type": "value"}],
            "reason": "分类维度与 1~2 个数值列在 2~20 行区间内，推荐柱状图对比",
        }

    return {
        "chart_type": "table_only",
        "title": _default_title(q, "table_only", None, []),
        "x_axis": None,
        "series": [],
        "y_axes": [],
        "reason": "结果形态或行数不满足折线/柱状/饼图/组合图/KPI 规则，回退为表格展示",
    }


async def _optimize_title_with_openai(
    question: str,
    spec: dict[str, Any],
    columns: list[str],
) -> str | None:
    settings = get_settings()
    if settings.LLM_MODE != "openai":
        return None
    payload = {
        "question": question,
        "chart_type": spec.get("chart_type"),
        "columns": columns,
        "current_title": spec.get("title"),
    }
    import json

    client: Any = None
    try:
        client = AsyncOpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY)
        response = await client.chat.completions.create(
            model=settings.LLM_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "你是数据可视化专家，请根据问句与图表类型生成简洁中文图表标题，仅输出标题文本且不超过 30 字。",
                },
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
            ],
            temperature=0.0,
        )
        content = response.choices[0].message.content if response.choices else None
        if content and content.strip():
            return content.strip().strip('"').strip("“”")[:60]
    except Exception:  # noqa: BLE001 - LLM 标题优化失败静默回退规则标题
        logger.debug("图表标题 LLM 优化失败，回退规则标题", exc_info=True)
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                pass
    return None


async def recommend_chart_async(
    question: str = "",
    columns: list[str] | None = None,
    rows: list[Any] | None = None,
    caliber_card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    spec = recommend_chart(question, columns, rows, caliber_card)
    if spec.get("chart_type") != "table_only":
        optimized = await _optimize_title_with_openai(
            str(question or ""), spec, [str(item) for item in (columns or [])]
        )
        if optimized:
            spec["title"] = optimized
    return spec


__all__ = ["CHART_TYPES", "recommend_chart", "recommend_chart_async"]
