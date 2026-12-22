"""确定性 CTE 物理 SQL 编译器。

核心职责：
- 从 metadata.db 动态读取数据对象、语义字段映射与 RLS 规则；
- 将涉及的每个数据对象包装为 ``cte_<obj_id>``，并在 CTE 内部强制注入 RLS 谓词；
- 计算公共水位线（LATEST 取所有含时间轴对象 latest_biz_date 的最小值）并下推时间条件；
- 自动完成枚举翻译、安全转义、GROUP BY 推导、WHERE/HAVING 分离、防爆 LIMIT；
- 生成确定性的白盒口径胶囊（caliber_card）。
"""

from __future__ import annotations

import calendar
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import sqlglot

from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.models.dsl import FilterCondition, FilterGroup, QueryDSL, TimeRange
from app.security.auth import AuthError, AuthUser, resolve_auth_user
from app.services import business_rule_engine as rule_engine
from app.services import dictionary_service
from app.services.sql_router import (
    CrossDatasourceJoinError,
    RoutePlan,
    _check_snapshot_smart_eligible,
    resolve_route_datasource,
)

_MAX_LIMIT = 1000
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORMULA_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_AGG_TEMPLATES: dict[str, str] = {
    "NONE": "{col}",
    "SUM": "SUM({col})",
    "AVG": "AVG({col})",
    "COUNT": "COUNT({col})",
    "COUNT_DISTINCT": "COUNT(DISTINCT {col})",
    "MAX": "MAX({col})",
    "MIN": "MIN({col})",
}


class CompileError(ValueError):
    """SQL 编译失败（未知语义字段、缺失 RLS 策略、非法用户等）。"""


@dataclass
class CompileResult:
    """编译产物：可直接执行的 SQL 与白盒口径胶囊。"""

    sql: str
    caliber_card: dict[str, Any] = field(default_factory=dict)
    dialect: str = "postgres"
    datasource_id: str = "ds_default_pg"
    masking_specs: list[dict[str, Any]] = field(default_factory=list)
    columns_meta: list[dict[str, Any]] = field(default_factory=list)

    @property
    def compiled_sql(self) -> str:
        """兼容别名：最终可执行 SQL。"""
        return self.sql


def transpile_sql(sql: str, target_dialect: str) -> str:
    """将标准 PostgreSQL SQL 通过 sqlglot 转译为目标方言；PG 方言保持原样。"""
    raw = str(target_dialect or "postgres").strip().lower()
    if raw in ("postgres", "postgresql", "pg"):
        return _cast_round_arguments_to_decimal(sql)
    if raw in ("mysql", "mariadb"):
        write_dialect = "mysql"
    elif raw in ("clickhouse", "ch"):
        write_dialect = "clickhouse"
    else:
        raise CompileError(f"不支持的目标方言：{target_dialect!r}")
    try:
        statements = sqlglot.transpile(sql, read="postgres", write=write_dialect)
    except Exception as exc:  # noqa: BLE001 - sqlglot 解析失败统一转换为编译错误
        raise CompileError(f"SQL 方言转译失败（{write_dialect}）：{exc}") from exc
    if not statements or not statements[0].strip():
        raise CompileError(f"SQL 方言转译结果为空（{write_dialect}）")
    return statements[0]


# ---------------------------------------------------------------------------
# 基础安全工具
# ---------------------------------------------------------------------------


def _quote_ident(identifier: str) -> str:
    """安全引用 SQL 标识符（列名/别名），拒绝控制字符。"""
    if not isinstance(identifier, str) or not identifier or "\x00" in identifier:
        raise CompileError(f"非法 SQL 标识符：{identifier!r}")
    return '"' + identifier.replace('"', '""') + '"'


def _sql_literal(value: Any) -> str:
    """将 Python 值安全转换为 SQL 字面量，彻底转义单引号防注入。"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        if "\x00" in value:
            raise CompileError("SQL 过滤值包含非法空字符")
        return "'" + value.replace("'", "''") + "'"
    raise CompileError(f"不支持的过滤值类型：{type(value).__name__}")


def _cte_name(obj_id: str) -> str:
    if not _IDENT_RE.match(obj_id):
        raise CompileError(f"数据对象 ID 含非法字符：{obj_id!r}")
    return f"cte_{obj_id}"


def _agg_cte_name(obj_id: str) -> str:
    if not _IDENT_RE.match(obj_id):
        raise CompileError(f"数据对象 ID 含非法字符：{obj_id!r}")
    return f"agg_cte_{obj_id}"


def _pool_kind(pool: dict[str, Any] | None) -> str:
    return str((pool or {}).get("pool_kind") or "BASE").upper()


def _formula_placeholder_deps(pool: dict[str, Any]) -> list[str]:
    deps = pool.get("formula_deps")
    parsed: list[str] = []
    if isinstance(deps, str):
        try:
            deps = json.loads(deps)
        except (TypeError, json.JSONDecodeError):
            deps = [item.strip() for item in deps.split(",") if item.strip()]
    if isinstance(deps, (list, tuple, set)):
        for item in deps:
            text = str(item).strip()
            if text and text not in parsed:
                parsed.append(text)
    if parsed:
        return parsed
    expr = str(pool.get("formula_expr") or "")
    return list(dict.fromkeys(_FORMULA_PLACEHOLDER_RE.findall(expr)))


def _expand_required_pools(
    dsl: QueryDSL,
    route_plan: RoutePlan,
    pools: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """展开语义字段与衍生公式依赖，返回 (全量涉及语义字段, 基础物理语义字段)。"""
    seed_pools = route_plan.required_pools or dsl.collect_pool_ids()
    ordered: list[str] = []
    base_pools: list[str] = []
    completed: set[str] = set()
    path: set[str] = set()

    def add(list_ref: list[str], pool_id: str) -> None:
        if pool_id not in list_ref:
            list_ref.append(pool_id)

    def visit(pool_id: str) -> None:
        if pool_id in completed:
            return
        if pool_id in path:
            raise CompileError(f"衍生公式存在循环依赖：{pool_id}")
        pool = pools.get(pool_id)
        if pool is None:
            raise CompileError(f"语义字段未定义：{pool_id}")
        if pool.get("status") != "ACTIVE":
            raise CompileError(f"语义字段未启用：{pool_id}")
        add(ordered, pool_id)
        path.add(pool_id)
        if _pool_kind(pool) == "FORMULA":
            deps = _formula_placeholder_deps(pool)
            if not deps:
                raise CompileError(f"衍生公式池 {pool_id} 缺少 formula_deps/formula_expr 依赖")
            for dep in deps:
                if dep not in pools:
                    raise CompileError(f"衍生公式池 {pool_id} 依赖的语义字段未定义：{dep}")
                visit(dep)
        else:
            add(base_pools, pool_id)
        path.remove(pool_id)
        completed.add(pool_id)

    for pool_id in seed_pools:
        visit(pool_id)
    return ordered, base_pools


def _collect_formula_base_pools(
    pool_id: str,
    formula_pools: dict[str, dict[str, Any]],
    pools: dict[str, dict[str, Any]],
    seen: set[str] | None = None,
) -> list[str]:
    """递归收集公式池最终依赖的基础语义字段 ID。"""
    seen = set(seen or set())
    if pool_id in seen:
        raise CompileError(f"衍生公式存在循环依赖：{pool_id}")
    pool = formula_pools.get(pool_id)
    if pool is None:
        return [pool_id]
    seen.add(pool_id)
    result: list[str] = []
    for dep in _formula_placeholder_deps(pool):
        if dep in formula_pools:
            sub = _collect_formula_base_pools(dep, formula_pools, pools, seen)
        else:
            sub = [dep]
        for item in sub:
            if item not in result:
                result.append(item)
    return result


def _max_trading_day_in_range(start_date: str, end_date: str) -> str | None:
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(
            "SELECT MAX(cal_date) AS dt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date BETWEEN %s AND %s",
            (date.fromisoformat(start_date), date.fromisoformat(end_date)),
        ).fetchone()
    except Exception:  # noqa: BLE001 - 日历不可用时由调用方回退到区间结束日
        return None
    finally:
        conn.close()
    if row is None or row["dt"] is None:
        return None
    return _iso_date(row["dt"])


def _apply_agg(column_expr: str, agg: str) -> str:
    template = _AGG_TEMPLATES.get(agg)
    if template is None:
        raise CompileError(f"不支持的聚合函数：{agg}")
    return template.format(col=column_expr)


def _combine_preagg_agg(inner_agg: str, outer_agg: str) -> str:
    """把外层聚合正确合并到预聚合 CTE 已计算好的局部聚合列上。

    N:M 防膨胀预聚合 CTE 内已按 Group Key 计算局部聚合值（如 COUNT(flow_id)），
    外层再次 GROUP BY 时必须合并该局部聚合结果：
    - COUNT(col) 预聚合为局部计数，外层 COUNT/SUM 应改为 SUM(局部计数)；
    - SUM(col) 保持 SUM；MAX/MIN 保持对应极值聚合。
    """
    inner = str(inner_agg or "NONE").upper()
    outer = str(outer_agg or "NONE").upper()
    if inner == "COUNT" and outer in ("COUNT", "SUM"):
        return "SUM"
    if inner == "SUM" and outer in ("SUM", "COUNT"):
        return "SUM"
    if inner in ("MAX", "MIN") and outer == inner:
        return outer
    return outer


def _apply_outer_pool_agg(
    pool_id: str,
    column_expr: str,
    agg: str,
    pool_source: dict[str, tuple[str, str]],
    preagg_objects: list[str],
    preagg_specs: dict[str, dict[str, Any]],
) -> str:
    effective = str(agg or "NONE").upper()
    source = pool_source.get(pool_id)
    if source is not None and source[0] in preagg_objects:
        spec = preagg_specs.get(source[0]) or {}
        inner_agg = (spec.get("agg_fields") or {}).get(source[1])
        if inner_agg:
            effective = _combine_preagg_agg(inner_agg, effective)
    return _apply_agg(column_expr, effective)


def _parse_json_field(raw: Any, field_name: str) -> Any:
    if raw is None or raw == "":
        return None
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise CompileError(f"{field_name} 不是合法 JSON：{raw!r}") from exc


# ---------------------------------------------------------------------------
# 元数据加载与映射解析
# ---------------------------------------------------------------------------


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _load_metadata() -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        objects: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT * FROM meta_data_object").fetchall():
            obj = dict(row)
            obj["latest_biz_date"] = _iso_date(obj.get("latest_biz_date"))
            objects[obj["obj_id"]] = obj
        pools = {
            row["pool_id"]: dict(row)
            for row in conn.execute("SELECT * FROM meta_field_pool").fetchall()
        }
        mapping_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_pool_mapping ORDER BY is_primary DESC, mapping_id"
            ).fetchall()
        ]
        rls_rules = {
            row["policy_key"]: dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_rls_rule WHERE is_active = TRUE "
                "AND COALESCE(status, 'ACTIVE') = 'ACTIVE'"
            ).fetchall()
        }
        domains = {
            row["domain_id"]: dict(row)
            for row in conn.execute("SELECT * FROM meta_domain").fetchall()
        }
        try:
            datasources = {
                row["ds_id"]: dict(row)
                for row in conn.execute("SELECT * FROM meta_datasource").fetchall()
            }
        except Exception:  # noqa: BLE001 - 向后兼容尚未执行 phase2b 迁移的元数据库
            datasources = {}
        try:
            business_rules = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM meta_business_rule ORDER BY rule_type, rule_id"
                ).fetchall()
            ]
        except Exception:  # noqa: BLE001 - 兼容尚未执行 phase10a 迁移的元数据库
            business_rules = []
    finally:
        conn.close()

    mappings_by_pool: dict[str, list[dict]] = {}
    mapping_lookup: dict[tuple[str, str], str] = {}
    for mapping in mapping_rows:
        mappings_by_pool.setdefault(mapping["pool_id"], []).append(mapping)
        # 同池同对象若存在多条（异常数据），优先 is_primary=1
        mapping_lookup.setdefault((mapping["pool_id"], mapping["obj_id"]), mapping["field_name"])
    return {
        "objects": objects,
        "pools": pools,
        "mappings_by_pool": mappings_by_pool,
        "mapping_lookup": mapping_lookup,
        "rls_rules": rls_rules,
        "domains": domains,
        "datasources": datasources,
        "business_rules": business_rules,
    }


def _resolve_pool_field(
    pool_id: str,
    route_plan: RoutePlan,
    mappings_by_pool: dict[str, list[dict]],
) -> tuple[str, str]:
    """为语义字段确定在当前路由计划中使用的物理对象与列名。"""
    route_objects = set(route_plan.objects)
    # 路由器故障转移后给出显式生效映射，优先采用以保证主/备切换一致
    effective = (getattr(route_plan, "effective_mappings", None) or {}).get(pool_id)
    if isinstance(effective, dict):
        eff_obj = str(effective.get("obj_id") or "")
        eff_field = str(effective.get("field_name") or "")
        if eff_obj in route_objects and eff_field:
            return eff_obj, eff_field
    mappings = [
        m for m in mappings_by_pool.get(pool_id, []) if m["obj_id"] in route_objects
    ]
    if not mappings:
        raise CompileError(f"语义字段 {pool_id} 在当前路由对象中没有可用映射")

    if len(route_plan.objects) == 1:
        target_obj = route_plan.objects[0]
        for mapping in mappings:
            if mapping["obj_id"] == target_obj:
                return target_obj, mapping["field_name"]
        raise CompileError(f"单表路由对象 {target_obj} 未覆盖语义字段 {pool_id}")

    primary = [m for m in mappings if bool(m.get("is_primary"))]
    if len(primary) == 1:
        return primary[0]["obj_id"], primary[0]["field_name"]
    if len(primary) > 1:
        raise CompileError(f"语义字段 {pool_id} 在路由对象中存在多条主映射")
    # 主映射对象未纳入本次路由时，允许由路由覆盖集合内的次级映射承载
    ordered = sorted(mappings, key=lambda m: int(m.get("mapping_id") or 0))
    if ordered:
        return ordered[0]["obj_id"], ordered[0]["field_name"]
    raise CompileError(f"语义字段 {pool_id} 在路由对象中缺少可用映射")


# ---------------------------------------------------------------------------
# 时间条件解析与公共水位线
# ---------------------------------------------------------------------------


def _latest_trading_day_on_or_before(anchor_date: str) -> str:
    """借助 dim_trade_calendar 查找 <= anchor_date 的最近交易日。"""
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(
            "SELECT MAX(cal_date) AS dt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date <= %s",
            (date.fromisoformat(anchor_date),),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row["dt"] is None:
        raise CompileError(f"交易日历中找不到不晚于 {anchor_date} 的交易日")
    return _iso_date(row["dt"]) or ""


def _recent_trading_days(end_date: str, count: int) -> tuple[str, str]:
    """取包含 end_date 在内的最近 count 个交易日，返回 (start, end)。"""
    conn = get_warehouse_ro_conn()
    try:
        rows = conn.execute(
            "SELECT cal_date FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date <= %s "
            "ORDER BY cal_date DESC LIMIT %s",
            (date.fromisoformat(end_date), count),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        raise CompileError(f"交易日历中找不到 {end_date} 之前的交易日")
    start_date = min(_iso_date(row["cal_date"]) or "" for row in rows)
    return start_date, end_date


def _recent_calendar_days(end_date: str, count: int) -> tuple[str, str]:
    """取包含 end_date 在内的最近 count 个自然日，返回 (start, end)。"""
    conn = get_warehouse_ro_conn()
    try:
        rows = conn.execute(
            "SELECT cal_date FROM dim_trade_calendar "
            "WHERE cal_date <= %s ORDER BY cal_date DESC LIMIT %s",
            (date.fromisoformat(end_date), count),
        ).fetchall()
    finally:
        conn.close()
    if rows:
        start_date = min(_iso_date(row["cal_date"]) or "" for row in rows)
        return start_date, end_date
    # 日历表极端缺失时退化为日期运算
    start = date.fromisoformat(end_date) - timedelta(days=count - 1)
    return start.isoformat(), end_date


def _shift_months(anchor: date, months_back: int) -> date:
    """向前回溯 N 个月，自动处理月末截断。"""
    total_months = anchor.year * 12 + (anchor.month - 1) - months_back
    year, month_zero = divmod(total_months, 12)
    month = month_zero + 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _reference_anchor(common_latest: str | None) -> str:
    """计算相对/年初至今时间范围的基准交易日。

    以「当前日期」为上限，同时不晚于本次查询涉及的含时间轴对象的公共就绪日，
    再通过交易日历回退到最近一个交易日，避免静态演示数据因系统日期推移而查空。
    """
    today_str = date.today().isoformat()
    upper = min(today_str, common_latest) if common_latest else today_str
    return _latest_trading_day_on_or_before(upper)


def _build_time_context(
    dsl: QueryDSL,
    route_plan: RoutePlan,
    objects: dict[str, dict],
    pools: dict[str, dict],
    mapping_lookup: dict[tuple[str, str], str],
) -> dict[str, Any]:
    """计算每个 CTE 的时间过滤谓词、落地日期与口径说明。"""
    predicates_by_obj: dict[str, list[str]] = {oid: [] for oid in route_plan.objects}
    notes: list[str] = []
    time_card: dict[str, Any] | None = None
    effective_date: str | None = None

    time_axis_pools = {
        pid
        for pid, pool in pools.items()
        if bool(pool.get("is_time_axis")) and pool.get("status") == "ACTIVE"
    }

    # 每个路由对象自身的时间轴物理列（用于识别大表/含时间轴对象）
    obj_time_fields: dict[str, str] = {}
    for obj_id in route_plan.objects:
        preferred = (
            [dsl.time_range.time_pool_id]
            if dsl.time_range is not None and dsl.time_range.time_pool_id
            else []
        )
        for pid in preferred + sorted(time_axis_pools):
            field_name = mapping_lookup.get((pid, obj_id))
            if field_name:
                obj_time_fields[obj_id] = field_name
                break

    # 含时间轴且具备水位线的对象
    watermark_objs = [
        oid
        for oid in route_plan.objects
        if oid in obj_time_fields and objects[oid].get("latest_biz_date")
    ]
    common_latest: str | None = None
    if watermark_objs:
        common_latest = min(str(objects[oid]["latest_biz_date"]) for oid in watermark_objs)

    # ---------- 未提供 time_range：大表自动兜底最新交易日 ----------
    if dsl.time_range is None:
        explicit_time_filter = any(
            cond.pool_id in time_axis_pools for cond in (dsl.filters.conditions if dsl.filters else [])
        )
        if not explicit_time_filter and watermark_objs and common_latest:
            for oid in watermark_objs:
                field_name = obj_time_fields[oid]
                predicates_by_obj[oid].append(
                    f"{_quote_ident(field_name)} = {_sql_literal(common_latest)}"
                )
            effective_date = common_latest
            time_card = {
                "type": "FALLBACK_LATEST",
                "pool_id": None,
                "start": common_latest,
                "end": common_latest,
            }
            notes.append(
                f"查询未显式指定时间条件，已自动兜底最新公共交易日 {common_latest} 防查空/防爆"
            )
        return {
            "predicates_by_obj": predicates_by_obj,
            "effective_date": effective_date,
            "time_card": time_card,
            "notes": notes,
            "time_field_by_obj": dict(obj_time_fields),
        }

    time_range = dsl.time_range
    time_pool_id = time_range.time_pool_id
    pool = pools.get(time_pool_id)
    if pool is None:
        raise CompileError(f"时间语义字段未定义：{time_pool_id}")
    if pool.get("status") != "ACTIVE":
        raise CompileError(f"时间语义字段未启用：{time_pool_id}")

    field_by_obj = {
        oid: mapping_lookup[(time_pool_id, oid)]
        for oid in route_plan.objects
        if (time_pool_id, oid) in mapping_lookup
    }
    if not field_by_obj:
        raise CompileError(f"时间语义字段 {time_pool_id} 在当前路由对象中没有映射")

    range_type = time_range.type
    if range_type == "LATEST":
        if common_latest is None:
            raise CompileError("LATEST 时间范围无法确定公共就绪交易日")
        effective_date = common_latest
        for oid, field_name in field_by_obj.items():
            predicates_by_obj[oid].append(
                f"{_quote_ident(field_name)} = {_sql_literal(common_latest)}"
            )
        time_card = {
            "type": "LATEST",
            "pool_id": time_pool_id,
            "start": common_latest,
            "end": common_latest,
            "common_watermark": True,
        }
        if len(watermark_objs) > 1:
            notes.append(
                "跨时间轴对象公共水位线对齐："
                + "、".join(f"{oid}={objects[oid]['latest_biz_date']}" for oid in watermark_objs)
                + f"，取最小值 {common_latest}"
            )
    elif range_type == "RELATIVE":
        anchor = _reference_anchor(common_latest)
        unit = time_range.relative_unit
        value = int(time_range.relative_value or 0)
        if value <= 0:
            raise CompileError("RELATIVE 的 relative_value 必须为正整数")
        if unit == "TRADING_DAY":
            start, end = _recent_trading_days(anchor, value)
        elif unit == "DAY":
            start, end = _recent_calendar_days(anchor, value)
        elif unit == "MONTH":
            start_date = _shift_months(date.fromisoformat(anchor), value)
            start, end = start_date.isoformat(), anchor
        else:
            raise CompileError(f"不支持的相对时间单位：{unit}")
        effective_date = f"{start} ~ {end}"
        for oid, field_name in field_by_obj.items():
            predicates_by_obj[oid].append(
                f"{_quote_ident(field_name)} BETWEEN {_sql_literal(start)} AND {_sql_literal(end)}"
            )
        time_card = {
            "type": "RELATIVE",
            "pool_id": time_pool_id,
            "relative_unit": unit,
            "relative_value": value,
            "anchor": anchor,
            "start": start,
            "end": end,
        }
    elif range_type == "YTD":
        anchor = _reference_anchor(common_latest)
        start = f"{anchor[:4]}-01-01"
        end = anchor
        effective_date = f"{start} ~ {end}"
        for oid, field_name in field_by_obj.items():
            predicates_by_obj[oid].append(
                f"{_quote_ident(field_name)} BETWEEN {_sql_literal(start)} AND {_sql_literal(end)}"
            )
        time_card = {
            "type": "YTD",
            "pool_id": time_pool_id,
            "anchor": anchor,
            "start": start,
            "end": end,
        }
    elif range_type == "ABSOLUTE":
        if not time_range.start_date or not time_range.end_date:
            raise CompileError("ABSOLUTE 时间范围缺少 start_date/end_date")
        start, end = time_range.start_date, time_range.end_date
        effective_date = f"{start} ~ {end}"
        for oid, field_name in field_by_obj.items():
            predicates_by_obj[oid].append(
                f"{_quote_ident(field_name)} BETWEEN {_sql_literal(start)} AND {_sql_literal(end)}"
            )
        time_card = {
            "type": "ABSOLUTE",
            "pool_id": time_pool_id,
            "start": start,
            "end": end,
        }
    else:
        raise CompileError(f"不支持的时间范围类型：{range_type}")

    return {
        "predicates_by_obj": predicates_by_obj,
        "effective_date": effective_date,
        "time_card": time_card,
        "notes": notes,
        "time_field_by_obj": dict(obj_time_fields),
    }


# ---------------------------------------------------------------------------
# RLS 与过滤条件编译
# ---------------------------------------------------------------------------


def _render_literal_list(values: list[Any] | None) -> str:
    if not values:
        return "NULL"
    return ", ".join(_sql_literal(item) for item in values)


_ALLOWED_PLACEHOLDER_RE = re.compile(r":(?:allowed_values|allowed_ids|allowed_desk_ids)\b")


def _parse_rule_text_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return [text]
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [text]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


def _normalize_attr_values(raw: Any, value_type: str | None) -> list[Any]:
    """将 JWT attributes 中的权限属性规范为标量列表（NUMBER 类型安全转换）。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("[") and text.endswith("]"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                items = [text]
            else:
                items = parsed if isinstance(parsed, list) else [text]
        else:
            items = [text]
    else:
        items = [raw]

    vt = str(value_type or "STRING").strip().upper()
    normalized: list[Any] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, str) and not item.strip():
            continue
        if isinstance(item, (dict, list)):
            continue
        if vt == "NUMBER":
            if isinstance(item, bool):
                continue
            if isinstance(item, (int, float)):
                normalized.append(item)
                continue
            text = str(item).strip()
            try:
                normalized.append(int(text))
            except ValueError:
                try:
                    normalized.append(float(text))
                except ValueError:
                    continue
        else:
            normalized.append(str(item).strip())
    return normalized


def _rule_bypasses(rule: dict[str, Any], user: AuthUser) -> bool:
    roles = {str(role).strip().upper() for role in user.roles if str(role).strip()}
    bypass = {
        role.upper() for role in _parse_rule_text_list(rule.get("allow_bypass_roles"))
    }
    return bool(roles & bypass)


def _evaluate_rls_rule(rule: dict[str, Any], user: AuthUser) -> str | None:
    """按 meta_rls_rule 与 JWT attributes 动态渲染 RLS 表达式。

    - 角色命中 allow_bypass_roles：返回 None（放行）；
    - 属性键缺失或属性值为空：Fail-Closed 返回 ``1 = 0``；
    - 否则将 filter_expr 中的 :allowed_values 替换为安全转义字面量列表。
    """
    if _rule_bypasses(rule, user):
        return None
    attr_key = str(rule.get("user_attr_key") or "").strip()
    if not attr_key:
        return "1 = 0"
    allowed_values = _normalize_attr_values(
        user.attributes.get(attr_key), rule.get("value_type")
    )
    if not allowed_values:
        return "1 = 0"
    literal_list = _render_literal_list(allowed_values)
    filter_expr = str(rule.get("filter_expr") or "").strip()
    if not filter_expr:
        return "1 = 0"
    rendered = _ALLOWED_PLACEHOLDER_RE.sub(lambda _: literal_list, filter_expr)
    return rendered or "1 = 0"


def _render_rls_predicate(rule: dict[str, Any], user: AuthUser) -> str | None:
    """CTE WHERE 谓词：放行返回 None，否则返回包含括号的 RLS 或 Fail-Closed 表达式。"""
    expr = _evaluate_rls_rule(rule, user)
    if expr is None:
        return None
    if expr.strip() == "1 = 0":
        return "1 = 0"
    return f"({expr})"


def _build_rls_scope(
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    rls_rules: dict[str, dict[str, Any]],
    user: AuthUser,
) -> str:
    scopes: list[str] = []
    for obj_id in route_plan.objects:
        policy_key = (objects.get(obj_id) or {}).get("rls_policy_key")
        if not policy_key:
            continue
        rule = rls_rules.get(policy_key)
        if rule is None:
            continue
        expr = _evaluate_rls_rule(rule, user)
        if expr is None:
            continue
        if expr and expr not in scopes:
            scopes.append(expr)
    return " AND ".join(scopes) if scopes else "ALL"


def _translate_enum_values(pool: dict[str, Any], values: list[Any]) -> list[Any]:
    """按语义字段 enum_values(JSONB) 将业务名翻译为物理码；未命中则原样保留。"""
    enum_raw = pool.get("enum_values")
    if not enum_raw:
        return list(values)
    if isinstance(enum_raw, str):
        mapping = _parse_json_field(enum_raw, f"{pool['pool_id']}.enum_values")
    else:
        mapping = enum_raw
    if not isinstance(mapping, dict):
        raise CompileError(f"语义字段 {pool['pool_id']} 的枚举配置必须为 JSON 对象")
    translated: list[Any] = []
    for value in values:
        if isinstance(value, str) and value in mapping:
            translated.append(mapping[value])
        else:
            translated.append(value)
    return translated


def _build_columns_meta(
    dsl: QueryDSL, pools: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """构造结果列元数据（别名 -> pool_id / dict_id），供反向中文回译使用。"""
    columns_meta: list[dict[str, Any]] = []
    for item in dsl.select:
        pool = pools.get(item.pool_id) or {}
        dict_id = str(pool.get("dict_id") or "").strip() or None
        columns_meta.append(
            {
                "column": _select_alias(item, pools),
                "pool_id": item.pool_id,
                "pool_name": str(pool.get("pool_name") or item.pool_id),
                "dict_id": dict_id,
                "data_type": str(pool.get("data_type") or "").strip().upper() or None,
                "unit": pool.get("unit"),
                "additivity": str(pool.get("additivity") or "").strip().upper() or None,
                "pool_kind": str(pool.get("pool_kind") or "BASE").strip().upper(),
                "is_time_axis": bool(pool.get("is_time_axis", False)),
            }
        )
    return columns_meta


def _resolve_filter_object_id(
    pool_id: str,
    route_plan: RoutePlan | None,
    pool_source: dict[str, tuple[str, str]] | None,
) -> str:
    """解析过滤语义字段在当前路由计划中的物理目标对象 ID。"""
    if route_plan is not None:
        effective = (getattr(route_plan, "effective_mappings", None) or {}).get(pool_id)
        if isinstance(effective, dict) and effective.get("obj_id"):
            return str(effective["obj_id"])
    if pool_source:
        source = pool_source.get(pool_id)
        if source and source[0]:
            return str(source[0])
    return ""


def _translate_dict_filter_value(
    dict_id: str,
    value: Any,
    datasource_id: str | None,
    object_id: str | None,
) -> Any:
    """标准字典逻辑码 -> 目标数据源/对象物理值；未命中或异常时安全原样保留。"""
    if not isinstance(value, str) or not value.strip():
        return value
    text = value.strip()
    try:
        return dictionary_service.to_physical_value(
            dict_id,
            text,
            datasource_id=datasource_id or None,
            object_id=object_id or None,
        )
    except dictionary_service.DictionaryNotFoundError:
        # 兼容标准中文展示名/同义词输入（如“买入” -> 物理值）
        try:
            preview = dictionary_service.preview_translation(
                dict_id,
                text,
                datasource_id=datasource_id or None,
                object_id=object_id or None,
            )
            if (
                isinstance(preview, dict)
                and preview.get("matched")
                and preview.get("direction") == "LOGICAL_TO_PHYSICAL"
            ):
                return str(preview.get("physical_value") or value)
        except Exception:  # noqa: BLE001 - 反向兜底失败保持原值
            pass
        return value
    except Exception:  # noqa: BLE001 - 字典服务异常不阻断编译主链路
        return value


def _translate_condition_values(
    pool: dict[str, Any],
    values: list[Any],
    op: str,
    route_plan: RoutePlan | None,
    pool_source: dict[str, tuple[str, str]] | None,
) -> list[Any]:
    """过滤值翻译：绑定了 dict_id 的语义字段按目标数据源/对象落译物理值。"""
    dict_id = str(pool.get("dict_id") or "").strip()
    normalized_op = str(op or "EQ").strip().upper()
    if dict_id and normalized_op in {"EQ", "NEQ", "IN", "NOT_IN"}:
        datasource_id = (
            str(getattr(route_plan, "datasource_id", "") or "").strip() or None
            if route_plan is not None
            else None
        )
        object_id = _resolve_filter_object_id(
            str(pool.get("pool_id") or ""), route_plan, pool_source
        )
        return [
            _translate_dict_filter_value(dict_id, value, datasource_id, object_id)
            for value in values
        ]
    return _translate_enum_values(pool, values)


def _build_filter_predicate(expr: str, op: str, values: list[Any]) -> str:
    """根据算子生成参数化字面量（已安全转义）的谓词 SQL。"""
    if op == "IS_NULL":
        return f"{expr} IS NULL"
    if op == "BETWEEN":
        if len(values) != 2:
            raise CompileError("BETWEEN 条件需要 2 个值")
        return (
            f"{expr} BETWEEN {_sql_literal(values[0])} AND {_sql_literal(values[1])}"
        )
    if op in ("IN", "NOT_IN"):
        if not values:
            return "1 = 0" if op == "IN" else "1 = 1"
        literals = ", ".join(_sql_literal(value) for value in values)
        keyword = "IN" if op == "IN" else "NOT IN"
        return f"{expr} {keyword} ({literals})"
    if len(values) != 1:
        raise CompileError(f"{op} 条件需要恰好 1 个值")
    value = values[0]
    if op == "EQ":
        return f"{expr} = {_sql_literal(value)}"
    if op == "NEQ":
        return f"{expr} <> {_sql_literal(value)}"
    if op == "GT":
        return f"{expr} > {_sql_literal(value)}"
    if op == "GTE":
        return f"{expr} >= {_sql_literal(value)}"
    if op == "LT":
        return f"{expr} < {_sql_literal(value)}"
    if op == "LTE":
        return f"{expr} <= {_sql_literal(value)}"
    if op == "LIKE":
        return f"{expr} LIKE {_sql_literal(value)}"
    raise CompileError(f"不支持的比较算子：{op}")


def _apply_semi_additive_protection(
    dsl: QueryDSL,
    pools: dict[str, dict[str, Any]],
    pool_source: dict[str, tuple[str, str]],
    formula_pools: dict[str, dict[str, Any]],
    time_ctx: dict[str, Any],
) -> list[str]:
    """跨多日且输出不含时间轴时，对 SEMI_ADDITIVE_LAST 指标所属对象注入期末时点过滤。"""
    semi_notes: list[str] = []
    time_card = time_ctx.get("time_card") or {}
    range_type = str(time_card.get("type") or "")
    start = time_card.get("start")
    end = time_card.get("end")
    if (
        range_type not in {"RELATIVE", "YTD", "ABSOLUTE"}
        or not start
        or not end
        or str(start) >= str(end)
    ):
        return semi_notes
    # 输出包含任意时间轴字段时，保留逐日明细，不做期末时点收敛
    if any(
        bool((pools.get(item.pool_id) or {}).get("is_time_axis"))
        for item in dsl.select
    ):
        return semi_notes

    semi_by_obj: dict[str, list[str]] = {}

    def collect(pool_id: str, seen: set[str]) -> None:
        if pool_id in seen:
            return
        seen.add(pool_id)
        pool = pools.get(pool_id) or {}
        if _pool_kind(pool) == "FORMULA":
            formula = formula_pools.get(pool_id) or pool
            for dep in _formula_placeholder_deps(formula):
                collect(dep, seen)
            return
        if str(pool.get("additivity") or "").upper() != "SEMI_ADDITIVE_LAST":
            return
        source = pool_source.get(pool_id)
        if source is None:
            return
        obj_id = source[0]
        metric_name = str(pool.get("pool_name") or pool_id)
        names = semi_by_obj.setdefault(obj_id, [])
        if metric_name not in names:
            names.append(metric_name)

    for item in dsl.select:
        collect(item.pool_id, set())
    if not semi_by_obj:
        return semi_notes

    end_trading_day = _max_trading_day_in_range(str(start), str(end)) or str(end)
    time_fields = time_ctx.get("time_field_by_obj") or {}
    predicates_by_obj = time_ctx.setdefault("predicates_by_obj", {})
    for obj_id, names in semi_by_obj.items():
        date_field = time_fields.get(obj_id)
        if not date_field:
            continue
        predicate = f"{_quote_ident(date_field)} = {_sql_literal(end_trading_day)}"
        predicates = predicates_by_obj.setdefault(obj_id, [])
        if predicate not in predicates:
            predicates.append(predicate)
        note = (
            f"检测到半可加指标（{'、'.join(names)}，SEMI_ADDITIVE_LAST）跨多日聚合且输出不含时间轴列，"
            f"已在对象 {obj_id} 自动注入期末时点过滤：{date_field} = {end_trading_day}"
        )
        semi_notes.append(note)
        time_ctx.setdefault("notes", []).append(note)
    return semi_notes


def _build_preagg_specs(
    dsl: QueryDSL,
    pools: dict[str, dict[str, Any]],
    pool_source: dict[str, tuple[str, str]],
    formula_pools: dict[str, dict[str, Any]],
    preagg_objects: list[str],
    route_plan: RoutePlan,
) -> dict[str, dict[str, Any]]:
    """为每个事实对象计算中间聚合 CTE 的局部 Group Keys 与度量聚合方式。"""
    conditions = dsl.filters.conditions if dsl.filters is not None else []
    group_by_obj: dict[str, list[str]] = {oid: [] for oid in preagg_objects}
    planned_keys = getattr(route_plan, "fact_group_keys", {}) or {}

    def add_group(obj_id: str, field_name: str) -> None:
        if obj_id in group_by_obj and field_name not in group_by_obj[obj_id]:
            group_by_obj[obj_id].append(field_name)

    for obj_id in preagg_objects:
        for field_name in planned_keys.get(obj_id, []) or []:
            add_group(obj_id, str(field_name))

    # 关联键必须进入局部 Group Keys
    for step in route_plan.joins:
        for key in step.join_keys:
            if step.left_obj_id in group_by_obj:
                add_group(step.left_obj_id, str(key["left_field"]))
            if step.right_obj_id in group_by_obj:
                add_group(step.right_obj_id, str(key["right_field"]))

    # 被选维度 / 非聚合过滤列必须作为分组列保留在中间 CTE
    non_aggregate_pools: list[str] = []
    for item in dsl.select:
        if item.agg == "NONE":
            non_aggregate_pools.append(item.pool_id)
    for condition in conditions:
        if condition.agg == "NONE":
            non_aggregate_pools.append(condition.pool_id)
    for order_item in dsl.order_by:
        if order_item.agg == "NONE":
            non_aggregate_pools.append(order_item.pool_id)
    for pool_id in non_aggregate_pools:
        source = pool_source.get(pool_id)
        if source is not None and source[0] in group_by_obj:
            add_group(source[0], source[1])

    agg_fields_by_obj: dict[str, dict[str, str]] = {oid: {} for oid in preagg_objects}

    def add_agg(pool_id: str, agg: str) -> None:
        if agg == "NONE" or pool_id not in pool_source:
            return
        obj_id, field_name = pool_source[pool_id]
        if obj_id not in agg_fields_by_obj:
            return
        if field_name in group_by_obj[obj_id]:
            return
        agg_fields_by_obj[obj_id].setdefault(field_name, agg)

    for item in dsl.select:
        add_agg(item.pool_id, item.agg)
    for condition in conditions:
        add_agg(condition.pool_id, condition.agg)
    for order_item in dsl.order_by:
        add_agg(order_item.pool_id, order_item.agg)

    # 公式引用的基础度量（占位符通常包裹在 SUM 中）默认按 SUM 预聚合
    for formula_pool_id in formula_pools:
        base_deps = _collect_formula_base_pools(formula_pool_id, formula_pools, pools)
        for dep in base_deps:
            source = pool_source.get(dep)
            if source is None:
                continue
            obj_id, field_name = source
            if obj_id in agg_fields_by_obj and field_name not in group_by_obj[obj_id]:
                agg_fields_by_obj[obj_id].setdefault(field_name, "SUM")

    return {
        obj_id: {
            "group_fields": list(group_by_obj[obj_id]),
            "agg_fields": dict(agg_fields_by_obj[obj_id]),
        }
        for obj_id in preagg_objects
    }


def _expand_formula_expr(
    pool_id: str,
    formula_pools: dict[str, dict[str, Any]],
    pool_fields: dict[str, tuple[str, str]],
    stack: set[str] | None = None,
) -> str:
    """递归展开衍生公式池的 ${pool_id} 占位符。"""
    stack = set(stack or set())
    pool = formula_pools.get(pool_id)
    if pool is None:
        source = pool_fields.get(pool_id)
        if source is None:
            raise CompileError(f"衍生公式依赖的语义字段未路由：{pool_id}")
        return source[1]
    if pool_id in stack:
        raise CompileError(f"衍生公式存在循环依赖：{pool_id}")
    expr = str(pool.get("formula_expr") or "").strip()
    if not expr:
        raise CompileError(f"衍生公式池 {pool_id} 缺少 formula_expr")
    next_stack = stack | {pool_id}

    def replace(match: re.Match[str]) -> str:
        dep = match.group(1)
        return _expand_formula_expr(dep, formula_pools, pool_fields, next_stack)

    expanded = _FORMULA_PLACEHOLDER_RE.sub(replace, expr)
    leftover = _FORMULA_PLACEHOLDER_RE.search(expanded)
    if leftover:
        raise CompileError(f"衍生公式池 {pool_id} 存在未解析占位符：{leftover.group(0)}")
    return expanded


def _cast_round_arguments_to_decimal(expr: str) -> str:
    """为公式 ROUND(arg, n) 的被舍入表达式注入可移植数值类型转换。

    PostgreSQL 的 ROUND(double precision, integer) 不存在，而 PostgreSQL / MySQL /
    ClickHouse 均支持 DECIMAL(38, 8) 类型转换（sqlglot 会转译为目标方言对应类型），
    因此统一将 ROUND 第一参数 CAST 为 DECIMAL，保留 NULLIF 防除零语义不变。
    """
    text = str(expr or "")
    upper = text.upper()
    out: list[str] = []
    pos = 0
    while True:
        idx = upper.find("ROUND(", pos)
        if idx < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:idx])
        open_idx = idx + len("ROUND(")
        depth = 1
        cursor = open_idx
        while cursor < len(text) and depth > 0:
            if text[cursor] == "(":
                depth += 1
            elif text[cursor] == ")":
                depth -= 1
            cursor += 1
        if depth != 0:
            out.append(text[idx:])
            break
        inner = text[open_idx : cursor - 1]
        split_idx = -1
        inner_depth = 0
        for j, ch in enumerate(inner):
            if ch == "(":
                inner_depth += 1
            elif ch == ")":
                inner_depth -= 1
            elif ch == "," and inner_depth == 0:
                split_idx = j
        if split_idx > 0:
            first_arg = inner[:split_idx].strip()
            rest = inner[split_idx + 1 :].strip()
            if not first_arg.upper().startswith("CAST("):
                first_arg = f"CAST({first_arg} AS DECIMAL(38, 8))"
            out.append(f"ROUND({first_arg}, {rest})")
        else:
            out.append(text[idx:cursor])
        pos = cursor
    return "".join(out)



# ---------------------------------------------------------------------------
# Phase 3A：高阶分析 SQL 编译器（同比/环比、分组 TopN、滚动窗口）
# ---------------------------------------------------------------------------


def _calendar_scalar(sql: str, params: tuple[Any, ...]) -> Any:
    conn = get_warehouse_ro_conn()
    try:
        row = conn.execute(sql, params).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return list(row.values())[0] if isinstance(row, dict) else row[0]


def _trading_day_on_or_before_fallback(anchor: str) -> str:
    try:
        value = _calendar_scalar(
            "SELECT MAX(cal_date) AS dt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date <= %s",
            (date.fromisoformat(anchor),),
        )
    except Exception:  # noqa: BLE001 - 日历不可用时回退原日期
        value = None
    return _iso_date(value) or anchor


def _previous_trading_day(anchor: str) -> str:
    try:
        value = _calendar_scalar(
            "SELECT MAX(cal_date) AS dt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date < %s",
            (date.fromisoformat(anchor),),
        )
    except Exception:  # noqa: BLE001
        value = None
    if value is None:
        return (date.fromisoformat(anchor) - timedelta(days=1)).isoformat()
    return _iso_date(value) or anchor


def _previous_trading_days_before(anchor: str, count: int) -> list[str]:
    if count <= 0:
        return []
    conn = get_warehouse_ro_conn()
    try:
        rows = conn.execute(
            "SELECT cal_date FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date < %s "
            "ORDER BY cal_date DESC LIMIT %s",
            (date.fromisoformat(anchor), int(count)),
        ).fetchall()
    finally:
        conn.close()
    return sorted(_iso_date(row["cal_date"]) or "" for row in rows)


def _count_trading_days(start: str, end: str) -> int:
    try:
        value = _calendar_scalar(
            "SELECT COUNT(*) AS cnt FROM dim_trade_calendar "
            "WHERE is_trading_day = TRUE AND cal_date BETWEEN %s AND %s",
            (date.fromisoformat(start), date.fromisoformat(end)),
        )
    except Exception:  # noqa: BLE001
        value = None
    if value:
        return int(value)
    # 日历极端缺失时按工作日估算
    cursor = date.fromisoformat(start)
    end_date = date.fromisoformat(end)
    count = 0
    while cursor <= end_date:
        if cursor.weekday() < 5:
            count += 1
        cursor += timedelta(days=1)
    return max(count, 1)


def _shift_anchor_trading(anchor: str, months_back: int) -> str:
    shifted = _shift_months(date.fromisoformat(anchor), months_back).isoformat()
    return _trading_day_on_or_before_fallback(shifted)


def _comparison_prev_range(
    comparison_type: str, start: str, end: str
) -> tuple[str, str, str]:
    """基于 dim_trade_calendar 计算对比区间与基准日说明。"""
    ctype = str(comparison_type or "").upper()
    if ctype == "DOD":
        if start == end:
            prev = _previous_trading_day(start)
            return prev, prev, prev
        count = _count_trading_days(start, end)
        rows = _previous_trading_days_before(start, max(count, 1))
        if rows:
            prev_start, prev_end = min(rows), max(rows)
            return prev_start, prev_end, prev_end
        delta = max(count, 1)
        prev_start = (date.fromisoformat(start) - timedelta(days=delta)).isoformat()
        prev_end = (date.fromisoformat(end) - timedelta(days=delta)).isoformat()
        return prev_start, prev_end, prev_end
    if ctype in ("MOM", "YOY"):
        months_back = 1 if ctype == "MOM" else 12
        if start == end:
            prev = _shift_anchor_trading(start, months_back)
            return prev, prev, prev
        prev_start = _shift_anchor_trading(start, months_back)
        prev_end = _shift_anchor_trading(end, months_back)
        return prev_start, prev_end, prev_end
    raise CompileError(f"不支持的对比类型：{comparison_type}")


def _rls_predicates_by_obj(
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    rls_rules: dict[str, dict[str, Any]],
    auth_user: AuthUser,
) -> dict[str, str | None]:
    predicates: dict[str, str | None] = {}
    for obj_id in route_plan.objects:
        policy_key = (objects.get(obj_id) or {}).get("rls_policy_key")
        if not policy_key:
            predicates[obj_id] = None
            continue
        rule = rls_rules.get(policy_key)
        if rule is None:
            raise CompileError(
                f"数据对象 {obj_id} 引用的 RLS 策略不存在或未启用：{policy_key}"
            )
        predicates[obj_id] = _render_rls_predicate(rule, auth_user)
    return predicates


def _make_period_raw_ctes(
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    rls_predicates: dict[str, str | None],
    time_fields: dict[str, str],
    start: str,
    end: str,
    suffix: str,
) -> tuple[list[str], dict[str, str]]:
    cte_parts: list[str] = []
    raw_names: dict[str, str] = {}
    for obj_id in route_plan.objects:
        template = str((objects.get(obj_id) or {}).get("sql_template") or "").strip().rstrip(";")
        if not template:
            raise CompileError(f"数据对象 {obj_id} 缺少 sql_template")
        cte_name = f"{_cte_name(obj_id)}_{suffix}"
        raw_names[obj_id] = cte_name
        predicates: list[str] = []
        rls_predicate = rls_predicates.get(obj_id)
        if rls_predicate:
            predicates.append(rls_predicate)
        time_field = time_fields.get(obj_id)
        if time_field:
            predicates.append(
                f"{_quote_ident(time_field)} BETWEEN {_sql_literal(start)} AND {_sql_literal(end)}"
            )
        where_lines = ["1=1"] + [f"    AND {predicate}" for predicate in predicates]
        cte_parts.append(
            f"{cte_name} AS (\n"
            f"    SELECT * FROM (\n"
            f"        {template}\n"
            f"    ) AS _raw\n"
            f"    WHERE " + "\n".join(where_lines) + "\n"
            f")"
        )
    return cte_parts, raw_names


def _build_raw_pool_expr_map(
    base_required_pools: list[str],
    formula_pools: dict[str, dict[str, Any]],
    pool_source: dict[str, tuple[str, str]],
    raw_names: dict[str, str],
) -> dict[str, str]:
    pool_fields_q: dict[str, tuple[str, str]] = {}
    for pool_id in base_required_pools:
        obj_id, field_name = pool_source[pool_id]
        pool_fields_q[pool_id] = (
            obj_id,
            f"{raw_names[obj_id]}.{_quote_ident(field_name)}",
        )
    expr_map: dict[str, str] = {
        pool_id: expr for pool_id, (_obj_id, expr) in pool_fields_q.items()
    }
    for pool_id in formula_pools:
        expr_map[pool_id] = _expand_formula_expr(
            pool_id, formula_pools, pool_fields_q
        )
    return expr_map


def _render_filter_predicates(
    dsl: QueryDSL,
    pools: dict[str, dict[str, Any]],
    formula_pools: dict[str, dict[str, Any]],
    expr_map: dict[str, str],
    route_plan: RoutePlan | None = None,
    pool_source: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, str, list[dict[str, Any]], list[dict[str, Any]]]:
    where_conditions: list[str] = []
    having_conditions: list[str] = []
    applied_filters: list[dict[str, Any]] = []
    editable_filters: list[dict[str, Any]] = []
    logic = dsl.filters.logic if dsl.filters is not None else "AND"
    conditions = dsl.filters.conditions if dsl.filters is not None else []
    for filter_index, condition in enumerate(conditions):
        if condition.pool_id not in expr_map:
            raise CompileError(f"过滤条件引用了未路由语义字段：{condition.pool_id}")
        pool = pools.get(condition.pool_id) or {}
        original_values = list(condition.value)
        editable_filters.append(
            {
                "filter_index": filter_index,
                "pool_id": condition.pool_id,
                "pool_name": pool.get("pool_name", condition.pool_id),
                "op": condition.op,
                "agg": condition.agg,
                "value": original_values,
                "values": original_values,
            }
        )
        translated_values = _translate_condition_values(
            pool, original_values, condition.op, route_plan, pool_source
        )
        if condition.pool_id in formula_pools:
            expr = expr_map[condition.pool_id]
            predicate_sql = _build_filter_predicate(expr, condition.op, translated_values)
            target = "HAVING"
        else:
            col_expr = expr_map[condition.pool_id]
            expr = _apply_agg(col_expr, condition.agg)
            predicate_sql = _build_filter_predicate(expr, condition.op, translated_values)
            target = "HAVING" if condition.agg != "NONE" else "WHERE"
        if target == "HAVING":
            having_conditions.append(predicate_sql)
        else:
            where_conditions.append(predicate_sql)
        applied_filters.append(
            {
                "pool_id": condition.pool_id,
                "pool_name": pool.get("pool_name", condition.pool_id),
                "agg": condition.agg,
                "op": condition.op,
                "original_values": original_values,
                "translated_values": translated_values,
                "target": target,
            }
        )
    if logic == "OR" and where_conditions and having_conditions:
        raise CompileError("OR 逻辑同时包含明细过滤与聚合过滤，无法安全拆分 WHERE/HAVING")

    def _join(parts: list[str]) -> str:
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0]
        return "(" + f" {logic} ".join(parts) + ")"

    return (
        _join(where_conditions),
        _join(having_conditions),
        applied_filters,
        editable_filters,
    )


def _render_def_expr(
    definition: dict[str, Any],
    expr_map: dict[str, str],
    formula_pools: dict[str, dict[str, Any]],
) -> str:
    pool_id = definition["pool_id"]
    if pool_id not in expr_map:
        raise CompileError(f"语义字段未路由：{pool_id}")
    col_expr = expr_map[pool_id]
    if pool_id in formula_pools:
        return col_expr
    agg = definition.get("agg") or "NONE"
    if definition.get("kind") == "DIM":
        agg = "NONE"
    return _apply_agg(col_expr, agg)


def _render_period_cte(
    cte_name: str,
    route_plan: RoutePlan,
    raw_names: dict[str, str],
    dim_defs: list[dict[str, Any]],
    measure_defs: list[dict[str, Any]],
    expr_map: dict[str, str],
    formula_pools: dict[str, dict[str, Any]],
    where_sql: str,
    having_sql: str,
) -> str:
    select_parts: list[str] = []
    group_parts: list[str] = []
    for definition in dim_defs:
        expr = _render_def_expr(definition, expr_map, formula_pools)
        select_parts.append(f"{expr} AS {_quote_ident(definition['alias'])}")
        group_parts.append(expr)
    for definition in measure_defs:
        expr = _render_def_expr(definition, expr_map, formula_pools)
        select_parts.append(f"{expr} AS {_quote_ident(definition['alias'])}")
    if not select_parts:
        raise CompileError("高阶分析查询缺少可输出的字段")

    from_clause = raw_names[route_plan.objects[0]]
    join_clauses: list[str] = []
    joined_objects: set[str] = {route_plan.objects[0]}
    for step in route_plan.joins:
        if step.left_obj_id not in joined_objects:
            raise CompileError(f"连接顺序非法：左对象 {step.left_obj_id} 尚未加入查询")
        if step.right_obj_id in joined_objects:
            raise CompileError(f"连接计划重复加入对象：{step.right_obj_id}")
        on_parts = [
            f"{raw_names[step.left_obj_id]}.{_quote_ident(key['left_field'])} = "
            f"{raw_names[step.right_obj_id]}.{_quote_ident(key['right_field'])}"
            for key in step.join_keys
        ]
        join_clauses.append(
            f"INNER JOIN {raw_names[step.right_obj_id]} ON " + " AND ".join(on_parts)
        )
        joined_objects.add(step.right_obj_id)
    if joined_objects != set(route_plan.objects):
        raise CompileError("连接计划未覆盖全部路由对象")

    sql = (
        f"{cte_name} AS (\n"
        f"    SELECT\n        " + ",\n        ".join(select_parts) + "\n"
        f"    FROM {from_clause}"
    )
    for clause in join_clauses:
        sql += f"\n    {clause}"
    if where_sql:
        sql += f"\n    WHERE {where_sql}"
    if group_parts and measure_defs:
        sql += "\n    GROUP BY " + ", ".join(group_parts)
    if having_sql:
        sql += f"\n    HAVING {having_sql}"
    sql += "\n)"
    return sql


def _select_alias(item: Any, pools: dict[str, dict[str, Any]]) -> str:
    pool_meta = pools.get(item.pool_id) or {}
    return item.alias or str(pool_meta.get("pool_name") or item.pool_id)


def _output_order_expr(
    order_item: Any,
    select_alias_by_pool: dict[str, str],
    dim_alias_by_pool: dict[str, str],
    internal_aliases: set[str],
    window_order_pool: str | None,
) -> str:
    pool_id = order_item.pool_id
    if pool_id in select_alias_by_pool:
        return _quote_ident(select_alias_by_pool[pool_id])
    if pool_id in dim_alias_by_pool:
        return _quote_ident(dim_alias_by_pool[pool_id])
    if window_order_pool and pool_id == window_order_pool and "_rank_metric" in internal_aliases:
        return _quote_ident("_rank_metric")
    raise CompileError(f"ORDER BY 引用了未输出语义字段：{pool_id}")


_CARDINALITY_HUMAN_LABELS: dict[str, str] = {
    "1:1": "一对一",
    "1:N": "一对多",
    "N:1": "多对一",
    "N:M": "多对多",
}
_JOIN_TYPE_HUMAN_LABELS: dict[str, str] = {
    "LEFT": "左连接",
    "INNER": "内连接",
}


def _build_join_explanations(
    route_plan: RoutePlan, objects: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """按命中关系边自动拼装业务端《人话版取数说明书》关联解释。"""
    explanations: list[dict[str, Any]] = []
    for step in route_plan.joins or []:
        left_meta = objects.get(step.left_obj_id) or {}
        right_meta = objects.get(step.right_obj_id) or {}
        source_name = str(left_meta.get("obj_name") or step.left_obj_id)
        target_name = str(right_meta.get("obj_name") or step.right_obj_id)
        cardinality = str(step.cardinality or "").strip().upper()
        cardinality_label = _CARDINALITY_HUMAN_LABELS.get(cardinality, cardinality)
        join_type = str(getattr(step, "join_type", "INNER") or "INNER").strip().upper()
        if join_type.startswith("LEFT"):
            join_type = "LEFT"
        elif join_type.startswith("INNER") or not join_type:
            join_type = "INNER"
        join_type_label = _JOIN_TYPE_HUMAN_LABELS.get(join_type, join_type)
        relation_label = str(
            getattr(step, "relation_label", "") or ""
        ).strip() or "关联关系"
        time_align_mode = str(
            getattr(step, "time_align_mode", "NONE") or "NONE"
        ).strip().upper()
        anti_fanout_enabled = cardinality == "N:M"
        join_keys = [
            f"{key['left_field']} = {key['right_field']}"
            for key in (step.join_keys or [])
        ]
        key_field_labels: list[str] = []
        for key in step.join_keys or []:
            left_field = str(key.get("left_field") or "")
            right_field = str(key.get("right_field") or "")
            label = (
                left_field
                if left_field == right_field
                else f"{left_field}（{right_field}）"
            )
            if label and label not in key_field_labels:
                key_field_labels.append(label)
        fields_text = "、".join(key_field_labels) if key_field_labels else "关联键"
        human_text = (
            f"【{source_name}】与【{target_name}】通过 {fields_text} 关联"
            f"（{cardinality_label} · {join_type_label}，关系：{relation_label}）"
        )
        tail_parts: list[str] = []
        if anti_fanout_enabled:
            tail_parts.append("明细先聚合防重复计算")
        if time_align_mode == "COMMON_WATERMARK":
            tail_parts.append("公共交易日水位线对齐")
        if tail_parts:
            human_text += "；已自动启用" + "与".join(tail_parts) + "。"
        else:
            human_text += "。"
        explanations.append(
            {
                "source_name": source_name,
                "target_name": target_name,
                "cardinality": cardinality,
                "join_type": f"{join_type} JOIN",
                "relation_label": relation_label,
                "join_keys": join_keys,
                "anti_fanout_enabled": anti_fanout_enabled,
                "time_align_mode": time_align_mode,
                "human_text": human_text,
            }
        )
    return explanations


def _build_advanced_caliber_card(
    *,
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    domains: dict[str, dict[str, Any]],
    required_pools: list[str],
    pools: dict[str, dict[str, Any]],
    datasource_id: str,
    target_dialect: str,
    datasource_name: str | None,
    time_ctx: dict[str, Any],
    rls_scope: str,
    effective_limit: int,
    applied_filters: list[dict[str, Any]],
    editable_filters: list[dict[str, Any]],
    notes: list[str],
) -> dict[str, Any]:
    involved_domain_ids: list[str] = []
    for pool_id in required_pools:
        domain_id = str((pools.get(pool_id) or {}).get("domain_id") or "").strip()
        if domain_id and domain_id not in involved_domain_ids:
            involved_domain_ids.append(domain_id)
    if not involved_domain_ids:
        for obj_id in route_plan.objects:
            domain_id = str((objects.get(obj_id) or {}).get("domain_id") or "").strip()
            if domain_id and domain_id not in involved_domain_ids:
                involved_domain_ids.append(domain_id)
    domain_names: list[str] = []
    for domain_id in involved_domain_ids:
        domain_row = domains.get(domain_id) or {}
        domain_name = str(domain_row.get("domain_name") or domain_id).strip()
        if domain_name and domain_name not in domain_names:
            domain_names.append(domain_name)
    return {
        "sources": [objects[obj_id]["obj_name"] for obj_id in route_plan.objects],
        "source_object_ids": list(route_plan.objects),
        "is_downgraded": bool(route_plan.is_downgraded),
        "downgrade_reason": route_plan.downgrade_reason,
        "effective_date": time_ctx["effective_date"],
        "time_range": time_ctx["time_card"],
        "applied_filters": applied_filters,
        "rls_scope": rls_scope,
        "limit": effective_limit,
        "notes": notes,
        "domain_name": "、".join(domain_names) if domain_names else None,
        "grounding_notes": [],
        "editable_filters": editable_filters,
        "fanout_protected": False,
        "pre_agg_objects": [],
        "pre_agg_group_keys": {},
        "semi_additive_notes": [],
        "join_explanations": _build_join_explanations(route_plan, objects),
        "datasource_id": datasource_id,
        "datasource_name": datasource_name or datasource_id,
        "dialect": target_dialect,
        "failover_notes": list(getattr(route_plan, "failover_notes", None) or []),
        "entity_paths": list(getattr(route_plan, "entity_paths", None) or []),
        "triggered_rules": list(
            getattr(route_plan, "triggered_rules_payload", None) or []
        ),
        "join_strategy": str(
            getattr(route_plan, "join_strategy", "ANCHOR_JOIN") or "ANCHOR_JOIN"
        ),
        "join_strategy_reason": getattr(route_plan, "join_strategy_reason", None),
        "rule_enforcements": getattr(route_plan, "rule_enforcements", None),
    }


def _compile_comparison_rank_sql(
    *,
    dsl: QueryDSL,
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    pools: dict[str, dict[str, Any]],
    mapping_lookup: dict[tuple[str, str], str],
    rls_rules: dict[str, dict[str, Any]],
    domains: dict[str, dict[str, Any]],
    required_pools: list[str],
    base_required_pools: list[str],
    formula_pools: dict[str, dict[str, Any]],
    pool_source: dict[str, tuple[str, str]],
    time_ctx: dict[str, Any],
    rls_scope: str,
    auth_user: AuthUser,
    datasource_id: str,
    target_dialect: str,
    datasource_name: str | None,
) -> CompileResult:
    current_start, current_end = _get_time_card_range(time_ctx)
    time_fields = dict(time_ctx.get("time_field_by_obj") or {})
    rls_predicates = _rls_predicates_by_obj(route_plan, objects, rls_rules, auth_user)

    select_dim_defs: list[dict[str, Any]] = []
    select_measure_defs: list[dict[str, Any]] = []
    select_alias_by_pool: dict[str, str] = {}
    select_dim_alias_by_pool: dict[str, str] = {}
    for item in dsl.select:
        if item.pool_id not in pools:
            raise CompileError(f"语义字段未定义：{item.pool_id}")
        alias = _select_alias(item, pools)
        if item.pool_id in select_alias_by_pool:
            pass
        else:
            select_alias_by_pool[item.pool_id] = alias
        is_formula = item.pool_id in formula_pools
        if is_formula or item.agg != "NONE":
            select_measure_defs.append(
                {
                    "alias": alias,
                    "pool_id": item.pool_id,
                    "agg": "NONE" if is_formula else item.agg,
                    "kind": "MEASURE",
                }
            )
        else:
            select_dim_defs.append(
                {
                    "alias": alias,
                    "pool_id": item.pool_id,
                    "agg": "NONE",
                    "kind": "DIM",
                }
            )
            select_dim_alias_by_pool[item.pool_id] = alias

    # 分区维度补齐（已在 SELECT 中出现的直接复用其别名）
    extra_dim_defs: list[dict[str, Any]] = []
    dim_alias_by_pool: dict[str, str] = dict(select_dim_alias_by_pool)
    window_rank = dsl.window_rank
    if window_rank is not None:
        for idx, pool_id in enumerate(window_rank.partition_by):
            if pool_id in dim_alias_by_pool:
                continue
            hidden_alias = f"_part_{idx}"
            extra_dim_defs.append(
                {"alias": hidden_alias, "pool_id": pool_id, "agg": "NONE", "kind": "DIM"}
            )
            dim_alias_by_pool[pool_id] = hidden_alias
    all_dim_defs = select_dim_defs + extra_dim_defs

    measure_defs_for_curr: list[dict[str, Any]] = list(select_measure_defs)
    comparison_entries: list[dict[str, Any]] = []
    for idx, comp in enumerate(dsl.comparisons):
        if comp.pool_id not in pools:
            raise CompileError(f"对比语义字段未定义：{comp.pool_id}")
        internal = f"_cmp_{idx}"
        measure_defs_for_curr.append(
            {
                "alias": internal,
                "pool_id": comp.pool_id,
                "agg": "NONE" if comp.pool_id in formula_pools else comp.agg,
                "kind": "MEASURE",
                "hidden": True,
            }
        )
        comparison_entries.append({"index": idx, "spec": comp, "internal": internal})

    rank_metric_added = False
    if window_rank is not None:
        if window_rank.order_by_pool_id not in pools:
            raise CompileError(f"分组排名排序语义字段未定义：{window_rank.order_by_pool_id}")
        measure_defs_for_curr.append(
            {
                "alias": "_rank_metric",
                "pool_id": window_rank.order_by_pool_id,
                "agg": "NONE"
                if window_rank.order_by_pool_id in formula_pools
                else window_rank.agg,
                "kind": "MEASURE",
                "hidden": True,
            }
        )
        rank_metric_added = True

    # ---------------- 当前期 CTE（RLS + 当前时间范围） ----------------
    cte_parts: list[str] = []
    curr_raw_parts, curr_raw_names = _make_period_raw_ctes(
        route_plan, objects, rls_predicates, time_fields,
        current_start, current_end, "curr",
    )
    cte_parts.extend(curr_raw_parts)
    curr_expr_map = _build_raw_pool_expr_map(
        base_required_pools, formula_pools, pool_source, curr_raw_names
    )
    curr_where, curr_having, applied_filters, editable_filters = (
        _render_filter_predicates(
            dsl, pools, formula_pools, curr_expr_map, route_plan, pool_source
        )
    )
    cte_parts.append(
        _render_period_cte(
            "curr_cte", route_plan, curr_raw_names, all_dim_defs,
            measure_defs_for_curr, curr_expr_map, formula_pools,
            curr_where, curr_having,
        )
    )

    # ---------------- 上期 CTE（每个对比类型独立 RLS + 上期时间范围） ----------------
    prev_ctes: list[dict[str, Any]] = []
    prev_type_meta: dict[str, dict[str, Any]] = {}
    comparison_baselines: list[dict[str, Any]] = []
    notes = list(time_ctx.get("notes") or [])
    for entry in comparison_entries:
        comp = entry["spec"]
        ctype = str(comp.type).upper()
        if ctype in prev_type_meta:
            meta = prev_type_meta[ctype]
            prev_ctes = prev_ctes  # 复用已生成的同类型上期 CTE
            entry["prev_alias"] = f"_prev_{ctype.lower()}_{entry['index']}"
            continue
        prev_start, prev_end, baseline_date = _comparison_prev_range(
            ctype, current_start, current_end
        )
        suffix = f"prev_{ctype.lower()}"
        prev_raw_parts, prev_raw_names = _make_period_raw_ctes(
            route_plan, objects, rls_predicates, time_fields,
            prev_start, prev_end, suffix,
        )
        cte_parts.extend(prev_raw_parts)
        prev_expr_map = _build_raw_pool_expr_map(
            base_required_pools, formula_pools, pool_source, prev_raw_names
        )
        prev_where, prev_having, _pf, _ef = _render_filter_predicates(
            dsl, pools, formula_pools, prev_expr_map, route_plan, pool_source
        )
        prev_measure_defs = [
            {
                "alias": item["internal"],
                "pool_id": item["spec"].pool_id,
                "agg": "NONE"
                if item["spec"].pool_id in formula_pools
                else item["spec"].agg,
                "kind": "MEASURE",
                "hidden": True,
            }
            for item in comparison_entries
        ]
        prev_cte_name = f"prev_cte_{ctype.lower()}"
        cte_parts.append(
            _render_period_cte(
                prev_cte_name, route_plan, prev_raw_names, all_dim_defs,
                prev_measure_defs, prev_expr_map, formula_pools,
                prev_where, prev_having,
            )
        )
        meta = {
            "type": ctype,
            "cte_name": prev_cte_name,
            "prev_start": prev_start,
            "prev_end": prev_end,
            "baseline_date": baseline_date,
        }
        prev_type_meta[ctype] = meta
        prev_ctes.append(meta)
        entry["prev_alias"] = f"_prev_{ctype.lower()}_{entry['index']}"

    for entry in comparison_entries:
        comp = entry["spec"]
        ctype = str(comp.type).upper()
        meta = prev_type_meta[ctype]
        comparison_baselines.append(
            {
                "type": ctype,
                "pool_id": comp.pool_id,
                "agg": comp.agg,
                "output_mode": comp.output_mode,
                "alias_prefix": comp.alias_prefix,
                "current_start": current_start,
                "current_end": current_end,
                "prev_start": meta["prev_start"],
                "prev_end": meta["prev_end"],
                "baseline_date": meta["baseline_date"],
            }
        )
        notes.append(
            f"{ctype} 对比基准日为 {meta['baseline_date']}（上期区间 {meta['prev_start']} ~ {meta['prev_end']}）"
        )

    # ---------------- 合并当前期与上期 LEFT JOIN ----------------
    dim_alias_list = [definition["alias"] for definition in all_dim_defs]
    source_cte = "curr_cte"
    combined_cte_added = False
    if comparison_entries:
        combined_select: list[str] = []
        for definition in all_dim_defs:
            alias = definition["alias"]
            combined_select.append(f'_src_curr.{_quote_ident(alias)} AS {_quote_ident(alias)}')
        for definition in select_measure_defs:
            alias = definition["alias"]
            combined_select.append(f'_src_curr.{_quote_ident(alias)} AS {_quote_ident(alias)}')
        for entry in comparison_entries:
            internal = entry["internal"]
            curr_alias = f"_curr_cmp_{entry['index']}"
            combined_select.append(
                f"_src_curr.{_quote_ident(internal)} AS {_quote_ident(curr_alias)}"
            )
        if rank_metric_added:
            combined_select.append(
                f'_src_curr.{_quote_ident("_rank_metric")} AS {_quote_ident("_rank_metric")}'
            )
        join_sql_parts: list[str] = []
        for meta in prev_ctes:
            p_alias = f"_src_{meta['type'].lower()}"
            for entry in comparison_entries:
                if str(entry["spec"].type).upper() != meta["type"]:
                    continue
                internal = entry["internal"]
                prev_alias = entry["prev_alias"]
                combined_select.append(
                    f'{p_alias}.{_quote_ident(internal)} AS {_quote_ident(prev_alias)}'
                )
            if dim_alias_list:
                on_clause = " AND ".join(
                    f'_src_curr.{_quote_ident(dim_alias)} = {p_alias}.{_quote_ident(dim_alias)}'
                    for dim_alias in dim_alias_list
                )
            else:
                on_clause = "1 = 1"
            join_sql_parts.append(
                f"LEFT JOIN {meta['cte_name']} AS {p_alias} ON {on_clause}"
            )
        combined_sql = (
            "combined_cte AS (\n"
            "    SELECT\n        " + ",\n        ".join(combined_select) + "\n"
            "    FROM curr_cte AS _src_curr"
        )
        for part in join_sql_parts:
            combined_sql += f"\n    {part}"
        combined_sql += "\n)"
        cte_parts.append(combined_sql)
        source_cte = "combined_cte"
        combined_cte_added = True

    # ---------------- 分组 TopN 窗口排名 ----------------
    internal_aliases: set[str] = set()
    if comparison_entries:
        for entry in comparison_entries:
            internal_aliases.add(f"_curr_cmp_{entry['index']}")
            internal_aliases.add(entry["prev_alias"])
    if rank_metric_added:
        internal_aliases.add("_rank_metric")

    final_source = source_cte
    if window_rank is not None:
        partition_cols = []
        for pool_id in window_rank.partition_by:
            alias = dim_alias_by_pool.get(pool_id)
            if alias is None:
                raise CompileError(f"分组排名分区字段未解析：{pool_id}")
            partition_cols.append(_quote_ident(alias))
        partition_sql = (
            "PARTITION BY " + ", ".join(partition_cols) + " "
            if partition_cols
            else ""
        )
        order_direction = str(window_rank.direction or "DESC").upper()
        ranked_sql = (
            "ranked_cte AS (\n"
            "    SELECT\n"
            f"        _src_rank.*,\n"
            f"        ROW_NUMBER() OVER ({partition_sql}ORDER BY {_quote_ident('_rank_metric')} {order_direction}) AS {_quote_ident('_rn')}\n"
            f"    FROM {source_cte} AS _src_rank\n"
            ")"
        )
        cte_parts.append(ranked_sql)
        final_source = "ranked_cte"

    # ---------------- 最终 SELECT ----------------
    type_labels = {"MOM": "环比", "YOY": "同比", "DOD": "日环比"}
    base_prefixes: list[str] = []
    for entry in comparison_entries:
        comp = entry["spec"]
        pool_meta = pools.get(comp.pool_id) or {}
        base_prefixes.append(
            comp.alias_prefix or str(pool_meta.get("pool_name") or comp.pool_id)
        )
    prefix_counts: dict[str, int] = {}
    for raw_prefix in base_prefixes:
        prefix_counts[raw_prefix] = prefix_counts.get(raw_prefix, 0) + 1
    output_prefixes: list[str] = []
    used_prefixes: set[str] = set()
    for entry, raw_prefix in zip(comparison_entries, base_prefixes):
        prefix = raw_prefix
        ctype = str(entry["spec"].type).upper()
        if prefix_counts.get(raw_prefix, 0) > 1:
            label = type_labels.get(ctype, ctype)
            if label not in prefix:
                prefix = f"{raw_prefix}{label}"
        if prefix in used_prefixes:
            prefix = f"{prefix}_{entry['index'] + 1}"
        used_prefixes.add(prefix)
        output_prefixes.append(prefix)
        for baseline in comparison_baselines:
            if (
                baseline.get("pool_id") == entry["spec"].pool_id
                and baseline.get("type") == ctype
                and baseline.get("alias_prefix") == entry["spec"].alias_prefix
            ):
                baseline["output_prefix"] = prefix
                break

    final_select_parts: list[str] = []
    for item in dsl.select:
        alias = _select_alias(item, pools)
        final_select_parts.append(f"{_quote_ident(alias)} AS {_quote_ident(alias)}")
    for entry, prefix in zip(comparison_entries, output_prefixes):
        comp = entry["spec"]
        curr_col = _quote_ident(f"_curr_cmp_{entry['index']}")
        prev_col = _quote_ident(entry["prev_alias"])
        mode = str(comp.output_mode or "RATE_AND_DIFF").upper()
        final_select_parts.append(
            f"{prev_col} AS {_quote_ident(f'{prefix}上期值')}"
        )
        if mode != "RATE_ONLY":
            final_select_parts.append(
                f"({curr_col} - {prev_col}) AS {_quote_ident(f'{prefix}变动额')}"
            )
        if mode != "DIFF_ONLY":
            final_select_parts.append(
                f"ROUND(CAST(({curr_col} - {prev_col}) * 100.0 AS DECIMAL(38, 8)) "
                f"/ CAST(NULLIF(ABS({prev_col}), 0) AS DECIMAL(38, 8)), 2) "
                f"AS {_quote_ident(f'{prefix}增长率')}"
            )
    if window_rank is not None:
        rank_alias = window_rank.rank_alias or "类内排名"
        final_select_parts.append(
            f"{_quote_ident('_rn')} AS {_quote_ident(rank_alias)}"
        )

    effective_limit = min(max(int(dsl.limit), 1), _MAX_LIMIT)
    sql_lines: list[str] = [
        "WITH",
        ",\n".join(cte_parts),
        "SELECT",
        ",\n".join(f"    {item}" for item in final_select_parts),
        f"FROM {final_source}",
    ]
    if window_rank is not None:
        sql_lines.append(f"WHERE {_quote_ident('_rn')} <= {int(window_rank.top_n)}")

    order_parts: list[str] = []
    window_order_pool = window_rank.order_by_pool_id if window_rank is not None else None
    for order_item in dsl.order_by:
        expr = _output_order_expr(
            order_item, select_alias_by_pool, dim_alias_by_pool,
            internal_aliases, window_order_pool,
        )
        order_parts.append(f"{expr} {str(order_item.direction).upper()}")
    if not order_parts:
        if window_rank is not None:
            for definition in all_dim_defs:
                order_parts.append(f"{_quote_ident(definition['alias'])} ASC")
            order_parts.append(f"{_quote_ident('_rn')} ASC")
        elif select_dim_defs:
            for definition in select_dim_defs:
                order_parts.append(f"{_quote_ident(definition['alias'])} ASC")
    if order_parts:
        sql_lines.append("ORDER BY " + ", ".join(order_parts))
    sql_lines.append(f"LIMIT {effective_limit}")
    pg_sql = "\n".join(sql_lines)
    final_sql = transpile_sql(pg_sql, target_dialect)

    caliber_card = _build_advanced_caliber_card(
        route_plan=route_plan,
        objects=objects,
        domains=domains,
        required_pools=required_pools,
        pools=pools,
        datasource_id=datasource_id,
        target_dialect=target_dialect,
        datasource_name=datasource_name,
        time_ctx=time_ctx,
        rls_scope=rls_scope,
        effective_limit=effective_limit,
        applied_filters=applied_filters,
        editable_filters=editable_filters,
        notes=notes,
    )
    if comparison_baselines:
        caliber_card["comparisons"] = comparison_baselines
        caliber_card["comparison_baseline_dates"] = {
            item["type"]: item["baseline_date"] for item in comparison_baselines
        }
    if window_rank is not None:
        caliber_card["window_rank"] = {
            "partition_by": list(window_rank.partition_by),
            "order_by_pool_id": window_rank.order_by_pool_id,
            "agg": window_rank.agg,
            "direction": window_rank.direction,
            "top_n": window_rank.top_n,
            "rank_alias": window_rank.rank_alias or "类内排名",
        }

    masking_specs: list[dict[str, Any]] = []
    for item in dsl.select:
        pool_meta = pools.get(item.pool_id) or {}
        masking_rule = str(pool_meta.get("masking_rule") or "NONE").strip().upper() or "NONE"
        if masking_rule != "NONE":
            masking_specs.append(
                {
                    "column": _select_alias(item, pools),
                    "pool_id": item.pool_id,
                    "rule": masking_rule,
                    "unmask_roles": _parse_rule_text_list(pool_meta.get("unmask_roles")),
                }
            )

    return CompileResult(
        sql=final_sql,
        caliber_card=caliber_card,
        dialect=target_dialect,
        datasource_id=datasource_id,
        masking_specs=masking_specs,
        columns_meta=_build_columns_meta(dsl, pools),
    )


def _extend_rolling_start(start: str, window_size: int, unit: str) -> str:
    if window_size <= 1:
        return start
    rolled_unit = str(unit or "TRADING_DAY").upper()
    if rolled_unit == "TRADING_DAY":
        rows = _previous_trading_days_before(start, window_size - 1)
        if not rows:
            return start
        return min([start] + rows)
    if rolled_unit == "DAY":
        return (
            date.fromisoformat(start) - timedelta(days=window_size - 1)
        ).isoformat()
    if rolled_unit == "MONTH":
        return _shift_months(date.fromisoformat(start), window_size - 1).isoformat()
    raise CompileError(f"不支持的滚动窗口单位：{unit}")


def _compile_rolling_sql(
    *,
    dsl: QueryDSL,
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    pools: dict[str, dict[str, Any]],
    mapping_lookup: dict[tuple[str, str], str],
    rls_rules: dict[str, dict[str, Any]],
    domains: dict[str, dict[str, Any]],
    required_pools: list[str],
    base_required_pools: list[str],
    formula_pools: dict[str, dict[str, Any]],
    pool_source: dict[str, tuple[str, str]],
    time_ctx: dict[str, Any],
    rls_scope: str,
    auth_user: AuthUser,
    datasource_id: str,
    target_dialect: str,
    datasource_name: str | None,
) -> CompileResult:
    display_start, display_end = _get_time_card_range(time_ctx)
    time_pool_id = None
    if dsl.time_range is not None:
        time_pool_id = dsl.time_range.time_pool_id
    elif (time_ctx.get("time_card") or {}).get("pool_id"):
        time_pool_id = str((time_ctx.get("time_card") or {})["pool_id"])
    if not time_pool_id:
        for pool_id, pool in pools.items():
            if bool(pool.get("is_time_axis")) and any(
                (pool_id, obj_id) in mapping_lookup for obj_id in route_plan.objects
            ):
                time_pool_id = pool_id
                break
    if not time_pool_id:
        raise CompileError("滚动窗口查询缺少时间轴语义字段")

    time_fields: dict[str, str] = {}
    for obj_id in route_plan.objects:
        field_name = mapping_lookup.get((time_pool_id, obj_id))
        if not field_name:
            field_name = (time_ctx.get("time_field_by_obj") or {}).get(obj_id)
        if field_name:
            time_fields[obj_id] = field_name
    if not time_fields:
        raise CompileError(f"时间语义字段 {time_pool_id} 在当前路由对象中没有映射")

    extended_start = display_start
    for spec in dsl.rolling:
        candidate = _extend_rolling_start(display_start, spec.window_size, spec.unit)
        if candidate < extended_start:
            extended_start = candidate

    rls_predicates = _rls_predicates_by_obj(route_plan, objects, rls_rules, auth_user)
    cte_parts: list[str] = []
    raw_parts, raw_names = _make_period_raw_ctes(
        route_plan, objects, rls_predicates, time_fields,
        extended_start, display_end, "roll",
    )
    cte_parts.extend(raw_parts)
    expr_map = _build_raw_pool_expr_map(
        base_required_pools, formula_pools, pool_source, raw_names
    )
    where_sql, having_sql, applied_filters, editable_filters = (
        _render_filter_predicates(
            dsl, pools, formula_pools, expr_map, route_plan, pool_source
        )
    )

    dim_defs: list[dict[str, Any]] = []
    measure_defs: list[dict[str, Any]] = []
    select_alias_by_pool: dict[str, str] = {}
    select_dim_alias_by_pool: dict[str, str] = {}
    select_measure_by_pool: dict[str, dict[str, Any]] = {}
    time_alias: str | None = None
    time_hidden_added = False
    time_pool_meta = pools.get(time_pool_id) or {}
    for item in dsl.select:
        if item.pool_id not in pools:
            raise CompileError(f"语义字段未定义：{item.pool_id}")
        alias = _select_alias(item, pools)
        select_alias_by_pool.setdefault(item.pool_id, alias)
        is_formula = item.pool_id in formula_pools
        if is_formula or item.agg != "NONE":
            definition = {
                "alias": alias,
                "pool_id": item.pool_id,
                "agg": "NONE" if is_formula else item.agg,
                "kind": "MEASURE",
            }
            measure_defs.append(definition)
            select_measure_by_pool.setdefault(item.pool_id, definition)
        else:
            definition = {
                "alias": alias,
                "pool_id": item.pool_id,
                "agg": "NONE",
                "kind": "DIM",
            }
            dim_defs.append(definition)
            select_dim_alias_by_pool[item.pool_id] = alias
            if item.pool_id == time_pool_id:
                time_alias = alias
    if time_alias is None:
        time_alias = "_time_key"
        hidden_alias = time_alias
        hidden_pool = next(
            (pid for pid in pools if pid == time_pool_id), time_pool_id
        )
        # 时间池可能因未显式 collect 而不在 expr_map，使用原始列构造表达式
        dim_defs.append(
            {
                "alias": hidden_alias,
                "pool_id": hidden_pool,
                "agg": "NONE",
                "kind": "DIM",
                "_raw_expr": None,
            }
        )
        time_hidden_added = True
    if time_hidden_added:
        # 用已解析的物理时间列补齐隐藏时间维表达式
        first_obj = next(iter(time_fields))
        hidden_expr = f"{raw_names[first_obj]}.{_quote_ident(time_fields[first_obj])}"
        for definition in dim_defs:
            if definition["alias"] == time_alias:
                definition["pool_id"] = time_pool_id
                definition["_fixed_expr"] = hidden_expr
                break

    partition_dim_defs = [
        definition
        for definition in dim_defs
        if definition["pool_id"] != time_pool_id and definition.get("kind") == "DIM"
    ]
    partition_aliases = [definition["alias"] for definition in partition_dim_defs]

    rolling_meta: list[dict[str, Any]] = []
    for idx, spec in enumerate(dsl.rolling):
        if spec.pool_id not in pools:
            raise CompileError(f"滚动指标语义字段未定义：{spec.pool_id}")
        source_alias: str | None = None
        if spec.pool_id in select_alias_by_pool:
            source_alias = select_alias_by_pool[spec.pool_id]
        if source_alias is None:
            source_alias = f"_roll_src_{idx}"
            measure_defs.append(
                {
                    "alias": source_alias,
                    "pool_id": spec.pool_id,
                    "agg": "NONE" if spec.pool_id in formula_pools else "SUM",
                    "kind": "MEASURE",
                    "hidden": True,
                }
            )
        window_agg = str(spec.agg or "AVG").upper()
        if window_agg == "NONE":
            window_agg = "AVG"
        out_alias = spec.alias or f"近{spec.window_size}交易日均值"
        rolling_meta.append(
            {
                "index": idx,
                "spec": spec,
                "source_alias": source_alias,
                "window_agg": window_agg,
                "output_alias": out_alias,
                "hidden_alias": f"_roll_{idx}",
            }
        )

    # 渲染底层日粒度聚合 CTE（含滚动源指标隐藏列）
    dim_select_parts: list[str] = []
    group_parts: list[str] = []
    for definition in dim_defs:
        if definition.get("_fixed_expr"):
            expr = definition["_fixed_expr"]
        else:
            expr = _render_def_expr(definition, expr_map, formula_pools)
        dim_select_parts.append(f"{expr} AS {_quote_ident(definition['alias'])}")
        group_parts.append(expr)
    measure_select_parts: list[str] = []
    for definition in measure_defs:
        expr = _render_def_expr(definition, expr_map, formula_pools)
        measure_select_parts.append(f"{expr} AS {_quote_ident(definition['alias'])}")

    from_clause = raw_names[route_plan.objects[0]]
    join_clauses: list[str] = []
    joined_objects: set[str] = {route_plan.objects[0]}
    for step in route_plan.joins:
        if step.left_obj_id not in joined_objects:
            raise CompileError(f"连接顺序非法：左对象 {step.left_obj_id} 尚未加入查询")
        if step.right_obj_id in joined_objects:
            raise CompileError(f"连接计划重复加入对象：{step.right_obj_id}")
        on_parts = [
            f"{raw_names[step.left_obj_id]}.{_quote_ident(key['left_field'])} = "
            f"{raw_names[step.right_obj_id]}.{_quote_ident(key['right_field'])}"
            for key in step.join_keys
        ]
        join_clauses.append(
            f"INNER JOIN {raw_names[step.right_obj_id]} ON " + " AND ".join(on_parts)
        )
        joined_objects.add(step.right_obj_id)
    if joined_objects != set(route_plan.objects):
        raise CompileError("连接计划未覆盖全部路由对象")

    rolling_base_sql = (
        "rolling_base_cte AS (\n"
        "    SELECT\n        " + ",\n        ".join(dim_select_parts + measure_select_parts) + "\n"
        f"    FROM {from_clause}"
    )
    for clause in join_clauses:
        rolling_base_sql += f"\n    {clause}"
    if where_sql:
        rolling_base_sql += f"\n    WHERE {where_sql}"
    if group_parts:
        rolling_base_sql += "\n    GROUP BY " + ", ".join(group_parts)
    if having_sql:
        rolling_base_sql += f"\n    HAVING {having_sql}"
    rolling_base_sql += "\n)"
    cte_parts.append(rolling_base_sql)

    window_select_parts: list[str] = ["_rb.*"]
    for meta in rolling_meta:
        spec = meta["spec"]
        window_parts = []
        if partition_aliases:
            window_parts.append(
                "PARTITION BY " + ", ".join(
                    f"_rb.{_quote_ident(alias)}" for alias in partition_aliases
                )
            )
        window_parts.append(f"ORDER BY _rb.{_quote_ident(time_alias)} ASC")
        window_parts.append(
            f"ROWS BETWEEN {int(spec.window_size) - 1} PRECEDING AND CURRENT ROW"
        )
        window_expr = (
            f"{meta['window_agg']}(_rb.{_quote_ident(meta['source_alias'])}) "
            f"OVER ({' '.join(window_parts)})"
        )
        window_select_parts.append(
            f"{window_expr} AS {_quote_ident(meta['hidden_alias'])}"
        )
    rolling_cte_sql = (
        "rolling_cte AS (\n"
        "    SELECT\n        " + ",\n        ".join(window_select_parts) + "\n"
        "    FROM rolling_base_cte AS _rb\n"
        ")"
    )
    cte_parts.append(rolling_cte_sql)

    final_select_parts: list[str] = []
    for item in dsl.select:
        alias = _select_alias(item, pools)
        final_select_parts.append(f"{_quote_ident(alias)} AS {_quote_ident(alias)}")
    for meta in rolling_meta:
        final_select_parts.append(
            f"{_quote_ident(meta['hidden_alias'])} AS {_quote_ident(meta['output_alias'])}"
        )

    effective_limit = min(max(int(dsl.limit), 1), _MAX_LIMIT)
    sql_lines: list[str] = [
        "WITH",
        ",\n".join(cte_parts),
        "SELECT",
        ",\n".join(f"    {item}" for item in final_select_parts),
        "FROM rolling_cte",
        f"WHERE {_quote_ident(time_alias)} BETWEEN {_sql_literal(display_start)} "
        f"AND {_sql_literal(display_end)}",
    ]
    order_parts: list[str] = []
    for order_item in dsl.order_by:
        if order_item.pool_id in select_alias_by_pool:
            expr = _quote_ident(select_alias_by_pool[order_item.pool_id])
        elif order_item.pool_id in select_dim_alias_by_pool:
            expr = _quote_ident(select_dim_alias_by_pool[order_item.pool_id])
        else:
            raise CompileError(f"ORDER BY 引用了未输出语义字段：{order_item.pool_id}")
        order_parts.append(f"{expr} {str(order_item.direction).upper()}")
    if not order_parts:
        for definition in partition_dim_defs:
            order_parts.append(f"{_quote_ident(definition['alias'])} ASC")
        order_parts.append(f"{_quote_ident(time_alias)} ASC")
    if order_parts:
        sql_lines.append("ORDER BY " + ", ".join(order_parts))
    sql_lines.append(f"LIMIT {effective_limit}")
    final_sql = transpile_sql("\n".join(sql_lines), target_dialect)

    notes = list(time_ctx.get("notes") or [])
    notes.append(
        f"滚动窗口底层 CTE 起始日已由 {display_start} 向前扩展至 {extended_start}，"
        f"最外层已裁切回展示区间 {display_start} ~ {display_end}"
    )
    caliber_card = _build_advanced_caliber_card(
        route_plan=route_plan,
        objects=objects,
        domains=domains,
        required_pools=required_pools,
        pools=pools,
        datasource_id=datasource_id,
        target_dialect=target_dialect,
        datasource_name=datasource_name,
        time_ctx=time_ctx,
        rls_scope=rls_scope,
        effective_limit=effective_limit,
        applied_filters=applied_filters,
        editable_filters=editable_filters,
        notes=notes,
    )
    caliber_card["rolling"] = [
        {
            "pool_id": meta["spec"].pool_id,
            "agg": meta["window_agg"],
            "window_size": meta["spec"].window_size,
            "unit": meta["spec"].unit,
            "alias": meta["output_alias"],
            "display_start": display_start,
            "display_end": display_end,
            "extended_start": extended_start,
        }
        for meta in rolling_meta
    ]

    masking_specs: list[dict[str, Any]] = []
    for item in dsl.select:
        pool_meta = pools.get(item.pool_id) or {}
        masking_rule = str(pool_meta.get("masking_rule") or "NONE").strip().upper() or "NONE"
        if masking_rule != "NONE":
            masking_specs.append(
                {
                    "column": _select_alias(item, pools),
                    "pool_id": item.pool_id,
                    "rule": masking_rule,
                    "unmask_roles": _parse_rule_text_list(pool_meta.get("unmask_roles")),
                }
            )

    return CompileResult(
        sql=final_sql,
        caliber_card=caliber_card,
        dialect=target_dialect,
        datasource_id=datasource_id,
        masking_specs=masking_specs,
        columns_meta=_build_columns_meta(dsl, pools),
    )


def _get_time_card_range(time_ctx: dict[str, Any]) -> tuple[str, str]:
    card = time_ctx.get("time_card") or {}
    start = card.get("start")
    end = card.get("end")
    if not start or not end:
        raise CompileError("高阶分析查询需要明确的时间范围（start/end）")
    return str(start), str(end)



# ---------------------------------------------------------------------------
# 主编译入口
# ---------------------------------------------------------------------------


def _prepare_rule_enforcement(
    dsl: QueryDSL,
    meta: dict[str, Any],
    *,
    explicit_rules: list[dict[str, Any]] | None = None,
    question: str | None = None,
) -> tuple[QueryDSL, list[dict[str, Any]], list[dict[str, Any]], bool]:
    """解析触发规则并从确定性阶段补齐 DSL 遗漏的强制过滤/默认时间口径。"""
    pools = meta.get("pools") or {}
    raw_rules: Any = explicit_rules
    if raw_rules is None:
        dsl_rules = getattr(dsl, "triggered_rules", None)
        raw_rules = list(dsl_rules) if dsl_rules else None
    resolved_rules = rule_engine.resolve_triggered_rules(
        raw_rules,
        meta.get("business_rules") or [],
        question=str(question or ""),
        pools=pools,
        scope_pool_ids=dsl.collect_pool_ids(),
    )
    constraints = rule_engine.extract_rule_constraints(resolved_rules)
    valid_conditions = [
        condition
        for condition in (constraints.get("conditions") or [])
        if str(condition.get("pool_id") or "") in pools
    ]
    existing_conditions = list(dsl.filters.conditions) if dsl.filters is not None else []
    missing = rule_engine.missing_conditions(valid_conditions, existing_conditions)
    injected_models: list[FilterCondition] = []
    for condition in missing:
        try:
            injected_models.append(FilterCondition.model_validate(condition))
        except Exception:  # noqa: BLE001 - 非法规则表达式跳过但在口径说明中告警
            continue
    rule_time_range = constraints.get("time_range")
    applied_time_rule = False
    effective_time_range = dsl.time_range
    if isinstance(rule_time_range, dict) and dsl.time_range is None:
        try:
            effective_time_range = TimeRange.model_validate(rule_time_range)
            applied_time_rule = True
        except Exception:  # noqa: BLE001
            effective_time_range = dsl.time_range
    if injected_models or applied_time_rule:
        payload = dsl.model_dump(mode="json")
        if injected_models:
            existing_payload = [
                item.model_dump(mode="json") for item in existing_conditions
            ]
            logic_value: Any = (
                dsl.filters.logic if dsl.filters is not None else "AND"
            ) or "AND"
            if hasattr(logic_value, "value"):
                logic_value = logic_value.value
            payload["filters"] = {
                "logic": str(logic_value).upper(),
                "conditions": [
                    *existing_payload,
                    *[item.model_dump(mode="json") for item in injected_models],
                ],
            }
        if applied_time_rule and effective_time_range is not None:
            payload["time_range"] = effective_time_range.model_dump(mode="json")
        effective_dsl = QueryDSL.model_validate(payload)
    else:
        effective_dsl = dsl
    return effective_dsl, resolved_rules, injected_models, applied_time_rule


def compile_sql(
    dsl: QueryDSL,
    route_plan: RoutePlan,
    user_id: str | AuthUser,
    *,
    triggered_rules: list[dict[str, Any]] | None = None,
    question: str | None = None,
) -> CompileResult:
    """将标准 DSL 与路由方案编译为可执行 SQL，并产出白盒口径胶囊。"""
    try:
        auth_user = resolve_auth_user(user_id)
    except AuthError as exc:
        raise CompileError(
            f"未知用户身份：{user_id!r}，无法应用行级权限策略"
        ) from exc

    meta = _load_metadata()
    objects: dict[str, dict] = meta["objects"]
    pools: dict[str, dict] = meta["pools"]
    mappings_by_pool: dict[str, list[dict]] = meta["mappings_by_pool"]
    mapping_lookup: dict[tuple[str, str], str] = meta["mapping_lookup"]
    rls_rules: dict[str, dict] = meta["rls_rules"]
    domains: dict[str, dict] = meta.get("domains") or {}

    original_dsl = dsl
    dsl, resolved_rules, injected_rule_conditions, applied_time_rule = (
        _prepare_rule_enforcement(
            dsl,
            meta,
            explicit_rules=triggered_rules,
            question=question,
        )
    )
    existing_condition_count = (
        len(original_dsl.filters.conditions) if original_dsl.filters is not None else 0
    )
    try:
        setattr(
            route_plan,
            "triggered_rules_payload",
            rule_engine.triggered_rules_payload(resolved_rules),
        )
        setattr(
            route_plan,
            "rule_enforcements",
            {
                "injected_filters": [
                    {
                        "pool_id": item.pool_id,
                        "op": item.op,
                        "value": list(item.value),
                    }
                    for item in injected_rule_conditions
                ],
                "injected_time_range": (
                    dsl.time_range.model_dump(mode="json")
                    if applied_time_rule and dsl.time_range is not None
                    else None
                ),
            },
        )
    except Exception:  # noqa: BLE001
        pass

    if not route_plan.objects:
        raise CompileError("路由计划未包含任何数据对象")
    # 校验路由对象均为活跃对象
    for obj_id in route_plan.objects:
        obj = objects.get(obj_id)
        if obj is None:
            raise CompileError(f"路由对象不存在：{obj_id}")
        if obj.get("status") != "ACTIVE":
            raise CompileError(f"路由对象未启用：{obj_id}")

    # 智能 0-JOIN 安全复验：若路由计划为 SMART_0_JOIN 但当前用户 RLS/触发规则无法下推，则强制回退 Anchor JOIN
    if (
        getattr(route_plan, "join_strategy", "") == "SMART_0_JOIN"
        and getattr(route_plan, "snapshot_object_id", None)
    ):
        snapshot_obj_id = str(getattr(route_plan, "snapshot_object_id"))
        anchor_obj_id = getattr(route_plan, "anchor_object_id", None)
        base_physical_pools: list[str] = []
        pool_map_for_check: dict[tuple[str, str], dict[str, Any]] = {}
        for row in (
            mapping
            for mappings in mappings_by_pool.values()
            for mapping in mappings
        ):
            pool_map_for_check[
                (str(row.get("pool_id") or ""), str(row.get("obj_id") or ""))
            ] = row
        for row in (
            mapping
            for mappings in mappings_by_pool.values()
            for mapping in mappings
        ):
            if str(row.get("obj_id") or "") == snapshot_obj_id:
                pool_id = str(row.get("pool_id") or "")
                if pool_id and pool_id not in base_physical_pools:
                    base_physical_pools.append(pool_id)
        for pool_id in getattr(route_plan, "required_pools", None) or []:
            if (
                pool_id in pools
                and _pool_kind(pools.get(pool_id)) != "FORMULA"
                and pool_id not in base_physical_pools
            ):
                base_physical_pools.append(pool_id)
        eligible, failure = _check_snapshot_smart_eligible(
            snapshot_obj_id,
            str(anchor_obj_id) if anchor_obj_id else None,
            physical_pools=base_physical_pools,
            mapping_by_pool_obj=pool_map_for_check,
            objects=objects,
            rls_rules=rls_rules,
            auth_user=auth_user,
            resolved_rules=resolved_rules,
            datasource_id=str(getattr(route_plan, "datasource_id", "") or "") or None,
            columns_cache={},
        )
        if not eligible:
            try:
                from app.services import sql_router as router_module

                route_plan = router_module.route_query(
                    dsl,
                    auth_user,
                    triggered_rules=resolved_rules,
                )
            except Exception as exc:  # noqa: BLE001 - 无法安全回退时拒绝编译
                raise CompileError(
                    f"智能 0-JOIN 安全复验失败且无法回退 Anchor JOIN：{failure or exc}"
                ) from exc

    try:
        setattr(
            route_plan,
            "triggered_rules_payload",
            rule_engine.triggered_rules_payload(resolved_rules),
        )
        setattr(
            route_plan,
            "rule_enforcements",
            {
                "injected_filters": [
                    {
                        "pool_id": item.pool_id,
                        "op": item.op,
                        "value": list(item.value),
                    }
                    for item in injected_rule_conditions
                ],
                "injected_time_range": (
                    dsl.time_range.model_dump(mode="json")
                    if applied_time_rule and dsl.time_range is not None
                    else None
                ),
            },
        )
    except Exception:  # noqa: BLE001
        pass

    # 跨物理数据源守卫与目标方言解析（同一查询仅允许单物理数据源）
    datasource_id, target_dialect, datasource_name = resolve_route_datasource(
        objects, list(route_plan.objects), meta.get("datasources") or {}
    )

    cte_names = {obj_id: _cte_name(obj_id) for obj_id in route_plan.objects}

    # 解析本次查询涉及语义字段与衍生公式依赖
    required_pools, base_required_pools = _expand_required_pools(dsl, route_plan, pools)
    formula_pools: dict[str, dict[str, Any]] = {
        pool_id: pools[pool_id]
        for pool_id in required_pools
        if _pool_kind(pools.get(pool_id)) == "FORMULA"
    }
    pool_source: dict[str, tuple[str, str]] = {}
    for pool_id in base_required_pools:
        if pool_id not in pools:
            raise CompileError(f"语义字段未定义：{pool_id}")
        if pools[pool_id].get("status") != "ACTIVE":
            raise CompileError(f"语义字段未启用：{pool_id}")
        obj_id, field_name = _resolve_pool_field(pool_id, route_plan, mappings_by_pool)
        pool_source[pool_id] = (obj_id, field_name)

    # 时间条件与公共水位线
    time_ctx = _build_time_context(dsl, route_plan, objects, pools, mapping_lookup)
    semi_additive_notes = _apply_semi_additive_protection(
        dsl, pools, pool_source, formula_pools, time_ctx
    )
    time_predicates: dict[str, list[str]] = time_ctx["predicates_by_obj"]

    # RLS 范围（口径胶囊展示）
    rls_scope = _build_rls_scope(route_plan, objects, rls_rules, auth_user)

    # Phase 3A 高阶分析：滚动窗口 / 同比环比 / 分组 TopN 独立编译分支
    if dsl.rolling:
        if dsl.comparisons or dsl.window_rank is not None:
            raise CompileError("滚动窗口暂不支持与同比环比/分组 TopN 同时组合")
        return _compile_rolling_sql(
            dsl=dsl,
            route_plan=route_plan,
            objects=objects,
            pools=pools,
            mapping_lookup=mapping_lookup,
            rls_rules=rls_rules,
            domains=domains,
            required_pools=required_pools,
            base_required_pools=base_required_pools,
            formula_pools=formula_pools,
            pool_source=pool_source,
            time_ctx=time_ctx,
            rls_scope=rls_scope,
            auth_user=auth_user,
            datasource_id=datasource_id,
            target_dialect=target_dialect,
            datasource_name=datasource_name,
        )
    if dsl.comparisons or dsl.window_rank is not None:
        return _compile_comparison_rank_sql(
            dsl=dsl,
            route_plan=route_plan,
            objects=objects,
            pools=pools,
            mapping_lookup=mapping_lookup,
            rls_rules=rls_rules,
            domains=domains,
            required_pools=required_pools,
            base_required_pools=base_required_pools,
            formula_pools=formula_pools,
            pool_source=pool_source,
            time_ctx=time_ctx,
            rls_scope=rls_scope,
            auth_user=auth_user,
            datasource_id=datasource_id,
            target_dialect=target_dialect,
            datasource_name=datasource_name,
        )

    # ---------------- 防膨胀：事实对象局部预聚合 CTE 计划 ----------------
    requires_pre_agg = bool(getattr(route_plan, "requires_pre_agg", False))
    preagg_objects: list[str] = []
    preagg_specs: dict[str, dict[str, Any]] = {}
    if requires_pre_agg:
        candidates = [
            oid
            for oid in (getattr(route_plan, "fact_objects", []) or [])
            if oid in route_plan.objects
        ]
        if not candidates:
            candidates = [
                oid
                for oid in route_plan.objects
                if oid in (getattr(route_plan, "fact_group_keys", {}) or {})
            ]
        preagg_objects = candidates
        if preagg_objects:
            preagg_specs = _build_preagg_specs(
                dsl, pools, pool_source, formula_pools, preagg_objects, route_plan
            )
        else:
            requires_pre_agg = False

    outer_names: dict[str, str] = dict(cte_names)
    for obj_id in preagg_objects:
        outer_names[obj_id] = _agg_cte_name(obj_id)

    # ---------------- 编译各对象基础 CTE（RLS + 时间谓词强制下推） ----------------
    cte_parts: list[str] = []
    for obj_id in route_plan.objects:
        obj = objects[obj_id]
        template = str(obj.get("sql_template") or "").strip().rstrip(";")
        if not template:
            raise CompileError(f"数据对象 {obj_id} 缺少 sql_template")

        predicates: list[str] = []
        policy_key = obj.get("rls_policy_key")
        if policy_key:
            rule = rls_rules.get(policy_key)
            if rule is None:
                raise CompileError(
                    f"数据对象 {obj_id} 引用的 RLS 策略不存在或未启用：{policy_key}"
                )
            rule_predicate = _render_rls_predicate(rule, auth_user)
            if rule_predicate is not None:
                predicates.append(rule_predicate)
        predicates.extend(time_predicates.get(obj_id, []))

        where_lines = ["1=1"]
        for predicate in predicates:
            where_lines.append(f"    AND {predicate}")

        cte_parts.append(
            f"{cte_names[obj_id]} AS (\n"
            f"    SELECT * FROM (\n"
            f"        {template}\n"
            f"    ) AS _raw\n"
            f"    WHERE " + "\n".join(where_lines) + "\n"
            f")"
        )

    # ---------------- 编译事实对象中间聚合 CTE（agg_cte_<obj_id>，先聚合再 JOIN） ----------------
    agg_cte_parts: list[str] = []
    for obj_id in preagg_objects:
        spec = preagg_specs.get(obj_id) or {"group_fields": [], "agg_fields": {}}
        group_fields = list(spec["group_fields"])
        agg_fields = dict(spec["agg_fields"])
        select_exprs: list[str] = []
        for field_name in group_fields:
            quoted = _quote_ident(field_name)
            select_exprs.append(f"{cte_names[obj_id]}.{quoted} AS {quoted}")
        for field_name, agg in agg_fields.items():
            if field_name in group_fields:
                continue
            quoted = _quote_ident(field_name)
            select_exprs.append(
                f"{_apply_agg(f'{cte_names[obj_id]}.{quoted}', agg)} AS {quoted}"
            )
        if not select_exprs:
            select_exprs.append(f"{cte_names[obj_id]}.*")
        agg_sql = (
            f"{outer_names[obj_id]} AS (\n"
            f"    SELECT\n        " + ",\n        ".join(select_exprs) + "\n"
            f"    FROM {cte_names[obj_id]}"
        )
        if group_fields:
            agg_sql += "\n    GROUP BY " + ", ".join(
                f"{cte_names[obj_id]}.{_quote_ident(field_name)}"
                for field_name in group_fields
            )
        agg_sql += "\n)"
        agg_cte_parts.append(agg_sql)

    all_cte_parts = cte_parts + agg_cte_parts

    # 构建外层字段表达式：基础语义字段 + 衍生公式池展开
    pool_fields: dict[str, tuple[str, str]] = {}
    for pool_id in base_required_pools:
        obj_id, field_name = pool_source[pool_id]
        qualified = f"{outer_names[obj_id]}.{_quote_ident(field_name)}"
        pool_fields[pool_id] = (obj_id, qualified)
    for pool_id in formula_pools:
        expanded_expr = _expand_formula_expr(pool_id, formula_pools, pool_fields)
        pool_fields[pool_id] = ("", expanded_expr)

    # ---------------- 编译 SELECT 列表 ----------------
    select_sql_items: list[str] = []
    raw_select_exprs: list[str] = []
    masking_specs: list[dict[str, Any]] = []
    if not dsl.select:
        raise CompileError("查询缺少 select 字段")
    for item in dsl.select:
        if item.pool_id not in pool_fields:
            raise CompileError(f"SELECT 引用了未路由语义字段：{item.pool_id}")
        pool_meta = pools.get(item.pool_id) or {}
        pool_name_alias = str(pool_meta.get("pool_name") or item.pool_id)
        if item.pool_id in formula_pools:
            expr = pool_fields[item.pool_id][1]
            alias = item.alias or pool_name_alias
        else:
            col_expr = pool_fields[item.pool_id][1]
            expr = _apply_outer_pool_agg(
                item.pool_id, col_expr, item.agg, pool_source, preagg_objects, preagg_specs
            )
            if item.agg == "NONE":
                if expr not in raw_select_exprs:
                    raw_select_exprs.append(expr)
            alias = item.alias or pool_name_alias
        select_sql_items.append(f"{expr} AS {_quote_ident(alias)}")
        masking_rule = str(pool_meta.get("masking_rule") or "NONE").strip().upper() or "NONE"
        if masking_rule != "NONE":
            masking_specs.append(
                {
                    "column": alias,
                    "pool_id": item.pool_id,
                    "rule": masking_rule,
                    "unmask_roles": _parse_rule_text_list(pool_meta.get("unmask_roles")),
                }
            )

    # ---------------- 编译过滤条件（WHERE / HAVING 分离 + 枚举翻译） ----------------
    where_conditions: list[str] = []
    having_conditions: list[str] = []
    applied_filters: list[dict[str, Any]] = []
    editable_filters: list[dict[str, Any]] = []
    logic = dsl.filters.logic if dsl.filters is not None else "AND"
    conditions = dsl.filters.conditions if dsl.filters is not None else []
    for filter_index, condition in enumerate(conditions):
        if condition.pool_id not in pool_fields:
            raise CompileError(f"过滤条件引用了未路由语义字段：{condition.pool_id}")
        pool = pools[condition.pool_id]
        original_values = list(condition.value)
        editable_filters.append(
            {
                "filter_index": filter_index,
                "pool_id": condition.pool_id,
                "pool_name": pool.get("pool_name", condition.pool_id),
                "op": condition.op,
                "agg": condition.agg,
                "value": original_values,
                "values": original_values,
            }
        )
        translated_values = _translate_condition_values(
            pool, original_values, condition.op, route_plan, pool_source
        )
        if condition.pool_id in formula_pools:
            # 公式结果过滤进入 HAVING（公式表达式内部已含聚合，禁止再套聚合函数）
            expr = pool_fields[condition.pool_id][1]
            predicate_sql = _build_filter_predicate(expr, condition.op, translated_values)
            target = "HAVING"
        else:
            col_expr = pool_fields[condition.pool_id][1]
            expr = _apply_outer_pool_agg(
                condition.pool_id, col_expr, condition.agg, pool_source, preagg_objects, preagg_specs
            )
            predicate_sql = _build_filter_predicate(expr, condition.op, translated_values)
            target = "HAVING" if condition.agg != "NONE" else "WHERE"
        if target == "HAVING":
            having_conditions.append(predicate_sql)
        else:
            where_conditions.append(predicate_sql)
        applied_filters.append(
            {
                "pool_id": condition.pool_id,
                "pool_name": pool.get("pool_name", condition.pool_id),
                "agg": condition.agg,
                "op": condition.op,
                "original_values": original_values,
                "translated_values": translated_values,
                "target": target,
                **({"source": "RULE"} if filter_index >= existing_condition_count else {}),
            }
        )

    if logic == "OR" and where_conditions and having_conditions:
        raise CompileError("OR 逻辑同时包含明细过滤与聚合过滤，无法安全拆分 WHERE/HAVING")

    def _join_conditions(parts: list[str]) -> str:
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0]
        return "(" + f" {logic} ".join(parts) + ")"

    where_sql = _join_conditions(where_conditions)
    having_sql = _join_conditions(having_conditions)

    # ---------------- 聚合判断与自动 GROUP BY ----------------
    referenced_pool_ids = (
        {item.pool_id for item in dsl.select}
        | {cond.pool_id for cond in conditions}
        | {item.pool_id for item in dsl.order_by}
    )
    has_aggregation = (
        any(pool_id in formula_pools for pool_id in referenced_pool_ids)
        or any(item.agg != "NONE" for item in dsl.select)
        or any(cond.agg != "NONE" for cond in conditions)
        or any(item.agg != "NONE" for item in dsl.order_by)
    )
    group_by_exprs = raw_select_exprs if has_aggregation else []

    # ---------------- ORDER BY ----------------
    order_sql_items: list[str] = []
    for order_item in dsl.order_by:
        if order_item.pool_id not in pool_fields:
            raise CompileError(f"ORDER BY 引用了未路由语义字段：{order_item.pool_id}")
        if order_item.pool_id in formula_pools:
            expr = pool_fields[order_item.pool_id][1]
        else:
            col_expr = pool_fields[order_item.pool_id][1]
            expr = _apply_outer_pool_agg(
                order_item.pool_id, col_expr, order_item.agg, pool_source, preagg_objects, preagg_specs
            )
        order_sql_items.append(f"{expr} {order_item.direction}")

    # ---------------- FROM / JOIN ----------------
    from_clause = outer_names[route_plan.objects[0]]
    join_clauses: list[str] = []
    joined_objects: set[str] = {route_plan.objects[0]}
    for step in route_plan.joins:
        if step.left_obj_id not in joined_objects:
            raise CompileError(
                f"连接顺序非法：左对象 {step.left_obj_id} 尚未加入查询"
            )
        if step.right_obj_id in joined_objects:
            raise CompileError(f"连接计划重复加入对象：{step.right_obj_id}")
        if step.right_obj_id not in cte_names:
            raise CompileError(f"连接计划引用了未路由对象：{step.right_obj_id}")
        if not step.join_keys:
            raise CompileError(f"连接 {step.left_obj_id} -> {step.right_obj_id} 缺少关联键")
        on_parts = [
            f"{outer_names[step.left_obj_id]}.{_quote_ident(key['left_field'])} = "
            f"{outer_names[step.right_obj_id]}.{_quote_ident(key['right_field'])}"
            for key in step.join_keys
        ]
        join_clauses.append(
            f"INNER JOIN {outer_names[step.right_obj_id]} ON " + " AND ".join(on_parts)
        )
        joined_objects.add(step.right_obj_id)

    if joined_objects != set(route_plan.objects):
        raise CompileError(
            f"连接计划未覆盖全部路由对象：已加入 {sorted(joined_objects)}，"
            f"计划对象 {route_plan.objects}"
        )

    # ---------------- 防爆闸门 LIMIT ----------------
    effective_limit = min(max(int(dsl.limit), 1), _MAX_LIMIT)

    # ---------------- 组装最终 SQL ----------------
    sql_parts: list[str] = [
        "WITH",
        ",\n".join(all_cte_parts),
        "SELECT",
        ",\n".join(f"    {item}" for item in select_sql_items),
        f"FROM {from_clause}",
    ]
    if join_clauses:
        sql_parts.extend(join_clauses)
    if where_sql:
        sql_parts.append(f"WHERE {where_sql}")
    if group_by_exprs:
        sql_parts.append("GROUP BY " + ", ".join(group_by_exprs))
    if having_sql:
        sql_parts.append(f"HAVING {having_sql}")
    if order_sql_items:
        sql_parts.append("ORDER BY " + ", ".join(order_sql_items))
    sql_parts.append(f"LIMIT {effective_limit}")
    pg_sql = "\n".join(sql_parts)
    final_sql = transpile_sql(pg_sql, target_dialect)

    # ---------------- 业务域名称展示 ----------------
    involved_domain_ids: list[str] = []
    for pool_id in required_pools:
        domain_id = str((pools.get(pool_id) or {}).get("domain_id") or "").strip()
        if domain_id and domain_id not in involved_domain_ids:
            involved_domain_ids.append(domain_id)
    if not involved_domain_ids:
        for obj_id in route_plan.objects:
            domain_id = str((objects.get(obj_id) or {}).get("domain_id") or "").strip()
            if domain_id and domain_id not in involved_domain_ids:
                involved_domain_ids.append(domain_id)
    domain_names: list[str] = []
    for domain_id in involved_domain_ids:
        domain_row = domains.get(domain_id) or {}
        domain_name = str(domain_row.get("domain_name") or domain_id).strip()
        if domain_name and domain_name not in domain_names:
            domain_names.append(domain_name)
    domain_name = "、".join(domain_names) if domain_names else None

    # ---------------- 白盒口径胶囊 ----------------
    rule_notes = list(time_ctx["notes"])
    rule_enforcements: dict[str, Any] = {
        "injected_filters": [
            {
                "pool_id": item.pool_id,
                "op": item.op,
                "value": list(item.value),
            }
            for item in injected_rule_conditions
        ],
        "injected_time_range": (
            dsl.time_range.model_dump(mode="json")
            if applied_time_rule and dsl.time_range is not None
            else None
        ),
    }
    if injected_rule_conditions:
        rule_notes.append(
            "已按命中的业务口径规则自动补齐过滤条件："
            + "、".join(
                f"{item.pool_id} {item.op} {list(item.value)}"
                for item in injected_rule_conditions
            )
        )
    if applied_time_rule:
        rule_notes.append("已按默认防坑口径规则自动注入默认时间范围")
    join_strategy = str(getattr(route_plan, "join_strategy", "ANCHOR_JOIN") or "ANCHOR_JOIN")
    join_strategy_reason = getattr(route_plan, "join_strategy_reason", None)
    caliber_card: dict[str, Any] = {
        "sources": [objects[obj_id]["obj_name"] for obj_id in route_plan.objects],
        "source_object_ids": list(route_plan.objects),
        "is_downgraded": bool(route_plan.is_downgraded),
        "downgrade_reason": route_plan.downgrade_reason,
        "effective_date": time_ctx["effective_date"],
        "time_range": time_ctx["time_card"],
        "applied_filters": applied_filters,
        "rls_scope": rls_scope,
        "limit": effective_limit,
        "notes": rule_notes,
        "domain_name": domain_name,
        "grounding_notes": [],
        "editable_filters": editable_filters,
        "fanout_protected": bool(requires_pre_agg),
        "pre_agg_objects": list(preagg_objects) if requires_pre_agg else [],
        "pre_agg_group_keys": {
            obj_id: list(preagg_specs.get(obj_id, {}).get("group_fields") or [])
            for obj_id in preagg_objects
        }
        if requires_pre_agg
        else {},
        "semi_additive_notes": list(semi_additive_notes),
        "join_explanations": _build_join_explanations(route_plan, objects),
        "datasource_id": datasource_id,
        "datasource_name": datasource_name or datasource_id,
        "dialect": target_dialect,
        "failover_notes": list(getattr(route_plan, "failover_notes", None) or []),
        "entity_paths": list(getattr(route_plan, "entity_paths", None) or []),
        "triggered_rules": rule_engine.triggered_rules_payload(resolved_rules),
        "join_strategy": join_strategy,
        "join_strategy_reason": join_strategy_reason,
        "rule_enforcements": rule_enforcements,
    }

    return CompileResult(
        sql=final_sql,
        caliber_card=caliber_card,
        dialect=target_dialect,
        datasource_id=datasource_id,
        masking_specs=masking_specs,
        columns_meta=_build_columns_meta(dsl, pools),
    )
