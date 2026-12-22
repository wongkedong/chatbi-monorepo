"""0 结果自动归因诊断服务：非交易日 / 未对齐实体 / 过严筛选条件。

所有针对业务数据的探测查询（剥离过滤条件的 COUNT 探测）均复用确定性编译器
``compile_sql(..., user_id)``，确保 RLS 行级权限与主查询一致，绝不绕过权限。
"""

from __future__ import annotations

import copy
import logging
import re
from datetime import date
from typing import Any

from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.models.dsl import QueryDSL
from app.security.auth import AuthUser
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query

logger = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not _DATE_RE.match(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _is_trading_day(day: date) -> bool | None:
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(
            "SELECT is_trading_day FROM dim_trade_calendar WHERE cal_date = %s",
            (day,),
        ).fetchone()
        conn.rollback()
    except Exception:  # noqa: BLE001 - 日历表异常时不阻断诊断
        logger.debug("查询交易日历失败", exc_info=True)
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return bool(row["is_trading_day"])


def _previous_trading_day(day: date) -> str | None:
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(
            "SELECT MAX(cal_date) AS dt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date < %s",
            (day,),
        ).fetchone()
        conn.rollback()
    except Exception:  # noqa: BLE001
        logger.debug("查询上一交易日失败", exc_info=True)
        return None
    finally:
        conn.close()
    if row is None or row["dt"] is None:
        return None
    return row["dt"].isoformat() if isinstance(row["dt"], date) else str(row["dt"])


def _next_trading_day(day: date) -> str | None:
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(
            "SELECT MIN(cal_date) AS dt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date > %s",
            (day,),
        ).fetchone()
        conn.rollback()
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()
    if row is None or row["dt"] is None:
        return None
    return row["dt"].isoformat() if isinstance(row["dt"], date) else str(row["dt"])


def _trading_day_nearby(day: date) -> tuple[str, str] | None:
    """非交易日 -> (方向, 最近交易日)：优先上一交易日，其次下一交易日。"""
    previous = _previous_trading_day(day)
    if previous:
        return "previous", previous
    following = _next_trading_day(day)
    if following:
        return "next", following
    return None


def _load_time_axis_pools() -> dict[str, dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT pool_id, pool_name, is_time_axis FROM meta_field_pool"
        ).fetchall()
        return {row["pool_id"]: dict(row) for row in rows}
    finally:
        conn.close()


def _probe_count(candidate: QueryDSL, user_id: str) -> int | None:
    """在强制注入当前用户 RLS 的编译 SQL 上执行 COUNT(*) 探测。"""
    try:
        plan = route_query(candidate, user_id)
        compiled = compile_sql(candidate, plan, user_id)
        probe_sql = f"SELECT COUNT(*) AS cnt FROM ({compiled.sql}) AS _zero_probe"
        conn = get_warehouse_ro_conn()
        try:
            conn.execute("SET LOCAL statement_timeout = '5000'")
            row = conn.execute(probe_sql).fetchone()
            conn.rollback()
        finally:
            conn.close()
        if row is None:
            return None
        return int(row["cnt"] or 0)
    except Exception:  # noqa: BLE001 - 探测失败按无法判断处理
        logger.warning("0 结果诊断探测查询失败", exc_info=True)
        return None


def _non_trading_day_diagnosis(
    dsl: QueryDSL,
    pool_meta: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reasons: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    time_range = dsl.time_range
    if (
        time_range is not None
        and time_range.type == "ABSOLUTE"
        and time_range.start_date
        and time_range.end_date
        and str(time_range.start_date) == str(time_range.end_date)
    ):
        start_day = _parse_date(time_range.start_date)
        if start_day is not None and _is_trading_day(start_day) is False:
            nearby = _trading_day_nearby(start_day)
            date_text = start_day.isoformat()
            if nearby:
                direction, replacement = nearby
                patched = dsl.model_copy(deep=True)
                patched.time_range.start_date = replacement
                patched.time_range.end_date = replacement
                label_prefix = (
                    "切换到上一交易日" if direction == "previous" else "切换到下一交易日"
                )
                reasons.append(
                    {
                        "type": "NON_TRADING_DAY",
                        "date": date_text,
                        "is_trading_day": False,
                        "suggested_date": replacement,
                        "message": f"查询日期 {date_text} 为非交易日，最近可用交易日为 {replacement}",
                    }
                )
                actions.append(
                    {
                        "action": (
                            "SWITCH_TO_PREVIOUS_TRADING_DAY"
                            if direction == "previous"
                            else "SWITCH_TO_NEXT_TRADING_DAY"
                        ),
                        "label": f"{label_prefix} {replacement}",
                        "description": f"将查询日期由非交易日 {date_text} 调整为交易日 {replacement}",
                        "patched_dsl": patched.model_dump(mode="json"),
                    }
                )

    # 兼容用户在 filters 中直接过滤时间轴字段日期
    conditions = dsl.filters.conditions if dsl.filters is not None else []
    for filter_index, condition in enumerate(conditions):
        pool = pool_meta.get(condition.pool_id) or {}
        if not bool(pool.get("is_time_axis")):
            continue
        if len(condition.value) != 1:
            continue
        day = _parse_date(condition.value[0])
        if day is None or _is_trading_day(day) is not False:
            continue
        nearby = _trading_day_nearby(day)
        if not nearby:
            continue
        direction, replacement = nearby
        patched = dsl.model_copy(deep=True)
        patched.filters.conditions[filter_index].value = [replacement]
        date_text = day.isoformat()
        reasons.append(
            {
                "type": "NON_TRADING_DAY",
                "date": date_text,
                "is_trading_day": False,
                "suggested_date": replacement,
                "filter_index": filter_index,
                "message": (
                    f"过滤条件 {pool.get('pool_name') or condition.pool_id} 的日期 "
                    f"{date_text} 为非交易日，最近可用交易日为 {replacement}"
                ),
            }
        )
        actions.append(
            {
                "action": (
                    "SWITCH_TO_PREVIOUS_TRADING_DAY"
                    if direction == "previous"
                    else "SWITCH_TO_NEXT_TRADING_DAY"
                ),
                "label": f"{'切换到上一交易日' if direction == 'previous' else '切换到下一交易日'} {replacement}",
                "description": f"将过滤条件日期由 {date_text} 调整为交易日 {replacement}",
                "patched_dsl": patched.model_dump(mode="json"),
            }
        )
    return reasons, actions


def diagnose_zero_result(
    dsl: QueryDSL,
    user_id: str | AuthUser,
    grounding_misses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """对主查询 0 结果做自动归因，返回 reasons 与带 patched_dsl 的 suggested_actions。"""
    reasons: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    pool_meta = _load_time_axis_pools()

    # 1. 非交易日归因
    nt_reasons, nt_actions = _non_trading_day_diagnosis(dsl, pool_meta)
    reasons.extend(nt_reasons)
    actions.extend(nt_actions)

    # 2. 未对齐实体归因（编排层对齐阶段 NOT_FOUND 透传）
    for miss in grounding_misses or []:
        if not isinstance(miss, dict):
            continue
        raw_value = str(miss.get("raw_value") or "")
        reasons.append(
            {
                "type": "ENTITY_NOT_ALIGNED",
                "stage": "ENTITY_GROUNDING",
                "status": "NOT_FOUND",
                "filter_index": miss.get("filter_index"),
                "pool_id": miss.get("pool_id"),
                "raw_value": raw_value,
                "message": f"实体值“{raw_value}”未能在实体索引中对齐到规范实体（对齐阶段 NOT_FOUND）",
            }
        )
        actions.append(
            {
                "action": "CHECK_ENTITY_VALUE",
                "label": f"确认实体值“{raw_value}”",
                "description": "该实体值未匹配到规范编码，请核对名称后重新查询",
                "patched_dsl": None,
            }
        )

    # 3. 过严筛选条件归因：逐一剥离用户条件，用强制 RLS 的探测 SQL 验证
    conditions = dsl.filters.conditions if dsl.filters is not None else []
    for filter_index, condition in enumerate(conditions):
        patched = dsl.model_copy(deep=True)
        patched.filters.conditions.pop(filter_index)
        probe_rows = _probe_count(patched, user_id)
        if probe_rows is None or probe_rows <= 0:
            continue
        pool = pool_meta.get(condition.pool_id) or {}
        pool_name = str(pool.get("pool_name") or condition.pool_id)
        values = copy.deepcopy(list(condition.value))
        reasons.append(
            {
                "type": "OVER_STRICT_FILTER",
                "filter_index": filter_index,
                "pool_id": condition.pool_id,
                "pool_name": pool_name,
                "op": condition.op,
                "values": values,
                "probe_row_count": probe_rows,
                "message": (
                    f"移除筛选条件“{pool_name} {condition.op} {values}”后，"
                    f"在当前用户数据权限范围内可命中 {probe_rows} 行"
                ),
            }
        )
        actions.append(
            {
                "action": "REMOVE_FILTER",
                "label": f"移除筛选条件：{pool_name} {condition.op} {values}",
                "description": f"移除该条件后探测查询返回 {probe_rows} 行，可重新获得数据",
                "patched_dsl": patched.model_dump(mode="json"),
            }
        )

    if not reasons:
        reasons.append(
            {
                "type": "NO_DATA",
                "message": "主查询返回 0 行，未发现非交易日、未对齐实体或可剥离的过严筛选条件",
            }
        )

    return {"reasons": reasons, "suggested_actions": actions}
