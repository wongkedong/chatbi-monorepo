"""Phase 3B-2 离线回归评测引擎：DSL 语义等价比对与黄金集批量评测。"""

from __future__ import annotations

import inspect
import json
import time
import uuid
from collections import Counter
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from app.db.database import get_meta_conn
from app.models.dsl import QueryDSL
from app.models.modelops import (
    ALLOWED_GOLDEN_SPLITS,
    ALLOWED_PROMPT_MODES,
)
from app.services import ai_client
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query


class EvaluationNotFoundError(LookupError):
    """评测批次或黄金用例不存在。"""


class EvaluationValidationError(ValueError):
    """评测请求参数校验失败。"""


# ---------------------------------------------------------------------------
# 通用解析与规范化
# ---------------------------------------------------------------------------


def _parse_dsl(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    if isinstance(payload, str) and payload.strip():
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _normalize_scalar(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_normalize_scalar(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _normalize_scalar(value[key])
            for key in sorted(value.keys(), key=lambda item: str(item))
        }
    if isinstance(value, (int, float, str)):
        return value
    return str(value)


def _canonical(value: Any) -> str:
    return json.dumps(
        _normalize_scalar(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _normalized_dsl_payload(payload: Any) -> dict[str, Any]:
    data = _parse_dsl(payload)
    try:
        return QueryDSL.model_validate(data).model_dump(mode="json")
    except (ValidationError, Exception):  # noqa: BLE001 - 非法 DSL 退化为原始结构比对
        return _normalize_scalar(data)


def _upper(value: Any, default: str) -> str:
    text = str(value or "").strip().upper()
    return text or default


def _normalize_select(data: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in data.get("select") or []:
        if not isinstance(item, dict):
            continue
        pool_id = str(item.get("pool_id") or "").strip()
        if not pool_id:
            continue
        pairs.append((pool_id, _upper(item.get("agg"), "NONE")))
    return sorted(pairs)


def _normalize_condition(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    pool_id = str(raw.get("pool_id") or "").strip()
    if not pool_id:
        return None
    value = raw.get("value")
    if value is None:
        value_list: list[Any] = []
    elif isinstance(value, list):
        value_list = [_normalize_scalar(item) for item in value]
    else:
        value_list = [_normalize_scalar(value)]
    return {
        "pool_id": pool_id,
        "agg": _upper(raw.get("agg"), "NONE"),
        "op": _upper(raw.get("op"), "EQ"),
        "value": value_list,
    }


def _normalize_filters(data: dict[str, Any]) -> dict[str, Any]:
    raw_filters = data.get("filters")
    if not isinstance(raw_filters, dict):
        raw_filters = {}
    logic = _upper(raw_filters.get("logic"), "AND")
    conditions: list[dict[str, Any]] = []
    for raw in raw_filters.get("conditions") or []:
        condition = _normalize_condition(raw)
        if condition is not None:
            conditions.append(condition)
    if logic == "AND":
        conditions.sort(key=lambda item: _canonical(item))
    return {"logic": logic, "conditions": conditions}


def _normalize_time_range(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    normalized: dict[str, Any] = {
        "time_pool_id": str(raw.get("time_pool_id") or "").strip(),
        "type": _upper(raw.get("type"), "LATEST"),
    }
    if raw.get("relative_unit") is not None:
        normalized["relative_unit"] = _upper(raw.get("relative_unit"), "")
    if raw.get("relative_value") is not None:
        try:
            normalized["relative_value"] = int(raw["relative_value"])
        except (TypeError, ValueError):
            normalized["relative_value"] = raw["relative_value"]
    if raw.get("start_date") is not None:
        normalized["start_date"] = str(raw["start_date"])
    if raw.get("end_date") is not None:
        normalized["end_date"] = str(raw["end_date"])
    return normalized


def _normalize_order_by(data: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in data.get("order_by") or []:
        if not isinstance(raw, dict):
            continue
        pool_id = str(raw.get("pool_id") or "").strip()
        if not pool_id:
            continue
        result.append(
            {
                "pool_id": pool_id,
                "agg": _upper(raw.get("agg"), "NONE"),
                "direction": _upper(raw.get("direction"), "DESC"),
            }
        )
    return result


def _normalize_limit(data: dict[str, Any]) -> int:
    raw = data.get("limit", 1000)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 1000


def _normalize_comparisons(data: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in data.get("comparisons") or []:
        if not isinstance(raw, dict):
            continue
        pool_id = str(raw.get("pool_id") or "").strip()
        if not pool_id:
            continue
        result.append(
            {
                "type": _upper(raw.get("type"), "YOY"),
                "pool_id": pool_id,
                "agg": _upper(raw.get("agg"), "SUM"),
                "output_mode": _upper(raw.get("output_mode"), "RATE_AND_DIFF"),
            }
        )
    result.sort(key=_canonical)
    return result


def _normalize_window_rank(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    order_by_pool_id = str(raw.get("order_by_pool_id") or "").strip()
    if not order_by_pool_id:
        return None
    partition_by = [
        str(item).strip()
        for item in (raw.get("partition_by") or [])
        if str(item).strip()
    ]
    try:
        top_n = int(raw.get("top_n", 3))
    except (TypeError, ValueError):
        top_n = 3
    return {
        "partition_by": sorted(partition_by),
        "order_by_pool_id": order_by_pool_id,
        "agg": _upper(raw.get("agg"), "SUM"),
        "direction": _upper(raw.get("direction"), "DESC"),
        "top_n": top_n,
    }


def _normalize_rolling(data: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in data.get("rolling") or []:
        if not isinstance(raw, dict):
            continue
        pool_id = str(raw.get("pool_id") or "").strip()
        if not pool_id:
            continue
        try:
            window_size = int(raw.get("window_size", 1))
        except (TypeError, ValueError):
            window_size = 1
        result.append(
            {
                "pool_id": pool_id,
                "agg": _upper(raw.get("agg"), "AVG"),
                "window_size": window_size,
                "unit": _upper(raw.get("unit"), "TRADING_DAY"),
            }
        )
    result.sort(key=_canonical)
    return result


def _semantic_shape(payload: Any) -> dict[str, Any]:
    data = _parse_dsl(payload)
    return {
        "status": _upper(data.get("status"), "READY"),
        "select": _normalize_select(data),
        "filters": _normalize_filters(data),
        "time_range": _normalize_time_range(data.get("time_range")),
        "order_by": _normalize_order_by(data),
        "limit": _normalize_limit(data),
        "comparisons": _normalize_comparisons(data),
        "window_rank": _normalize_window_rank(data.get("window_rank")),
        "rolling": _normalize_rolling(data),
    }


def _format_condition(condition: dict[str, Any]) -> str:
    return (
        f"{condition['pool_id']}.{condition['agg']} {condition['op']} "
        f"{json.dumps(condition['value'], ensure_ascii=False)}"
    )


def compare_dsl_equivalence(
    expected_dsl: Any, predicted_dsl: Any
) -> dict[str, Any]:
    """确定性比对待评测 DSL 与黄金期望 DSL。"""
    expected_exact = _normalized_dsl_payload(expected_dsl)
    predicted_exact = _normalized_dsl_payload(predicted_dsl)
    exact_match = _canonical(expected_exact) == _canonical(predicted_exact)

    expected = _semantic_shape(expected_dsl)
    predicted = _semantic_shape(predicted_dsl)
    diffs: list[str] = []

    if expected["status"] != predicted["status"]:
        diffs.append(
            f"status 不一致：预期 {expected['status']}，实际 {predicted['status']}"
        )

    if expected["select"] != predicted["select"]:
        exp_counter = Counter(expected["select"])
        act_counter = Counter(predicted["select"])
        missing = list((exp_counter - act_counter).elements())
        extra = list((act_counter - exp_counter).elements())
        parts: list[str] = ["select 不一致"]
        if missing:
            parts.append(
                "缺少字段 "
                + "、".join(f"({pid}, {agg})" for pid, agg in missing)
            )
        if extra:
            parts.append(
                "多出字段 "
                + "、".join(f"({pid}, {agg})" for pid, agg in extra)
            )
        diffs.append("：".join(parts))

    expected_filters = expected["filters"]
    predicted_filters = predicted["filters"]
    if expected_filters != predicted_filters:
        parts: list[str] = ["filters 不一致"]
        if expected_filters["logic"] != predicted_filters["logic"]:
            parts.append(
                f"logic 预期 {expected_filters['logic']}，实际 {predicted_filters['logic']}"
            )
        exp_counter = Counter(
            _canonical(item) for item in expected_filters["conditions"]
        )
        act_counter = Counter(
            _canonical(item) for item in predicted_filters["conditions"]
        )
        missing_keys = list((exp_counter - act_counter).elements())
        extra_keys = list((act_counter - exp_counter).elements())
        cond_by_key = {
            _canonical(item): item
            for item in expected_filters["conditions"]
            + predicted_filters["conditions"]
        }
        if missing_keys:
            parts.append(
                "缺少条件 "
                + "、".join(
                    _format_condition(cond_by_key[key]) for key in missing_keys
                )
            )
        if extra_keys:
            parts.append(
                "多出条件 "
                + "、".join(
                    _format_condition(cond_by_key[key]) for key in extra_keys
                )
            )
        if len(parts) == 1:
            parts.append(
                "条件顺序或内容不同：预期 "
                f"{json.dumps(expected_filters, ensure_ascii=False, sort_keys=True)}，"
                "实际 "
                f"{json.dumps(predicted_filters, ensure_ascii=False, sort_keys=True)}"
            )
        diffs.append("：".join(parts))

    if expected["time_range"] != predicted["time_range"]:
        diffs.append(
            "time_range 不一致：预期 "
            f"{json.dumps(expected['time_range'], ensure_ascii=False, sort_keys=True)}，"
            "实际 "
            f"{json.dumps(predicted['time_range'], ensure_ascii=False, sort_keys=True)}"
        )

    if expected["order_by"] != predicted["order_by"]:
        diffs.append(
            "order_by 不一致：预期 "
            f"{json.dumps(expected['order_by'], ensure_ascii=False, sort_keys=True)}，"
            "实际 "
            f"{json.dumps(predicted['order_by'], ensure_ascii=False, sort_keys=True)}"
        )

    if expected["limit"] != predicted["limit"]:
        diffs.append(
            f"limit 不一致：预期 {expected['limit']}，实际 {predicted['limit']}"
        )

    if expected["comparisons"] != predicted["comparisons"]:
        diffs.append(
            "comparisons 不一致：预期 "
            f"{json.dumps(expected['comparisons'], ensure_ascii=False, sort_keys=True)}，"
            "实际 "
            f"{json.dumps(predicted['comparisons'], ensure_ascii=False, sort_keys=True)}"
        )

    if expected["window_rank"] != predicted["window_rank"]:
        diffs.append(
            "window_rank 不一致：预期 "
            f"{json.dumps(expected['window_rank'], ensure_ascii=False, sort_keys=True)}，"
            "实际 "
            f"{json.dumps(predicted['window_rank'], ensure_ascii=False, sort_keys=True)}"
        )

    if expected["rolling"] != predicted["rolling"]:
        diffs.append(
            "rolling 不一致：预期 "
            f"{json.dumps(expected['rolling'], ensure_ascii=False, sort_keys=True)}，"
            "实际 "
            f"{json.dumps(predicted['rolling'], ensure_ascii=False, sort_keys=True)}"
        )

    semantic_equivalent = len(diffs) == 0
    return {
        "dsl_exact_match": bool(exact_match),
        "dsl_semantic_equiv": bool(semantic_equivalent),
        "diff_summary": "" if semantic_equivalent else "；".join(diffs),
    }


# ---------------------------------------------------------------------------
# 批量回归评测
# ---------------------------------------------------------------------------


def _to_iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _json_value(value: Any) -> Any:
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def _row_to_eval_run(row: Any) -> dict[str, Any]:
    raw_score = row.get("sc_consensus_score")
    try:
        score = float(raw_score) if raw_score is not None else None
    except (TypeError, ValueError):
        score = None
    return {
        "eval_id": str(row["eval_id"]),
        "run_name": str(row.get("run_name") or ""),
        "model_version": str(row.get("model_version") or "base-27b"),
        "prompt_mode": str(row.get("prompt_mode") or "FULL"),
        "engine_mode": str(row.get("engine_mode") or "DSL"),
        "sc_votes": int(row.get("sc_votes") or 1),
        "parsed_s2sql": row.get("parsed_s2sql"),
        "corrected_s2sql": row.get("corrected_s2sql"),
        "sc_consensus_score": score,
        "domain_id": row.get("domain_id"),
        "split": row.get("split"),
        "total_cases": int(row.get("total_cases") or 0),
        "dsl_exact_match_count": int(row.get("dsl_exact_match_count") or 0),
        "dsl_equiv_count": int(row.get("dsl_equiv_count") or 0),
        "sql_compile_pass_count": int(row.get("sql_compile_pass_count") or 0),
        "avg_latency_ms": float(row.get("avg_latency_ms") or 0.0),
        "avg_prompt_tokens": float(row.get("avg_prompt_tokens") or 0.0),
        "dsl_equiv_rate": float(row.get("dsl_equiv_rate") or 0.0),
        "sql_compile_pass_rate": float(row.get("sql_compile_pass_rate") or 0.0),
        "created_by": str(row.get("created_by") or ""),
        "created_at": _to_iso(row.get("created_at")),
        "finished_at": _to_iso(row.get("finished_at")),
    }


def _row_to_eval_item(row: Any) -> dict[str, Any]:
    return {
        "item_id": int(row["item_id"]),
        "eval_id": str(row["eval_id"]),
        "case_id": str(row["case_id"]) if row.get("case_id") is not None else None,
        "question": str(row.get("question") or ""),
        "predicted_dsl_json": _json_value(row.get("predicted_dsl_json")),
        "expected_dsl_json": _json_value(row.get("expected_dsl_json")),
        "dsl_exact_match": bool(row.get("dsl_exact_match")),
        "dsl_semantic_equiv": bool(row.get("dsl_semantic_equiv")),
        "sql_compile_ok": bool(row.get("sql_compile_ok")),
        "latency_ms": int(row.get("latency_ms") or 0),
        "prompt_tokens": int(row.get("prompt_tokens") or 0),
        "completion_tokens": int(row.get("completion_tokens") or 0),
        "diff_summary": str(row.get("diff_summary") or ""),
    }


def _resolve_prompt_mode(
    conn: psycopg.Connection,
    model_version: str,
    explicit_mode: str | None,
) -> str:
    if explicit_mode is not None and str(explicit_mode).strip():
        mode = str(explicit_mode).strip().upper()
        if mode not in ALLOWED_PROMPT_MODES:
            raise EvaluationValidationError("prompt_mode 仅支持 FULL / COMPACT_LORA")
        return mode
    row = conn.execute(
        "SELECT prompt_mode FROM ai_model_route "
        "WHERE route_id = %s OR adapter_model_name = %s "
        "ORDER BY CASE WHEN route_id = %s THEN 0 ELSE 1 END LIMIT 1",
        (model_version, model_version, model_version),
    ).fetchone()
    if row is not None:
        mode = str(row["prompt_mode"] or "FULL").upper()
        if mode in ALLOWED_PROMPT_MODES:
            return mode
    return "FULL"


def _sql_compile_dryrun(predicted: Any) -> tuple[bool, str]:
    data = _parse_dsl(predicted)
    if not data:
        return False, "预测 DSL 为空"
    try:
        dsl = QueryDSL.model_validate(data)
    except ValidationError as exc:
        return False, f"预测 DSL 结构校验失败：{exc.errors()[:1]}"
    try:
        plan = route_query(dsl, "admin")
        compile_sql(dsl, plan, "admin")
    except Exception as exc:  # noqa: BLE001 - 编译失败记录为不通过
        return False, str(exc)
    return True, ""


async def run_evaluation(
    payload: Any = None,
    admin_user: Any = "admin",
    *,
    run_name: str | None = None,
    model_version: str | None = None,
    prompt_mode: str | None = None,
    domain_id: str | None = None,
    split: str | None = None,
) -> dict[str, Any]:
    """拉取 VERIFIED 黄金用例执行批量回归评测并落库 ai_eval_run / ai_eval_item。"""
    data: dict[str, Any] = {}
    explicit_prompt_mode = prompt_mode
    if payload is not None:
        if hasattr(payload, "model_dump"):
            data = payload.model_dump(mode="json")
            if hasattr(payload, "model_fields_set") and "prompt_mode" not in payload.model_fields_set:
                explicit_prompt_mode = None
        else:
            raw = dict(payload) if isinstance(payload, dict) else {}
            data = raw
            if "prompt_mode" not in raw:
                explicit_prompt_mode = None
    if model_version is not None:
        data["model_version"] = model_version
    if run_name is not None:
        data["run_name"] = run_name
    if domain_id is not None or "domain_id" in data:
        if domain_id is not None:
            data["domain_id"] = domain_id
    if split is not None:
        data["split"] = split
    if prompt_mode is not None:
        explicit_prompt_mode = prompt_mode

    eval_model_version = str(data.get("model_version") or "base-27b").strip() or "base-27b"
    eval_run_name = str(data.get("run_name") or "").strip()
    eval_engine_mode = str(data.get("engine_mode") or "DSL").strip().upper() or "DSL"
    if eval_engine_mode not in {"DSL", "S2SQL", "AUTO"}:
        raise EvaluationValidationError("engine_mode 仅支持 DSL / S2SQL / AUTO")
    try:
        eval_sc_votes = int(data.get("sc_votes") or 1)
    except (TypeError, ValueError) as exc:
        raise EvaluationValidationError("sc_votes 必须为 1~9 的整数") from exc
    if eval_sc_votes < 1 or eval_sc_votes > 9:
        raise EvaluationValidationError("sc_votes 必须为 1~9 的整数")
    eval_domain = (
        str(data.get("domain_id")).strip() if data.get("domain_id") not in (None, "") else None
    )
    raw_split = data.get("split", "EVAL")
    eval_split: str | None
    if raw_split in (None, ""):
        eval_split = None
    else:
        eval_split = str(raw_split).strip().upper()
        if eval_split not in ALLOWED_GOLDEN_SPLITS:
            raise EvaluationValidationError("split 仅支持 TRAIN / EVAL")

    conn = get_meta_conn()
    try:
        resolved_prompt_mode = _resolve_prompt_mode(
            conn, eval_model_version, explicit_prompt_mode
        )
        clauses = ["status = 'VERIFIED'"]
        params: list[Any] = []
        if eval_domain:
            clauses.append("domain_id = %s")
            params.append(eval_domain)
        if eval_split:
            clauses.append("split = %s")
            params.append(eval_split)
        case_rows = conn.execute(
            "SELECT * FROM ai_golden_dataset WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at ASC, case_id ASC",
            params,
        ).fetchall()
    finally:
        conn.close()

    eval_id = str(uuid.uuid4())
    created_by = str(
        getattr(admin_user, "user_id", None) or admin_user or "admin"
    )
    items: list[dict[str, Any]] = []
    latencies: list[int] = []
    prompt_tokens_list: list[int] = []
    run_parsed_s2sql: str | None = None
    run_corrected_s2sql: str | None = None
    run_sc_consensus_score: float | None = None

    parse_fn = ai_client.parse_dsl
    try:
        parse_params = inspect.signature(parse_fn).parameters
        accepts_kw = any(
            item.kind == inspect.Parameter.VAR_KEYWORD
            for item in parse_params.values()
        )
    except (TypeError, ValueError):
        parse_params = {}
        accepts_kw = True

    for case_row in case_rows:
        case_id = str(case_row["case_id"])
        question = str(case_row.get("question") or "")
        expected_dsl = _json_value(case_row.get("expected_dsl_json")) or {}
        previous_dsl = _json_value(case_row.get("previous_dsl_json"))
        predicted_dsl: dict[str, Any] | None = None
        prompt_tokens = 0
        completion_tokens = 0
        error_message = ""
        started = time.perf_counter()
        try:
            parse_kwargs: dict[str, Any] = {
                "trace_id": f"eval-{eval_id}-{case_id[:8]}",
                "question": question,
                "top_k": 15,
                "previous_dsl": previous_dsl if isinstance(previous_dsl, dict) else None,
                "force_model_version": eval_model_version,
                "routing_key": f"eval:{case_id}",
            }
            if accepts_kw or "engine_mode" in parse_params:
                parse_kwargs["engine_mode"] = eval_engine_mode
            if accepts_kw or "sc_votes" in parse_params:
                parse_kwargs["sc_votes"] = eval_sc_votes
            response = await parse_fn(**parse_kwargs)
            latency_ms = int((time.perf_counter() - started) * 1000)
            raw_predicted = response.get("dsl") or {}
            predicted_dsl = raw_predicted if isinstance(raw_predicted, dict) else {}
            prompt_tokens = int(response.get("prompt_tokens") or 0)
            completion_tokens = int(response.get("completion_tokens") or 0)
            if run_parsed_s2sql is None and response.get("parsed_s2sql"):
                run_parsed_s2sql = str(response.get("parsed_s2sql"))
            if run_corrected_s2sql is None and response.get("corrected_s2sql"):
                run_corrected_s2sql = str(response.get("corrected_s2sql"))
            if run_sc_consensus_score is None and response.get("sc_consensus_score") is not None:
                try:
                    run_sc_consensus_score = float(response.get("sc_consensus_score"))
                except (TypeError, ValueError):
                    run_sc_consensus_score = None
        except Exception as exc:  # noqa: BLE001 - 单条失败记录明细，批次继续完成
            latency_ms = int((time.perf_counter() - started) * 1000)
            predicted_dsl = None
            error_message = f"cokeai 解析失败：{exc}"

        if predicted_dsl is None:
            comparison = {
                "dsl_exact_match": False,
                "dsl_semantic_equiv": False,
                "diff_summary": error_message or "预测 DSL 为空",
            }
            sql_compile_ok = False
        else:
            comparison = compare_dsl_equivalence(expected_dsl, predicted_dsl)
            sql_compile_ok, compile_error = _sql_compile_dryrun(predicted_dsl)
            if not sql_compile_ok and not comparison["diff_summary"]:
                comparison["diff_summary"] = f"SQL 编译失败：{compile_error}"
            elif not sql_compile_ok:
                suffix = f"SQL 编译失败：{compile_error}"
                comparison["diff_summary"] = (
                    f"{comparison['diff_summary']}；{suffix}"
                    if comparison["diff_summary"]
                    else suffix
                )

        latencies.append(latency_ms)
        prompt_tokens_list.append(prompt_tokens)
        items.append(
            {
                "eval_id": eval_id,
                "case_id": case_id,
                "question": question,
                "predicted_dsl_json": predicted_dsl,
                "expected_dsl_json": expected_dsl,
                "dsl_exact_match": bool(comparison["dsl_exact_match"]),
                "dsl_semantic_equiv": bool(comparison["dsl_semantic_equiv"]),
                "sql_compile_ok": bool(sql_compile_ok),
                "latency_ms": latency_ms,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "diff_summary": str(comparison["diff_summary"] or ""),
            }
        )

    total_cases = len(items)
    exact_count = sum(1 for item in items if item["dsl_exact_match"])
    equiv_count = sum(1 for item in items if item["dsl_semantic_equiv"])
    compile_pass_count = sum(1 for item in items if item["sql_compile_ok"])
    avg_latency = (
        round(sum(latencies) / total_cases, 4) if total_cases else 0.0
    )
    avg_prompt_tokens = (
        round(sum(prompt_tokens_list) / total_cases, 4) if total_cases else 0.0
    )
    equiv_rate = round(equiv_count / total_cases, 6) if total_cases else 0.0
    compile_rate = round(compile_pass_count / total_cases, 6) if total_cases else 0.0

    conn = get_meta_conn()
    try:
        run_row = conn.execute(
            "INSERT INTO ai_eval_run "
            "(eval_id, run_name, model_version, prompt_mode, engine_mode, sc_votes, "
            " parsed_s2sql, corrected_s2sql, sc_consensus_score, "
            " domain_id, split, "
            " total_cases, dsl_exact_match_count, dsl_equiv_count, sql_compile_pass_count, "
            " avg_latency_ms, avg_prompt_tokens, dsl_equiv_rate, sql_compile_pass_rate, "
            " created_by, finished_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()) "
            "RETURNING *",
            (
                eval_id,
                eval_run_name,
                eval_model_version,
                resolved_prompt_mode,
                eval_engine_mode,
                eval_sc_votes,
                run_parsed_s2sql,
                run_corrected_s2sql,
                run_sc_consensus_score,
                eval_domain,
                eval_split,
                total_cases,
                exact_count,
                equiv_count,
                compile_pass_count,
                avg_latency,
                avg_prompt_tokens,
                equiv_rate,
                compile_rate,
                created_by,
            ),
        ).fetchone()
        for item in items:
            item_row = conn.execute(
                "INSERT INTO ai_eval_item "
                "(eval_id, case_id, question, predicted_dsl_json, expected_dsl_json, "
                " dsl_exact_match, dsl_semantic_equiv, sql_compile_ok, latency_ms, "
                " prompt_tokens, completion_tokens, diff_summary) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING item_id",
                (
                    eval_id,
                    item["case_id"],
                    item["question"],
                    Jsonb(item["predicted_dsl_json"])
                    if item["predicted_dsl_json"] is not None
                    else None,
                    Jsonb(item["expected_dsl_json"]),
                    item["dsl_exact_match"],
                    item["dsl_semantic_equiv"],
                    item["sql_compile_ok"],
                    item["latency_ms"],
                    item["prompt_tokens"],
                    item["completion_tokens"],
                    item["diff_summary"],
                ),
            ).fetchone()
            item["item_id"] = int(item_row["item_id"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    result = _row_to_eval_run(run_row)
    result["items"] = items
    return result


def list_eval_runs(
    model_version: str | None = None,
    domain_id: str | None = None,
    limit: int = 20,
    page: int = 1,
) -> dict[str, Any]:
    """分页查询评测批次列表。"""
    safe_limit = max(1, min(100, int(limit or 20)))
    safe_page = max(1, int(page or 1))
    clauses: list[str] = []
    params: list[Any] = []
    if model_version:
        clauses.append("model_version = %s")
        params.append(str(model_version).strip())
    if domain_id:
        clauses.append("domain_id = %s")
        params.append(str(domain_id).strip())
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    offset = (safe_page - 1) * safe_limit
    conn = get_meta_conn()
    try:
        total_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM ai_eval_run {where}", params
        ).fetchone()
        rows = conn.execute(
            f"SELECT * FROM ai_eval_run {where}"
            "ORDER BY created_at DESC, eval_id DESC LIMIT %s OFFSET %s",
            [*params, safe_limit, offset],
        ).fetchall()
    finally:
        conn.close()
    return {
        "items": [_row_to_eval_run(row) for row in rows],
        "total": int(total_row["cnt"]) if total_row else 0,
    }


def get_evaluation_run(eval_id: str) -> dict[str, Any]:
    """查询单个评测批次与逐题明细。"""
    conn = get_meta_conn()
    try:
        run_row = conn.execute(
            "SELECT * FROM ai_eval_run WHERE eval_id::text = %s",
            (str(eval_id),),
        ).fetchone()
        if run_row is None:
            raise EvaluationNotFoundError(f"评测批次不存在：{eval_id}")
        item_rows = conn.execute(
            "SELECT * FROM ai_eval_item WHERE eval_id::text = %s "
            "ORDER BY item_id ASC",
            (str(eval_id),),
        ).fetchall()
    finally:
        conn.close()
    result = _row_to_eval_run(run_row)
    result["items"] = [_row_to_eval_item(row) for row in item_rows]
    return result
