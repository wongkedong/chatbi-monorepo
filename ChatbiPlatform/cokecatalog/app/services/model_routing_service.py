"""多版本 / LoRA 模型路由配置 CRUD 与快照同步服务（chatbi_meta.ai_model_route）。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import psycopg

from app.db.database import get_meta_conn
from app.models.modelops import ALLOWED_PROMPT_MODES
from app.services import meta_service

_ROUTE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class ModelRouteNotFoundError(LookupError):
    """模型路由不存在。"""


class ModelRouteValidationError(ValueError):
    """模型路由参数校验失败。"""


def _to_iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _normalize_domain_pinning(value: Any) -> list[str]:
    result: list[str] = []
    for item in value or []:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def _row_to_route(row: Any) -> dict[str, Any]:
    return {
        "route_id": str(row["route_id"]),
        "display_name": str(row.get("display_name") or ""),
        "adapter_model_name": str(row.get("adapter_model_name") or ""),
        "prompt_mode": str(row.get("prompt_mode") or "FULL"),
        "traffic_weight": int(row.get("traffic_weight") or 0),
        "domain_pinning": [str(item) for item in (row.get("domain_pinning") or [])],
        "is_fallback": bool(row.get("is_fallback")),
        "is_enabled": bool(row.get("is_enabled")),
        "description": str(row.get("description") or ""),
        "engine_mode": str(row.get("engine_mode") or "DSL").strip().upper() or "DSL",
        "sc_votes": int(row.get("sc_votes") or 1),
        "summary_model_version": (
            str(row.get("summary_model_version")).strip()
            if row.get("summary_model_version")
            else None
        ),
        "summary_enabled": bool(row.get("summary_enabled", True)),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _validate_engine_mode(value: Any) -> str:
    mode = str(value or "DSL").strip().upper()
    if mode not in {"DSL", "S2SQL", "AUTO"}:
        raise ModelRouteValidationError("engine_mode 仅支持 DSL / S2SQL / AUTO")
    return mode


def _validate_sc_votes(value: Any) -> int:
    try:
        votes = int(value)
    except (TypeError, ValueError) as exc:
        raise ModelRouteValidationError("sc_votes 必须为 1~9 的整数") from exc
    if votes < 1 or votes > 9:
        raise ModelRouteValidationError("sc_votes 必须为 1~9 的整数")
    return votes


def _validate_prompt_mode(value: Any) -> str:
    mode = str(value or "FULL").strip().upper()
    if mode not in ALLOWED_PROMPT_MODES:
        raise ModelRouteValidationError("prompt_mode 仅支持 FULL / COMPACT_LORA")
    return mode


def _validate_weight(value: Any) -> int:
    try:
        weight = int(value)
    except (TypeError, ValueError) as exc:
        raise ModelRouteValidationError("traffic_weight 必须为 0~100 的整数") from exc
    if weight < 0 or weight > 100:
        raise ModelRouteValidationError("traffic_weight 必须为 0~100 的整数")
    return weight


def _normalize_summary_model_version(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > 128:
        raise ModelRouteValidationError("summary_model_version 长度不能超过 128")
    return text


def _assert_has_enabled_fallback(conn: psycopg.Connection) -> None:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM ai_model_route "
        "WHERE is_fallback = TRUE AND is_enabled = TRUE"
    ).fetchone()
    if not row or int(row["cnt"]) < 1:
        raise ModelRouteValidationError(
            "至少需要保留一个启用的兜底路由（is_fallback=true 且 is_enabled=true）"
        )


def list_model_routes() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM ai_model_route "
            "ORDER BY is_fallback DESC, route_id ASC"
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_route(row) for row in rows]


def get_model_route(route_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM ai_model_route WHERE route_id = %s",
            (str(route_id),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise ModelRouteNotFoundError(f"模型路由不存在：{route_id}")
    return _row_to_route(row)


def create_model_route(payload: Any) -> dict[str, Any]:
    data = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else dict(payload or {})
    route_id = str(data.get("route_id") or "").strip()
    if not route_id:
        raise ModelRouteValidationError("route_id 不能为空")
    if not _ROUTE_ID_RE.match(route_id):
        raise ModelRouteValidationError("route_id 仅支持字母、数字、下划线、横线、点与冒号，长度 1~64")
    prompt_mode = _validate_prompt_mode(data.get("prompt_mode"))
    weight = _validate_weight(data.get("traffic_weight", 0))
    engine_mode = _validate_engine_mode(data.get("engine_mode"))
    sc_votes = _validate_sc_votes(data.get("sc_votes", 1))
    adapter_model_name = str(data.get("adapter_model_name") or route_id).strip()
    if not adapter_model_name:
        raise ModelRouteValidationError("adapter_model_name 不能为空")
    display_name = str(data.get("display_name") or route_id).strip() or route_id
    domain_pinning = _normalize_domain_pinning(data.get("domain_pinning"))
    is_fallback = bool(data.get("is_fallback", False))
    is_enabled = bool(data.get("is_enabled", True))
    description = str(data.get("description") or "")
    summary_model_version = _normalize_summary_model_version(
        data.get("summary_model_version")
    )
    summary_enabled = bool(data.get("summary_enabled", True))

    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM ai_model_route WHERE route_id = %s", (route_id,)
        ).fetchone()
        if existing is not None:
            raise ModelRouteValidationError(f"模型路由已存在：{route_id}")
        if is_fallback:
            conn.execute(
                "UPDATE ai_model_route SET is_fallback = FALSE, updated_at = now() "
                "WHERE is_fallback = TRUE"
            )
        row = conn.execute(
            "INSERT INTO ai_model_route "
            "(route_id, display_name, adapter_model_name, prompt_mode, traffic_weight, "
            " domain_pinning, is_fallback, is_enabled, description, engine_mode, sc_votes, "
            " summary_model_version, summary_enabled) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                route_id,
                display_name,
                adapter_model_name,
                prompt_mode,
                weight,
                domain_pinning,
                is_fallback,
                is_enabled,
                description,
                engine_mode,
                sc_votes,
                summary_model_version,
                summary_enabled,
            ),
        ).fetchone()
        _assert_has_enabled_fallback(conn)
        conn.commit()
        return _row_to_route(row)
    except (ModelRouteValidationError, psycopg.IntegrityError):
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_model_route(route_id: str, payload: Any) -> dict[str, Any]:
    if hasattr(payload, "model_fields_set"):
        raw = payload.model_dump(mode="json")
        data = {key: value for key, value in raw.items() if key in payload.model_fields_set}
    elif hasattr(payload, "model_dump"):
        data = payload.model_dump(mode="json", exclude_unset=True)
    else:
        data = dict(payload or {})

    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM ai_model_route WHERE route_id = %s FOR UPDATE",
            (str(route_id),),
        ).fetchone()
        if existing is None:
            raise ModelRouteNotFoundError(f"模型路由不存在：{route_id}")

        updates: dict[str, Any] = {}
        if "display_name" in data and data["display_name"] is not None:
            updates["display_name"] = str(data["display_name"]).strip() or str(route_id)
        if "adapter_model_name" in data and data["adapter_model_name"] is not None:
            adapter = str(data["adapter_model_name"]).strip()
            if not adapter:
                raise ModelRouteValidationError("adapter_model_name 不能为空")
            updates["adapter_model_name"] = adapter
        if "prompt_mode" in data and data["prompt_mode"] is not None:
            updates["prompt_mode"] = _validate_prompt_mode(data["prompt_mode"])
        if "traffic_weight" in data and data["traffic_weight"] is not None:
            updates["traffic_weight"] = _validate_weight(data["traffic_weight"])
        if "domain_pinning" in data and data["domain_pinning"] is not None:
            updates["domain_pinning"] = _normalize_domain_pinning(
                data["domain_pinning"]
            )
        if "is_fallback" in data and data["is_fallback"] is not None:
            new_fallback = bool(data["is_fallback"])
            updates["is_fallback"] = new_fallback
            if new_fallback:
                conn.execute(
                    "UPDATE ai_model_route SET is_fallback = FALSE, updated_at = now() "
                    "WHERE route_id <> %s AND is_fallback = TRUE",
                    (str(route_id),),
                )
        if "is_enabled" in data and data["is_enabled"] is not None:
            updates["is_enabled"] = bool(data["is_enabled"])
        if "description" in data and data["description"] is not None:
            updates["description"] = str(data["description"])
        if "engine_mode" in data and data["engine_mode"] is not None:
            updates["engine_mode"] = _validate_engine_mode(data["engine_mode"])
        if "sc_votes" in data and data["sc_votes"] is not None:
            updates["sc_votes"] = _validate_sc_votes(data["sc_votes"])
        if "summary_model_version" in data:
            updates["summary_model_version"] = _normalize_summary_model_version(
                data["summary_model_version"]
            )
        if "summary_enabled" in data and data["summary_enabled"] is not None:
            updates["summary_enabled"] = bool(data["summary_enabled"])

        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [str(route_id)]
            row = conn.execute(
                f"UPDATE ai_model_route SET {set_clause}, updated_at = now() "
                "WHERE route_id = %s RETURNING *",
                params,
            ).fetchone()
        else:
            row = existing
        _assert_has_enabled_fallback(conn)
        conn.commit()
        return _row_to_route(row)
    except ModelRouteNotFoundError:
        conn.rollback()
        raise
    except ModelRouteValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise ModelRouteValidationError(f"模型路由更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_model_route(route_id: str) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM ai_model_route WHERE route_id = %s FOR UPDATE",
            (str(route_id),),
        ).fetchone()
        if existing is None:
            raise ModelRouteNotFoundError(f"模型路由不存在：{route_id}")
        conn.execute(
            "DELETE FROM ai_model_route WHERE route_id = %s",
            (str(route_id),),
        )
        _assert_has_enabled_fallback(conn)
        conn.commit()
    except (ModelRouteNotFoundError, ModelRouteValidationError):
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def resolve_summary_model_config() -> dict[str, Any]:
    """解析 SUMMARY 阶段生效的独立模型绑定与开关（不改变主解析路由选择）。"""
    result: dict[str, Any] = {
        "summary_enabled": True,
        "summary_model_version": None,
        "route_id": None,
        "adapter_model_name": None,
    }
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT route_id, adapter_model_name, summary_model_version, summary_enabled "
            "FROM ai_model_route WHERE is_enabled = TRUE "
            "ORDER BY is_fallback DESC, traffic_weight DESC, route_id ASC LIMIT 1"
        ).fetchone()
    except Exception:  # noqa: BLE001 - 未执行 phase9 迁移时安全回退默认
        row = None
    finally:
        conn.close()
    if row is None:
        return result
    summary_model = row.get("summary_model_version")
    summary_enabled_value = row.get("summary_enabled")
    return {
        "summary_enabled": (
            True if summary_enabled_value is None else bool(summary_enabled_value)
        ),
        "summary_model_version": (
            str(summary_model).strip() if summary_model else None
        ),
        "route_id": str(row.get("route_id") or "") or None,
        "adapter_model_name": (
            str(row.get("adapter_model_name") or "") or None
        ),
    }


async def notify_model_routes_changed() -> bool:
    """路由变更后热同步 cokeai 全量快照（失败不阻断 CRUD）。"""
    return await meta_service.notify_ai_index_changed()


def resolve_engine_config(
    *,
    force_engine_mode: str | None = None,
    force_sc_votes: int | None = None,
) -> tuple[str, int]:
    """解析本次请求生效的 engine_mode 与 sc_votes（显式强制优先，否则取当前兜底路由）。"""
    engine_mode = "DSL"
    sc_votes = 1
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT engine_mode, sc_votes FROM ai_model_route "
            "WHERE is_enabled = TRUE "
            "ORDER BY is_fallback DESC, traffic_weight DESC, route_id ASC LIMIT 1"
        ).fetchone()
    except Exception:  # noqa: BLE001 - 未执行 phase8 迁移时安全回退默认 DSL/1
        row = None
    finally:
        conn.close()
    if row is not None:
        try:
            candidate_mode = str(row.get("engine_mode") or "DSL").strip().upper()
            if candidate_mode in {"DSL", "S2SQL", "AUTO"}:
                engine_mode = candidate_mode
        except Exception:  # noqa: BLE001
            pass
        try:
            candidate_votes = int(row.get("sc_votes") or 1)
            if 1 <= candidate_votes <= 9:
                sc_votes = candidate_votes
        except (TypeError, ValueError):
            pass
    if force_engine_mode is not None and str(force_engine_mode).strip():
        text = str(force_engine_mode).strip().upper()
        if text not in {"DSL", "S2SQL", "AUTO"}:
            raise ModelRouteValidationError("force_engine_mode 仅支持 DSL / S2SQL / AUTO")
        engine_mode = text
    if force_sc_votes is not None:
        sc_votes = _validate_sc_votes(force_sc_votes)
    return engine_mode, sc_votes


# ---------------------------------------------------------------------------
# 线上 AB 指标聚合（按 model_version + prompt_mode 分组）
# ---------------------------------------------------------------------------

_UP_FEEDBACK_VALUES = {"up", "like", "thumbs_up", "thumbsup", "1", "点赞", "赞"}
_DOWN_FEEDBACK_VALUES = {
    "down",
    "dislike",
    "thumbs_down",
    "thumbsdown",
    "-1",
    "点踩",
    "踩",
}


def _percentile(values: list[float], pct: float) -> float:
    """线性插值分位数（与 PostgreSQL percentile_cont 口径一致）。"""
    if not values:
        return 0.0
    ordered = sorted(float(item) for item in values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (float(pct) / 100.0)
    lower = int(position // 1)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _feedback_category(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in _UP_FEEDBACK_VALUES:
        return "UP"
    if text in _DOWN_FEEDBACK_VALUES:
        return "DOWN"
    return "OTHER" if text else "NONE"


def get_ab_metrics(
    days: int = 7,
    domain_id: str | None = None,
    baseline_version: str = "base-27b",
) -> dict[str, Any]:
    """按模型版本 + Prompt 模式聚合线上 AB 指标（请求量、成功率、点赞率、P50/P95、Token 节省率）。"""
    try:
        window_days = max(1, min(365, int(days or 7)))
    except (TypeError, ValueError):
        window_days = 7

    clauses = ["created_at >= now() - make_interval(days => %s)"]
    params: list[Any] = [window_days]
    domain_text = str(domain_id).strip() if domain_id else ""
    if domain_text:
        clauses.append(
            "EXISTS ("
            " SELECT 1 FROM jsonb_array_elements("
            "   CASE WHEN jsonb_typeof(recalled_pools) = 'array' "
            "        THEN recalled_pools ELSE '[]'::jsonb END"
            " ) AS elem "
            " WHERE elem->>'domain_id' = %s)"
        )
        params.append(domain_text)

    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT model_version, prompt_mode, engine_mode, sc_votes, status, duration_ms, "
            " prompt_tokens, completion_tokens, user_feedback "
            "FROM query_audit_log WHERE " + " AND ".join(clauses),
            params,
        ).fetchall()
    finally:
        conn.close()

    groups: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for row in rows:
        model_version = str(row.get("model_version") or "base-27b")
        prompt_mode = str(row.get("prompt_mode") or "FULL").upper()
        engine_mode = str(row.get("engine_mode") or "DSL").strip().upper() or "DSL"
        try:
            sc_votes = max(1, int(row.get("sc_votes") or 1))
        except (TypeError, ValueError):
            sc_votes = 1
        key = (model_version, prompt_mode, engine_mode, sc_votes)
        bucket = groups.setdefault(
            key,
            {
                "request_count": 0,
                "success_count": 0,
                "feedback_total": 0,
                "like_count": 0,
                "latencies": [],
                "prompt_tokens": [],
                "completion_tokens": [],
            },
        )
        bucket["request_count"] += 1
        if str(row.get("status") or "").upper() == "SUCCESS":
            bucket["success_count"] += 1
        if row.get("duration_ms") is not None:
            bucket["latencies"].append(float(row["duration_ms"]))
        if row.get("prompt_tokens") is not None:
            bucket["prompt_tokens"].append(float(row["prompt_tokens"]))
        if row.get("completion_tokens") is not None:
            bucket["completion_tokens"].append(float(row["completion_tokens"]))
        category = _feedback_category(row.get("user_feedback"))
        if category != "NONE":
            bucket["feedback_total"] += 1
            if category == "UP":
                bucket["like_count"] += 1

    metric_rows: list[dict[str, Any]] = []
    for (model_version, prompt_mode, engine_mode, sc_votes) in sorted(groups.keys()):
        bucket = groups[(model_version, prompt_mode, engine_mode, sc_votes)]
        request_count = int(bucket["request_count"])
        success_count = int(bucket["success_count"])
        feedback_total = int(bucket["feedback_total"])
        like_count = int(bucket["like_count"])
        latencies = list(bucket["latencies"])
        prompt_tokens = list(bucket["prompt_tokens"])
        completion_tokens = list(bucket["completion_tokens"])
        metric_rows.append(
            {
                "model_version": model_version,
                "prompt_mode": prompt_mode,
                "engine_mode": engine_mode,
                "sc_votes": sc_votes,
                "request_count": request_count,
                "success_count": success_count,
                "success_rate": round(success_count / request_count, 6)
                if request_count
                else 0.0,
                "feedback_total": feedback_total,
                "like_count": like_count,
                "like_rate": round(like_count / feedback_total, 6)
                if feedback_total
                else 0.0,
                "p50_latency_ms": round(_percentile(latencies, 50), 4),
                "p95_latency_ms": round(_percentile(latencies, 95), 4),
                "avg_latency_ms": round(
                    sum(latencies) / len(latencies), 4
                )
                if latencies
                else 0.0,
                "avg_prompt_tokens": round(
                    sum(prompt_tokens) / len(prompt_tokens), 4
                )
                if prompt_tokens
                else 0.0,
                "avg_completion_tokens": round(
                    sum(completion_tokens) / len(completion_tokens), 4
                )
                if completion_tokens
                else 0.0,
                "prompt_token_saving_rate": 0.0,
            }
        )

    baseline_avg: float | None = None
    for row in metric_rows:
        if row["model_version"] == baseline_version:
            baseline_avg = float(row["avg_prompt_tokens"])
            break
    if baseline_avg is None:
        for row in metric_rows:
            if row["prompt_mode"] == "FULL" and row["avg_prompt_tokens"] > 0:
                baseline_avg = float(row["avg_prompt_tokens"])
                break
    if baseline_avg is None or baseline_avg <= 0:
        baseline_avg = 0.0
    if baseline_avg > 0:
        for row in metric_rows:
            saved = (baseline_avg - float(row["avg_prompt_tokens"])) / baseline_avg
            row["prompt_token_saving_rate"] = round(saved, 6)

    return {
        "days": window_days,
        "domain_id": domain_text or None,
        "baseline_version": baseline_version,
        "rows": metric_rows,
    }
