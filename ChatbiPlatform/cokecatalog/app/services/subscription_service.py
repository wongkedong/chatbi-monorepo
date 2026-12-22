"""定时推数订阅引擎：APScheduler 分钟扫描 + Redis 分布式锁 + 严格身份还原执行。"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from croniter import croniter
from psycopg.types.json import Jsonb

from app.db import redis_client
from app.db.database import get_meta_conn
from app.models.dsl import QueryDSL
from app.security.auth import AuthUser, resolve_auth_user
from app.security.crypto import decrypt_secret, encrypt_secret
from app.services import ai_client, im_adapter, query_orchestrator, snapshot_service

logger = logging.getLogger(__name__)

ALLOWED_CHANNEL_TYPES = frozenset({"wecom", "dingtalk", "feishu", "mock_webhook"})
MASKED_SECRET = "******"
SUBSCRIPTION_LOCK_PREFIX = "chatbi:lock:sub"


class SubscriptionServiceError(RuntimeError):
    """订阅服务异常基类。"""


class SubscriptionNotFoundError(SubscriptionServiceError, LookupError):
    """订阅不存在。"""


class SubscriptionOwnershipError(SubscriptionServiceError, PermissionError):
    """无权访问/修改他人订阅。"""


class SubscriptionValidationError(SubscriptionServiceError, ValueError):
    """订阅参数或 cron 表达式非法。"""


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _parse_uuid(raw: Any) -> uuid.UUID:
    try:
        return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError) as exc:
        raise SubscriptionNotFoundError(f"订阅不存在：{raw}") from exc


def _mask_secret(value: Any) -> str | None:
    return MASKED_SECRET if value else None


def _refresh_lineage() -> None:
    """订阅写操作后自动刷新全量血缘（失败不阻断订阅主流程）。"""
    try:
        from app.services import lineage_service

        lineage_service.rebuild_lineage()
    except Exception:  # noqa: BLE001 - 血缘刷新失败不阻断订阅操作
        logger.warning("订阅变更后刷新血缘失败", exc_info=True)


def _collect_dsl_pool_ids(dsl_json: Any) -> list[str]:
    if not isinstance(dsl_json, dict) or not dsl_json:
        return []
    try:
        return list(QueryDSL.model_validate(dsl_json).collect_pool_ids())
    except Exception:  # noqa: BLE001 - DSL 不完整时退回通用递归解析
        try:
            from app.services.lineage_service import extract_pool_ids_from_dsl

            return list(extract_pool_ids_from_dsl(dsl_json))
        except Exception:  # noqa: BLE001
            return []


def _detect_degraded_dependencies(dsl_json: Any) -> list[dict[str, Any]]:
    """检查订阅 DSL 涉及语义字段是否处于熔断维护态，返回命中池信息列表。"""
    pool_ids = _collect_dsl_pool_ids(dsl_json)
    if not pool_ids:
        return []
    try:
        from app.services import meta_service

        broken_map = meta_service.get_broken_pool_map()
    except Exception:  # noqa: BLE001 - 健康态评估失败时不阻断订阅执行
        logger.warning("订阅依赖健康态评估失败", exc_info=True)
        return []
    degraded: list[dict[str, Any]] = []
    for pool_id in pool_ids:
        info = broken_map.get(pool_id)
        if not info:
            continue
        degraded.append(
            {
                "pool_id": str(pool_id),
                "pool_name": str(info.get("pool_name") or pool_id),
                "synonyms": [str(item) for item in (info.get("synonyms") or [])],
                "domain_id": str(info.get("domain_id") or ""),
                "reason": str(info.get("reason") or "语义字段已熔断维护"),
            }
        )
    return degraded


def _validate_cron(cron_expr: Any) -> str:
    text = str(cron_expr or "").strip()
    if not text:
        raise SubscriptionValidationError("cron_expr 不能为空")
    try:
        valid = croniter.is_valid(text)
        if not valid:
            raise ValueError("invalid cron")
        croniter(text)
    except Exception as exc:  # noqa: BLE001
        raise SubscriptionValidationError(f"非法 cron_expr：{cron_expr!r}") from exc
    return text


def _normalize_channel(channel_type: Any) -> str:
    text = str(channel_type or "mock_webhook").strip().lower() or "mock_webhook"
    if text not in ALLOWED_CHANNEL_TYPES:
        raise SubscriptionValidationError(
            f"不支持的推送渠道 channel_type：{channel_type!r}"
        )
    return text


def _normalize_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def serialize_subscription(row: dict[str, Any]) -> dict[str, Any]:
    roles = row.get("owner_roles_json") or []
    attrs = row.get("owner_attrs_json") or {}
    webhook_masked = _mask_secret(row.get("webhook_url_encrypted"))
    sign_masked = _mask_secret(row.get("sign_secret_encrypted"))
    return {
        "sub_id": str(row["sub_id"]),
        "owner_user_id": str(row["owner_user_id"]),
        "owner_roles": _json_safe(list(roles) if isinstance(roles, (list, tuple)) else roles),
        "owner_attrs": _json_safe(attrs),
        "sub_name": str(row.get("sub_name") or ""),
        "question": str(row.get("question") or ""),
        "dsl_json": _json_safe(row.get("dsl_json")),
        "cron_expr": str(row.get("cron_expr") or ""),
        "channel_type": str(row.get("channel_type") or "mock_webhook"),
        "webhook_url": webhook_masked,
        "webhook_url_masked": webhook_masked,
        "sign_secret": sign_masked,
        "sign_secret_masked": sign_masked,
        "has_webhook_url": bool(row.get("webhook_url_encrypted")),
        "has_sign_secret": bool(row.get("sign_secret_encrypted")),
        "is_enabled": bool(row.get("is_enabled")),
        "last_run_at": _json_safe(row.get("last_run_at")),
        "last_status": row.get("last_status"),
        "created_at": _json_safe(row.get("created_at")),
        "updated_at": _json_safe(row.get("updated_at")),
    }


def serialize_run_log(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": int(row["run_id"]),
        "sub_id": str(row["sub_id"]),
        "snapshot_id": str(row["snapshot_id"]) if row.get("snapshot_id") else None,
        "trigger_type": str(row.get("trigger_type") or "SCHEDULED"),
        "row_count": int(row.get("row_count") or 0),
        "push_status": str(row.get("push_status") or "PENDING"),
        "error_msg": row.get("error_msg"),
        "latency_ms": int(row["latency_ms"]) if row.get("latency_ms") is not None else None,
        "executed_at": _json_safe(row.get("executed_at")),
    }


def _load_row(sub_id: str | uuid.UUID) -> dict[str, Any]:
    parsed_id = sub_id if isinstance(sub_id, uuid.UUID) else _parse_uuid(sub_id)
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_subscription WHERE sub_id = %s", (parsed_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SubscriptionNotFoundError(f"订阅不存在：{sub_id}")
    return dict(row)


def _check_access(row: dict[str, Any], user: AuthUser | dict[str, Any] | str) -> AuthUser:
    auth_user = resolve_auth_user(user)
    if str(row.get("owner_user_id")) != auth_user.user_id and not auth_user.has_role("ADMIN"):
        raise SubscriptionOwnershipError("无权访问或操作他人订阅")
    return auth_user


def _owner_auth_from_row(row: dict[str, Any]) -> AuthUser:
    """严格按订阅落库身份重建 AuthUser，严禁以管理员身份代查。"""
    user_id = str(row.get("owner_user_id") or "")
    roles_raw = row.get("owner_roles_json") or []
    attrs_raw = row.get("owner_attrs_json") or {}
    roles = [str(role) for role in roles_raw] if isinstance(roles_raw, (list, tuple)) else []
    attrs = dict(attrs_raw) if isinstance(attrs_raw, dict) else {}
    return AuthUser(
        user_id=user_id,
        username=user_id,
        display_name=user_id,
        roles=roles,
        attributes=attrs,
        description="订阅归属用户身份（后台任务复用，严禁提权）",
    )


def create_subscription(
    user: AuthUser | dict[str, Any] | str,
    payload: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    auth_user = resolve_auth_user(user)
    data: dict[str, Any] = {}
    if isinstance(payload, dict):
        data.update(payload)
    data.update(kwargs)

    sub_name = str(data.get("sub_name") or "").strip()
    question = str(data.get("question") or "").strip()
    if not sub_name:
        raise SubscriptionValidationError("sub_name 不能为空")
    if not question:
        raise SubscriptionValidationError("question 不能为空")
    cron_expr = _validate_cron(data.get("cron_expr"))
    channel_type = _normalize_channel(data.get("channel_type"))
    dsl_json = data.get("dsl_json")
    if dsl_json is not None and not isinstance(dsl_json, dict):
        raise SubscriptionValidationError("dsl_json 必须为 JSON 对象")
    webhook_plain = _normalize_optional_str(data.get("webhook_url"))
    sign_plain = _normalize_optional_str(data.get("sign_secret"))
    webhook_encrypted = encrypt_secret(webhook_plain) if webhook_plain else None
    sign_encrypted = encrypt_secret(sign_plain) if sign_plain else None
    is_enabled = bool(data.get("is_enabled", True))
    sub_id = uuid.uuid4()

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO meta_subscription "
            "(sub_id, owner_user_id, owner_roles_json, owner_attrs_json, sub_name, "
            " question, dsl_json, cron_expr, channel_type, webhook_url_encrypted, "
            " sign_secret_encrypted, is_enabled) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                sub_id,
                auth_user.user_id,
                Jsonb(_json_safe(list(auth_user.roles))),
                Jsonb(_json_safe(dict(auth_user.attributes))),
                sub_name,
                question,
                Jsonb(_json_safe(dsl_json)) if dsl_json is not None else None,
                cron_expr,
                channel_type,
                webhook_encrypted,
                sign_encrypted,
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
    _refresh_lineage()
    return serialize_subscription(dict(row))


def list_subscriptions(
    user: AuthUser | dict[str, Any] | str,
) -> list[dict[str, Any]]:
    auth_user = resolve_auth_user(user)
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_subscription WHERE owner_user_id = %s "
            "ORDER BY created_at DESC, sub_id DESC",
            (auth_user.user_id,),
        ).fetchall()
    finally:
        conn.close()
    return [serialize_subscription(dict(row)) for row in rows]


def get_subscription(
    sub_id: str,
    user: AuthUser | dict[str, Any] | str,
) -> dict[str, Any]:
    row = _load_row(sub_id)
    _check_access(row, user)
    return serialize_subscription(row)


def update_subscription(
    sub_id: str,
    user: AuthUser | dict[str, Any] | str,
    payload: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    row = _load_row(sub_id)
    _check_access(row, user)
    data: dict[str, Any] = {}
    if isinstance(payload, dict):
        data.update(payload)
    data.update(kwargs)
    if not data:
        return serialize_subscription(row)

    updates: dict[str, Any] = {}
    if "sub_name" in data:
        name = str(data.get("sub_name") or "").strip()
        if not name:
            raise SubscriptionValidationError("sub_name 不能为空")
        updates["sub_name"] = name
    if "question" in data:
        q = str(data.get("question") or "").strip()
        if not q:
            raise SubscriptionValidationError("question 不能为空")
        updates["question"] = q
    if "dsl_json" in data:
        dsl_json = data.get("dsl_json")
        if dsl_json is not None and not isinstance(dsl_json, dict):
            raise SubscriptionValidationError("dsl_json 必须为 JSON 对象")
        updates["dsl_json"] = (
            Jsonb(_json_safe(dsl_json)) if dsl_json is not None else None
        )
    if "cron_expr" in data:
        updates["cron_expr"] = _validate_cron(data.get("cron_expr"))
    if "channel_type" in data:
        updates["channel_type"] = _normalize_channel(data.get("channel_type"))
    if "webhook_url" in data:
        plain = _normalize_optional_str(data.get("webhook_url"))
        if plain and plain != MASKED_SECRET:
            updates["webhook_url_encrypted"] = encrypt_secret(plain)
    if "sign_secret" in data:
        plain = _normalize_optional_str(data.get("sign_secret"))
        if plain and plain != MASKED_SECRET:
            updates["sign_secret_encrypted"] = encrypt_secret(plain)
    if "is_enabled" in data:
        updates["is_enabled"] = bool(data.get("is_enabled"))

    if not updates:
        return serialize_subscription(row)
    set_clauses = [f"{column} = %s" for column in updates]
    set_clauses.append("updated_at = now()")
    params: list[Any] = list(updates.values())
    params.append(_parse_uuid(sub_id))
    conn = get_meta_conn()
    try:
        updated = conn.execute(
            f"UPDATE meta_subscription SET {', '.join(set_clauses)} "
            "WHERE sub_id = %s RETURNING *",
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
    _refresh_lineage()
    return serialize_subscription(dict(updated))


def delete_subscription(
    sub_id: str,
    user: AuthUser | dict[str, Any] | str,
) -> dict[str, Any]:
    row = _load_row(sub_id)
    _check_access(row, user)
    parsed_id = _parse_uuid(sub_id)
    conn = get_meta_conn()
    try:
        conn.execute("DELETE FROM meta_subscription WHERE sub_id = %s", (parsed_id,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    _refresh_lineage()
    return {"success": True, "sub_id": str(parsed_id)}


def toggle_subscription(
    sub_id: str,
    user: AuthUser | dict[str, Any] | str,
    is_enabled: bool | None = None,
) -> dict[str, Any]:
    row = _load_row(sub_id)
    _check_access(row, user)
    target = (not bool(row.get("is_enabled"))) if is_enabled is None else bool(is_enabled)
    return update_subscription(sub_id, user, is_enabled=target)


def list_subscription_logs(
    sub_id: str,
    user: AuthUser | dict[str, Any] | str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    row = _load_row(sub_id)
    _check_access(row, user)
    parsed_id = _parse_uuid(sub_id)
    conn = get_meta_conn()
    try:
        logs = conn.execute(
            "SELECT * FROM subscription_run_log WHERE sub_id = %s "
            "ORDER BY executed_at DESC, run_id DESC LIMIT %s",
            (parsed_id, max(1, min(int(limit), 200))),
        ).fetchall()
    finally:
        conn.close()
    return [serialize_run_log(dict(item)) for item in logs]


def _insert_run_log(
    sub_id: uuid.UUID,
    snapshot_id: uuid.UUID | str | None,
    trigger_type: str,
    row_count: int,
    push_status: str,
    error_msg: str | None,
    latency_ms: int,
    executed_at: datetime | None = None,
) -> dict[str, Any]:
    snap_uuid: uuid.UUID | None = None
    if snapshot_id:
        try:
            snap_uuid = (
                snapshot_id
                if isinstance(snapshot_id, uuid.UUID)
                else uuid.UUID(str(snapshot_id))
            )
        except (TypeError, ValueError):
            snap_uuid = None
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO subscription_run_log "
            "(sub_id, snapshot_id, trigger_type, row_count, push_status, error_msg, "
            " latency_ms, executed_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                sub_id,
                snap_uuid,
                trigger_type,
                int(row_count),
                push_status,
                error_msg,
                int(latency_ms),
                executed_at or datetime.now(timezone.utc),
            ),
        ).fetchone()
        conn.execute(
            "UPDATE meta_subscription SET last_run_at = now(), last_status = %s, "
            "updated_at = now() WHERE sub_id = %s",
            (push_status, sub_id),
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
    return serialize_run_log(dict(row))


async def _deliver_subscription_card(
    sub_row: dict[str, Any],
    snapshot_data: dict[str, Any],
) -> tuple[str, str | None]:
    """通过统一 im_adapter 推卡：mock_webhook 投递本地 Mock Sink。"""
    question = str(sub_row.get("question") or "")
    title = str(sub_row.get("sub_name") or question or "ChatBI 定时推数").strip()
    card_data = im_adapter.build_card_data(
        title=title,
        caliber_card=snapshot_data.get("caliber_card") or {},
        columns=snapshot_data.get("columns") or [],
        rows=snapshot_data.get("rows") or [],
        summary=snapshot_data.get("summary") or "",
        snapshot_id=snapshot_data.get("snapshot_id"),
        question=question,
    )
    webhook_url = None
    sign_secret = None
    try:
        if sub_row.get("webhook_url_encrypted"):
            webhook_url = decrypt_secret(str(sub_row["webhook_url_encrypted"]))
        if sub_row.get("sign_secret_encrypted"):
            sign_secret = decrypt_secret(str(sub_row["sign_secret_encrypted"]))
    except Exception as exc:  # noqa: BLE001
        return "FAILED", f"订阅推送密钥解密失败：{exc}"
    result = await im_adapter.push_card(
        channel_type=str(sub_row.get("channel_type") or "mock_webhook"),
        card_data=card_data,
        webhook_url=webhook_url,
        sign_secret=sign_secret,
        sub_id=str(sub_row.get("sub_id") or ""),
    )
    status = str(result.get("status") or "FAILED").upper()
    if status == "SUCCESS":
        return "SUCCESS", None
    return "FAILED", str(result.get("error") or "IM 推卡失败")


async def _execute_dsl_with_identity(
    dsl: QueryDSL,
    owner_user: AuthUser,
    question: str,
    trace_id: str,
) -> dict[str, Any]:
    """按订阅保存的 DSL 直接执行（强注入 RLS + 脱敏 + 图表 + 摘要 + 快照）。"""
    dsl_payload = dsl.model_dump(mode="json")
    if dsl.status == "COMPLEX_ANALYSIS":
        execution = await query_orchestrator._execute_complex_analysis(
            dsl, owner_user, question
        )
        columns = list(execution["columns"])
        rows = [dict(row) for row in execution["rows"]]
        caliber_card = execution["caliber_card"]
        chart_spec = execution.get("chart_spec")
        analysis_mode = str(execution.get("analysis_mode") or "PYTHON_SANDBOX")
        sandbox_code = execution.get("sandbox_code")
    elif dsl.status == "READY":
        execution = query_orchestrator._execute_ready_query(dsl, owner_user, [])
        columns = list(execution["columns"])
        rows = [dict(row) for row in execution["rows"]]
        caliber_card = execution["caliber_card"]
        analysis_mode = "SQL"
        sandbox_code = None
        chart_spec = await query_orchestrator._recommend_chart_spec(
            question, columns, rows, caliber_card
        )
    else:
        raise SubscriptionValidationError(
            f"订阅 DSL 状态不可执行：{dsl.status}"
        )

    try:
        summary = await ai_client.generate_nlg_summary(
            trace_id=trace_id,
            question=question,
            caliber_card=caliber_card,
            columns=columns,
            rows=rows,
        )
    except Exception as exc:  # noqa: BLE001 - 摘要失败不阻断推数
        logger.warning("订阅摘要生成失败，使用兜底摘要：%s", exc)
        summary = f"本次订阅查询共返回 {len(rows)} 条结果。"

    snapshot = snapshot_service.create_snapshot(
        owner_user.user_id,
        question,
        dsl_payload,
        caliber_card,
        columns,
        rows,
        chart_spec,
        summary,
        analysis_mode,
        sandbox_code,
    )
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "caliber_card": caliber_card,
        "chart_spec": chart_spec,
        "summary": summary,
        "snapshot_id": snapshot["snapshot_id"],
        "snapshot": snapshot,
        "analysis_mode": analysis_mode,
        "sandbox_code": sandbox_code,
    }


async def execute_subscription(
    sub_id: str,
    trigger_type: str = "MANUAL",
    now: datetime | None = None,
) -> dict[str, Any]:
    """执行一次订阅（严格使用落库 owner 身份），写入快照与运行日志。"""
    started = time.perf_counter()
    row = _load_row(sub_id)
    parsed_id = _parse_uuid(sub_id)
    owner_user = _owner_auth_from_row(row)
    question = str(row.get("question") or "")
    trace_id = uuid.uuid4().hex

    # Phase 3B-1：执行前检查依赖语义字段健康态，熔断时阻断推数并记录治理失败日志
    degraded_pools = _detect_degraded_dependencies(row.get("dsl_json"))
    if degraded_pools:
        latency_ms = int((time.perf_counter() - started) * 1000)
        log = _insert_run_log(
            parsed_id,
            None,
            str(trigger_type or "MANUAL").upper(),
            0,
            "FAILED",
            "依赖指标已熔断维护",
            latency_ms,
            now,
        )
        return {
            "success": False,
            "sub_id": str(parsed_id),
            "trigger_type": str(trigger_type or "MANUAL").upper(),
            "run_id": log["run_id"],
            "snapshot_id": None,
            "row_count": 0,
            "push_status": "FAILED",
            "error_msg": "依赖指标已熔断维护",
            "latency_ms": latency_ms,
            "columns": [],
            "rows": [],
            "chart_spec": None,
            "summary": "依赖指标已熔断维护，本次推数已阻断",
            "analysis_mode": "SQL",
            "sandbox_code": None,
            "log": log,
            "degraded_pools": degraded_pools,
        }

    snapshot_id: str | None = None
    columns: list[str] = []
    rows: list[dict[str, Any]] = []
    chart_spec: dict[str, Any] | None = None
    summary = ""
    analysis_mode = "SQL"
    sandbox_code: str | None = None
    push_status = "SUCCESS"
    error_msg: str | None = None

    try:
        dsl_json = row.get("dsl_json")
        if isinstance(dsl_json, dict) and dsl_json:
            dsl = QueryDSL.model_validate(dsl_json)
            execution = await _execute_dsl_with_identity(
                dsl, owner_user, question, trace_id
            )
            columns = execution["columns"]
            rows = execution["rows"]
            chart_spec = execution["chart_spec"]
            summary = execution["summary"]
            snapshot_id = execution["snapshot_id"]
            analysis_mode = execution["analysis_mode"]
            sandbox_code = execution["sandbox_code"]
            snapshot_data = execution["snapshot"]
        else:
            response = await query_orchestrator.ask(question, owner_user)
            if response.status != "SUCCESS":
                raise RuntimeError(response.error or response.summary or "订阅执行失败")
            columns = list(response.columns)
            rows = [dict(item) for item in response.rows]
            chart_spec = response.chart_spec
            summary = response.summary
            snapshot_id = response.snapshot_id
            analysis_mode = response.analysis_mode
            sandbox_code = response.sandbox_code
            snapshot_data = {
                "snapshot_id": snapshot_id,
                "columns": columns,
                "rows": rows,
                "chart_spec": chart_spec,
                "summary": summary,
                "caliber_card": response.caliber_card or {},
            }
            if snapshot_id is None:
                snapshot = snapshot_service.create_snapshot(
                    owner_user.user_id,
                    question,
                    row.get("dsl_json"),
                    response.caliber_card,
                    columns,
                    rows,
                    chart_spec,
                    summary,
                    analysis_mode,
                    sandbox_code,
                )
                snapshot_id = snapshot["snapshot_id"]
                snapshot_data = snapshot

        push_status, error_msg = await _deliver_subscription_card(row, snapshot_data)
    except Exception as exc:  # noqa: BLE001 - 订阅失败写入运行日志
        logger.warning("订阅 %s 执行失败：%s", sub_id, exc)
        push_status = "FAILED"
        error_msg = str(exc)
        rows = []

    latency_ms = int((time.perf_counter() - started) * 1000)
    log = _insert_run_log(
        parsed_id,
        snapshot_id,
        str(trigger_type or "MANUAL").upper(),
        len(rows),
        push_status,
        error_msg,
        latency_ms,
        now,
    )
    return {
        "success": push_status == "SUCCESS",
        "sub_id": str(parsed_id),
        "trigger_type": str(trigger_type or "MANUAL").upper(),
        "run_id": log["run_id"],
        "snapshot_id": snapshot_id,
        "row_count": len(rows),
        "push_status": push_status,
        "error_msg": error_msg,
        "latency_ms": latency_ms,
        "columns": columns,
        "rows": rows,
        "chart_spec": chart_spec,
        "summary": summary,
        "analysis_mode": analysis_mode,
        "sandbox_code": sandbox_code,
        "log": log,
    }


async def run_subscription_now(
    sub_id: str,
    user: AuthUser | dict[str, Any] | str,
    now: datetime | None = None,
) -> dict[str, Any]:
    row = _load_row(sub_id)
    _check_access(row, user)
    return await execute_subscription(sub_id, trigger_type="MANUAL", now=now)


run_now = run_subscription_now
run_subscription = run_subscription_now


# ---------------------------------------------------------------------------
# APScheduler 分钟扫描 + Redis SETNX 分布式锁
# ---------------------------------------------------------------------------


def is_cron_due(cron_expr: str, now: datetime) -> bool:
    try:
        if not croniter.is_valid(str(cron_expr or "").strip()):
            return False
        minute = now.replace(second=0, microsecond=0)
        return bool(croniter.match(str(cron_expr).strip(), minute))
    except Exception:  # noqa: BLE001
        return False


def subscription_lock_key(sub_id: str, minute: str | int) -> str:
    return f"{SUBSCRIPTION_LOCK_PREFIX}:{sub_id}:{minute}"


def acquire_subscription_lock(
    sub_id: str, minute: str | int, ttl_seconds: int = 120
) -> bool:
    """Redis SETNX 分布式锁：同一订阅同一分钟仅允许一个实例执行。"""
    key = subscription_lock_key(sub_id, minute)
    try:
        return bool(
            redis_client.get_redis().set(
                key, "1", nx=True, ex=max(1, int(ttl_seconds))
            )
        )
    except Exception as exc:  # noqa: BLE001 - Redis 不可用时拒绝重复执行
        logger.warning("获取订阅分布式锁失败：%s", exc)
        return False


async def scan_due_subscriptions(
    now: datetime | None = None,
    *,
    use_lock: bool = True,
) -> list[dict[str, Any]]:
    """扫描当前分钟到期的启用订阅并串行执行（供 APScheduler 每分钟调用）。"""
    current = now or datetime.now(timezone.utc)
    minute_key = current.strftime("%Y%m%d%H%M")
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_subscription WHERE is_enabled = TRUE "
            "ORDER BY created_at ASC"
        ).fetchall()
    finally:
        conn.close()
    results: list[dict[str, Any]] = []
    for row in rows:
        sub_id = str(row["sub_id"])
        cron_expr = str(row.get("cron_expr") or "")
        if not is_cron_due(cron_expr, current):
            continue
        if use_lock and not acquire_subscription_lock(sub_id, minute_key):
            logger.debug("订阅 %s 在分钟 %s 已由其他实例锁定，跳过", sub_id, minute_key)
            continue
        try:
            results.append(
                await execute_subscription(
                    sub_id, trigger_type="SCHEDULED", now=current
                )
            )
        except Exception:  # noqa: BLE001 - 单个订阅异常不影响其他订阅
            logger.exception("调度执行订阅 %s 失败", sub_id)
    return results


async def _scheduled_scan_job() -> None:
    await scan_due_subscriptions()


_SCHEDULER: AsyncIOScheduler | None = None


def start_scheduler() -> AsyncIOScheduler | None:
    """启动分钟级订阅扫描调度器（幂等，不阻塞应用启动）。"""
    global _SCHEDULER
    if _SCHEDULER is not None and getattr(_SCHEDULER, "running", False):
        return _SCHEDULER
    try:
        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(
            _scheduled_scan_job,
            trigger="interval",
            minutes=1,
            id="phase3a_subscription_scan",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        _SCHEDULER = scheduler
    except Exception:  # noqa: BLE001 - 调度器启动失败不阻塞主服务
        logger.warning("启动订阅调度器失败", exc_info=True)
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
            logger.debug("停止订阅调度器异常", exc_info=True)


def scheduler_running() -> bool:
    return _SCHEDULER is not None and bool(getattr(_SCHEDULER, "running", False))


__all__ = [
    "ALLOWED_CHANNEL_TYPES",
    "MASKED_SECRET",
    "SubscriptionServiceError",
    "SubscriptionNotFoundError",
    "SubscriptionOwnershipError",
    "SubscriptionValidationError",
    "serialize_subscription",
    "serialize_run_log",
    "create_subscription",
    "list_subscriptions",
    "get_subscription",
    "update_subscription",
    "delete_subscription",
    "toggle_subscription",
    "list_subscription_logs",
    "execute_subscription",
    "run_subscription_now",
    "run_now",
    "run_subscription",
    "is_cron_due",
    "subscription_lock_key",
    "acquire_subscription_lock",
    "scan_due_subscriptions",
    "start_scheduler",
    "stop_scheduler",
    "scheduler_running",
]
