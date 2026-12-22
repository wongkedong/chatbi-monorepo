"""Phase 3B-1 三方言自动巡检引擎、防风暴 IM 告警与治理告警通道服务。

核心能力：
1. 通过 ``ds_manager.inspect_object_schema`` 只读探针巡检 PG / MySQL / ClickHouse
   数据对象，比对已映射物理列与语义字段类型，精准判定 HEALTHY / WARNING / BROKEN；
2. 异常对象调用 ``lineage_service.assess_impact`` 计算波及语义字段/公式池与订阅；
3. 仅当对象健康状态发生跃迁（HEALTHY/WARNING -> BROKEN 或 BROKEN -> HEALTHY）
   时推送 IM 告警卡片，防止定时巡检重复刷屏；
4. 定时任务使用 Redis SETNX 分布式锁防多副本重复执行，并暴露 Prometheus 指标；
5. 治理告警通道 CRUD：URL / 签名密钥复用 Fernet 加密落库，GET 掩码返回。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import date, datetime, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db import ds_manager, redis_client
from app.db.database import get_meta_conn
from app.models.governance import ALLOWED_ALERT_CHANNEL_TYPES, MASKED_SECRET
from app.observability import (
    observe_inspection_run,
    set_broken_objects_count,
    set_object_health_status,
)
from app.security.crypto import CryptoError, decrypt_secret, encrypt_secret
from app.services import ai_client, im_adapter, lineage_service, meta_service

logger = logging.getLogger(__name__)

INSPECTION_LOCK_PREFIX = "chatbi:lock:inspection"
DEFAULT_INSPECTION_CRON = "0 7 * * *"
INSPECTION_TIMEOUT_SEC = 10


class InspectionServiceError(RuntimeError):
    """巡检/治理告警服务异常基类。"""


class InspectionValidationError(InspectionServiceError, ValueError):
    """巡检请求或告警通道参数非法。"""


class InspectionNotFoundError(InspectionServiceError, LookupError):
    """巡检批次、对象或告警通道不存在。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return default
    return value


def _json_list(value: Any) -> list[Any]:
    decoded = _decode_json(value, [])
    return list(decoded) if isinstance(decoded, (list, tuple)) else []


def _as_dict(payload: Any, *, exclude_unset: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return dict(payload.model_dump(exclude_unset=exclude_unset))
    if isinstance(payload, dict):
        return dict(payload)
    return {}


def _normalize_optional_secret(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_uuid(raw: Any, *, not_found_message: str) -> uuid.UUID:
    try:
        return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InspectionNotFoundError(not_found_message) from exc


# ---------------------------------------------------------------------------
# 探针结果比对：列缺失与类型兼容校验
# ---------------------------------------------------------------------------


def _compare_pool_type(pool_type: str, actual_type: str) -> tuple[str | None, str]:
    """比对语义字段声明类型与探针归一化类型，返回 (severity, reason)。"""
    expected = str(pool_type or "STRING").strip().upper()
    actual = str(actual_type or "OTHER").strip().upper()
    if expected in ("NUMBER", "NUMERIC", "INTEGER", "DECIMAL", "FLOAT", "DOUBLE"):
        if actual == "NUMERIC":
            return None, ""
        return "BROKEN", f"数值池底列类型漂移：期望 NUMERIC，实际 {actual}"
    if expected in ("DATE", "DATETIME", "TIMESTAMP"):
        if actual == "DATE":
            return None, ""
        if actual == "STRING":
            return "WARNING", "日期池底列退化为字符串类型（仍可解析，标记 WARNING）"
        return "BROKEN", f"日期池底列变为非日期/非字符串类型：实际 {actual}"
    if expected in ("BOOLEAN", "BOOL"):
        if actual == "BOOLEAN":
            return None, ""
        return "BROKEN", f"布尔池底列类型漂移：期望 BOOLEAN，实际 {actual}"
    # 默认按 STRING 语义字段处理
    if actual == "STRING":
        return None, ""
    return "WARNING", f"字符串池底列类型漂移：期望 STRING，实际 {actual}"


def _extract_prev_columns(prev_snapshot: Any) -> dict[str, Any]:
    decoded = _decode_json(prev_snapshot, {})
    if not isinstance(decoded, dict):
        return {}
    columns = decoded.get("columns")
    return columns if isinstance(columns, dict) else {}


def _build_schema_snapshot(columns: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "columns": {
            str(item.get("name") or "").lower(): {
                "name": str(item.get("name") or ""),
                "type": str(item.get("type") or "OTHER"),
                "raw_type": str(item.get("raw_type") or ""),
            }
            for item in columns
            if str(item.get("name") or "").strip()
        },
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }


def _summarize_diffs(diffs: list[dict[str, Any]], severity: str) -> str:
    matched = [
        str(item.get("reason") or f"{item.get('column')} 类型异常")
        for item in diffs
        if str(item.get("severity") or "").upper() == severity
    ]
    return "；".join(matched)


def _map_probe_error_code(probe_code: str) -> str:
    code = str(probe_code or "SQL_SYNTAX_ERROR").upper()
    if code == "DS_UNREACHABLE":
        return "DS_UNREACHABLE"
    if code == "TIMEOUT":
        return "TIMEOUT"
    if code == "SQL_SYNTAX_ERROR":
        return "SQL_SYNTAX_ERROR"
    # 表/列不存在（例如物理列被重命名导致 SQL 报错）统一归为映射列缺失
    return "MAPPED_COLUMN_MISSING"


def _safe_assess_impact(object_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        impact = lineage_service.assess_impact("DATA_OBJECT", object_id)
    except Exception as exc:  # noqa: BLE001 - 影响评估失败不阻断巡检
        logger.warning("对象 %s 影响评估失败：%s", object_id, exc)
        return [], []
    affected_pools: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in [
        *(impact.get("affected_field_pools") or []),
        *(impact.get("affected_formula_pools") or []),
    ]:
        key = (str(item.get("node_type") or ""), str(item.get("node_id") or ""))
        if key in seen:
            continue
        seen.add(key)
        affected_pools.append(dict(item))
    affected_subs = [dict(item) for item in (impact.get("affected_subscriptions") or [])]
    return affected_pools, affected_subs


def _inspect_one_object(
    obj: dict[str, Any],
    ds_row: dict[str, Any],
    mappings: list[dict[str, Any]],
    prev_snapshot: Any,
) -> dict[str, Any]:
    obj_id = str(obj.get("obj_id") or "")
    obj_name = str(obj.get("obj_name") or obj_id)
    ds_id = str(obj.get("datasource_id") or "ds_default_pg")
    try:
        dialect = ds_manager.normalize_dialect(ds_row.get("dialect") or "postgres")
    except ds_manager.UnsupportedDialectError:
        dialect = "postgres"
    ds_name = str(ds_row.get("ds_name") or ds_id)
    prev_status = str(obj.get("health_status") or "HEALTHY").strip().upper()
    if prev_status not in ("HEALTHY", "WARNING", "BROKEN"):
        prev_status = "HEALTHY"
    checked_at = datetime.now(timezone.utc)
    started = time.perf_counter()

    if str(ds_row.get("status") or "ACTIVE").upper() != "ACTIVE":
        probe = {
            "success": False,
            "error_code": "DS_UNREACHABLE",
            "error_message": f"数据源未启用：{ds_id}",
            "columns": [],
            "latency_ms": 0,
        }
    else:
        try:
            probe = ds_manager.inspect_object_schema(
                ds_id,
                str(obj.get("sql_template") or ""),
                timeout_sec=INSPECTION_TIMEOUT_SEC,
            )
        except Exception as exc:  # noqa: BLE001 - 探针异常统一转换为失败结果
            probe = {
                "success": False,
                "error_code": "DS_UNREACHABLE",
                "error_message": str(exc),
                "columns": [],
                "latency_ms": int((time.perf_counter() - started) * 1000),
            }

    latency_ms = int(probe.get("latency_ms") or 0) or int(
        (time.perf_counter() - started) * 1000
    )
    missing_columns: list[str] = []
    type_diffs: list[dict[str, Any]] = []
    schema_snapshot: dict[str, Any] = {}
    curr_status = "HEALTHY"
    error_code = "OK"
    error_detail: str | None = None

    if not probe.get("success"):
        curr_status = "BROKEN"
        raw_code = str(probe.get("error_code") or "SQL_SYNTAX_ERROR").upper()
        error_code = _map_probe_error_code(raw_code)
        error_detail = str(probe.get("error_message") or raw_code)
        if raw_code != error_code:
            error_detail = f"[{raw_code}] {error_detail}"
    else:
        columns = list(probe.get("columns") or [])
        schema_snapshot = _build_schema_snapshot(columns)
        column_map = {
            str(item.get("name") or "").lower(): item for item in columns
        }
        for mapping in mappings:
            field_name = str(mapping.get("field_name") or "")
            if field_name and field_name.lower() not in column_map:
                if field_name not in missing_columns:
                    missing_columns.append(field_name)

        if missing_columns:
            curr_status = "BROKEN"
            error_code = "MAPPED_COLUMN_MISSING"
            error_detail = "缺失已映射物理列：" + "、".join(missing_columns)
        else:
            prev_columns = _extract_prev_columns(prev_snapshot)
            broken_flag = False
            warning_flag = False
            for mapping in mappings:
                field_name = str(mapping.get("field_name") or "")
                field_key = field_name.lower()
                if field_key not in column_map:
                    continue
                column = column_map[field_key]
                actual_type = str(column.get("type") or "OTHER")
                actual_raw = str(column.get("raw_type") or "")
                pool_type = str(mapping.get("data_type") or "STRING")
                severity, reason = _compare_pool_type(pool_type, actual_type)
                if severity:
                    diff = {
                        "column": field_name,
                        "pool_id": str(mapping.get("pool_id") or ""),
                        "pool_name": str(mapping.get("pool_name") or ""),
                        "expected_pool_type": pool_type.upper(),
                        "actual_normalized_type": actual_type,
                        "actual_raw_type": actual_raw,
                        "severity": severity,
                        "reason": reason,
                    }
                    type_diffs.append(diff)
                    if severity == "BROKEN":
                        broken_flag = True
                    else:
                        warning_flag = True
                    continue
                # 轻微数值精度/存储类型变化（归一化后仍为 NUMERIC）判定 WARNING
                if str(pool_type).upper() in (
                    "NUMBER",
                    "NUMERIC",
                    "INTEGER",
                    "DECIMAL",
                    "FLOAT",
                    "DOUBLE",
                ) and actual_type == "NUMERIC":
                    prev_entry = prev_columns.get(field_key)
                    prev_raw = ""
                    if isinstance(prev_entry, dict):
                        prev_raw = str(prev_entry.get("raw_type") or "")
                    elif isinstance(prev_entry, str):
                        prev_raw = prev_entry
                    if prev_raw and actual_raw and prev_raw != actual_raw:
                        type_diffs.append(
                            {
                                "column": field_name,
                                "pool_id": str(mapping.get("pool_id") or ""),
                                "pool_name": str(mapping.get("pool_name") or ""),
                                "expected_pool_type": pool_type.upper(),
                                "actual_normalized_type": actual_type,
                                "expected_raw_type": prev_raw,
                                "actual_raw_type": actual_raw,
                                "severity": "WARNING",
                                "reason": f"数值列精度/存储类型变化：{prev_raw} -> {actual_raw}",
                            }
                        )
                        warning_flag = True

            if broken_flag:
                curr_status = "BROKEN"
                error_code = "TYPE_MISMATCH"
                error_detail = _summarize_diffs(type_diffs, "BROKEN")
            elif warning_flag:
                curr_status = "WARNING"
                error_code = "TYPE_MISMATCH"
                error_detail = _summarize_diffs(type_diffs, "WARNING")
            else:
                curr_status = "HEALTHY"
                error_code = "OK"
                error_detail = None

    affected_pools: list[dict[str, Any]] = []
    affected_subs: list[dict[str, Any]] = []
    if curr_status != "HEALTHY":
        affected_pools, affected_subs = _safe_assess_impact(obj_id)

    return {
        "item_id": None,
        "run_id": None,
        "object_id": obj_id,
        "obj_name": obj_name,
        "datasource_id": ds_id,
        "datasource_name": ds_name,
        "dialect": dialect,
        "prev_status": prev_status,
        "curr_status": curr_status,
        "error_code": error_code,
        "error_detail": error_detail,
        "missing_columns_json": missing_columns,
        "type_diffs_json": type_diffs,
        "affected_pools_json": affected_pools,
        "affected_subscriptions_json": affected_subs,
        "schema_snapshot_json": schema_snapshot,
        "latency_ms": latency_ms,
        "checked_at": checked_at,
    }


# ---------------------------------------------------------------------------
# 巡检执行
# ---------------------------------------------------------------------------


def _load_inspection_context(
    object_id: str | None,
    datasource_id: str | None,
) -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    dict[str, Any],
]:
    conn = get_meta_conn()
    try:
        ds_rows = conn.execute(
            "SELECT ds_id, ds_name, dialect, status FROM meta_datasource ORDER BY ds_id"
        ).fetchall()
        datasources = {str(row["ds_id"]): dict(row) for row in ds_rows}
        if object_id:
            obj_rows = conn.execute(
                "SELECT * FROM meta_data_object WHERE obj_id = %s ORDER BY obj_id",
                (object_id,),
            ).fetchall()
        elif datasource_id:
            obj_rows = conn.execute(
                "SELECT * FROM meta_data_object WHERE datasource_id = %s "
                "AND status = 'ACTIVE' ORDER BY obj_id",
                (datasource_id,),
            ).fetchall()
        else:
            obj_rows = conn.execute(
                "SELECT * FROM meta_data_object WHERE status = 'ACTIVE' ORDER BY obj_id"
            ).fetchall()
        objects = [dict(row) for row in obj_rows]
        obj_ids = [str(row["obj_id"]) for row in objects]

        mappings_by_obj: dict[str, list[dict[str, Any]]] = {}
        if obj_ids:
            mapping_rows = conn.execute(
                "SELECT m.obj_id, m.pool_id, m.field_name, m.is_primary, "
                "       p.pool_name, p.data_type, p.pool_kind, p.domain_id "
                "FROM meta_pool_mapping m "
                "JOIN meta_field_pool p ON p.pool_id = m.pool_id "
                "WHERE m.obj_id = ANY(%s) "
                "ORDER BY m.obj_id, m.mapping_id",
                (obj_ids,),
            ).fetchall()
            for row in mapping_rows:
                mappings_by_obj.setdefault(str(row["obj_id"]), []).append(dict(row))

        prev_snapshots: dict[str, Any] = {}
        if obj_ids:
            prev_rows = conn.execute(
                "SELECT DISTINCT ON (object_id) object_id, schema_snapshot_json "
                "FROM meta_inspection_item "
                "WHERE object_id = ANY(%s) AND schema_snapshot_json <> '{}'::JSONB "
                "ORDER BY object_id, checked_at DESC, item_id DESC",
                (obj_ids,),
            ).fetchall()
            prev_snapshots = {
                str(row["object_id"]): row["schema_snapshot_json"] for row in prev_rows
            }
        return objects, datasources, mappings_by_obj, prev_snapshots
    finally:
        conn.close()


def _serialize_item(item: dict[str, Any]) -> dict[str, Any]:
    missing = _json_list(item.get("missing_columns_json"))
    type_diffs = _json_list(item.get("type_diffs_json"))
    affected_pools = _json_list(item.get("affected_pools_json"))
    affected_subs = _json_list(item.get("affected_subscriptions_json"))
    snapshot = _decode_json(item.get("schema_snapshot_json"), {})
    if not isinstance(snapshot, dict):
        snapshot = {}
    return {
        "item_id": int(item["item_id"]) if item.get("item_id") is not None else None,
        "run_id": str(item.get("run_id") or ""),
        "object_id": str(item.get("object_id") or ""),
        "obj_name": item.get("obj_name"),
        "datasource_id": item.get("datasource_id"),
        "dialect": item.get("dialect"),
        "prev_status": item.get("prev_status"),
        "curr_status": str(item.get("curr_status") or "HEALTHY"),
        "error_code": str(item.get("error_code") or "OK"),
        "error_detail": item.get("error_detail"),
        "schema_snapshot_json": snapshot,
        "missing_columns": missing,
        "type_diffs": type_diffs,
        "affected_pools": affected_pools,
        "affected_subscriptions": affected_subs,
        "missing_columns_json": missing,
        "type_diffs_json": type_diffs,
        "affected_pools_json": affected_pools,
        "affected_subscriptions_json": affected_subs,
        "latency_ms": int(item["latency_ms"]) if item.get("latency_ms") is not None else None,
        "checked_at": _iso(item.get("checked_at")),
    }


def _serialize_run(run: dict[str, Any], items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "run_id": str(run.get("run_id") or ""),
        "trigger_type": str(run.get("trigger_type") or "MANUAL"),
        "triggered_by": str(run.get("triggered_by") or ""),
        "total_objects": int(run.get("total_objects") or 0),
        "healthy_count": int(run.get("healthy_count") or 0),
        "warning_count": int(run.get("warning_count") or 0),
        "broken_count": int(run.get("broken_count") or 0),
        "duration_ms": int(run.get("duration_ms") or 0),
        "started_at": _iso(run.get("started_at")),
        "finished_at": _iso(run.get("finished_at")),
        "items": [_serialize_item(item) for item in (items or [])],
    }


def sync_health_metrics() -> None:
    """从元数据库同步 Prometheus 治理健康指标（启动与巡检后调用）。"""
    try:
        conn = get_meta_conn()
        try:
            ds_rows = conn.execute(
                "SELECT ds_id, dialect FROM meta_datasource ORDER BY ds_id"
            ).fetchall()
            ds_map = {str(row["ds_id"]): str(row.get("dialect") or "postgres") for row in ds_rows}
            obj_rows = conn.execute(
                "SELECT obj_id, datasource_id, health_status FROM meta_data_object ORDER BY obj_id"
            ).fetchall()
        finally:
            conn.close()
        broken_counts: dict[str, int] = {"postgres": 0, "mysql": 0, "clickhouse": 0}
        for row in obj_rows:
            ds_id = str(row.get("datasource_id") or "ds_default_pg")
            try:
                dialect = ds_manager.normalize_dialect(ds_map.get(ds_id) or "postgres")
            except Exception:  # noqa: BLE001
                dialect = "postgres"
            status = str(row.get("health_status") or "HEALTHY").upper()
            set_object_health_status(ds_id, dialect, str(row["obj_id"]), status)
            broken_counts.setdefault(dialect, 0)
            if status == "BROKEN":
                broken_counts[dialect] += 1
        for dialect, count in broken_counts.items():
            set_broken_objects_count(dialect, count)
    except Exception:  # noqa: BLE001 - 指标同步失败不影响主流程
        logger.warning("同步治理健康指标失败", exc_info=True)


async def run_inspection(
    object_id: str | None = None,
    datasource_id: str | None = None,
    trigger_type: str = "MANUAL",
    triggered_by: str = "system",
) -> dict[str, Any]:
    """执行一次全量或单对象/单数据源只读巡检，落库并触发告警与热同步。"""
    started_at = datetime.now(timezone.utc)
    started_ts = time.perf_counter()
    trigger = str(trigger_type or "MANUAL").strip().upper()
    if trigger not in ("MANUAL", "SCHEDULE"):
        trigger = "MANUAL"
    obj_filter = str(object_id or "").strip() or None
    ds_filter = str(datasource_id or "").strip() or None

    try:
        objects, datasources, mappings_by_obj, prev_snapshots = (
            _load_inspection_context(obj_filter, ds_filter)
        )
        if obj_filter and not objects:
            raise InspectionNotFoundError(f"数据对象不存在：{obj_filter}")

        items: list[dict[str, Any]] = []
        for obj in objects:
            obj_id = str(obj.get("obj_id") or "")
            ds_id = str(obj.get("datasource_id") or "ds_default_pg")
            ds_row = datasources.get(ds_id) or {
                "ds_id": ds_id,
                "ds_name": ds_id,
                "dialect": "postgres",
                "status": "ACTIVE",
            }
            try:
                item = _inspect_one_object(
                    obj,
                    ds_row,
                    mappings_by_obj.get(obj_id, []),
                    prev_snapshots.get(obj_id),
                )
            except Exception as exc:  # noqa: BLE001 - 单对象异常不影响其余对象
                logger.exception("巡检对象 %s 出现未预期异常", obj_id)
                item = {
                    "item_id": None,
                    "run_id": None,
                    "object_id": obj_id,
                    "obj_name": str(obj.get("obj_name") or obj_id),
                    "datasource_id": ds_id,
                    "datasource_name": str(ds_row.get("ds_name") or ds_id),
                    "dialect": str(ds_row.get("dialect") or "postgres"),
                    "prev_status": str(obj.get("health_status") or "HEALTHY"),
                    "curr_status": "BROKEN",
                    "error_code": "SQL_SYNTAX_ERROR",
                    "error_detail": str(exc),
                    "missing_columns_json": [],
                    "type_diffs_json": [],
                    "affected_pools_json": [],
                    "affected_subscriptions_json": [],
                    "schema_snapshot_json": {},
                    "latency_ms": int((time.perf_counter() - started_ts) * 1000),
                    "checked_at": datetime.now(timezone.utc),
                }
            items.append(item)

        run_id = uuid.uuid4()
        for item in items:
            item["run_id"] = str(run_id)
        finished_at = datetime.now(timezone.utc)
        duration_ms = int((time.perf_counter() - started_ts) * 1000)
        healthy_count = sum(1 for item in items if item["curr_status"] == "HEALTHY")
        warning_count = sum(1 for item in items if item["curr_status"] == "WARNING")
        broken_count = sum(1 for item in items if item["curr_status"] == "BROKEN")

        conn = get_meta_conn()
        try:
            conn.execute(
                "INSERT INTO meta_inspection_run "
                "(run_id, trigger_type, triggered_by, total_objects, healthy_count, "
                " warning_count, broken_count, duration_ms, started_at, finished_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    run_id,
                    trigger,
                    str(triggered_by or "system"),
                    len(items),
                    healthy_count,
                    warning_count,
                    broken_count,
                    duration_ms,
                    started_at,
                    finished_at,
                ),
            )
            if items:
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO meta_inspection_item "
                        "(run_id, object_id, datasource_id, dialect, prev_status, "
                        " curr_status, error_code, error_detail, schema_snapshot_json, "
                        " missing_columns_json, type_diffs_json, affected_pools_json, "
                        " affected_subscriptions_json, latency_ms, checked_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        [
                            (
                                run_id,
                                item["object_id"],
                                item["datasource_id"],
                                item["dialect"],
                                item["prev_status"],
                                item["curr_status"],
                                item["error_code"],
                                item["error_detail"],
                                Jsonb(item["schema_snapshot_json"]),
                                Jsonb(item["missing_columns_json"]),
                                Jsonb(item["type_diffs_json"]),
                                Jsonb(item["affected_pools_json"]),
                                Jsonb(item["affected_subscriptions_json"]),
                                int(item["latency_ms"] or 0),
                                item["checked_at"],
                            )
                            for item in items
                        ],
                    )
                    cur.executemany(
                        "UPDATE meta_data_object SET health_status = %s, "
                        "health_message = %s, last_inspected_at = %s WHERE obj_id = %s",
                        [
                            (
                                item["curr_status"],
                                None
                                if item["curr_status"] == "HEALTHY"
                                else item.get("error_detail"),
                                finished_at,
                                item["object_id"],
                            )
                            for item in items
                        ],
                    )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            conn.close()

        # 指标同步与巡检批次计数
        sync_health_metrics()
        observe_inspection_run(trigger, "success")

        # 仅当存在对象健康状态跃迁时热同步 cokeai 索引
        changed = [
            item for item in items if item["prev_status"] != item["curr_status"]
        ]
        if changed:
            try:
                redis_client.clear_result_cache()
            except Exception as exc:  # noqa: BLE001 - 缓存清理失败不阻断巡检结果
                logger.warning("巡检状态变更后清理查询缓存失败：%s", exc)
            try:
                snapshot = meta_service.get_full_snapshot()
                await ai_client.notify_reload(snapshot)
            except Exception as exc:  # noqa: BLE001 - 热同步失败不阻断巡检结果
                logger.warning("巡检后通知 cokeai 刷新索引失败：%s", exc)

        # IM 防风暴告警：仅状态跃迁对象推送
        try:
            await _dispatch_transition_alerts(items, datasources)
        except Exception as exc:  # noqa: BLE001 - 告警失败不阻断巡检结果
            logger.warning("巡检状态跃迁告警推送失败：%s", exc)

        run_payload = {
            "run_id": run_id,
            "trigger_type": trigger,
            "triggered_by": str(triggered_by or "system"),
            "total_objects": len(items),
            "healthy_count": healthy_count,
            "warning_count": warning_count,
            "broken_count": broken_count,
            "duration_ms": duration_ms,
            "started_at": started_at,
            "finished_at": finished_at,
        }
        return _serialize_run(run_payload, items)
    except Exception:
        observe_inspection_run(trigger, "failed")
        raise


# 兼容语义别名
run_inspection_now = run_inspection


# ---------------------------------------------------------------------------
# 状态跃迁 IM 告警（防风暴）
# ---------------------------------------------------------------------------


def _load_enabled_alert_channels() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_governance_alert_channel "
            "WHERE is_enabled = TRUE ORDER BY updated_at DESC, channel_id"
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _build_transition_card(
    item: dict[str, Any], kind: str, ds_row: dict[str, Any]
) -> dict[str, Any]:
    obj_name = str(item.get("obj_name") or item.get("object_id"))
    obj_id = str(item.get("object_id") or "")
    ds_name = str(ds_row.get("ds_name") or item.get("datasource_id") or "")
    dialect = str(item.get("dialect") or "postgres")
    prev_status = str(item.get("prev_status") or "")
    curr_status = str(item.get("curr_status") or "")
    error_code = str(item.get("error_code") or "OK")
    error_detail = str(item.get("error_detail") or "-")
    affected_pools = _json_list(item.get("affected_pools_json"))
    affected_subs = _json_list(item.get("affected_subscriptions_json"))
    formula_count = sum(
        1
        for pool in affected_pools
        if str(pool.get("node_type") or "") == "FORMULA_POOL"
        or str(pool.get("pool_kind") or "").upper() == "FORMULA"
    )
    if kind == "broken":
        title = f"【紧急熔断告警卡】{obj_name} 已熔断维护"
        summary = (
            f"数据对象 {obj_name}（{obj_id}）巡检异常，状态由 {prev_status} 变更为 {curr_status}，"
            f"错误码 {error_code}：{error_detail}。波及字段/公式池 {len(affected_pools)} 个"
            f"（其中衍生公式池 {formula_count} 个）、定时订阅 {len(affected_subs)} 个，"
            "请尽快排查上游表结构或恢复数据对象。"
        )
    else:
        title = f"【恢复自愈通知卡】{obj_name} 已恢复健康"
        summary = (
            f"数据对象 {obj_name}（{obj_id}）已由 {prev_status} 恢复为 {curr_status}，"
            "上游表结构与字段映射校验通过，问数与定时订阅服务已恢复正常。"
        )
    caliber_card = {
        "effective_date": date.today().isoformat(),
        "datasource_name": ds_name,
        "datasource_id": str(item.get("datasource_id") or ""),
        "dialect": dialect,
        "rls_scope": "GOVERNANCE",
    }
    rows = [
        {"字段": "数据对象", "内容": f"{obj_name}（{obj_id}）"},
        {"字段": "数据源", "内容": f"{ds_name}（{dialect}）"},
        {"字段": "健康状态", "内容": f"{prev_status} -> {curr_status}"},
        {"字段": "错误码", "内容": error_code},
        {"字段": "错误详情", "内容": error_detail},
        {"字段": "波及池数量", "内容": str(len(affected_pools))},
        {"字段": "波及订阅数量", "内容": str(len(affected_subs))},
    ]
    return im_adapter.build_card_data(
        title=title,
        caliber_card=caliber_card,
        columns=["字段", "内容"],
        rows=rows,
        summary=summary,
        snapshot_id=None,
        question=title,
    )


async def _dispatch_transition_alerts(
    items: list[dict[str, Any]],
    datasources: dict[str, dict[str, Any]],
) -> None:
    transitions: list[tuple[dict[str, Any], str]] = []
    for item in items:
        prev_status = str(item.get("prev_status") or "HEALTHY").upper()
        curr_status = str(item.get("curr_status") or "HEALTHY").upper()
        if prev_status != curr_status and prev_status in ("HEALTHY", "WARNING") and curr_status == "BROKEN":
            transitions.append((item, "broken"))
        elif prev_status != curr_status and prev_status == "BROKEN" and curr_status == "HEALTHY":
            transitions.append((item, "recovery"))
    if not transitions:
        return
    channels = _load_enabled_alert_channels()
    if not channels:
        return
    for item, kind in transitions:
        ds_id = str(item.get("datasource_id") or "")
        ds_row = datasources.get(ds_id) or {
            "ds_id": ds_id,
            "ds_name": str(item.get("datasource_name") or ds_id),
            "dialect": str(item.get("dialect") or "postgres"),
        }
        card_data = _build_transition_card(item, kind, ds_row)
        for channel in channels:
            channel_type = str(channel.get("channel_type") or "mock_webhook").lower()
            if kind == "broken" and not bool(channel.get("notify_on_broken", True)):
                continue
            if kind == "recovery" and not bool(channel.get("notify_on_recovery", True)):
                continue
            webhook_url: str | None = None
            sign_secret: str | None = None
            try:
                if channel.get("webhook_url_encrypted"):
                    webhook_url = decrypt_secret(str(channel["webhook_url_encrypted"]))
                if channel.get("sign_secret_encrypted"):
                    sign_secret = decrypt_secret(str(channel["sign_secret_encrypted"]))
            except CryptoError as exc:
                logger.warning("告警通道 %s 凭证解密失败：%s", channel.get("channel_id"), exc)
                continue
            result = await im_adapter.push_card(
                channel_type=channel_type,
                card_data=card_data,
                webhook_url=webhook_url,
                sign_secret=sign_secret,
                sub_id=None,
            )
            if str(result.get("status") or "").upper() != "SUCCESS":
                logger.warning(
                    "治理告警通道 %s（%s）推送失败：%s",
                    channel.get("channel_name"),
                    channel_type,
                    result.get("error"),
                )


# ---------------------------------------------------------------------------
# 巡检概览与历史批次查询
# ---------------------------------------------------------------------------


def get_inspection_summary() -> dict[str, Any]:
    """按 postgres / mysql / clickhouse 统计健康概览与对象状态列表。"""
    conn = get_meta_conn()
    try:
        ds_rows = conn.execute(
            "SELECT ds_id, ds_name, dialect FROM meta_datasource ORDER BY ds_id"
        ).fetchall()
        datasources = {str(row["ds_id"]): dict(row) for row in ds_rows}
        obj_rows = conn.execute(
            "SELECT * FROM meta_data_object ORDER BY obj_id"
        ).fetchall()
        last_run_row = conn.execute(
            "SELECT * FROM meta_inspection_run "
            "ORDER BY started_at DESC, run_id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    dialect_summaries: dict[str, dict[str, Any]] = {
        dialect: {
            "dialect": dialect,
            "total_objects": 0,
            "healthy_count": 0,
            "warning_count": 0,
            "broken_count": 0,
            "objects": [],
        }
        for dialect in ("postgres", "mysql", "clickhouse")
    }
    all_objects: list[dict[str, Any]] = []
    totals = {"total_objects": 0, "healthy_count": 0, "warning_count": 0, "broken_count": 0}
    for row in obj_rows:
        obj = dict(row)
        ds_id = str(obj.get("datasource_id") or "ds_default_pg")
        ds_row = datasources.get(ds_id) or {}
        try:
            dialect = ds_manager.normalize_dialect(ds_row.get("dialect") or "postgres")
        except Exception:  # noqa: BLE001
            dialect = "postgres"
        status = str(obj.get("health_status") or "HEALTHY").upper()
        if status not in ("HEALTHY", "WARNING", "BROKEN"):
            status = "HEALTHY"
        entry = {
            "obj_id": str(obj.get("obj_id") or ""),
            "obj_name": str(obj.get("obj_name") or obj.get("obj_id") or ""),
            "datasource_id": ds_id,
            "datasource_name": str(ds_row.get("ds_name") or ds_id),
            "dialect": dialect,
            "domain_id": str(obj.get("domain_id") or ""),
            "table_name": str(obj.get("table_name") or ""),
            "health_status": status,
            "health_message": obj.get("health_message"),
            "last_inspected_at": _iso(obj.get("last_inspected_at")),
        }
        all_objects.append(entry)
        summary = dialect_summaries.setdefault(
            dialect,
            {
                "dialect": dialect,
                "total_objects": 0,
                "healthy_count": 0,
                "warning_count": 0,
                "broken_count": 0,
                "objects": [],
            },
        )
        summary["objects"].append(entry)
        summary["total_objects"] += 1
        totals["total_objects"] += 1
        if status == "HEALTHY":
            summary["healthy_count"] += 1
            totals["healthy_count"] += 1
        elif status == "WARNING":
            summary["warning_count"] += 1
            totals["warning_count"] += 1
        else:
            summary["broken_count"] += 1
            totals["broken_count"] += 1

    last_run = None
    if last_run_row is not None:
        last_run = _serialize_run(dict(last_run_row), [])
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_objects": totals["total_objects"],
        "healthy_count": totals["healthy_count"],
        "warning_count": totals["warning_count"],
        "broken_count": totals["broken_count"],
        "last_run": last_run,
        "dialects": dialect_summaries,
        "by_dialect": dialect_summaries,
        "objects": all_objects,
    }


def list_inspection_runs(
    page: int = 1,
    page_size: int = 20,
    object_id: str | None = None,
) -> dict[str, Any]:
    """分页查询历史巡检批次与明细。"""
    current_page = max(1, int(page or 1))
    size = max(1, min(int(page_size or 20), 100))
    offset = (current_page - 1) * size
    obj_filter = str(object_id or "").strip() or None

    conn = get_meta_conn()
    try:
        if obj_filter:
            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_inspection_run r "
                "WHERE EXISTS (SELECT 1 FROM meta_inspection_item i "
                "              WHERE i.run_id = r.run_id AND i.object_id = %s)",
                (obj_filter,),
            ).fetchone()["cnt"]
            run_rows = conn.execute(
                "SELECT r.* FROM meta_inspection_run r "
                "WHERE EXISTS (SELECT 1 FROM meta_inspection_item i "
                "              WHERE i.run_id = r.run_id AND i.object_id = %s) "
                "ORDER BY r.started_at DESC, r.run_id DESC LIMIT %s OFFSET %s",
                (obj_filter, size, offset),
            ).fetchall()
        else:
            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_inspection_run"
            ).fetchone()["cnt"]
            run_rows = conn.execute(
                "SELECT * FROM meta_inspection_run "
                "ORDER BY started_at DESC, run_id DESC LIMIT %s OFFSET %s",
                (size, offset),
            ).fetchall()

        runs: list[dict[str, Any]] = []
        for run_row in run_rows:
            run = dict(run_row)
            if obj_filter:
                item_rows = conn.execute(
                    "SELECT i.*, o.obj_name FROM meta_inspection_item i "
                    "LEFT JOIN meta_data_object o ON o.obj_id = i.object_id "
                    "WHERE i.run_id = %s AND i.object_id = %s ORDER BY i.item_id",
                    (run["run_id"], obj_filter),
                ).fetchall()
            else:
                item_rows = conn.execute(
                    "SELECT i.*, o.obj_name FROM meta_inspection_item i "
                    "LEFT JOIN meta_data_object o ON o.obj_id = i.object_id "
                    "WHERE i.run_id = %s ORDER BY i.item_id",
                    (run["run_id"],),
                ).fetchall()
            runs.append(_serialize_run(run, [dict(row) for row in item_rows]))
    finally:
        conn.close()
    return {
        "runs": runs,
        "total": int(total or 0),
        "page": current_page,
        "page_size": size,
    }


def get_inspection_run(run_id: str) -> dict[str, Any]:
    """查询单个巡检批次及其明细。"""
    parsed = _parse_uuid(run_id, not_found_message=f"巡检批次不存在：{run_id}")
    conn = get_meta_conn()
    try:
        run_row = conn.execute(
            "SELECT * FROM meta_inspection_run WHERE run_id = %s", (parsed,)
        ).fetchone()
        if run_row is None:
            raise InspectionNotFoundError(f"巡检批次不存在：{run_id}")
        item_rows = conn.execute(
            "SELECT i.*, o.obj_name FROM meta_inspection_item i "
            "LEFT JOIN meta_data_object o ON o.obj_id = i.object_id "
            "WHERE i.run_id = %s ORDER BY i.item_id",
            (parsed,),
        ).fetchall()
    finally:
        conn.close()
    return _serialize_run(dict(run_row), [dict(row) for row in item_rows])


# ---------------------------------------------------------------------------
# 定时调度（INSPECTION_CRON + Redis SETNX 分布式锁）
# ---------------------------------------------------------------------------


def inspection_lock_key(minute_key: str | int) -> str:
    return f"{INSPECTION_LOCK_PREFIX}:{minute_key}"


def acquire_inspection_lock(
    minute_key: str | int, ttl_seconds: int = 300
) -> bool:
    """Redis SETNX 分布式锁：同一巡检分钟仅允许一个副本执行。"""
    key = inspection_lock_key(minute_key)
    try:
        return bool(
            redis_client.get_redis().set(
                key, "1", nx=True, ex=max(1, int(ttl_seconds))
            )
        )
    except Exception as exc:  # noqa: BLE001 - Redis 不可用时拒绝重复执行
        logger.warning("获取巡检分布式锁失败：%s", exc)
        return False


async def _scheduled_inspection_job() -> dict[str, Any] | None:
    now = datetime.now(timezone.utc)
    minute_key = now.strftime("%Y%m%d%H%M")
    if not acquire_inspection_lock(minute_key):
        logger.debug("巡检分钟 %s 已由其他实例锁定，跳过", minute_key)
        return None
    try:
        return await run_inspection(
            trigger_type="SCHEDULE", triggered_by="scheduler"
        )
    except Exception:  # noqa: BLE001 - 调度任务异常仅记录
        logger.exception("每日自动巡检任务执行失败")
        return None


# 兼容公开名称
scheduled_inspection_job = _scheduled_inspection_job


def _resolve_inspection_cron() -> str:
    cron = str(get_settings().INSPECTION_CRON or "").strip() or DEFAULT_INSPECTION_CRON
    try:
        CronTrigger.from_crontab(cron)
        return cron
    except Exception:  # noqa: BLE001
        logger.warning("非法 INSPECTION_CRON=%r，回退默认 %s", cron, DEFAULT_INSPECTION_CRON)
        return DEFAULT_INSPECTION_CRON


_SCHEDULER: AsyncIOScheduler | None = None


def start_scheduler() -> AsyncIOScheduler | None:
    """注册每日定时巡检任务（幂等，不阻塞应用启动）。"""
    global _SCHEDULER
    if _SCHEDULER is not None and getattr(_SCHEDULER, "running", False):
        return _SCHEDULER
    try:
        cron = _resolve_inspection_cron()
        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(
            _scheduled_inspection_job,
            trigger=CronTrigger.from_crontab(cron),
            id="phase3b_1_daily_inspection",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        _SCHEDULER = scheduler
    except Exception:  # noqa: BLE001 - 调度器启动失败不阻塞主服务
        logger.warning("启动巡检调度器失败", exc_info=True)
        return None
    return _SCHEDULER


def stop_scheduler() -> None:
    global _SCHEDULER
    scheduler = _SCHEDULER
    _SCHEDULER = None
    if scheduler is not None:
        try:
            scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            logger.debug("停止巡检调度器异常", exc_info=True)


def scheduler_running() -> bool:
    return _SCHEDULER is not None and bool(getattr(_SCHEDULER, "running", False))


# 兼容语义别名
start_inspection_scheduler = start_scheduler
stop_inspection_scheduler = stop_scheduler


# ---------------------------------------------------------------------------
# 治理告警通道 CRUD（Fernet 加密存储，GET 恒掩码）
# ---------------------------------------------------------------------------


def _serialize_alert_channel(row: dict[str, Any]) -> dict[str, Any]:
    webhook_masked = MASKED_SECRET if row.get("webhook_url_encrypted") else None
    sign_masked = MASKED_SECRET if row.get("sign_secret_encrypted") else None
    return {
        "channel_id": str(row.get("channel_id") or ""),
        "channel_name": str(row.get("channel_name") or ""),
        "channel_type": str(row.get("channel_type") or "mock_webhook"),
        "webhook_url": webhook_masked,
        "webhook_url_masked": webhook_masked,
        "sign_secret": sign_masked,
        "sign_secret_masked": sign_masked,
        "has_webhook_url": bool(row.get("webhook_url_encrypted")),
        "has_sign_secret": bool(row.get("sign_secret_encrypted")),
        "notify_on_broken": bool(row.get("notify_on_broken", True)),
        "notify_on_recovery": bool(row.get("notify_on_recovery", True)),
        "is_enabled": bool(row.get("is_enabled", True)),
        "updated_at": _iso(row.get("updated_at")),
    }


def _normalize_channel_type(value: Any) -> str:
    channel = str(value or "mock_webhook").strip().lower() or "mock_webhook"
    if channel not in ALLOWED_ALERT_CHANNEL_TYPES:
        raise InspectionValidationError(
            f"不支持的告警通道类型 channel_type：{value!r}"
        )
    return channel


def _load_alert_channel_row(channel_id: str) -> dict[str, Any]:
    parsed = _parse_uuid(channel_id, not_found_message=f"告警通道不存在：{channel_id}")
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_governance_alert_channel WHERE channel_id = %s",
            (parsed,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise InspectionNotFoundError(f"告警通道不存在：{channel_id}")
    return dict(row)


def list_alert_channels() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_governance_alert_channel "
            "ORDER BY updated_at DESC, channel_id"
        ).fetchall()
    finally:
        conn.close()
    return [_serialize_alert_channel(dict(row)) for row in rows]


def get_alert_channel(channel_id: str) -> dict[str, Any]:
    return _serialize_alert_channel(_load_alert_channel_row(channel_id))


def create_alert_channel(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    channel_name = str(data.get("channel_name") or "").strip()
    if not channel_name:
        raise InspectionValidationError("channel_name 不能为空")
    channel_type = _normalize_channel_type(data.get("channel_type"))
    webhook_plain = _normalize_optional_secret(data.get("webhook_url"))
    sign_plain = _normalize_optional_secret(data.get("sign_secret"))
    webhook_encrypted = encrypt_secret(webhook_plain) if webhook_plain else None
    sign_encrypted = encrypt_secret(sign_plain) if sign_plain else None
    notify_on_broken = bool(data.get("notify_on_broken", True))
    notify_on_recovery = bool(data.get("notify_on_recovery", True))
    is_enabled = bool(data.get("is_enabled", True))
    channel_id = uuid.uuid4()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO meta_governance_alert_channel "
            "(channel_id, channel_name, channel_type, webhook_url_encrypted, "
            " sign_secret_encrypted, notify_on_broken, notify_on_recovery, "
            " is_enabled, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now()) RETURNING *",
            (
                channel_id,
                channel_name,
                channel_type,
                webhook_encrypted,
                sign_encrypted,
                notify_on_broken,
                notify_on_recovery,
                is_enabled,
            ),
        ).fetchone()
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    return _serialize_alert_channel(dict(row))


def update_alert_channel(channel_id: str, payload: Any) -> dict[str, Any]:
    existing = _load_alert_channel_row(channel_id)
    data = _as_dict(payload, exclude_unset=True)
    updates: dict[str, Any] = {}
    if "channel_name" in data:
        name = str(data.get("channel_name") or "").strip()
        if not name:
            raise InspectionValidationError("channel_name 不能为空")
        updates["channel_name"] = name
    if "channel_type" in data:
        updates["channel_type"] = _normalize_channel_type(data.get("channel_type"))
    if "webhook_url" in data:
        value = data.get("webhook_url")
        if value is None:
            updates["webhook_url_encrypted"] = None
        else:
            text = str(value).strip()
            if text and text != MASKED_SECRET:
                updates["webhook_url_encrypted"] = encrypt_secret(text)
            elif text == "":
                updates["webhook_url_encrypted"] = None
    if "sign_secret" in data:
        value = data.get("sign_secret")
        if value is None:
            updates["sign_secret_encrypted"] = None
        else:
            text = str(value).strip()
            if text and text != MASKED_SECRET:
                updates["sign_secret_encrypted"] = encrypt_secret(text)
            elif text == "":
                updates["sign_secret_encrypted"] = None
    if "notify_on_broken" in data:
        updates["notify_on_broken"] = bool(data.get("notify_on_broken"))
    if "notify_on_recovery" in data:
        updates["notify_on_recovery"] = bool(data.get("notify_on_recovery"))
    if "is_enabled" in data:
        updates["is_enabled"] = bool(data.get("is_enabled"))
    if not updates:
        return _serialize_alert_channel(existing)
    set_clause = ", ".join(f"{column} = %s" for column in updates)
    set_clause = f"{set_clause}, updated_at = now()"
    params = [*updates.values(), existing["channel_id"]]
    conn = get_meta_conn()
    try:
        row = conn.execute(
            f"UPDATE meta_governance_alert_channel SET {set_clause} "
            "WHERE channel_id = %s RETURNING *",
            tuple(params),
        ).fetchone()
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    return _serialize_alert_channel(dict(row))


def delete_alert_channel(channel_id: str) -> dict[str, Any]:
    parsed = _parse_uuid(channel_id, not_found_message=f"告警通道不存在：{channel_id}")
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "DELETE FROM meta_governance_alert_channel WHERE channel_id = %s "
            "RETURNING channel_id",
            (parsed,),
        ).fetchone()
        if row is None:
            raise InspectionNotFoundError(f"告警通道不存在：{channel_id}")
        conn.commit()
    except InspectionNotFoundError:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    return {"success": True, "channel_id": str(parsed)}


async def test_alert_channel(channel_id: str) -> dict[str, Any]:
    """向指定告警通道发送一条测试卡片（Mock Webhook 投递本地 Mock Sink）。"""
    row = _load_alert_channel_row(channel_id)
    channel_type = _normalize_channel_type(row.get("channel_type"))
    webhook_url: str | None = None
    sign_secret: str | None = None
    try:
        if row.get("webhook_url_encrypted"):
            webhook_url = decrypt_secret(str(row["webhook_url_encrypted"]))
        if row.get("sign_secret_encrypted"):
            sign_secret = decrypt_secret(str(row["sign_secret_encrypted"]))
    except CryptoError as exc:
        return {
            "success": False,
            "channel_id": str(row.get("channel_id")),
            "channel_type": channel_type,
            "status": "FAILED",
            "message": "告警通道凭证解密失败",
            "error": str(exc),
        }
    title = "【治理告警通道测试】巡检告警链路联通性验证"
    card_data = im_adapter.build_card_data(
        title=title,
        caliber_card={
            "effective_date": date.today().isoformat(),
            "datasource_name": str(row.get("channel_name") or "治理告警通道"),
            "rls_scope": "GOVERNANCE",
        },
        columns=["字段", "内容"],
        rows=[
            {"字段": "通道名称", "内容": str(row.get("channel_name") or "")},
            {"字段": "通道类型", "内容": channel_type},
            {"字段": "测试状态", "内容": "链路联通正常"},
        ],
        summary="这是一条 ChatBI 元数据治理巡检告警通道测试消息。",
        snapshot_id=None,
        question=title,
    )
    result = await im_adapter.push_card(
        channel_type=channel_type,
        card_data=card_data,
        webhook_url=webhook_url,
        sign_secret=sign_secret,
        sub_id=None,
    )
    status = str(result.get("status") or "FAILED").upper()
    success = status == "SUCCESS"
    return {
        "success": success,
        "channel_id": str(row.get("channel_id")),
        "channel_type": channel_type,
        "status": status,
        "message": "测试告警发送成功" if success else "测试告警发送失败",
        "error": result.get("error"),
    }


__all__ = [
    "INSPECTION_LOCK_PREFIX",
    "DEFAULT_INSPECTION_CRON",
    "INSPECTION_TIMEOUT_SEC",
    "InspectionServiceError",
    "InspectionValidationError",
    "InspectionNotFoundError",
    "run_inspection",
    "run_inspection_now",
    "get_inspection_summary",
    "list_inspection_runs",
    "get_inspection_run",
    "sync_health_metrics",
    "inspection_lock_key",
    "acquire_inspection_lock",
    "scheduled_inspection_job",
    "start_scheduler",
    "stop_scheduler",
    "scheduler_running",
    "start_inspection_scheduler",
    "stop_inspection_scheduler",
    "list_alert_channels",
    "get_alert_channel",
    "create_alert_channel",
    "update_alert_channel",
    "delete_alert_channel",
    "test_alert_channel",
]
