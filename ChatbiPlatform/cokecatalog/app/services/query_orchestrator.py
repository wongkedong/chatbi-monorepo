"""端到端问数编排：cokeai 召回/解析 -> PG 确定性路由/编译 -> 只读执行 -> 流式 NLG -> 审计。"""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db import redis_client
from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.models.dsl import QueryDSL
from app.models.meta import AskResponse
from app.security.auth import AuthUser, resolve_auth_user
from app.observability import observe_llm_latency, observe_query, observe_sql_exec
from app.services import (
    ai_client,
    business_rule_engine as rule_engine,
    companion_agg_service,
    diagnosis_service,
    dict_translator,
    masking_service,
    memory_feedback_service,
    model_routing_service,
    result_profiler,
    sandbox_client,
    s2sql_translator,
    session_service,
    snapshot_service,
    summary_verifier,
)
from app.services.sql_compiler import CompileError, compile_sql
from app.services.sql_router import (
    CrossDatasourceNotSupportedError,
    DegradedMetricError,
    RoutingError,
    UnrelatedEntitiesError,
    route_query,
)

logger = logging.getLogger(__name__)


class FeedbackNotFoundError(LookupError):
    """trace_id 对应的审计日志不存在。"""


class FeedbackValidationError(ValueError):
    """反馈值非法。"""


class ParseArtifactNotFoundError(LookupError):
    """两段式解析产物不存在（query_id + parse_id 未命中）。"""


class ParseArtifactForbiddenError(PermissionError):
    """当前登录用户与解析产物归属用户不一致。"""


class ParseArtifactNotExecutableError(ValueError):
    """解析产物当前状态/内容不可执行（如澄清态或缺少物理 SQL）。"""


def _duration_ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


async def _record_success_memory(
    question: str,
    engine_mode: str,
    dsl_payload: dict[str, Any] | None,
    corrected_s2sql: str | None,
    row_count: int,
) -> None:
    """成功返回有效结果后异步写入脱敏 PENDING 候选记忆（失败不影响主链路）。"""
    if int(row_count or 0) <= 0:
        return
    try:
        await memory_feedback_service.record_memory_candidate(
            question,
            engine_mode,
            dsl_payload or {},
            corrected_s2sql,
        )
    except Exception:  # noqa: BLE001
        logger.warning("写入脱敏候选记忆失败（不影响问数主链路）", exc_info=True)


# ---------------------------------------------------------------------------
# Phase 5A：SSE 5 步标准业务阶段富事件
# ---------------------------------------------------------------------------

STAGE_TITLES: dict[str, tuple[int, str]] = {
    "SEMANTIC_PARSE": (1, "理解问题与上下文"),
    "ROUTE_AND_GUARD": (2, "锁定数据表与防错路由"),
    "CALIBER_AND_AUTH": (3, "校验时间基准与数据权限"),
    "DATA_EXECUTION": (4, "安全执行数仓查询"),
    "VISUAL_AND_EXPLAIN": (5, "生成图表与白盒解读"),
}

# 向后兼容旧前端阶段枚举（旧测试断言前三个 step 依次为解析/编译/执行）
_LEGACY_STAGE_STEPS: dict[tuple[str, str], str] = {
    ("SEMANTIC_PARSE", "running"): "PARSING_DSL",
    ("SEMANTIC_PARSE", "done"): "COMPILING_SQL",
    ("SEMANTIC_PARSE", "branch"): "COMPILING_SQL",
    ("ROUTE_AND_GUARD", "running"): "EXECUTING_SQL",
    ("ROUTE_AND_GUARD", "done"): "EXECUTING_SQL",
    ("ROUTE_AND_GUARD", "branch"): "EXECUTING_SQL",
    ("CALIBER_AND_AUTH", "running"): "EXECUTING_SQL",
    ("CALIBER_AND_AUTH", "done"): "EXECUTING_SQL",
    ("CALIBER_AND_AUTH", "branch"): "EXECUTING_SQL",
    ("DATA_EXECUTION", "running"): "EXECUTING_SQL",
    ("DATA_EXECUTION", "done"): "EXECUTING_SQL",
    ("DATA_EXECUTION", "branch"): "EXECUTING_SQL",
    ("VISUAL_AND_EXPLAIN", "running"): "GENERATING_SUMMARY",
    ("VISUAL_AND_EXPLAIN", "done"): "GENERATING_SUMMARY",
    ("VISUAL_AND_EXPLAIN", "branch"): "GENERATING_SUMMARY",
}

_DIALECT_LABELS = {
    "postgres": ("PostgreSQL", "PG"),
    "postgresql": ("PostgreSQL", "PG"),
    "pg": ("PostgreSQL", "PG"),
    "mysql": ("MySQL", "MySQL"),
    "mariadb": ("MariaDB", "MariaDB"),
    "clickhouse": ("ClickHouse", "ClickHouse"),
    "ch": ("ClickHouse", "ClickHouse"),
}

_CHART_TYPE_LABELS = {
    "bar": "柱状图",
    "line": "折线图",
    "pie": "饼图",
    "combo": "双轴组合图",
    "kpi": "指标卡",
    "table_only": "明细表格",
}


def _emit_stage(
    step_key: str,
    step_index: int,
    title: str,
    status: str,
    summary: str,
    latency_ms: int = 0,
    branch_badge: str | None = None,
    detail_tags: list[str] | None = None,
    rewritten_question: str | None = None,
    recall_trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """统一构造 event: stage 富负载，并保留旧字段 step/stage/message 兼容。"""
    normalized_status = str(status or "done").strip().lower() or "done"
    legacy_step = _LEGACY_STAGE_STEPS.get((step_key, normalized_status)) or (
        _LEGACY_STAGE_STEPS.get((step_key, "done")) or step_key
    )
    message = str(summary or title or "")
    tags = [str(tag) for tag in (detail_tags or []) if str(tag).strip()]
    payload: dict[str, Any] = {
        # 旧字段（向后兼容既有 E2E / 前端 StageProgress）
        "step": legacy_step,
        "stage": legacy_step,
        "message": message,
        # 5 步富阶段字段
        "step_key": step_key,
        "step_index": int(step_index),
        "title": title,
        "status": normalized_status,
        "summary": message,
        "latency_ms": max(0, int(latency_ms or 0)),
        "branch_badge": branch_badge,
        "detail_tags": tags,
    }
    if rewritten_question is not None:
        payload["rewritten_question"] = str(rewritten_question)
    if recall_trace is not None:
        payload["recall_trace"] = recall_trace
        payload["execution_trace"] = {"recall_trace": recall_trace}
    return payload


def _empty_recall_trace() -> dict[str, Any]:
    return {
        "entities": [],
        "field_groups": [],
        "fields": [],
        "value_groundings": [],
        "business_rules": [],
        "filtered_noise": {"count": 0, "samples": []},
    }


def _normalize_recall_trace(raw: Any) -> dict[str, Any]:
    base = _empty_recall_trace()
    if not isinstance(raw, dict):
        return base
    for key in ("entities", "field_groups", "fields", "value_groundings", "business_rules"):
        value = raw.get(key)
        if isinstance(value, list):
            base[key] = value
    noise = raw.get("filtered_noise")
    if isinstance(noise, dict):
        samples = noise.get("samples")
        try:
            count = int(noise.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        base["filtered_noise"] = {
            "count": count,
            "samples": list(samples) if isinstance(samples, list) else [],
        }
    return base


def _extract_recall_trace(extras: dict[str, Any] | None) -> dict[str, Any]:
    payload = extras or {}
    return _normalize_recall_trace(payload.get("recall_trace"))


def _route_stage_payload(plan: Any) -> tuple[str, str | None, list[str]]:
    """生成 ROUTE_AND_GUARD 阶段摘要、分支徽章与细节标签。"""
    dialect = str(getattr(plan, "dialect", "postgres") or "postgres").lower()
    dialect_label, dialect_short = _DIALECT_LABELS.get(
        dialect, (dialect.upper() or "PostgreSQL", dialect.upper() or "PG")
    )
    objects = list(getattr(plan, "objects", None) or [])
    joins = list(getattr(plan, "joins", None) or [])
    object_count = len(objects)
    requires_pre_agg = bool(getattr(plan, "requires_pre_agg", False))
    failover_notes = list(getattr(plan, "failover_notes", None) or [])
    is_downgraded = bool(getattr(plan, "is_downgraded", False))

    if failover_notes:
        branch_badge = "故障转移"
    elif requires_pre_agg:
        branch_badge = "N:M 防膨胀"
    else:
        branch_badge = None

    summary_parts = [f"锁定 {dialect_short} {object_count} 张表"]
    if requires_pre_agg:
        summary_parts.append("启用 N:M 防重复计算")
    elif failover_notes:
        summary_parts.append("启用主备故障转移")
    elif is_downgraded:
        summary_parts.append("单表最小覆盖免关联")
    elif joins:
        summary_parts.append(f"{len(joins)} 步安全关联")
    else:
        summary_parts.append("直连目标表")

    tags = [dialect_label, f"{object_count}张表关联" if object_count > 1 else "单表直查"]
    if requires_pre_agg:
        tags.append("先聚合防膨胀")
    if failover_notes:
        tags.append(f"故障转移 {len(failover_notes)} 项")
    return " · ".join(summary_parts), branch_badge, tags


def _caliber_stage_payload(
    caliber_card: dict[str, Any] | None,
) -> tuple[str, str | None, list[str]]:
    """生成 CALIBER_AND_AUTH 阶段摘要、分支徽章与细节标签。"""
    card = caliber_card or {}
    effective_date = str(card.get("effective_date") or "最新交易日")
    rls_scope = str(card.get("rls_scope") or "ALL")
    notes = [str(item) for item in (card.get("notes") or [])]
    waterline_aligned = any("水位线对齐" in note for note in notes)

    if waterline_aligned:
        branch_badge = "水位线对齐"
    elif rls_scope and rls_scope != "ALL":
        branch_badge = "RLS 隔离"
    else:
        branch_badge = None

    rls_hint = "全量数据权限" if rls_scope == "ALL" else f"RLS {rls_scope}"
    summary = f"对齐数据截止日 {effective_date} · 权限范围 {rls_hint}"
    tags = [
        f"截止日 {effective_date}",
        "RLS 全量放行" if rls_scope == "ALL" else "RLS 行级隔离",
    ]
    if waterline_aligned:
        tags.append("跨表水位线对齐")
    return summary, branch_badge, tags


def _chart_type_label(chart_spec: dict[str, Any] | None) -> tuple[str, str]:
    if not isinstance(chart_spec, dict):
        return "table_only", _CHART_TYPE_LABELS["table_only"]
    chart_type = str(
        chart_spec.get("chart_type") or chart_spec.get("type") or "table_only"
    ).strip().lower() or "table_only"
    return chart_type, _CHART_TYPE_LABELS.get(chart_type, chart_type)


def _visual_stage_payload(
    chart_spec: dict[str, Any] | None,
    masked_columns: list[str] | None,
) -> tuple[str, str | None, list[str]]:
    """生成 VISUAL_AND_EXPLAIN 阶段摘要、分支徽章与细节标签。"""
    chart_type, chart_label = _chart_type_label(chart_spec)
    masked = [str(item) for item in (masked_columns or []) if str(item).strip()]
    if masked:
        branch_badge: str | None = "敏感列脱敏"
    elif chart_type == "combo":
        branch_badge = "双轴组合图"
    else:
        branch_badge = None

    summary = f"推荐{chart_label} · 已完成白盒解读"
    if masked:
        summary += f" · 已脱敏 {len(masked)} 列"
    else:
        summary += " · 无敏感列需脱敏"
    tags = [chart_label, f"脱敏 {len(masked)} 列" if masked else "无敏感列"]
    if masked:
        tags.append("敏感列脱敏")
    return summary, branch_badge, tags


def _card_dialect(caliber_card: dict[str, Any] | None) -> str | None:
    if not isinstance(caliber_card, dict):
        return None
    dialect = caliber_card.get("dialect")
    return str(dialect) if dialect else None


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _drop_empty_aggregate_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """无 GROUP BY 的聚合查询在空集上会返回单行全 NULL，业务语义上应视为 0 行。"""
    if len(rows) == 1 and rows[0] and all(value is None for value in rows[0].values()):
        return []
    return rows


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: _normalize_value(value) for key, value in row.items()}
        for row in rows
    ]


def _jsonb_or_none(value: Any) -> Jsonb | None:
    return Jsonb(value) if value is not None else None


def _write_audit_log(
    *,
    trace_id: str,
    user_id: str,
    question: str,
    recalled_pools: list[dict[str, Any]] | None,
    dsl: dict[str, Any] | None,
    compiled_sql: str | None,
    caliber_card: dict[str, Any] | None,
    row_count: int,
    duration_ms: int,
    status: str,
    answer_summary: str,
    error_message: str | None,
    session_id: str | None = None,
    turn_index: int | None = None,
    intent_type: str | None = None,
    datasource_id: str | None = None,
    cache_hit: bool = False,
    model_version: str = "base-27b",
    prompt_mode: str = "FULL",
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    engine_mode: str = "DSL",
    sc_votes: int = 1,
    parsed_s2sql: str | None = None,
    corrected_s2sql: str | None = None,
    sc_consensus_score: float | None = None,
    rule_corrections: list[str] | None = None,
    summary_text: str | None = None,
    summary_mode: str | None = None,
    is_truncated: bool = False,
    aggregation_scope: str | None = None,
    rls_scope_text: str | None = None,
    execution_trace: dict[str, Any] | None = None,
) -> None:
    _ = rule_corrections
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO query_audit_log "
            "(trace_id, user_id, question, recalled_pools, dsl, compiled_sql, "
            " caliber_card, row_count, duration_ms, status, answer_summary, error_message, "
            " session_id, turn_index, intent_type, datasource_id, cache_hit, "
            " model_version, prompt_mode, prompt_tokens, completion_tokens, "
            " engine_mode, sc_votes, parsed_s2sql, corrected_s2sql, sc_consensus_score, "
            " summary_text, summary_mode, is_truncated, aggregation_scope, rls_scope_text, "
            " execution_trace_json) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                trace_id,
                user_id,
                question,
                _jsonb_or_none(recalled_pools),
                _jsonb_or_none(dsl),
                compiled_sql,
                _jsonb_or_none(caliber_card),
                row_count,
                duration_ms,
                status,
                answer_summary,
                error_message,
                session_id,
                turn_index,
                intent_type,
                datasource_id,
                bool(cache_hit),
                str(model_version or "base-27b"),
                str(prompt_mode or "FULL").upper(),
                prompt_tokens,
                completion_tokens,
                str(engine_mode or "DSL").strip().upper() or "DSL",
                max(1, int(sc_votes or 1)),
                parsed_s2sql,
                corrected_s2sql,
                sc_consensus_score,
                summary_text,
                summary_mode,
                bool(is_truncated),
                aggregation_scope,
                rls_scope_text,
                _jsonb_or_none(execution_trace),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_compiled_sql(
    sql: str, datasource_id: str = "ds_default_pg"
) -> tuple[list[str], list[dict[str, Any]]]:
    """在只读数据源上执行编译 SQL；默认 PG 连接池注入 15 秒 statement_timeout。"""
    started = time.perf_counter()
    try:
        settings = get_settings()
        if datasource_id and datasource_id != "ds_default_pg":
            from app.db import ds_manager

            return ds_manager.execute_readonly_query(
                datasource_id,
                sql,
                timeout_sec=max(1.0, float(settings.STATEMENT_TIMEOUT_MS) / 1000.0),
            )
        timeout_ms = int(settings.STATEMENT_TIMEOUT_MS)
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
            return columns, _normalize_rows(rows)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    finally:
        observe_sql_exec(time.perf_counter() - started)


def _recalled_ids(recalled_pools: list[Any]) -> list[str]:
    ids: list[str] = []
    for pool in recalled_pools or []:
        if isinstance(pool, dict) and pool.get("pool_id"):
            pool_id = str(pool["pool_id"])
            if pool_id not in ids:
                ids.append(pool_id)
    return ids


def _normalize_alternative_interpretations(
    raw: Any,
    dsl: QueryDSL | None = None,
) -> list[dict[str, Any]]:
    """规范化软歧义备选口径列表（label/description/dsl）。"""
    items = raw
    if items is None and dsl is not None:
        items = [
            alt.model_dump(mode="json")
            for alt in getattr(dsl, "alternative_interpretations", None) or []
        ]
    normalized: list[dict[str, Any]] = []
    for item in items or []:
        if hasattr(item, "model_dump"):
            item = item.model_dump(mode="json")
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        raw_dsl = item.get("dsl")
        if not label or not isinstance(raw_dsl, dict):
            continue
        try:
            alt_dsl = QueryDSL.model_validate(raw_dsl).model_dump(mode="json")
        except Exception:  # noqa: BLE001 - 备选口径不合法时忽略，不阻断主口径
            continue
        normalized.append(
            {
                "label": label,
                "description": str(item.get("description") or ""),
                "dsl": alt_dsl,
            }
        )
    return normalized


class ParseResultTuple(tuple):
    """兼容旧 8 元组解包的解析结果，附带 Phase 8 S2SQL 演化元信息。"""

    extras: dict[str, Any]

    def __new__(cls, items: Any, extras: dict[str, Any] | None = None) -> "ParseResultTuple":
        obj = super().__new__(cls, items)
        obj.extras = dict(extras or {})
        return obj


async def _call_parse_with_ai(*args: Any, **kwargs: Any) -> Any:
    """兼容测试夹具替换 _parse_with_ai 时未声明新增可选参数的签名。"""
    try:
        parameters = inspect.signature(_parse_with_ai).parameters
        accepts_var_kw = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        if not accepts_var_kw:
            kwargs = {
                key: value
                for key, value in kwargs.items()
                if key in parameters
            }
    except (TypeError, ValueError):
        pass
    return await _parse_with_ai(*args, **kwargs)


def _parse_extras(parsed: Any) -> dict[str, Any]:
    extras = getattr(parsed, "extras", None)
    return dict(extras) if isinstance(extras, dict) else {}


async def _parse_with_ai(
    trace_id: str,
    question: str,
    previous_dsl: dict[str, Any] | None = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    engine_mode: str | None = None,
    sc_votes: int | None = None,
) -> tuple[
    list[dict[str, Any]],
    dict[str, Any],
    QueryDSL,
    str,
    list[str],
    dict[str, Any],
    str | None,
    list[dict[str, Any]],
]:
    """调用 cokeai 解析 DSL，并兼容旧版测试夹具（无多轮参数）调用签名。"""
    call_kwargs: dict[str, Any] = {
        "trace_id": trace_id,
        "question": question,
        "top_k": 15,
    }
    optional_kwargs: dict[str, Any] = {
        "previous_dsl": previous_dsl,
        "previous_question": previous_question,
        "history_brief": history_brief,
    }
    if force_model_version is not None:
        optional_kwargs["force_model_version"] = force_model_version
    if routing_key is not None:
        optional_kwargs["routing_key"] = routing_key
    if engine_mode is not None:
        optional_kwargs["engine_mode"] = engine_mode
    if sc_votes is not None:
        optional_kwargs["sc_votes"] = int(sc_votes)
    try:
        parameters = inspect.signature(ai_client.parse_dsl).parameters
        accepts_var_kw = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        for name, value in optional_kwargs.items():
            if accepts_var_kw or name in parameters:
                call_kwargs[name] = value
    except (TypeError, ValueError):
        call_kwargs.update(optional_kwargs)
    parse_started = time.perf_counter()
    try:
        ai_response = await ai_client.parse_dsl(**call_kwargs)
    finally:
        observe_llm_latency(time.perf_counter() - parse_started)
    recalled_pools = ai_response.get("recalled_pools") or []
    if not isinstance(recalled_pools, list):
        recalled_pools = []
    dsl_payload = ai_response.get("dsl") or {}
    dsl = QueryDSL.model_validate(dsl_payload)
    intent_type = str(ai_response.get("intent_type") or "NEW_QUERY").strip().upper()
    if intent_type not in {"NEW_QUERY", "MODIFY_PREVIOUS", "RESET_CONTEXT"}:
        intent_type = "NEW_QUERY"
    raw_notes = ai_response.get("change_notes") or []
    if isinstance(raw_notes, str):
        change_notes = [raw_notes] if raw_notes.strip() else []
    elif isinstance(raw_notes, (list, tuple)):
        change_notes = [str(item) for item in raw_notes if str(item).strip()]
    else:
        change_notes = []
    telemetry = _normalize_telemetry(ai_response)
    rewritten_question = str(ai_response.get("rewritten_question") or "").strip()
    if not rewritten_question:
        rewritten_question = str(
            getattr(dsl, "rewritten_question", None)
            or dsl_payload.get("rewritten_question")
            or ""
        ).strip()
    alternative_interpretations = _normalize_alternative_interpretations(
        ai_response.get("alternative_interpretations"),
        dsl,
    )
    extras = {
        "parsed_s2sql": ai_response.get("parsed_s2sql"),
        "corrected_s2sql": ai_response.get("corrected_s2sql"),
        "sc_consensus_score": ai_response.get("sc_consensus_score"),
        "rule_corrections": list(ai_response.get("rule_corrections") or []),
        "recall_trace": _normalize_recall_trace(ai_response.get("recall_trace")),
    }
    return ParseResultTuple(
        (
            recalled_pools,
            dsl.model_dump(mode="json"),
            dsl,
            intent_type,
            change_notes,
            telemetry,
            rewritten_question or None,
            alternative_interpretations,
        ),
        extras,
    )


def _resolve_engine_settings(
    force_engine_mode: str | None = None,
    force_sc_votes: int | None = None,
) -> tuple[str, int]:
    """解析本次请求的 engine_mode 与 sc_votes（强制优先，默认路由配置/DSL+1）。"""
    return model_routing_service.resolve_engine_config(
        force_engine_mode=force_engine_mode,
        force_sc_votes=force_sc_votes,
    )


def _ai_engine_mode(engine_mode: str) -> str:
    """cokeai 解析入参暂仅接受 DSL / S2SQL；AUTO 在第一阶段按 DSL 兼容透传。"""
    mode = str(engine_mode or "DSL").strip().upper()
    return mode if mode in {"DSL", "S2SQL"} else "DSL"


def _extract_s2sql_fields(extras: dict[str, Any] | None) -> dict[str, Any]:
    payload = extras or {}
    score = payload.get("sc_consensus_score")
    try:
        score_value = float(score) if score is not None else None
    except (TypeError, ValueError):
        score_value = None
    raw_corrections = payload.get("rule_corrections")
    if isinstance(raw_corrections, str):
        corrections = [raw_corrections] if raw_corrections.strip() else []
    elif isinstance(raw_corrections, (list, tuple, set)):
        corrections = [str(item) for item in raw_corrections if str(item).strip()]
    else:
        corrections = []
    return {
        "parsed_s2sql": payload.get("parsed_s2sql"),
        "corrected_s2sql": payload.get("corrected_s2sql"),
        "sc_consensus_score": score_value,
        "rule_corrections": corrections,
    }


def _normalize_telemetry(raw: dict[str, Any] | None) -> dict[str, Any]:
    payload = raw or {}
    model_version = str(payload.get("model_version") or "base-27b")
    adapter = str(payload.get("adapter_model_name") or model_version)
    prompt_mode = str(payload.get("prompt_mode") or "FULL").strip().upper()
    if prompt_mode not in {"FULL", "COMPACT_LORA"}:
        prompt_mode = "FULL"

    def _int_or_none(value: Any) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return {
        "model_version": model_version,
        "adapter_model_name": adapter,
        "prompt_mode": prompt_mode,
        "prompt_tokens": _int_or_none(payload.get("prompt_tokens")),
        "completion_tokens": _int_or_none(payload.get("completion_tokens")),
        "llm_latency_ms": _int_or_none(payload.get("llm_latency_ms")) or 0,
    }


def _unpack_parse_result(
    parsed: Any,
) -> tuple[
    list[dict[str, Any]],
    dict[str, Any],
    QueryDSL,
    str,
    list[str],
    dict[str, Any],
    str | None,
    list[dict[str, Any]],
]:
    """兼容返回 5/6 元组的旧测试夹具，统一补齐改写句、备选口径与遥测。"""
    if len(parsed) == 8:
        (
            recalled,
            dsl_payload,
            dsl,
            intent_type,
            change_notes,
            telemetry,
            rewritten_question,
            alternative_interpretations,
        ) = parsed
        return (
            recalled,
            dsl_payload,
            dsl,
            intent_type,
            change_notes,
            _normalize_telemetry(telemetry),
            rewritten_question
            or str(getattr(dsl, "rewritten_question", None) or "").strip()
            or None,
            _normalize_alternative_interpretations(
                alternative_interpretations, dsl
            ),
        )
    if len(parsed) == 6:
        recalled, dsl_payload, dsl, intent_type, change_notes, telemetry = parsed
    else:
        recalled, dsl_payload, dsl, intent_type, change_notes = parsed
        telemetry = {}
    rewritten_question = str(
        getattr(dsl, "rewritten_question", None)
        or (dsl_payload or {}).get("rewritten_question")
        or ""
    ).strip()
    return (
        recalled,
        dsl_payload,
        dsl,
        intent_type,
        change_notes,
        _normalize_telemetry(telemetry),
        rewritten_question or None,
        _normalize_alternative_interpretations(None, dsl),
    )


def _telemetry_audit_kwargs(telemetry: dict[str, Any] | None) -> dict[str, Any]:
    normalized = _normalize_telemetry(telemetry)
    return {
        "model_version": normalized["model_version"],
        "prompt_mode": normalized["prompt_mode"],
        "prompt_tokens": normalized["prompt_tokens"],
        "completion_tokens": normalized["completion_tokens"],
    }


def _telemetry_response_kwargs(telemetry: dict[str, Any] | None) -> dict[str, Any]:
    normalized = _normalize_telemetry(telemetry)
    return {
        "model_version": normalized["model_version"],
        "adapter_model_name": normalized["adapter_model_name"],
        "prompt_mode": normalized["prompt_mode"],
        "prompt_tokens": normalized["prompt_tokens"] or 0,
        "completion_tokens": normalized["completion_tokens"] or 0,
        "llm_latency_ms": normalized["llm_latency_ms"] or 0,
    }


def _telemetry_done_kwargs(telemetry: dict[str, Any] | None) -> dict[str, Any]:
    normalized = _normalize_telemetry(telemetry)
    return {
        "model_version": normalized["model_version"],
        "adapter_model_name": normalized["adapter_model_name"],
        "prompt_mode": normalized["prompt_mode"],
        "prompt_tokens": normalized["prompt_tokens"] or 0,
        "completion_tokens": normalized["completion_tokens"] or 0,
    }


def _resolve_turn_session(
    auth_user: AuthUser, session_id: str | None
) -> tuple[str, dict[str, Any]]:
    """加载指定会话上下文；未指定时为当前用户惰性创建新会话。"""
    if session_id:
        context = session_service.get_active_context(session_id, auth_user)
        return str(context["session_id"]), context
    session = session_service.create_session(auth_user)
    context = session_service.get_active_context(session["session_id"], auth_user)
    return str(session["session_id"]), context


def _cache_role_scope(auth_user: AuthUser) -> str:
    """缓存隔离范围：角色 + 权限属性，避免同一角色的不同属性用户串缓存。"""
    attributes = json.dumps(
        auth_user.attributes, ensure_ascii=False, sort_keys=True, default=str
    )
    return f"{auth_user.role_scope()}|{attributes}"


def _execute_ready_query(
    dsl: QueryDSL,
    auth_user: AuthUser,
    grounding_notes: list[str] | None = None,
) -> dict[str, Any]:
    """编译/执行 READY DSL，命中 Redis 热点缓存时直接返回已脱敏确定性结果。"""
    dsl_payload = dsl.model_dump(mode="json")
    # 先完成路由：确保 BROKEN 对象在命中热点缓存前即被熔断守卫拦截，
    # 并确定是否存在主备映射故障转移（故障转移结果不复用旧缓存）。
    plan = route_query(dsl, auth_user)
    use_cache = not bool(getattr(plan, "failover_notes", None))
    cache_key = redis_client.build_result_cache_key(
        auth_user.user_id, _cache_role_scope(auth_user), dsl_payload
    )
    if use_cache:
        cached = redis_client.get_cached_result(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("rows"), list):
            required = {"columns", "caliber_card", "compiled_sql", "datasource_id"}
            if required <= set(cached.keys()):
                cached_card = dict(cached.get("caliber_card") or {})
                _apply_asset_context(cached_card, dsl, plan)
                return {
                    "cache_hit": True,
                    "cache_key": cache_key,
                    "columns": list(cached.get("columns") or []),
                    "rows": [dict(row) for row in cached.get("rows") or []],
                    "caliber_card": cached_card,
                    "compiled_sql": str(cached.get("compiled_sql") or ""),
                    "datasource_id": str(cached.get("datasource_id") or "ds_default_pg"),
                    "masked_columns": list(cached.get("masked_columns") or []),
                }

    compiled = compile_sql(dsl, plan, auth_user)
    caliber_card = compiled.caliber_card
    _apply_grounding_notes(caliber_card, grounding_notes or [])
    _apply_asset_context(caliber_card, dsl, plan)
    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    rows = _drop_empty_aggregate_rows(rows)
    # 严格遵守：只读查询 -> masking_service 脱敏前置 -> dict_translator 枚举中文回译
    rows, masked_columns = masking_service.mask_rows(
        rows, compiled.masking_specs, auth_user
    )
    rows = dict_translator.translate_result_rows(
        rows, compiled.columns_meta, compiled.datasource_id
    )
    payload = {
        "columns": columns,
        "rows": rows,
        "caliber_card": caliber_card,
        "compiled_sql": compiled.sql,
        "datasource_id": compiled.datasource_id,
        "masked_columns": masked_columns,
    }
    if use_cache:
        redis_client.set_cached_result(cache_key, payload)
    return {
        "cache_hit": False,
        "cache_key": cache_key,
        **payload,
    }


def _execute_stream_query_with_probe(
    compiled: Any,
) -> tuple[list[str], list[dict[str, Any]], bool, int]:
    """以 LIMIT (N+1) 探测主查询截断，返回截断后前 N 行与 is_truncated 标记。"""
    probed_sql = compiled.sql
    limit_value = 0
    probe_applied = False
    try:
        probed_sql, limit_value = companion_agg_service.rewrite_limit_for_probe(
            compiled.sql,
            dialect=str(getattr(compiled, "dialect", "postgres") or "postgres"),
        )
        probe_applied = True
    except Exception as exc:  # noqa: BLE001 - 改写失败回退原查询，不阻断主流程
        logger.warning("截断探测 SQL 改写失败，回退原始查询：%s", exc)
    columns, rows = execute_compiled_sql(probed_sql, compiled.datasource_id)
    rows = _drop_empty_aggregate_rows(rows)
    if probe_applied and limit_value > 0 and len(rows) > limit_value:
        return columns, rows[:limit_value], True, limit_value
    return columns, rows, False, limit_value if probe_applied else 0


async def _generate_verified_summary(
    fact_pack: Any,
    trace_id: str,
    *,
    model_version: str | None = None,
) -> tuple[str, str, list[str]]:
    """调用 cokeai 受控流式总结并逐句核验；失败时 1 次纠错重写，再失败降级确定性模板。"""
    pack_dict = (
        fact_pack.model_dump(mode="json")
        if hasattr(fact_pack, "model_dump")
        else dict(fact_pack or {})
    )
    feedback: str | None = None
    for attempt in range(2):
        buffer = summary_verifier.SentenceBuffer()
        verified_sentences: list[str] = []
        failure_feedback = ""
        try:
            async for delta in ai_client.stream_summary(
                fact_pack=pack_dict,
                model_version=model_version,
                correction_feedback=feedback,
            ):
                for sentence in buffer.feed(delta):
                    verdict = summary_verifier.verify_sentence(sentence, pack_dict)
                    if not verdict.verified:
                        failure_feedback = verdict.correction_feedback or verdict.reason
                        break
                    verified_sentences.append(sentence)
                if failure_feedback:
                    break
            if not failure_feedback:
                for sentence in buffer.flush():
                    verdict = summary_verifier.verify_sentence(sentence, pack_dict)
                    if not verdict.verified:
                        failure_feedback = verdict.correction_feedback or verdict.reason
                        break
                    verified_sentences.append(sentence)
        except Exception as exc:  # noqa: BLE001 - AI 服务异常纳入统一降级
            failure_feedback = f"流式总结服务异常：{exc}"
        if not failure_feedback and verified_sentences:
            return "LLM_VERIFIED", "".join(verified_sentences), verified_sentences
        if not failure_feedback:
            failure_feedback = "未收到有效总结内容"
        logger.warning(
            "流式总结第 %d 次逐句核验未通过（trace_id=%s）：%s",
            attempt + 1,
            trace_id,
            failure_feedback,
        )
        feedback = failure_feedback

    template_text = summary_verifier.render_deterministic_template(pack_dict)
    template_sentences = summary_verifier.split_summary_sentences(template_text)
    if not template_sentences:
        template_sentences = [template_text]
    return "TEMPLATE_FALLBACK", "".join(template_sentences), template_sentences


async def _recommend_chart_spec(
    question: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    caliber_card: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """脱敏后调用 cokeai 确定性图表推荐；失败时降级为空 chart_spec，不阻断问数。"""
    try:
        return await ai_client.recommend_chart(
            question=question,
            columns=columns,
            rows=rows,
            caliber_card=caliber_card,
        )
    except Exception as exc:  # noqa: BLE001 - 图表推荐属增强能力，失败不阻断主链路
        logger.warning("图表推荐调用失败，跳过 chart_spec：%s", exc)
        return None


async def _execute_complex_analysis(
    dsl: QueryDSL,
    auth_user: AuthUser,
    question: str,
) -> dict[str, Any]:
    """COMPLEX_ANALYSIS 编排：base_fetch_dsl(RLS+脱敏) -> 代码生成 -> 沙箱 -> 图表推荐。"""
    plan = dsl.analysis_plan
    if plan is None:
        raise ValueError("COMPLEX_ANALYSIS 状态缺少 analysis_plan")
    base_dsl = plan.base_fetch_dsl
    grounding = await _ground_dsl_entities(base_dsl)
    if grounding["ambiguous_filters"]:
        raise ValueError(_ambiguous_message(grounding["ambiguous_filters"]))
    base_dsl = grounding["dsl"]

    base_execution = _execute_ready_query(base_dsl, auth_user, grounding["notes"])
    base_columns = list(base_execution["columns"])
    base_rows = [dict(row) for row in base_execution["rows"]]
    base_caliber_card = dict(base_execution["caliber_card"])

    generated = await ai_client.generate_analysis_code(
        objective=plan.objective,
        rows_preview=base_rows[:20],
        columns=base_columns,
    )
    if isinstance(generated, dict):
        code = str(generated.get("code") or generated.get("analysis_code") or "")
    else:
        code = str(generated or "")
    if not code.strip():
        raise sandbox_client.SandboxError("归因脚本生成失败：返回代码为空")

    sandbox_result = await sandbox_client.execute_code(
        code=code,
        columns=base_columns,
        rows=base_rows,
        timeout_sec=5.0,
    )
    status = str(sandbox_result.get("status") or "")
    if status != "OK":
        error_text = str(sandbox_result.get("error") or f"沙箱执行状态异常：{status}")
        raise sandbox_client.SandboxExecutionError(
            f"沙箱执行失败（{status}）：{error_text}",
            status=status or "RUNTIME_ERROR",
            result=sandbox_result,
        )

    columns = [str(item) for item in (sandbox_result.get("columns") or [])]
    rows = [dict(row) for row in (sandbox_result.get("rows") or []) if isinstance(row, dict)]
    insights = [str(item) for item in (sandbox_result.get("insights") or []) if str(item).strip()]

    caliber_card = dict(base_caliber_card)
    caliber_card["analysis_mode"] = "PYTHON_SANDBOX"
    caliber_card["sandbox_status"] = "OK"
    caliber_card["sandbox_insights"] = list(insights)
    notes = list(caliber_card.get("notes") or [])
    notes.append(
        f"复杂分析已通过 Python 隔离沙箱执行（数据已脱敏且已过 RLS）：{plan.objective}"
    )
    caliber_card["notes"] = notes

    chart_spec = await _recommend_chart_spec(question, columns, rows, caliber_card)
    return {
        "columns": columns,
        "rows": rows,
        "caliber_card": caliber_card,
        "compiled_sql": base_execution["compiled_sql"],
        "datasource_id": base_execution["datasource_id"],
        "masked_columns": list(base_execution["masked_columns"]),
        "cache_hit": bool(base_execution["cache_hit"]),
        "analysis_mode": "PYTHON_SANDBOX",
        "sandbox_code": code,
        "insights": insights,
        "chart_spec": chart_spec,
        "base_fetch_dsl": base_dsl.model_dump(mode="json"),
    }


def _append_session_turn(
    session_id: str,
    auth_user: AuthUser,
    *,
    question: str,
    dsl_payload: dict[str, Any] | None,
    intent_type: str,
    change_notes: list[str],
    summary: str,
    trace_id: str,
    cache_hit: bool,
    update_active: bool | None = None,
) -> dict[str, Any]:
    return session_service.append_turn(
        session_id,
        auth_user,
        question=question,
        dsl=dsl_payload,
        intent_type=intent_type,
        change_notes=change_notes,
        summary=summary,
        trace_id=trace_id,
        cache_hit=cache_hit,
        update_active=update_active,
    )


def _resolve_rerun_session(
    session_id: str | None,
    source_trace_id: str,
    auth_user: AuthUser,
) -> dict[str, Any] | None:
    """解析 rerun-dsl 所属会话：显式 session_id 优先，其次按 source_trace_id 反查。"""
    if session_id:
        return session_service.get_active_context(session_id, auth_user)
    if not source_trace_id:
        return None
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT session_id, user_id FROM query_audit_log "
            "WHERE trace_id = %s ORDER BY log_id DESC LIMIT 1",
            (source_trace_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None or not row.get("session_id"):
        return None
    if str(row.get("user_id") or "") != auth_user.user_id:
        return None
    return session_service.get_active_context(str(row["session_id"]), auth_user)


def _clarification_message(dsl: QueryDSL) -> str:
    if dsl.clarification_msg:
        return dsl.clarification_msg
    if dsl.status == "MAINTENANCE_DEGRADED":
        return "相关指标的上游数据对象正在熔断维护中，当前已临时降级，请稍后重试或更换其他健康指标。"
    if dsl.status == "NEED_ROLE_CLARIFICATION":
        return "识别到多角色业务主体，请确认您想查询的角色后重试。"
    return (
        "请补充更明确的指标、产品或时间范围。"
        if dsl.status == "NEED_CLARIFICATION"
        else "当前问题超出金融数据查询范围。"
    )


# ---------------------------------------------------------------------------
# 实体值对齐拦截（EXACT_MATCH 自动改写 / AMBIGUOUS 中断消歧）
# ---------------------------------------------------------------------------


def _load_entity_bindings() -> dict[str, dict[str, Any]]:
    """读取语义字段 -> 实体索引键 / 目标编码语义字段绑定。"""
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT p.pool_id, p.entity_index_key, p.pool_name, "
            "       c.target_code_pool_id, c.display_name "
            "FROM meta_field_pool p "
            "JOIN meta_entity_config c ON c.entity_index_key = p.entity_index_key "
            "WHERE p.status = 'ACTIVE' AND c.status = 'ACTIVE' "
            "  AND p.entity_index_key IS NOT NULL AND p.entity_index_key <> ''"
        ).fetchall()
        return {row["pool_id"]: dict(row) for row in rows}
    finally:
        conn.close()


async def _ground_dsl_entities(dsl: QueryDSL) -> dict[str, Any]:
    """过滤条件实体值对齐：精确命中改写为规范编码，多候选收集消歧信息。"""
    working = dsl.model_copy(deep=True)
    bindings = _load_entity_bindings()
    conditions = dsl.filters.conditions if dsl.filters is not None else []
    if not bindings or not conditions:
        return {
            "dsl": working,
            "notes": [],
            "ambiguous_filters": [],
            "grounding_misses": [],
        }

    notes: list[str] = []
    ambiguous_filters: list[dict[str, Any]] = []
    grounding_misses: list[dict[str, Any]] = []

    for filter_index, original_condition in enumerate(conditions):
        binding = bindings.get(original_condition.pool_id)
        if binding is None:
            continue
        entity_key = str(binding.get("entity_index_key") or "")
        target_code_pool_id = str(binding.get("target_code_pool_id") or "")
        raw_values = [str(value) for value in original_condition.value]
        if not raw_values or not entity_key or not target_code_pool_id:
            continue

        resolved_codes: list[str] = []
        all_exact = True
        for raw_value in raw_values:
            try:
                ground = await ai_client.ground_entity(
                    entity_index_key=entity_key, raw_value=raw_value, top_k=5
                )
            except Exception as exc:  # noqa: BLE001 - 对齐服务异常按未命中处理并继续诊断
                logger.warning("实体值对齐调用失败：%s", exc)
                ground = {"match_status": "NOT_FOUND", "candidates": []}
            match_status = str(ground.get("match_status") or "")
            if match_status == "EXACT_MATCH" and ground.get("resolved_code"):
                resolved_code = str(ground["resolved_code"])
                resolved_name = str(ground.get("resolved_name") or resolved_code)
                resolved_codes.append(resolved_code)
                notes.append(
                    f"实体对齐：{raw_value} → {resolved_code}（{resolved_name}）"
                )
            elif match_status == "AMBIGUOUS":
                all_exact = False
                ambiguous_filters.append(
                    {
                        "filter_index": filter_index,
                        "pool_id": original_condition.pool_id,
                        "target_code_pool_id": target_code_pool_id,
                        "raw_value": raw_value,
                        "candidates": ground.get("candidates") or [],
                    }
                )
            else:
                all_exact = False
                grounding_misses.append(
                    {
                        "filter_index": filter_index,
                        "pool_id": original_condition.pool_id,
                        "target_code_pool_id": target_code_pool_id,
                        "entity_index_key": entity_key,
                        "raw_value": raw_value,
                        "status": "NOT_FOUND",
                        "candidates": ground.get("candidates") or [],
                    }
                )

        if all_exact and resolved_codes and len(resolved_codes) == len(raw_values):
            rewritten = working.filters.conditions[filter_index]
            rewritten.pool_id = target_code_pool_id
            rewritten.op = "EQ" if len(resolved_codes) == 1 else "IN"
            rewritten.value = resolved_codes

    return {
        "dsl": working,
        "notes": notes,
        "ambiguous_filters": ambiguous_filters,
        "grounding_misses": grounding_misses,
    }


def _apply_grounding_notes(
    caliber_card: dict[str, Any] | None, notes: list[str]
) -> None:
    if caliber_card is not None:
        caliber_card["grounding_notes"] = list(notes)


def _apply_asset_context(
    caliber_card: dict[str, Any] | None,
    dsl: QueryDSL | None = None,
    plan: Any = None,
) -> None:
    """将实体关联路径 entity_paths 与值级锚定 value_grounding 写入白盒口径胶囊。"""
    if caliber_card is None:
        return
    if plan is not None:
        caliber_card["entity_paths"] = list(getattr(plan, "entity_paths", None) or [])
        caliber_card["join_strategy"] = str(
            getattr(plan, "join_strategy", None)
            or caliber_card.get("join_strategy")
            or "ANCHOR_JOIN"
        )
        caliber_card["join_strategy_reason"] = getattr(
            plan, "join_strategy_reason", None
        ) or caliber_card.get("join_strategy_reason")
    elif "entity_paths" not in caliber_card:
        caliber_card["entity_paths"] = []
    if dsl is not None:
        raw_rules = getattr(dsl, "triggered_rules", None)
        if raw_rules:
            caliber_card["triggered_rules"] = rule_engine.triggered_rules_payload(
                [
                    rule_engine.normalize_rule(item) or item
                    for item in raw_rules
                    if isinstance(item, dict)
                ]
            )
    value_grounding: Any = getattr(dsl, "value_grounding", None) if dsl is not None else None
    if value_grounding is not None:
        if hasattr(value_grounding, "model_dump"):
            value_grounding = value_grounding.model_dump(mode="json")
        elif not isinstance(value_grounding, dict):
            value_grounding = {
                "dict_matches": [],
                "master_matches": [],
            }
    if value_grounding is None:
        value_grounding = {
            "dict_matches": [],
            "master_matches": [],
        }
    caliber_card["value_grounding"] = value_grounding


def _role_clarification_info(dsl: QueryDSL) -> tuple[str, list[dict[str, Any]]]:
    """提取角色消歧事件所需的 entity_value 与 role_options（兼容 value_grounding 兜底）。"""
    entity_value = str(getattr(dsl, "entity_value", None) or "")
    raw_options = list(getattr(dsl, "role_options", None) or [])
    role_options: list[dict[str, Any]] = []
    for option in raw_options:
        if hasattr(option, "model_dump"):
            role_options.append(option.model_dump(mode="json"))
        elif isinstance(option, dict):
            role_options.append(dict(option))
    if role_options and entity_value:
        return entity_value, role_options
    grounding = getattr(dsl, "value_grounding", None)
    if grounding is not None:
        payload = (
            grounding.model_dump(mode="json")
            if hasattr(grounding, "model_dump")
            else dict(grounding)
            if isinstance(grounding, dict)
            else {}
        )
        for match in payload.get("master_matches") or []:
            if not isinstance(match, dict):
                continue
            if match.get("ambiguous_roles") and not match.get("resolved_pool_id"):
                entity_value = entity_value or str(match.get("canonical_value") or "")
                if not role_options:
                    role_options = [
                        dict(item)
                        for item in (match.get("ambiguous_roles") or [])
                        if isinstance(item, dict)
                    ]
                break
    return entity_value, role_options


def _ambiguous_message(ambiguous_filters: list[dict[str, Any]]) -> str:
    if not ambiguous_filters:
        return "存在多个可匹配实体，请明确选择具体实体后重试。"
    first = ambiguous_filters[0]
    raw_value = str(first.get("raw_value") or "")
    names = [
        str((candidate or {}).get("name") or (candidate or {}).get("code") or "")
        for candidate in (first.get("candidates") or [])[:5]
        if isinstance(candidate, dict)
    ]
    candidates_text = "、".join(name for name in names if name)
    if candidates_text:
        return f"实体“{raw_value}”存在多个匹配候选（{candidates_text}），请选择具体实体后重试。"
    return f"实体“{raw_value}”存在多个匹配候选，请选择具体实体后重试。"


def _zero_result_diagnosis(
    dsl: QueryDSL, user_id: str, grounding_misses: list[dict[str, Any]]
) -> dict[str, Any]:
    try:
        return diagnosis_service.diagnose_zero_result(
            dsl, user_id=user_id, grounding_misses=grounding_misses
        )
    except Exception:  # noqa: BLE001 - 诊断失败不覆盖主查询结果
        logger.warning("0 结果自动归因诊断失败", exc_info=True)
        return {"reasons": [], "suggested_actions": []}


def _lookup_source_question(trace_id: str) -> str:
    if not trace_id:
        return ""
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT question FROM query_audit_log WHERE trace_id = %s "
            "ORDER BY log_id DESC LIMIT 1",
            (trace_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return ""
    finally:
        conn.close()
    return str(row["question"]) if row is not None and row.get("question") else ""


def _rerun_summary_chunks(
    row_count: int,
    columns: list[str],
    caliber_card: dict[str, Any] | None,
) -> list[str]:
    if row_count == 0:
        text = (
            "本次重查返回 0 条结果。已按调整后的条件与当前用户数据权限范围重新执行确定性查询，"
            "可参考诊断建议继续调整。"
        )
    else:
        first = (
            f"本次重查共返回 {row_count} 条结果，"
            "已按调整后的条件与当前用户数据权限范围完成确定性重算。"
        )
        second = (
            f"结果字段包含：{'、'.join(columns[:8])}。"
            if columns
            else "结果已按新口径返回。"
        )
        text = first + second
    chunks = [part for part in re.split(r"(?<=。)", text) if part]
    if len(chunks) == 1 and len(text) >= 2:
        middle = len(text) // 2
        chunks = [text[:middle], text[middle:]]
    return chunks


async def ask(
    question: str,
    user_id: str | AuthUser = "admin",
    session_id: str | None = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    force_engine_mode: str | None = None,
    force_sc_votes: int | None = None,
) -> AskResponse:
    """端到端处理一次自然语言问数请求（同步 JSON），并写入审计日志。"""
    auth_user = resolve_auth_user(user_id)
    user_id = auth_user.user_id
    engine_mode, sc_votes = _resolve_engine_settings(
        force_engine_mode=force_engine_mode,
        force_sc_votes=force_sc_votes,
    )
    trace_id = str(uuid.uuid4())
    start = time.perf_counter()
    recalled_pools: list[dict[str, Any]] = []
    dsl_payload: dict[str, Any] | None = None
    compiled_sql: str | None = None
    caliber_card: dict[str, Any] | None = None
    resolved_session_id: str | None = None
    turn_index: int | None = None
    intent_type = "NEW_QUERY"
    change_notes: list[str] = []
    cache_hit = False
    datasource_id: str | None = None
    telemetry: dict[str, Any] = _normalize_telemetry({})
    recall_trace: dict[str, Any] = _empty_recall_trace()
    execution_trace: dict[str, Any] = {"recall_trace": recall_trace}

    try:
        resolved_session_id, context = _resolve_turn_session(auth_user, session_id)
        _parsed = await _call_parse_with_ai(
            trace_id,
            question,
            previous_dsl=context.get("active_dsl"),
            previous_question=context.get("active_question"),
            history_brief=context.get("history_brief"),
            force_model_version=force_model_version,
            routing_key=routing_key or session_id or resolved_session_id or trace_id,
            engine_mode=_ai_engine_mode(engine_mode),
            sc_votes=sc_votes,
        )
        (
            recalled_pools,
            dsl_payload,
            dsl,
            intent_type,
            change_notes,
            telemetry,
            _rewritten_question,
            _alternative_interpretations,
        ) = _unpack_parse_result(_parsed)
        parse_extras = _parse_extras(_parsed)
        s2sql_fields = _extract_s2sql_fields(parse_extras)
        recall_trace = _extract_recall_trace(parse_extras)
        execution_trace = {"recall_trace": recall_trace}
        recalled_ids = _recalled_ids(recalled_pools)

        # 反问澄清 / 超范围 / 指标维护降级：不执行 SQL，直接落审计日志（COMPLEX_ANALYSIS 走沙箱分支）
        is_degraded_dsl = str(dsl.status) == "MAINTENANCE_DEGRADED"
        if dsl.status not in {"READY", "COMPLEX_ANALYSIS"}:
            status = str(dsl.status)
            audit_status = "DEGRADED" if is_degraded_dsl else status
            degraded_pools = (
                list(dsl.degraded_pools or []) if is_degraded_dsl else []
            )
            clarification_msg = _clarification_message(dsl)
            role_entity_value, role_options = _role_clarification_info(dsl)
            raw_value_grounding = getattr(dsl, "value_grounding", None)
            value_grounding_payload = (
                raw_value_grounding.model_dump(mode="json")
                if hasattr(raw_value_grounding, "model_dump")
                else dict(raw_value_grounding)
                if isinstance(raw_value_grounding, dict)
                else None
            )
            duration = _duration_ms(start)
            turn = _append_session_turn(
                resolved_session_id,
                auth_user,
                question=question,
                dsl_payload=dsl_payload,
                intent_type=intent_type,
                change_notes=change_notes,
                summary=clarification_msg,
                trace_id=trace_id,
                cache_hit=False,
                update_active=False,
            )
            turn_index = int(turn["turn_index"])
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=None,
                caliber_card=None,
                row_count=0,
                duration_ms=duration,
                status=audit_status,
                answer_summary=clarification_msg,
                error_message=None,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=None,
                cache_hit=False,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                **s2sql_fields,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
            observe_query("degraded" if is_degraded_dsl else status, None, False)
            return AskResponse(
                trace_id=trace_id,
                status=status,
                question=question,
                user_id=user_id,
                dsl=dsl_payload,
                columns=[],
                rows=[],
                row_count=0,
                summary=clarification_msg,
                clarification_msg=clarification_msg,
                role_options=role_options,
                entity_value=role_entity_value or None,
                value_grounding=value_grounding_payload,
                caliber_card=None,
                compiled_sql=None,
                recalled_pool_ids=recalled_ids,
                duration_ms=duration,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                change_notes=change_notes,
                cache_hit=False,
                degraded_pools=degraded_pools,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                **s2sql_fields,
                            execution_trace=execution_trace,
                            recall_trace=recall_trace,
                            **_telemetry_response_kwargs(telemetry),
)

        if dsl.status == "COMPLEX_ANALYSIS":
            grounding = {"dsl": dsl, "ambiguous_filters": [], "notes": [], "grounding_misses": []}
        else:
            grounding = await _ground_dsl_entities(dsl)
            dsl = grounding["dsl"]
        dsl_payload = dsl.model_dump(mode="json")
        if grounding["ambiguous_filters"]:
            message = _ambiguous_message(grounding["ambiguous_filters"])
            duration = _duration_ms(start)
            turn = _append_session_turn(
                resolved_session_id,
                auth_user,
                question=question,
                dsl_payload=dsl_payload,
                intent_type=intent_type,
                change_notes=change_notes,
                summary=message,
                trace_id=trace_id,
                cache_hit=False,
                update_active=False,
            )
            turn_index = int(turn["turn_index"])
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=None,
                caliber_card=None,
                row_count=0,
                duration_ms=duration,
                status="AMBIGUOUS",
                answer_summary=message,
                error_message=None,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=None,
                cache_hit=False,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                **s2sql_fields,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
            observe_query("ambiguous", None, False)
            return AskResponse(
                trace_id=trace_id,
                status="NEED_CLARIFICATION",
                question=question,
                user_id=user_id,
                dsl=dsl_payload,
                columns=[],
                rows=[],
                row_count=0,
                summary=message,
                clarification_msg=message,
                caliber_card=None,
                compiled_sql=None,
                recalled_pool_ids=recalled_ids,
                duration_ms=duration,
                ambiguous_filters=grounding["ambiguous_filters"],
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                change_notes=change_notes,
                cache_hit=False,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                **s2sql_fields,
                            execution_trace=execution_trace,
                            recall_trace=recall_trace,
                            **_telemetry_response_kwargs(telemetry),
)

        complex_mode = dsl.status == "COMPLEX_ANALYSIS"
        if complex_mode:
            execution = await _execute_complex_analysis(dsl, auth_user, question)
        else:
            execution = _execute_ready_query(dsl, auth_user, grounding["notes"])
        columns = execution["columns"]
        rows = execution["rows"]
        compiled_sql = execution["compiled_sql"]
        caliber_card = execution["caliber_card"]
        masked_columns = execution["masked_columns"]
        cache_hit = bool(execution["cache_hit"])
        datasource_id = execution["datasource_id"]
        analysis_mode = str(execution.get("analysis_mode") or ("PYTHON_SANDBOX" if complex_mode else "SQL"))
        sandbox_code = execution.get("sandbox_code")
        insights = list(execution.get("insights") or [])
        chart_spec = execution.get("chart_spec")
        if chart_spec is None and not complex_mode:
            chart_spec = await _recommend_chart_spec(question, columns, rows, caliber_card)
        zero_diagnosis: dict[str, Any] | None = None
        if not rows and not complex_mode:
            zero_diagnosis = _zero_result_diagnosis(
                dsl, auth_user, grounding["grounding_misses"]
            )
        nlg_started = time.perf_counter()
        try:
            summary = await ai_client.generate_nlg_summary(
                trace_id=trace_id,
                question=question,
                caliber_card=caliber_card,
                columns=columns,
                rows=rows,
            )
        finally:
            observe_llm_latency(time.perf_counter() - nlg_started)
        snapshot = snapshot_service.create_snapshot(
            user_id,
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
        snapshot_id = snapshot["snapshot_id"]
        turn = _append_session_turn(
            resolved_session_id,
            auth_user,
            question=question,
            dsl_payload=dsl_payload,
            intent_type=intent_type,
            change_notes=change_notes,
            summary=summary,
            trace_id=trace_id,
            cache_hit=cache_hit,
            update_active=True,
        )
        turn_index = int(turn["turn_index"])
        duration = _duration_ms(start)
        _write_audit_log(
            trace_id=trace_id,
            user_id=user_id,
            question=question,
            recalled_pools=recalled_pools,
            dsl=dsl_payload,
            compiled_sql=compiled_sql,
            caliber_card=caliber_card,
            row_count=len(rows),
            duration_ms=duration,
            status="SUCCESS",
            answer_summary=summary,
            error_message=None,
            session_id=resolved_session_id,
            turn_index=turn_index,
            intent_type=intent_type,
            datasource_id=datasource_id,
            cache_hit=cache_hit,
            engine_mode=engine_mode,
            sc_votes=sc_votes,
            **s2sql_fields,
                    execution_trace=execution_trace,
                    **_telemetry_audit_kwargs(telemetry),
)
        await _record_success_memory(
            question,
            engine_mode,
            dsl_payload,
            s2sql_fields.get("corrected_s2sql"),
            len(rows),
        )
        observe_query("success", _card_dialect(caliber_card), cache_hit)
        return AskResponse(
            trace_id=trace_id,
            status="SUCCESS",
            question=question,
            user_id=user_id,
            dsl=dsl_payload,
            columns=columns,
            rows=rows,
            row_count=len(rows),
            summary=summary,
            clarification_msg=None,
            caliber_card=caliber_card,
            compiled_sql=compiled_sql,
            recalled_pool_ids=recalled_ids,
            duration_ms=duration,
            zero_result_diagnosis=zero_diagnosis,
            masked_columns=masked_columns,
            session_id=resolved_session_id,
            turn_index=turn_index,
            intent_type=intent_type,
            change_notes=change_notes,
            cache_hit=cache_hit,
            engine_mode=engine_mode,
            sc_votes=sc_votes,
            **s2sql_fields,
            chart_spec=chart_spec,
            analysis_mode=analysis_mode,
            sandbox_code=sandbox_code,
            insights=insights,
            snapshot_id=snapshot_id,
                    execution_trace=execution_trace,
                    recall_trace=recall_trace,
                    **_telemetry_response_kwargs(telemetry),
)
    except DegradedMetricError as exc:
        error_message = str(exc)
        duration = _duration_ms(start)
        degraded_pools = list(getattr(exc, "degraded_pools", None) or [])
        summary = error_message or "相关指标处于熔断维护状态，已临时降级。"
        recalled_ids = _recalled_ids(recalled_pools)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="DEGRADED",
                answer_summary=summary,
                error_message=error_message,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
        except Exception:  # noqa: BLE001
            logger.exception("写入降级审计日志失败")
        observe_query("degraded", _card_dialect(caliber_card), cache_hit)
        return AskResponse(
            trace_id=trace_id,
            status="MAINTENANCE_DEGRADED",
            question=question,
            user_id=user_id,
            dsl=dsl_payload,
            columns=[],
            rows=[],
            row_count=0,
            summary=summary,
            clarification_msg=summary,
            caliber_card=caliber_card,
            compiled_sql=compiled_sql,
            recalled_pool_ids=recalled_ids,
            duration_ms=duration,
            session_id=resolved_session_id,
            turn_index=turn_index,
            intent_type=intent_type,
            change_notes=change_notes,
            cache_hit=cache_hit,
            degraded_pools=degraded_pools,
            engine_mode=engine_mode,
            sc_votes=sc_votes,
                    execution_trace=execution_trace,
                    recall_trace=recall_trace,
                    **_telemetry_response_kwargs(telemetry),
)
    except Exception as exc:  # noqa: BLE001 - 统一转为结构化错误并记录审计日志
        error_message = str(exc)
        duration = _duration_ms(start)
        summary = f"查询处理失败：{error_message}"
        recalled_ids = _recalled_ids(recalled_pools)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="ERROR",
                answer_summary=summary,
                error_message=error_message,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
        except Exception:  # noqa: BLE001 - 审计写入失败不覆盖原始错误响应
            logger.exception("写入错误审计日志失败")
        observe_query("error", _card_dialect(caliber_card), cache_hit)
        return AskResponse(
            trace_id=trace_id,
            status="ERROR",
            question=question,
            user_id=user_id,
            dsl=dsl_payload,
            columns=[],
            rows=[],
            row_count=0,
            summary=summary,
            clarification_msg=None,
            caliber_card=caliber_card,
            compiled_sql=compiled_sql,
            recalled_pool_ids=recalled_ids,
            duration_ms=duration,
            error=error_message,
            session_id=resolved_session_id,
            turn_index=turn_index,
            intent_type=intent_type,
            change_notes=change_notes,
            cache_hit=cache_hit,
            engine_mode=engine_mode,
            sc_votes=sc_votes,
                    execution_trace=execution_trace,
                    recall_trace=recall_trace,
                    **_telemetry_response_kwargs(telemetry),
)


# ---------------------------------------------------------------------------
# Phase 8 两段式 parse / execute（解析持久化与凭据安全执行）
# ---------------------------------------------------------------------------


def _json_or_default(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


def _insert_parse_artifact(record: dict[str, Any]) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO query_parse_artifact "
            "(parse_id, query_id, user_id, session_id, engine_mode, question, "
            " dsl_json, parsed_s2sql, corrected_s2sql, physical_sql, "
            " caliber_card_json, status, sc_votes, sc_consensus_score, "
            " datasource_id, recalled_pools, masking_specs, columns_meta, "
            " telemetry, intent_type, change_notes, alternative_interpretations, "
            " rule_corrections, rewritten_question) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            " %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                record["parse_id"],
                record["query_id"],
                record.get("user_id"),
                record.get("session_id"),
                record.get("engine_mode") or "DSL",
                record.get("question") or "",
                Jsonb(record["dsl"]) if record.get("dsl") is not None else None,
                record.get("parsed_s2sql"),
                record.get("corrected_s2sql"),
                record.get("physical_sql"),
                Jsonb(record["caliber_card"])
                if record.get("caliber_card") is not None
                else None,
                record.get("status") or "READY",
                int(record.get("sc_votes") or 1),
                record.get("sc_consensus_score"),
                record.get("datasource_id") or "ds_default_pg",
                Jsonb(record.get("recalled_pools") or []),
                Jsonb(record.get("masking_specs") or []),
                Jsonb(record.get("columns_meta") or []),
                Jsonb(record.get("telemetry") or {}),
                record.get("intent_type") or "NEW_QUERY",
                Jsonb(record.get("change_notes") or []),
                Jsonb(record.get("alternative_interpretations") or []),
                Jsonb(record.get("rule_corrections") or []),
                record.get("rewritten_question"),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _load_parse_artifact(query_id: str, parse_id: str) -> dict[str, Any] | None:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM query_parse_artifact "
            "WHERE parse_id::text = %s AND query_id::text = %s LIMIT 1",
            (str(parse_id), str(query_id)),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else None


def _mark_parse_artifact_executed(parse_id: str) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE query_parse_artifact SET status = 'EXECUTED', executed_at = now() "
            "WHERE parse_id::text = %s",
            (str(parse_id),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("更新解析产物执行状态失败")
    finally:
        conn.close()


async def parse_query(
    question: str,
    user_id: str | AuthUser = "admin",
    session_id: str | None = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    force_engine_mode: str | None = None,
    force_sc_votes: int | None = None,
) -> dict[str, Any]:
    """两段式第一阶段：解析 + 路由/翻译候选物理 SQL 并持久化，绝不执行数仓查询。"""
    auth_user = resolve_auth_user(user_id)
    uid = auth_user.user_id
    engine_mode, sc_votes = _resolve_engine_settings(
        force_engine_mode=force_engine_mode,
        force_sc_votes=force_sc_votes,
    )
    trace_id = str(uuid.uuid4())
    query_id = str(uuid.uuid4())
    parse_id = str(uuid.uuid4())
    resolved_session_id: str | None = None
    intent_type = "NEW_QUERY"
    change_notes: list[str] = []
    alternatives: list[dict[str, Any]] = []
    rewritten_question: str | None = None

    resolved_session_id, context = _resolve_turn_session(auth_user, session_id)
    parsed = await _call_parse_with_ai(
        trace_id,
        question,
        previous_dsl=context.get("active_dsl"),
        previous_question=context.get("active_question"),
        history_brief=context.get("history_brief"),
        force_model_version=force_model_version,
        routing_key=routing_key or session_id or resolved_session_id or trace_id,
        engine_mode=_ai_engine_mode(engine_mode),
        sc_votes=sc_votes,
    )
    (
        recalled_pools,
        dsl_payload,
        dsl,
        intent_type,
        change_notes,
        telemetry,
        rewritten_question,
        alternatives,
    ) = _unpack_parse_result(parsed)
    parse_extras = _parse_extras(parsed)
    s2sql_fields = _extract_s2sql_fields(parse_extras)
    recall_trace = _extract_recall_trace(parse_extras)
    execution_trace = {"recall_trace": recall_trace}
    status = str(dsl.status)

    compiled: Any = None
    caliber_card: dict[str, Any] | None = None
    if dsl.status in {"READY", "COMPLEX_ANALYSIS"}:
        if dsl.status == "COMPLEX_ANALYSIS":
            grounding = {
                "dsl": dsl,
                "ambiguous_filters": [],
                "notes": [],
                "grounding_misses": [],
            }
        else:
            grounding = await _ground_dsl_entities(dsl)
            dsl = grounding["dsl"]
        dsl_payload = dsl.model_dump(mode="json")
        if grounding["ambiguous_filters"]:
            status = "AMBIGUOUS"
        elif (
            engine_mode == "S2SQL"
            and s2sql_fields.get("corrected_s2sql")
        ):
            translation = s2sql_translator.translate_s2sql(
                str(s2sql_fields["corrected_s2sql"]),
                auth_user,
                parsed_s2sql=s2sql_fields.get("parsed_s2sql"),
                question=question,
                limit=dsl.limit,
                triggered_rules=list(getattr(dsl, "triggered_rules", None) or []) or None,
            )
            compiled = SimpleNamespace(
                sql=str(translation),
                datasource_id=translation.datasource_id,
                caliber_card=dict(translation.caliber_card),
                masking_specs=list(translation.masking_specs),
                columns_meta=list(translation.columns_meta),
            )
            caliber_card = compiled.caliber_card
            _apply_grounding_notes(caliber_card, grounding.get("notes") or [])
            _apply_asset_context(caliber_card, dsl, translation.route_plan)
            status = str(dsl.status)
        else:
            compile_dsl = dsl
            if dsl.status == "COMPLEX_ANALYSIS":
                compile_dsl = (
                    dsl.analysis_plan.base_fetch_dsl
                    if dsl.analysis_plan is not None
                    else dsl
                )
            plan = route_query(
                compile_dsl,
                auth_user,
                triggered_rules=list(getattr(compile_dsl, "triggered_rules", None) or []) or None,
                question=question,
            )
            compiled = compile_sql(compile_dsl, plan, auth_user)
            caliber_card = dict(compiled.caliber_card)
            _apply_grounding_notes(caliber_card, grounding.get("notes") or [])
            _apply_asset_context(caliber_card, compile_dsl, plan)
            status = str(dsl.status)

    physical_sql = str(compiled.sql) if compiled is not None else None
    datasource_id = (
        str(compiled.datasource_id) if compiled is not None else "ds_default_pg"
    )
    _insert_parse_artifact(
        {
            "parse_id": parse_id,
            "query_id": query_id,
            "user_id": uid,
            "session_id": resolved_session_id,
            "engine_mode": engine_mode,
            "question": question,
            "dsl": dsl_payload,
            "parsed_s2sql": s2sql_fields.get("parsed_s2sql"),
            "corrected_s2sql": s2sql_fields.get("corrected_s2sql"),
            "physical_sql": physical_sql,
            "caliber_card": caliber_card,
            "status": status,
            "sc_votes": sc_votes,
            "sc_consensus_score": s2sql_fields.get("sc_consensus_score"),
            "datasource_id": datasource_id,
            "recalled_pools": recalled_pools,
            "masking_specs": list(getattr(compiled, "masking_specs", None) or [])
            if compiled is not None
            else [],
            "columns_meta": list(getattr(compiled, "columns_meta", None) or [])
            if compiled is not None
            else [],
            "telemetry": telemetry,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "alternative_interpretations": alternatives,
            "rule_corrections": s2sql_fields.get("rule_corrections") or [],
            "rewritten_question": rewritten_question,
        }
    )
    return {
        "query_id": query_id,
        "parse_id": parse_id,
        "engine_mode": engine_mode,
        "status": status,
        "dsl": dsl_payload,
        "parsed_s2sql": s2sql_fields.get("parsed_s2sql"),
        "corrected_s2sql": s2sql_fields.get("corrected_s2sql"),
        "physical_sql": physical_sql,
        "sc_consensus_score": s2sql_fields.get("sc_consensus_score"),
        "rule_corrections": s2sql_fields.get("rule_corrections") or [],
        "caliber_card": caliber_card,
        "sc_votes": sc_votes,
        "session_id": resolved_session_id,
        "question": question,
        "intent_type": intent_type,
        "change_notes": change_notes,
        "recall_trace": recall_trace,
        "execution_trace": execution_trace,
    }


async def execute_parse_artifact(
    query_id: str,
    parse_id: str,
    user_id: str | AuthUser = "admin",
) -> dict[str, Any]:
    """两段式第二阶段：校验归属后直接执行持久化物理 SQL，脱敏前置 -> 回译 -> 总结。"""
    auth_user = resolve_auth_user(user_id)
    uid = auth_user.user_id
    record = _load_parse_artifact(query_id, parse_id)
    if record is None:
        raise ParseArtifactNotFoundError(
            f"未找到对应的解析产物（query_id={query_id}, parse_id={parse_id}）"
        )
    if str(record.get("user_id") or "") != uid:
        raise ParseArtifactForbiddenError("无权执行其他用户的解析产物")
    artifact_status = str(record.get("status") or "")
    physical_sql = str(record.get("physical_sql") or "").strip()
    if artifact_status not in {"READY", "COMPLEX_ANALYSIS", "EXECUTED"} or not physical_sql:
        raise ParseArtifactNotExecutableError(
            f"解析产物当前状态（{artifact_status}）不可执行或缺少物理 SQL"
        )

    trace_id = str(uuid.uuid4())
    start = time.perf_counter()
    question = str(record.get("question") or "")
    engine_mode = str(record.get("engine_mode") or "DSL")
    sc_votes = max(1, int(record.get("sc_votes") or 1))
    parsed_s2sql = record.get("parsed_s2sql")
    corrected_s2sql = record.get("corrected_s2sql")
    raw_rule_corrections = _json_or_default(record.get("rule_corrections"), [])
    if not isinstance(raw_rule_corrections, list):
        raw_rule_corrections = []
    rule_corrections = [str(item) for item in raw_rule_corrections if str(item).strip()]
    raw_score = record.get("sc_consensus_score")
    try:
        sc_consensus_score = float(raw_score) if raw_score is not None else None
    except (TypeError, ValueError):
        sc_consensus_score = None
    dsl_payload = _json_or_default(record.get("dsl_json"), {})
    if not isinstance(dsl_payload, dict):
        dsl_payload = {}
    caliber_card = _json_or_default(record.get("caliber_card_json"), {})
    if not isinstance(caliber_card, dict):
        caliber_card = {}
    datasource_id = str(record.get("datasource_id") or "ds_default_pg")
    masking_specs = _json_or_default(record.get("masking_specs"), [])
    if not isinstance(masking_specs, list):
        masking_specs = []
    columns_meta = _json_or_default(record.get("columns_meta"), [])
    if not isinstance(columns_meta, list):
        columns_meta = []
    recalled_pools = _json_or_default(record.get("recalled_pools"), [])
    if not isinstance(recalled_pools, list):
        recalled_pools = []
    telemetry = _normalize_telemetry(_json_or_default(record.get("telemetry"), {}))
    change_notes = _json_or_default(record.get("change_notes"), [])
    if not isinstance(change_notes, list):
        change_notes = []
    intent_type = str(record.get("intent_type") or "NEW_QUERY")
    recall_trace: dict[str, Any] = _empty_recall_trace()
    execution_trace: dict[str, Any] = {"recall_trace": recall_trace}

    resolved_session_id: str | None = None
    turn_index: int | None = None
    try:
        columns, rows = execute_compiled_sql(physical_sql, datasource_id)
        rows = _drop_empty_aggregate_rows(rows)
        # 严格顺序：脱敏前置 -> 枚举物理码反向中文回译
        rows, masked_columns = masking_service.mask_rows(
            rows, masking_specs, auth_user
        )
        rows = dict_translator.translate_result_rows(
            rows, columns_meta, datasource_id
        )
        chart_spec = await _recommend_chart_spec(question, columns, rows, caliber_card)
        zero_diagnosis: dict[str, Any] | None = None
        if not rows and dsl_payload:
            try:
                dsl_obj = QueryDSL.model_validate(dsl_payload)
                zero_diagnosis = _zero_result_diagnosis(dsl_obj, uid, [])
            except Exception:  # noqa: BLE001 - 诊断失败不阻断已产出结果
                zero_diagnosis = None
        nlg_started = time.perf_counter()
        try:
            summary = await ai_client.generate_nlg_summary(
                trace_id=trace_id,
                question=question,
                caliber_card=caliber_card,
                columns=columns,
                rows=rows,
            )
        finally:
            observe_llm_latency(time.perf_counter() - nlg_started)
        snapshot = snapshot_service.create_snapshot(
            uid,
            question,
            dsl_payload,
            caliber_card,
            columns,
            rows,
            chart_spec,
            summary,
            "SQL",
            None,
        )
        snapshot_id = snapshot["snapshot_id"]
        resolved_session_id, _ = _resolve_turn_session(
            auth_user, record.get("session_id")
        )
        turn = _append_session_turn(
            resolved_session_id,
            auth_user,
            question=question,
            dsl_payload=dsl_payload,
            intent_type=intent_type,
            change_notes=change_notes,
            summary=summary,
            trace_id=trace_id,
            cache_hit=False,
            update_active=True,
        )
        turn_index = int(turn["turn_index"])
        duration = _duration_ms(start)
        _write_audit_log(
            trace_id=trace_id,
            user_id=uid,
            question=question,
            recalled_pools=recalled_pools,
            dsl=dsl_payload,
            compiled_sql=physical_sql,
            caliber_card=caliber_card,
            row_count=len(rows),
            duration_ms=duration,
            status="SUCCESS",
            answer_summary=summary,
            error_message=None,
            session_id=resolved_session_id,
            turn_index=turn_index,
            intent_type=intent_type,
            datasource_id=datasource_id,
            cache_hit=False,
            engine_mode=engine_mode,
            sc_votes=sc_votes,
            parsed_s2sql=parsed_s2sql,
            corrected_s2sql=corrected_s2sql,
            sc_consensus_score=sc_consensus_score,
            execution_trace=execution_trace,
            **_telemetry_audit_kwargs(telemetry),
        )
        await _record_success_memory(
            question,
            engine_mode,
            dsl_payload,
            corrected_s2sql,
            len(rows),
        )
        _mark_parse_artifact_executed(parse_id)
        observe_query("success", _card_dialect(caliber_card), False)
        return {
            "trace_id": trace_id,
            "query_id": query_id,
            "parse_id": parse_id,
            "status": "SUCCESS",
            "question": question,
            "user_id": uid,
            "engine_mode": engine_mode,
            "sc_votes": sc_votes,
            "dsl": dsl_payload,
            "parsed_s2sql": parsed_s2sql,
            "corrected_s2sql": corrected_s2sql,
            "sc_consensus_score": sc_consensus_score,
            "rule_corrections": rule_corrections,
            "physical_sql": physical_sql,
            "compiled_sql": physical_sql,
            "caliber_card": caliber_card,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "summary": summary,
            "clarification_msg": None,
            "masked_columns": masked_columns,
            "chart_spec": chart_spec,
            "snapshot_id": snapshot_id,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": False,
            "analysis_mode": "SQL",
            "duration_ms": duration,
            "error": None,
            "zero_result_diagnosis": zero_diagnosis,
            "execution_trace": execution_trace,
            "recall_trace": recall_trace,
            **_telemetry_response_kwargs(telemetry),
        }
    except Exception as exc:  # noqa: BLE001 - 统一结构化错误并记录审计
        error_message = str(exc)
        duration = _duration_ms(start)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=uid,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=physical_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="ERROR",
                answer_summary=f"查询处理失败：{error_message}",
                error_message=error_message,
                session_id=resolved_session_id or record.get("session_id"),
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=False,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                parsed_s2sql=parsed_s2sql,
                corrected_s2sql=corrected_s2sql,
                sc_consensus_score=sc_consensus_score,
                execution_trace=execution_trace,
                **_telemetry_audit_kwargs(telemetry),
            )
        except Exception:  # noqa: BLE001
            logger.exception("写入两段式执行错误审计日志失败")
        observe_query("error", _card_dialect(caliber_card), False)
        return {
            "trace_id": trace_id,
            "query_id": query_id,
            "parse_id": parse_id,
            "status": "ERROR",
            "question": question,
            "user_id": uid,
            "engine_mode": engine_mode,
            "sc_votes": sc_votes,
            "dsl": dsl_payload,
            "parsed_s2sql": parsed_s2sql,
            "corrected_s2sql": corrected_s2sql,
            "sc_consensus_score": sc_consensus_score,
            "rule_corrections": rule_corrections,
            "physical_sql": physical_sql,
            "compiled_sql": physical_sql,
            "caliber_card": caliber_card,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "summary": f"查询处理失败：{error_message}",
            "clarification_msg": None,
            "masked_columns": [],
            "chart_spec": None,
            "snapshot_id": None,
            "session_id": resolved_session_id or record.get("session_id"),
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": False,
            "analysis_mode": "SQL",
            "duration_ms": duration,
            "error": error_message,
            "zero_result_diagnosis": None,
            "execution_trace": execution_trace,
            "recall_trace": recall_trace,
            **_telemetry_response_kwargs(telemetry),
        }


def _stream_error_code(exc: Exception) -> str:
    if isinstance(exc, ai_client.AIServiceTimeout):
        return "AI_TIMEOUT"
    if isinstance(exc, DegradedMetricError):
        return "MAINTENANCE_DEGRADED"
    if isinstance(exc, (RoutingError, CompileError)):
        return "SQL_BLOCKED"
    if isinstance(exc, sandbox_client.SandboxError):
        return "SANDBOX_ERROR"
    if isinstance(exc, ai_client.AIServiceError):
        return "AI_TIMEOUT" if exc.code == "AI_TIMEOUT" else "INTERNAL_ERROR"
    return "INTERNAL_ERROR"


async def stream_ask_events(
    question: str,
    user_id: str | AuthUser = "admin",
    session_id: str | None = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    force_engine_mode: str | None = None,
    force_sc_votes: int | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """SSE 流式问数编排，产出 (event_name, payload) 事件序列。"""
    auth_user = resolve_auth_user(user_id)
    user_id = auth_user.user_id
    engine_mode, sc_votes = _resolve_engine_settings(
        force_engine_mode=force_engine_mode,
        force_sc_votes=force_sc_votes,
    )
    trace_id = str(uuid.uuid4())
    start = time.perf_counter()
    recalled_pools: list[dict[str, Any]] = []
    dsl_payload: dict[str, Any] | None = None
    compiled_sql: str | None = None
    caliber_card: dict[str, Any] | None = None
    resolved_session_id: str | None = None
    turn_index: int | None = None
    intent_type = "NEW_QUERY"
    change_notes: list[str] = []
    cache_hit = False
    datasource_id: str | None = None
    telemetry: dict[str, Any] = _normalize_telemetry({})
    recall_trace: dict[str, Any] = _empty_recall_trace()
    execution_trace: dict[str, Any] = {"recall_trace": recall_trace}

    try:
        resolved_session_id, context = _resolve_turn_session(auth_user, session_id)
        semantic_started = time.perf_counter()
        yield "stage", _emit_stage(
            "SEMANTIC_PARSE",
            1,
            "理解问题与上下文",
            "running",
            "正在召回语义字段并解析查询意图...",
            0,
            None,
            ["cokeai 语义解析"],
            rewritten_question=question,
        )
        _parsed = await _call_parse_with_ai(
            trace_id,
            question,
            previous_dsl=context.get("active_dsl"),
            previous_question=context.get("active_question"),
            history_brief=context.get("history_brief"),
            force_model_version=force_model_version,
            routing_key=routing_key or session_id or resolved_session_id or trace_id,
            engine_mode=_ai_engine_mode(engine_mode),
            sc_votes=sc_votes,
        )
        (
            recalled_pools,
            dsl_payload,
            dsl,
            intent_type,
            change_notes,
            telemetry,
            rewritten_question,
            alternative_interpretations,
        ) = _unpack_parse_result(_parsed)
        parse_extras = _parse_extras(_parsed)
        s2sql_fields = _extract_s2sql_fields(parse_extras)
        recall_trace = _extract_recall_trace(parse_extras)
        execution_trace = {"recall_trace": recall_trace}
        effective_rewritten_question = (
            str(rewritten_question or "").strip() or question
        )
        recalled_ids = _recalled_ids(recalled_pools)
        inherited_context = intent_type == "MODIFY_PREVIOUS"

        is_degraded_dsl = str(dsl.status) == "MAINTENANCE_DEGRADED"
        if dsl.status not in {"READY", "COMPLEX_ANALYSIS"}:
            semantic_ms = _duration_ms(semantic_started)
            semantic_badge = "维护降级" if is_degraded_dsl else (
                "多轮继承" if inherited_context else None
            )
            semantic_summary = (
                f"命中 {len(recalled_ids)} 个指标语义字段 · "
                + (
                    "相关指标处于维护降级"
                    if is_degraded_dsl
                    else f"意图判定为 {dsl.status}"
                )
            )
            if inherited_context and effective_rewritten_question:
                semantic_summary += (
                    f" · 已结合上轮理解为：{effective_rewritten_question}"
                )
            semantic_tags = [f"召回 {len(recalled_ids)} 个语义字段", f"意图 {intent_type}"]
            if is_degraded_dsl:
                semantic_tags.append("维护降级")
            yield "stage", _emit_stage(
                "SEMANTIC_PARSE",
                1,
                "理解问题与上下文",
                "done",
                semantic_summary,
                semantic_ms,
                semantic_badge,
                semantic_tags,
                rewritten_question=effective_rewritten_question,
                recall_trace=recall_trace,
            )
            status = str(dsl.status)
            audit_status = "DEGRADED" if is_degraded_dsl else status
            degraded_pools = (
                list(dsl.degraded_pools or []) if is_degraded_dsl else []
            )
            message = _clarification_message(dsl)
            is_role_clarification = status == "NEED_ROLE_CLARIFICATION"
            role_entity_value, role_options = _role_clarification_info(dsl)
            if is_role_clarification and not semantic_badge:
                semantic_badge = "主体角色消歧"
            duration = _duration_ms(start)
            turn = _append_session_turn(
                resolved_session_id,
                auth_user,
                question=question,
                dsl_payload=dsl_payload,
                intent_type=intent_type,
                change_notes=change_notes,
                summary=message,
                trace_id=trace_id,
                cache_hit=False,
                update_active=False,
            )
            turn_index = int(turn["turn_index"])
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=None,
                caliber_card=None,
                row_count=0,
                duration_ms=duration,
                status=audit_status,
                answer_summary=message,
                error_message=None,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=None,
                cache_hit=False,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                **s2sql_fields,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
            observe_query("degraded" if is_degraded_dsl else status, None, False)
            if is_role_clarification:
                yield "role_clarification", {
                    "trace_id": trace_id,
                    "status": "NEED_ROLE_CLARIFICATION",
                    "entity_value": role_entity_value,
                    "message": message,
                    "role_options": role_options,
                    "session_id": resolved_session_id,
                    "turn_index": turn_index,
                    "intent_type": intent_type,
                    "change_notes": change_notes,
                    "cache_hit": False,
                }
            elif is_degraded_dsl:
                yield "maintenance_degraded", {
                    "trace_id": trace_id,
                    "status": "MAINTENANCE_DEGRADED",
                    "message": message,
                    "degraded_pools": degraded_pools,
                    "session_id": resolved_session_id,
                    "turn_index": turn_index,
                    "intent_type": intent_type,
                    "change_notes": change_notes,
                    "cache_hit": False,
                }
            else:
                yield "clarify", {
                    "trace_id": trace_id,
                    "status": status,
                    "message": message,
                    "session_id": resolved_session_id,
                    "turn_index": turn_index,
                    "intent_type": intent_type,
                    "change_notes": change_notes,
                    "cache_hit": False,
                }
            yield "done", {
                "trace_id": trace_id,
                "latency_ms": duration,
                "exec_status": "DEGRADED" if is_degraded_dsl else "SUCCESS",
                "session_id": resolved_session_id,
                "turn_index": turn_index,
                "engine_mode": engine_mode,
                "sc_votes": sc_votes,
                            **_telemetry_done_kwargs(telemetry),
}
            return

        if dsl.status == "COMPLEX_ANALYSIS":
            grounding = {"dsl": dsl, "ambiguous_filters": [], "notes": [], "grounding_misses": []}
        else:
            grounding = await _ground_dsl_entities(dsl)
            dsl = grounding["dsl"]
        dsl_payload = dsl.model_dump(mode="json")
        semantic_ms = _duration_ms(semantic_started)
        if grounding["ambiguous_filters"]:
            semantic_badge = "实体消歧"
            semantic_summary = (
                f"命中 {len(recalled_ids)} 个指标语义字段 · 实体存在多候选，已触发消歧"
            )
            semantic_tags = [
                f"召回 {len(recalled_ids)} 个语义字段",
                f"意图 {intent_type}",
                "实体消歧",
            ]
        elif inherited_context:
            semantic_badge = "多轮继承"
            semantic_summary = (
                f"命中 {len(recalled_ids)} 个指标语义字段 · 多轮继承上一轮口径"
                f" · 已结合上轮理解为：{effective_rewritten_question}"
            )
            semantic_tags = [
                f"召回 {len(recalled_ids)} 个语义字段",
                f"意图 {intent_type}",
                "多轮继承",
            ]
        else:
            semantic_badge = None
            semantic_summary = f"命中 {len(recalled_ids)} 个指标语义字段 · 新建查询上下文"
            semantic_tags = [f"召回 {len(recalled_ids)} 个语义字段", f"意图 {intent_type}"]
        yield "stage", _emit_stage(
            "SEMANTIC_PARSE",
            1,
            "理解问题与上下文",
            "done",
            semantic_summary,
            semantic_ms,
            semantic_badge,
            semantic_tags,
            rewritten_question=effective_rewritten_question,
            recall_trace=recall_trace,
        )
        if grounding["ambiguous_filters"]:
            message = _ambiguous_message(grounding["ambiguous_filters"])
            duration = _duration_ms(start)
            turn = _append_session_turn(
                resolved_session_id,
                auth_user,
                question=question,
                dsl_payload=dsl_payload,
                intent_type=intent_type,
                change_notes=change_notes,
                summary=message,
                trace_id=trace_id,
                cache_hit=False,
                update_active=False,
            )
            turn_index = int(turn["turn_index"])
            try:
                _write_audit_log(
                    trace_id=trace_id,
                    user_id=user_id,
                    question=question,
                    recalled_pools=recalled_pools,
                    dsl=dsl_payload,
                    compiled_sql=None,
                    caliber_card=None,
                    row_count=0,
                    duration_ms=duration,
                    status="AMBIGUOUS",
                    answer_summary=message,
                    error_message=None,
                    session_id=resolved_session_id,
                    turn_index=turn_index,
                    intent_type=intent_type,
                    datasource_id=None,
                    cache_hit=False,
                    engine_mode=engine_mode,
                    sc_votes=sc_votes,
                    **s2sql_fields,
                                    execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
            except Exception:  # noqa: BLE001
                logger.exception("写入消歧审计日志失败")
            observe_query("ambiguous", None, False)
            yield "disambiguate", {
                "trace_id": trace_id,
                "message": message,
                "ambiguous_filters": grounding["ambiguous_filters"],
                "pending_dsl": dsl_payload,
                "session_id": resolved_session_id,
                "turn_index": turn_index,
                "intent_type": intent_type,
                "change_notes": change_notes,
                "cache_hit": False,
            }
            yield "done", {
                "trace_id": trace_id,
                "latency_ms": duration,
                "exec_status": "SUCCESS",
                "session_id": resolved_session_id,
                "turn_index": turn_index,
                "engine_mode": engine_mode,
                "sc_votes": sc_votes,
                            **_telemetry_done_kwargs(telemetry),
}
            return

        complex_mode = dsl.status == "COMPLEX_ANALYSIS"
        if complex_mode:
            route_started = time.perf_counter()
            yield "stage", _emit_stage(
                "ROUTE_AND_GUARD",
                2,
                "锁定数据表与防错路由",
                "running",
                "正在锁定数据表并校验跨库与故障转移...",
                0,
                None,
                ["语义字段路由", "防膨胀守卫"],
            )
            route_plan_dsl = (
                dsl.analysis_plan.base_fetch_dsl
                if dsl.analysis_plan is not None
                else dsl
            )
            base_plan = route_query(route_plan_dsl, auth_user)
            route_ms = _duration_ms(route_started)
            base_summary, base_badge, base_tags = _route_stage_payload(base_plan)
            yield "stage", _emit_stage(
                "ROUTE_AND_GUARD",
                2,
                "锁定数据表与防错路由",
                "done",
                base_summary,
                route_ms,
                base_badge,
                base_tags,
            )
            yield "stage", _emit_stage(
                "CALIBER_AND_AUTH",
                3,
                "校验时间基准与数据权限",
                "running",
                "正在校验时间基准、水位线与数据权限...",
                0,
                None,
                ["时间基准", "RLS 行级权限"],
            )
            data_started = time.perf_counter()
            yield "stage", _emit_stage(
                "DATA_EXECUTION",
                4,
                "安全执行数仓查询",
                "running",
                "正在执行基础取数并调用 Python 隔离沙箱...",
                0,
                None,
                ["只读执行", "Python 沙箱"],
            )
            execution = await _execute_complex_analysis(dsl, auth_user, question)
            data_ms = _duration_ms(data_started)
            caliber_summary, caliber_badge, caliber_tags = _caliber_stage_payload(
                execution["caliber_card"]
            )
            yield "stage", _emit_stage(
                "CALIBER_AND_AUTH",
                3,
                "校验时间基准与数据权限",
                "done",
                caliber_summary,
                data_ms,
                caliber_badge,
                caliber_tags,
            )
            complex_row_count = len(execution.get("rows") or [])
            yield "stage", _emit_stage(
                "DATA_EXECUTION",
                4,
                "安全执行数仓查询",
                "done",
                f"Python 沙箱执行完成，返回 {complex_row_count} 行 · 耗时 {data_ms}ms",
                data_ms,
                "Python 沙箱",
                ["Python 隔离沙箱", f"{complex_row_count} 行", f"耗时 {data_ms}ms"],
            )
        else:
            route_started = time.perf_counter()
            yield "stage", _emit_stage(
                "ROUTE_AND_GUARD",
                2,
                "锁定数据表与防错路由",
                "running",
                "正在锁定数据表并校验跨库与故障转移...",
                0,
                None,
                ["语义字段路由", "防膨胀守卫"],
            )
            plan = route_query(
                dsl,
                auth_user,
                triggered_rules=list(getattr(dsl, "triggered_rules", None) or []) or None,
                question=question,
            )
            route_ms = _duration_ms(route_started)
            route_summary, route_badge, route_tags = _route_stage_payload(plan)
            yield "stage", _emit_stage(
                "ROUTE_AND_GUARD",
                2,
                "锁定数据表与防错路由",
                "done",
                route_summary,
                route_ms,
                route_badge,
                route_tags,
            )

            use_cache = not bool(getattr(plan, "failover_notes", None))
            cache_key = redis_client.build_result_cache_key(
                auth_user.user_id, _cache_role_scope(auth_user), dsl_payload
            )
            cached_payload: dict[str, Any] | None = None
            if use_cache:
                cached = redis_client.get_cached_result(cache_key)
                if isinstance(cached, dict) and isinstance(cached.get("rows"), list):
                    required_cache_keys = {
                        "columns",
                        "caliber_card",
                        "compiled_sql",
                        "datasource_id",
                        "columns_meta",
                        "is_truncated",
                    }
                    if required_cache_keys <= set(cached.keys()):
                        cached_payload = cached

            if cached_payload is not None:
                cal_started = time.perf_counter()
                yield "stage", _emit_stage(
                    "CALIBER_AND_AUTH",
                    3,
                    "校验时间基准与数据权限",
                    "running",
                    "正在校验时间基准、水位线与数据权限...",
                    0,
                    None,
                    ["时间基准", "RLS 行级权限"],
                )
                caliber_card = dict(cached_payload.get("caliber_card") or {})
                _apply_grounding_notes(caliber_card, grounding["notes"])
                _apply_asset_context(caliber_card, dsl, plan)
                cal_summary, cal_badge, cal_tags = _caliber_stage_payload(caliber_card)
                cal_ms = _duration_ms(cal_started)
                yield "stage", _emit_stage(
                    "CALIBER_AND_AUTH",
                    3,
                    "校验时间基准与数据权限",
                    "done",
                    cal_summary,
                    cal_ms,
                    cal_badge,
                    cal_tags,
                )
                cached_rows = [dict(row) for row in cached_payload.get("rows") or []]
                cached_columns = list(cached_payload.get("columns") or [])
                cached_masked = list(cached_payload.get("masked_columns") or [])
                cached_row_count = len(cached_rows)
                yield "stage", _emit_stage(
                    "DATA_EXECUTION",
                    4,
                    "安全执行数仓查询",
                    "running",
                    "正在读取热点结果缓存...",
                    0,
                    None,
                    ["结果缓存"],
                )
                yield "stage", _emit_stage(
                    "DATA_EXECUTION",
                    4,
                    "安全执行数仓查询",
                    "done",
                    f"命中结果缓存，返回 {cached_row_count} 行 · 数据库耗时 0ms",
                    0,
                    "缓存命中",
                    ["Redis 结果缓存", f"{cached_row_count} 行", "0ms"],
                )
                cached_columns_meta = list(cached_payload.get("columns_meta") or [])
                cached_dialect = str(cached_payload.get("dialect") or "postgres")
                if not cached_columns_meta:
                    try:
                        _cache_compiled = compile_sql(dsl, plan, auth_user)
                        cached_columns_meta = list(_cache_compiled.columns_meta)
                        cached_dialect = str(_cache_compiled.dialect or cached_dialect)
                    except Exception:  # noqa: BLE001
                        cached_columns_meta = []
                execution = {
                    "cache_hit": True,
                    "cache_key": cache_key,
                    "columns": cached_columns,
                    "rows": cached_rows,
                    "caliber_card": caliber_card,
                    "compiled_sql": str(cached_payload.get("compiled_sql") or ""),
                    "datasource_id": str(
                        cached_payload.get("datasource_id") or "ds_default_pg"
                    ),
                    "masked_columns": cached_masked,
                    "is_truncated": bool(cached_payload.get("is_truncated", False)),
                    "columns_meta": cached_columns_meta,
                    "dialect": cached_dialect,
                }
            else:
                yield "stage", _emit_stage(
                    "CALIBER_AND_AUTH",
                    3,
                    "校验时间基准与数据权限",
                    "running",
                    "正在校验时间基准、水位线与数据权限...",
                    0,
                    None,
                    ["时间基准", "RLS 行级权限"],
                )
                cal_started = time.perf_counter()
                compiled = compile_sql(dsl, plan, auth_user)
                caliber_card = compiled.caliber_card
                _apply_grounding_notes(caliber_card, grounding["notes"])
                _apply_asset_context(caliber_card, dsl, plan)
                cal_summary, cal_badge, cal_tags = _caliber_stage_payload(caliber_card)
                cal_ms = _duration_ms(cal_started)
                yield "stage", _emit_stage(
                    "CALIBER_AND_AUTH",
                    3,
                    "校验时间基准与数据权限",
                    "done",
                    cal_summary,
                    cal_ms,
                    cal_badge,
                    cal_tags,
                )
                yield "stage", _emit_stage(
                    "DATA_EXECUTION",
                    4,
                    "安全执行数仓查询",
                    "running",
                    "正在执行只读数仓查询并应用行级权限与脱敏...",
                    0,
                    None,
                    ["只读执行", "脱敏前置"],
                )
                data_started = time.perf_counter()
                columns, rows, is_truncated, _probe_limit = _execute_stream_query_with_probe(
                    compiled
                )
                db_ms = _duration_ms(data_started)
                # 严格顺序：脱敏前置 -> 枚举物理码反向中文回译
                rows, masked_columns = masking_service.mask_rows(
                    rows, compiled.masking_specs, auth_user
                )
                rows = dict_translator.translate_result_rows(
                    rows, compiled.columns_meta, compiled.datasource_id
                )
                data_ms = _duration_ms(data_started)
                row_count = len(rows)
                data_tags = [f"{row_count} 行", f"数据库 {db_ms}ms"]
                data_tags.append(
                    f"脱敏 {len(masked_columns)} 列" if masked_columns else "无敏感列"
                )
                yield "stage", _emit_stage(
                    "DATA_EXECUTION",
                    4,
                    "安全执行数仓查询",
                    "done",
                    f"返回 {row_count} 行 · 数据库耗时 {db_ms}ms",
                    data_ms,
                    None,
                    data_tags,
                )
                payload = {
                    "columns": columns,
                    "rows": rows,
                    "caliber_card": caliber_card,
                    "compiled_sql": compiled.sql,
                    "datasource_id": compiled.datasource_id,
                    "masked_columns": masked_columns,
                    "columns_meta": list(compiled.columns_meta or []),
                    "is_truncated": bool(is_truncated),
                    "dialect": str(compiled.dialect or "postgres"),
                }
                if use_cache:
                    redis_client.set_cached_result(cache_key, payload)
                execution = {
                    "cache_hit": False,
                    "cache_key": cache_key,
                    **payload,
                }
        columns = execution["columns"]
        rows = execution["rows"]
        compiled_sql = execution["compiled_sql"]
        caliber_card = execution["caliber_card"]
        masked_columns = execution["masked_columns"]
        cache_hit = bool(execution["cache_hit"])
        datasource_id = execution["datasource_id"]
        is_truncated_current = bool(execution.get("is_truncated", False))
        columns_meta_current = list(execution.get("columns_meta") or [])
        dialect_current = str(execution.get("dialect") or "postgres")
        analysis_mode = str(execution.get("analysis_mode") or ("PYTHON_SANDBOX" if complex_mode else "SQL"))
        sandbox_code = execution.get("sandbox_code")
        insights = list(execution.get("insights") or [])
        visual_started = time.perf_counter()
        yield "stage", _emit_stage(
            "VISUAL_AND_EXPLAIN",
            5,
            "生成图表与白盒解读",
            "running",
            "正在生成图表推荐与白盒解读...",
            0,
            None,
            ["脱敏前置", "图表推荐"],
        )
        chart_spec = execution.get("chart_spec")
        if chart_spec is None and not complex_mode:
            chart_spec = await _recommend_chart_spec(question, columns, rows, caliber_card)
        row_count = len(rows)

        snapshot = snapshot_service.create_snapshot(
            user_id,
            question,
            dsl_payload,
            caliber_card,
            columns,
            rows,
            chart_spec,
            "",
            analysis_mode,
            sandbox_code,
        )
        snapshot_id = snapshot["snapshot_id"]
        turn = _append_session_turn(
            resolved_session_id,
            auth_user,
            question=question,
            dsl_payload=dsl_payload,
            intent_type=intent_type,
            change_notes=change_notes,
            summary="",
            trace_id=trace_id,
            cache_hit=cache_hit,
            update_active=True,
        )
        turn_index = int(turn["turn_index"])
        result_payload: dict[str, Any] = {
            "trace_id": trace_id,
            "snapshot_id": snapshot_id,
            "caliber_card": caliber_card,
            "columns": columns,
            "rows": rows,
            "row_count": row_count,
            "debug_sql": compiled_sql,
            "dsl_json": dsl_payload,
            "masked_columns": masked_columns,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "alternative_interpretations": list(alternative_interpretations or []),
            "cache_hit": cache_hit,
            "engine_mode": engine_mode,
            "sc_votes": sc_votes,
            **s2sql_fields,
            "chart_spec": chart_spec,
            "analysis_mode": analysis_mode,
            "sandbox_code": sandbox_code,
            "insights": insights,
            "is_truncated": is_truncated_current,
            "execution_trace": execution_trace,
            "recall_trace": recall_trace,
        }
        if complex_mode:
            result_payload["base_fetch_dsl"] = execution.get("base_fetch_dsl")
        if row_count == 0 and not complex_mode:
            result_payload["zero_result_diagnosis"] = _zero_result_diagnosis(
                dsl, auth_user, grounding["grounding_misses"]
            )
        yield "result", result_payload

        summary_text = ""
        summary_mode = "SKIPPED"
        aggregation_scope_final = "FULL_MEMORY"
        rls_scope_text = result_profiler.resolve_rls_scope_text(
            auth_user,
            caliber_card=caliber_card,
            rls_scope=str((caliber_card or {}).get("rls_scope") or "") or None,
        )
        summary_started = time.perf_counter()
        fact_pack: Any = None
        summary_start_emitted = False
        try:
            auto_summarize = result_profiler.should_auto_summarize(
                rows, columns_meta_current, is_truncated_current
            )
            if not auto_summarize:
                summary_mode = "SKIPPED"
                yield "summary_done", {
                    "trace_id": trace_id,
                    "summary_mode": "SKIPPED",
                    "verified": True,
                    "latency_ms": 0,
                    "rls_scope_text": rls_scope_text,
                    "aggregation_scope": aggregation_scope_final,
                }
            else:
                companion_result = None
                if is_truncated_current and not complex_mode:
                    companion_result = companion_agg_service.execute_companion_agg(
                        compiled_sql,
                        columns_meta_current,
                        columns=columns,
                        rows=rows,
                        datasource_id=datasource_id,
                        dialect=dialect_current,
                        caliber_card=caliber_card,
                        rls_scope_text=rls_scope_text,
                    )
                    if (
                        companion_result.aggregation_scope == "FULL_COMPANION_AGG"
                        and companion_result.total_rows is not None
                    ):
                        total_for_pack = int(companion_result.total_rows)
                    else:
                        total_for_pack = len(rows)
                else:
                    total_for_pack = len(rows)
                fact_pack = result_profiler.build_fact_pack(
                    question,
                    rows,
                    columns_meta_current,
                    companion_agg=companion_result,
                    auth_user=auth_user,
                    rls_scope=str((caliber_card or {}).get("rls_scope") or "") or None,
                    caliber_card=caliber_card,
                    is_truncated=is_truncated_current,
                    displayed_rows=len(rows),
                    total_rows=total_for_pack,
                    columns=columns,
                )
                aggregation_scope_final = str(fact_pack.aggregation_scope)
                rls_scope_text = fact_pack.rls_scope_text
                yield "summary_start", {
                    "trace_id": trace_id,
                    "aggregation_scope": aggregation_scope_final,
                    "total_rows": int(fact_pack.total_rows),
                    "rls_scope_text": rls_scope_text,
                    "is_truncated": bool(fact_pack.is_truncated),
                }
                summary_start_emitted = True
                model_config = model_routing_service.resolve_summary_model_config()
                summary_model_version = (
                    model_config.get("summary_model_version")
                    if model_config.get("summary_enabled", True)
                    else None
                )
                summary_mode, summary_text, sentences = await _generate_verified_summary(
                    fact_pack,
                    trace_id,
                    model_version=summary_model_version,
                )
                for sentence in sentences:
                    if sentence:
                        yield "summary_chunk", {
                            "sentence": sentence,
                            "verified": True,
                        }
                # 向后兼容旧前端/旧测试的 summary_delta 事件
                for sentence in sentences:
                    if sentence:
                        yield "summary_delta", {"delta": sentence}
                summary_latency_ms = _duration_ms(summary_started)
                yield "summary_done", {
                    "trace_id": trace_id,
                    "summary_mode": summary_mode,
                    "verified": True,
                    "latency_ms": summary_latency_ms,
                    "rls_scope_text": rls_scope_text,
                    "aggregation_scope": aggregation_scope_final,
                    "is_truncated": is_truncated_current,
                }
        except Exception as summary_exc:  # noqa: BLE001 - 总结异常降级模板，不阻断主结果
            logger.exception("Phase 9 流式总结管线异常，降级确定性模板")
            if fact_pack is None:
                try:
                    fact_pack = result_profiler.build_fact_pack(
                        question,
                        rows,
                        columns_meta_current,
                        auth_user=auth_user,
                        rls_scope=str((caliber_card or {}).get("rls_scope") or "") or None,
                        caliber_card=caliber_card,
                        is_truncated=is_truncated_current,
                        displayed_rows=len(rows),
                        total_rows=len(rows),
                        columns=columns,
                    )
                except Exception:  # noqa: BLE001
                    fact_pack = {
                        "rls_scope_text": rls_scope_text,
                        "aggregation_scope": "SAMPLE_TOP_N" if is_truncated_current else "FULL_MEMORY",
                        "is_truncated": is_truncated_current,
                        "displayed_rows": len(rows),
                        "total_rows": len(rows),
                        "metrics_profile": [],
                        "valid_number_pool": [],
                        "sample_rows": [],
                    }
            pack_dict = (
                fact_pack.model_dump(mode="json")
                if hasattr(fact_pack, "model_dump")
                else dict(fact_pack)
            )
            aggregation_scope_final = str(pack_dict.get("aggregation_scope") or aggregation_scope_final)
            rls_scope_text = str(pack_dict.get("rls_scope_text") or rls_scope_text)
            if not summary_start_emitted:
                yield "summary_start", {
                    "trace_id": trace_id,
                    "aggregation_scope": aggregation_scope_final,
                    "total_rows": int(pack_dict.get("total_rows") or len(rows)),
                    "rls_scope_text": rls_scope_text,
                    "is_truncated": bool(pack_dict.get("is_truncated", is_truncated_current)),
                }
            template_text = summary_verifier.render_deterministic_template(pack_dict)
            template_sentences = summary_verifier.split_summary_sentences(template_text)
            if not template_sentences:
                template_sentences = [template_text]
            summary_mode = "TEMPLATE_FALLBACK"
            summary_text = "".join(template_sentences)
            for sentence in template_sentences:
                if sentence:
                    yield "summary_chunk", {"sentence": sentence, "verified": True}
            for sentence in template_sentences:
                if sentence:
                    yield "summary_delta", {"delta": sentence}
            yield "summary_done", {
                "trace_id": trace_id,
                "summary_mode": "TEMPLATE_FALLBACK",
                "verified": True,
                "latency_ms": _duration_ms(summary_started),
                "rls_scope_text": rls_scope_text,
                "aggregation_scope": aggregation_scope_final,
                "is_truncated": is_truncated_current,
            }

        snapshot_service.update_snapshot_summary(
            snapshot_id,
            summary_text,
            summary_mode=summary_mode,
            is_truncated=is_truncated_current,
            aggregation_scope=aggregation_scope_final,
            rls_scope_text=rls_scope_text,
        )
        session_service.update_turn_summary(
            resolved_session_id, auth_user, turn_index, summary_text
        )
        visual_summary, visual_badge, visual_tags = _visual_stage_payload(
            chart_spec, masked_columns
        )
        visual_ms = _duration_ms(visual_started)
        yield "stage", _emit_stage(
            "VISUAL_AND_EXPLAIN",
            5,
            "生成图表与白盒解读",
            "done",
            visual_summary,
            visual_ms,
            visual_badge,
            visual_tags,
        )
        duration = _duration_ms(start)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=row_count,
                duration_ms=duration,
                status="SUCCESS",
                answer_summary=summary_text,
                error_message=None,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                summary_text=summary_text,
                summary_mode=summary_mode,
                is_truncated=is_truncated_current,
                aggregation_scope=aggregation_scope_final,
                rls_scope_text=rls_scope_text,
                **s2sql_fields,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
        except Exception:  # noqa: BLE001 - 审计失败不影响已产出结果与 done 事件
            logger.exception("写入流式问数审计日志失败")
        await _record_success_memory(
            question,
            engine_mode,
            dsl_payload,
            s2sql_fields.get("corrected_s2sql"),
            len(rows),
        )
        observe_query("success", _card_dialect(caliber_card), cache_hit)
        yield "done", {
            "trace_id": trace_id,
            "latency_ms": duration,
            "exec_status": "SUCCESS",
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "engine_mode": engine_mode,
            "sc_votes": sc_votes,
                    **_telemetry_done_kwargs(telemetry),
}
    except DegradedMetricError as exc:
        error_message = str(exc)
        duration = _duration_ms(start)
        degraded_pools = list(getattr(exc, "degraded_pools", None) or [])
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="DEGRADED",
                answer_summary=error_message,
                error_message=error_message,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
        except Exception:  # noqa: BLE001
            logger.exception("写入降级审计日志失败")
        observe_query("degraded", _card_dialect(caliber_card), cache_hit)
        yield "maintenance_degraded", {
            "trace_id": trace_id,
            "status": "MAINTENANCE_DEGRADED",
            "message": error_message,
            "degraded_pools": degraded_pools,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": cache_hit,
        }
        yield "done", {
            "trace_id": trace_id,
            "latency_ms": duration,
            "exec_status": "DEGRADED",
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "engine_mode": engine_mode,
            "sc_votes": sc_votes,
                    **_telemetry_done_kwargs(telemetry),
}
    except Exception as exc:  # noqa: BLE001 - SSE 统一输出 error 事件
        error_message = str(exc)
        error_code = _stream_error_code(exc)
        duration = _duration_ms(start)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=recalled_pools,
                dsl=dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="ERROR",
                answer_summary=f"查询处理失败：{error_message}",
                error_message=error_message,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
                engine_mode=engine_mode,
                sc_votes=sc_votes,
                            execution_trace=execution_trace,
                            **_telemetry_audit_kwargs(telemetry),
)
        except Exception:  # noqa: BLE001
            logger.exception("写入流式错误审计日志失败")
        observe_query("error", _card_dialect(caliber_card), cache_hit)
        yield "error", {
            "trace_id": trace_id,
            "code": error_code,
            "message": error_message,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": cache_hit,
        }


async def stream_rerun_events(
    dsl_payload: dict[str, Any],
    user_id: str | AuthUser = "admin",
    source_trace_id: str = "",
    reason: str = "CAPSULE_EDIT",
    session_id: str | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """免 LLM 确定性重查（SSE）：直接路由 -> 编译（强注入 RLS）-> 执行 -> 推送结果。"""
    auth_user = resolve_auth_user(user_id)
    user_id = auth_user.user_id
    trace_id = str(uuid.uuid4())
    start = time.perf_counter()
    question = _lookup_source_question(source_trace_id) or f"重查请求（{reason}）"
    compiled_sql: str | None = None
    caliber_card: dict[str, Any] | None = None
    dsl_dict: dict[str, Any] | None = None
    row_count = 0
    resolved_session_id: str | None = None
    turn_index: int | None = None
    intent_type = "NEW_QUERY"
    change_notes: list[str] = []
    cache_hit = False
    datasource_id: str | None = None
    try:
        dsl = QueryDSL.model_validate(dsl_payload)
        dsl_dict = dsl.model_dump(mode="json")
        if dsl.status != "READY":
            raise ValueError("rerun-dsl 仅支持 READY 状态的 QueryDSL")

        session_context = _resolve_rerun_session(
            session_id, source_trace_id, auth_user
        )
        if session_context is not None:
            resolved_session_id = str(session_context["session_id"])
            turn_index = session_context.get("active_turn_index")
            intent_type = "MODIFY_PREVIOUS"
            change_notes = ["微调 DSL 并写回会话上下文"]

        execution = _execute_ready_query(dsl, auth_user, [])
        columns = execution["columns"]
        rows = execution["rows"]
        compiled_sql = execution["compiled_sql"]
        caliber_card = execution["caliber_card"]
        masked_columns = execution["masked_columns"]
        cache_hit = bool(execution["cache_hit"])
        datasource_id = execution["datasource_id"]
        row_count = len(rows)

        # 微调后的 DSL 同步写回当前会话 active_dsl，下一轮自然语言追问从该版本继承
        if resolved_session_id:
            session_service.update_active_dsl(
                resolved_session_id, auth_user, dsl_dict
            )
        snapshot = snapshot_service.create_snapshot(
            user_id,
            question,
            dsl_dict,
            caliber_card,
            columns,
            rows,
            None,
            "",
            "SQL",
            None,
        )
        snapshot_id = snapshot["snapshot_id"]
        result_payload: dict[str, Any] = {
            "trace_id": trace_id,
            "snapshot_id": snapshot_id,
            "caliber_card": caliber_card,
            "columns": columns,
            "rows": rows,
            "row_count": row_count,
            "debug_sql": compiled_sql,
            "dsl_json": dsl_dict,
            "masked_columns": masked_columns,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": cache_hit,
        }
        if row_count == 0:
            result_payload["zero_result_diagnosis"] = _zero_result_diagnosis(
                dsl, auth_user, []
            )
        yield "result", result_payload

        summary_chunks = _rerun_summary_chunks(row_count, columns, caliber_card)
        summary = "".join(summary_chunks)
        snapshot_service.update_snapshot_summary(snapshot_id, summary)
        for chunk in summary_chunks:
            if chunk:
                yield "summary_delta", {"delta": chunk}

        duration = _duration_ms(start)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=None,
                dsl=dsl_dict,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=row_count,
                duration_ms=duration,
                status="SUCCESS",
                answer_summary=summary,
                error_message=None,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
            )
        except Exception:  # noqa: BLE001
            logger.exception("写入重查审计日志失败")
        await _record_success_memory(
            question,
            "DSL",
            dsl_dict,
            None,
            row_count,
        )
        observe_query("success", _card_dialect(caliber_card), cache_hit)
        yield "done", {
            "trace_id": trace_id,
            "latency_ms": duration,
            "exec_status": "SUCCESS",
            "session_id": resolved_session_id,
            "turn_index": turn_index,
        }
    except DegradedMetricError as exc:
        error_message = str(exc)
        duration = _duration_ms(start)
        degraded_pools = list(getattr(exc, "degraded_pools", None) or [])
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=None,
                dsl=dsl_dict or dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="DEGRADED",
                answer_summary=error_message,
                error_message=error_message,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
            )
        except Exception:  # noqa: BLE001
            logger.exception("写入重查降级审计日志失败")
        observe_query("degraded", _card_dialect(caliber_card), cache_hit)
        yield "maintenance_degraded", {
            "trace_id": trace_id,
            "status": "MAINTENANCE_DEGRADED",
            "message": error_message,
            "degraded_pools": degraded_pools,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": cache_hit,
        }
        yield "done", {
            "trace_id": trace_id,
            "latency_ms": duration,
            "exec_status": "DEGRADED",
            "session_id": resolved_session_id,
            "turn_index": turn_index,
        }
    except Exception as exc:  # noqa: BLE001
        error_message = str(exc)
        error_code = _stream_error_code(exc)
        duration = _duration_ms(start)
        try:
            _write_audit_log(
                trace_id=trace_id,
                user_id=user_id,
                question=question,
                recalled_pools=None,
                dsl=dsl_dict or dsl_payload,
                compiled_sql=compiled_sql,
                caliber_card=caliber_card,
                row_count=0,
                duration_ms=duration,
                status="ERROR",
                answer_summary=f"重查处理失败：{error_message}",
                error_message=error_message,
                session_id=resolved_session_id,
                turn_index=turn_index,
                intent_type=intent_type,
                datasource_id=datasource_id,
                cache_hit=cache_hit,
            )
        except Exception:  # noqa: BLE001
            logger.exception("写入重查错误审计日志失败")
        observe_query("error", _card_dialect(caliber_card), cache_hit)
        yield "error", {
            "trace_id": trace_id,
            "code": error_code,
            "message": error_message,
            "session_id": resolved_session_id,
            "turn_index": turn_index,
            "intent_type": intent_type,
            "change_notes": change_notes,
            "cache_hit": cache_hit,
        }


def normalize_feedback(raw_feedback: str) -> str:
    """将前端/调用方反馈值规范为 UP 或 DOWN。"""
    text = str(raw_feedback or "").strip().lower()
    up_values = {"up", "like", "thumbs_up", "thumbsup", "1", "点赞", "赞"}
    down_values = {"down", "dislike", "thumbs_down", "thumbsdown", "-1", "点踩", "踩"}
    if text in up_values:
        return "UP"
    if text in down_values:
        return "DOWN"
    raise FeedbackValidationError("feedback 仅支持 UP / DOWN（或 like / dislike / 1 / -1）")


def update_feedback(trace_id: str, feedback: str) -> dict[str, Any]:
    """更新指定 trace_id 的审计日志反馈状态。"""
    normalized = normalize_feedback(feedback)
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT log_id FROM query_audit_log WHERE trace_id = %s "
            "ORDER BY log_id DESC LIMIT 1",
            (trace_id,),
        ).fetchone()
        if row is None:
            raise FeedbackNotFoundError(f"未找到 trace_id 对应的审计日志：{trace_id}")
        conn.execute(
            "UPDATE query_audit_log SET user_feedback = %s WHERE trace_id = %s",
            (normalized, trace_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "success": True,
        "trace_id": trace_id,
        "user_feedback": normalized,
        "message": "反馈已记录",
    }


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def list_audit_logs(limit: int = 20) -> list[dict[str, Any]]:
    """返回最近 N 条审计日志（默认 20 条）。"""
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM query_audit_log ORDER BY log_id DESC LIMIT %s", (limit,)
        ).fetchall()
    finally:
        conn.close()
    logs: list[dict[str, Any]] = []
    for row in rows:
        logs.append(
            {
                "log_id": row["log_id"],
                "trace_id": row["trace_id"],
                "user_id": row["user_id"],
                "question": row["question"],
                "status": row["status"],
                "duration_ms": row["duration_ms"],
                "row_count": row["row_count"],
                "user_feedback": row["user_feedback"],
                "created_at": _normalize_value(row["created_at"]),
                "recalled_pools": _json_value(row["recalled_pools"]),
                "dsl": _json_value(row["dsl"]),
                "compiled_sql": row["compiled_sql"],
                "caliber_card": _json_value(row["caliber_card"]),
                "answer_summary": row["answer_summary"],
                "error_message": row["error_message"],
                "session_id": row.get("session_id"),
                "turn_index": row.get("turn_index"),
                "intent_type": row.get("intent_type"),
                "datasource_id": row.get("datasource_id"),
                "cache_hit": bool(row.get("cache_hit")),
                "engine_mode": row.get("engine_mode") or "DSL",
                "sc_votes": int(row.get("sc_votes") or 1),
                "parsed_s2sql": row.get("parsed_s2sql"),
                "corrected_s2sql": row.get("corrected_s2sql"),
                "sc_consensus_score": row.get("sc_consensus_score"),
                "model_version": row.get("model_version") or "base-27b",
                "prompt_mode": row.get("prompt_mode") or "FULL",
                "prompt_tokens": row.get("prompt_tokens"),
                "completion_tokens": row.get("completion_tokens"),
                "annotation_status": row.get("annotation_status") or "UNREVIEWED",
                "corrected_dsl_json": _json_value(row.get("corrected_dsl_json")),
                "annotated_by": row.get("annotated_by"),
                "annotated_at": _normalize_value(row.get("annotated_at")),
                "summary_text": row.get("summary_text"),
                "summary_mode": row.get("summary_mode"),
                "is_truncated": bool(row.get("is_truncated", False)),
                "aggregation_scope": row.get("aggregation_scope"),
                "rls_scope_text": row.get("rls_scope_text"),
                "execution_trace": _json_value(row.get("execution_trace_json")),
                "execution_trace_json": _json_value(row.get("execution_trace_json")),
                "recall_trace": (
                    (_json_value(row.get("execution_trace_json")) or {}).get("recall_trace")
                    if isinstance(_json_value(row.get("execution_trace_json")), dict)
                    else None
                ),
            }
        )
    return logs


def list_users() -> list[dict[str, Any]]:
    """返回演示用登录角色及权限说明。"""
    return [
        {
            "user_id": "admin",
            "display_name": "管理员(全量)",
            "scope": "ALL",
            "description": "全量数据权限（6 只产品）",
            "allowed_managers": None,
            "allowed_desk_ids": None,
        },
        {
            "user_id": "mgr_a",
            "display_name": "基金经理A(仅4只产品)",
            "scope": "manager_id IN ('MGR_A')",
            "description": "仅可查询基金经理A名下 4 只产品",
            "allowed_managers": ["MGR_A"],
            "allowed_desk_ids": ["DESK_A"],
        },
        {
            "user_id": "mgr_b",
            "display_name": "基金经理B(仅2只产品)",
            "scope": "manager_id IN ('MGR_B')",
            "description": "仅可查询基金经理B名下 2 只产品",
            "allowed_managers": ["MGR_B"],
            "allowed_desk_ids": ["DESK_B"],
        },
    ]
