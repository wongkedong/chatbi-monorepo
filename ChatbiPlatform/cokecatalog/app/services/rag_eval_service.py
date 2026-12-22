"""Phase 6B Task 4：召回离线评测、最佳版本留优与对比学习三元组脱敏导出。

- ``run_rag_evaluation``：拉取 VERIFIED 黄金集，从 expected DSL 提取标准答案语义字段，
  逐题调用 cokeai ``/internal/v1/rag/debug-recall``，计算 Recall@5/10、MRR、
  NDCG@10 与平均召回耗时，落库 ``rag_eval_run`` / ``rag_eval_item``，回写
  ``rag_index_version.metrics_json``，并按需自动标记历史最佳版本；
- ``export_embedding_triplets``：遍历 VERIFIED 黄金集与 CORRECTED 审计日志，
  以富语义卡片为正样本、误召回字段卡片为难负样本，问句与输出行均做
  PII（手机号 / 身份证号 / 邮箱）脱敏后流式输出 JSONL。
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from datetime import date, datetime
from typing import Any, Iterator

from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db.database import get_meta_conn
from app.services import ai_client, annotation_service, rag_index_service
from app.services.rag_index_service import RagIndexNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_EVAL_TOP_K = 15
DEFAULT_TRIPLET_TOP_K = 15
DEFAULT_MAX_HARD_NEGATIVES = 5


class RagEvalError(RuntimeError):
    """召回评测或三元组导出异常。"""


class RagEvalNotFoundError(RagEvalError, LookupError):
    """评测版本/评测报告不存在。"""


class RagEvalValidationError(RagEvalError, ValueError):
    """评测或导出参数校验失败。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _to_iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _parse_json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def _parse_dict(value: Any) -> dict[str, Any]:
    parsed = _parse_json_value(value)
    return parsed if isinstance(parsed, dict) else {}


def _resolve_actor(admin_user: Any) -> str:
    if admin_user is None:
        return "admin"
    if isinstance(admin_user, str):
        return admin_user.strip() or "admin"
    if isinstance(admin_user, dict):
        for key in ("user_id", "username", "sub"):
            value = str(admin_user.get(key) or "").strip()
            if value:
                return value
        return "admin"
    for attr in ("user_id", "username"):
        value = str(getattr(admin_user, attr, "") or "").strip()
        if value:
            return value
    return "admin"


def _normalize_id_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            except json.JSONDecodeError:
                pass
        return [text]
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in result:
                result.append(text)
        return result
    return []


# ---------------------------------------------------------------------------
# 标准答案字段提取（覆盖 select/filters/order_by/comparisons/window_rank/rolling）
# ---------------------------------------------------------------------------


def extract_expected_pool_ids(expected_dsl_json: Any) -> list[str]:
    """从 expected DSL 中提取标准答案语义字段 ID 列表（去重且保持产出现顺序）。"""
    dsl = _parse_json_value(expected_dsl_json)
    if not isinstance(dsl, dict):
        return []
    result: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in result:
            result.append(text)

    def _collect_section(node: Any) -> None:
        if isinstance(node, dict):
            partition = node.get("partition_by")
            if isinstance(partition, list):
                for item in partition:
                    if isinstance(item, str):
                        _add(item)
                    elif isinstance(item, (dict, list)):
                        _collect_section(item)
            elif isinstance(partition, dict):
                _collect_section(partition)
            for key in ("pool_id", "order_by_pool_id", "time_pool_id"):
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    _add(value)
            conditions = node.get("conditions")
            if isinstance(conditions, list):
                for item in conditions:
                    if isinstance(item, str):
                        _add(item)
                    elif isinstance(item, (dict, list)):
                        _collect_section(item)
            elif isinstance(conditions, dict):
                _collect_section(conditions)
            if "filters" in node and isinstance(node.get("filters"), (dict, list)):
                _collect_section(node["filters"])
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, (dict, list)):
                    _collect_section(item)

    for section_key in (
        "select",
        "filters",
        "order_by",
        "comparisons",
        "window_rank",
        "rolling",
    ):
        if section_key in dsl:
            _collect_section(dsl.get(section_key))
    return result


# ---------------------------------------------------------------------------
# 指标计算
# ---------------------------------------------------------------------------


def compute_case_metrics(
    expected_pool_ids: list[str],
    recalled_pool_ids: list[str],
) -> dict[str, Any]:
    """单题指标：命中@5/10、Recall@5/10、RR、NDCG@10。"""
    expected = _normalize_id_list(expected_pool_ids)
    recalled = _normalize_id_list(recalled_pool_ids)
    expected_set = set(expected)
    top5 = recalled[:5]
    top10 = recalled[:10]
    hit_at_5 = any(pool_id in expected_set for pool_id in top5)
    hit_at_10 = any(pool_id in expected_set for pool_id in top10)
    reciprocal_rank = 0.0
    for rank, pool_id in enumerate(recalled, start=1):
        if pool_id in expected_set:
            reciprocal_rank = 1.0 / float(rank)
            break
    if expected:
        recall_at_5 = len([pid for pid in top5 if pid in expected_set]) / len(expected_set)
        recall_at_10 = len([pid for pid in top10 if pid in expected_set]) / len(expected_set)
    else:
        recall_at_5 = 0.0
        recall_at_10 = 0.0

    dcg = 0.0
    for rank, pool_id in enumerate(top10, start=1):
        if pool_id in expected_set:
            dcg += 1.0 / math.log2(rank + 1)
    ideal_count = min(len(expected_set), 10)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_count + 1))
    ndcg_at_10 = (dcg / idcg) if idcg > 0 else 0.0
    return {
        "hit_at_5": bool(hit_at_5),
        "hit_at_10": bool(hit_at_10),
        "reciprocal_rank": float(reciprocal_rank),
        "recall_at_5": float(recall_at_5),
        "recall_at_10": float(recall_at_10),
        "ndcg_at_10": float(ndcg_at_10),
    }


# ---------------------------------------------------------------------------
# 离线评测：Recall@5/10 / MRR / NDCG@10
# ---------------------------------------------------------------------------


def _load_eval_cases(dataset_tag: str) -> list[dict[str, Any]]:
    clauses = ["status = 'VERIFIED'"]
    params: list[Any] = []
    tag = str(dataset_tag or "ALL").strip() or "ALL"
    if tag.upper() != "ALL":
        clauses.append("%s = ANY(tags)")
        params.append(tag)
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT case_id, question, expected_dsl_json "
            "FROM ai_golden_dataset WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at ASC, case_id ASC",
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _version_metrics_tuple(metrics: dict[str, Any]) -> tuple[float, float]:
    try:
        recall_at_10 = float(metrics.get("recall_at_10") or 0.0)
    except (TypeError, ValueError):
        recall_at_10 = 0.0
    try:
        mrr = float(metrics.get("mrr") or 0.0)
    except (TypeError, ValueError):
        mrr = 0.0
    return recall_at_10, mrr


def _should_auto_mark_best(
    conn: Any,
    version_id: str,
    current_metrics: dict[str, Any],
) -> bool:
    current_tuple = _version_metrics_tuple(current_metrics)
    if current_tuple <= (0.0, 0.0):
        return False
    rows = conn.execute(
        "SELECT version_id, metrics_json FROM rag_index_version "
        "WHERE version_id <> %s",
        (str(version_id),),
    ).fetchall()
    historical: list[tuple[float, float]] = []
    for row in rows:
        metrics = _parse_dict(row.get("metrics_json"))
        tuple_value = _version_metrics_tuple(metrics)
        if tuple_value > (0.0, 0.0):
            historical.append(tuple_value)
    return all(current_tuple > item for item in historical)


def _row_to_eval_run(row: Any) -> dict[str, Any]:
    return {
        "eval_id": str(row["eval_id"]),
        "version_id": str(row["version_id"]) if row.get("version_id") else None,
        "dataset_tag": str(row.get("dataset_tag") or "ALL"),
        "total_queries": int(row.get("total_queries") or 0),
        "recall_at_5": float(row.get("recall_at_5") or 0.0),
        "recall_at_10": float(row.get("recall_at_10") or 0.0),
        "mrr": float(row.get("mrr") or 0.0),
        "ndcg_at_10": float(row.get("ndcg_at_10") or 0.0),
        "avg_latency_ms": float(row.get("avg_latency_ms") or 0.0),
        "triggered_by": row.get("triggered_by"),
        "created_at": _to_iso(row.get("created_at")),
    }


def _row_to_eval_item(row: Any) -> dict[str, Any]:
    return {
        "item_id": int(row["item_id"]),
        "eval_id": str(row["eval_id"]),
        "case_id": str(row["case_id"]) if row.get("case_id") else None,
        "question": str(row.get("question") or ""),
        "expected_pool_ids": _normalize_id_list(row.get("expected_pool_ids")),
        "recalled_pool_ids": _normalize_id_list(row.get("recalled_pool_ids")),
        "hit_at_5": bool(row.get("hit_at_5")),
        "hit_at_10": bool(row.get("hit_at_10")),
        "reciprocal_rank": float(row.get("reciprocal_rank") or 0.0),
        "channel_breakdown_json": _parse_dict(row.get("channel_breakdown_json")),
    }


def _extract_recalled_ids(debug_response: dict[str, Any]) -> list[str]:
    results: Any = debug_response.get("recommended_pools")
    if not isinstance(results, list):
        results = debug_response.get("final_results")
    if not isinstance(results, list):
        results = debug_response.get("reranked")
    if not isinstance(results, list):
        return []
    recalled: list[str] = []
    for item in results:
        if isinstance(item, dict):
            pool_id = str(item.get("pool_id") or "").strip()
        elif isinstance(item, str):
            pool_id = item.strip()
        else:
            pool_id = ""
        if pool_id and pool_id not in recalled:
            recalled.append(pool_id)
    return recalled


def _channel_breakdown(
    debug_response: dict[str, Any],
    *,
    es_index_name: str,
    latency_ms: float,
) -> dict[str, Any]:
    def _ids(key: str) -> list[str]:
        values = debug_response.get(key)
        result: list[str] = []
        if isinstance(values, list):
            for item in values:
                if isinstance(item, dict):
                    pool_id = str(item.get("pool_id") or "").strip()
                    if not pool_id:
                        pool_id = (
                            str(item.get("field_name") or "").strip()
                            if item.get("completion_type")
                            else ""
                        )
                elif isinstance(item, str):
                    pool_id = item.strip()
                else:
                    pool_id = ""
                if pool_id and pool_id not in result:
                    result.append(pool_id)
        return result

    return {
        "es_index_name": es_index_name,
        "bm25_pool_ids": _ids("bm25_hits"),
        "vector_pool_ids": _ids("vector_hits"),
        "value_pool_ids": _ids("value_hits"),
        "rrf_pool_ids": _ids("rrf_fused"),
        "reranked_pool_ids": _ids("reranked"),
        "graph_completed_pool_ids": _ids("graph_completed"),
        "final_pool_ids": _ids("final_results") or _ids("recommended_pools"),
        "relation_hints": list(debug_response.get("relation_hints") or []),
        "total_ms": float(latency_ms),
    }


def run_rag_evaluation(
    version_id: str,
    dataset_tag: str = "ALL",
    admin_user: Any = None,
    auto_mark_best: bool = False,
    top_k: int = DEFAULT_EVAL_TOP_K,
) -> dict[str, Any]:
    """对指定索引版本执行离线召回评测并落库，返回含明细的评测报告。"""
    resolved_version_id = str(version_id or "").strip()
    if not resolved_version_id:
        raise RagEvalValidationError("version_id 不能为空")
    try:
        version = rag_index_service.get_version(resolved_version_id)
    except RagIndexNotFoundError as exc:
        raise RagEvalNotFoundError(str(exc)) from exc
    if version.get("status") != "READY":
        raise RagEvalValidationError(
            f"仅 READY 状态的索引版本可执行离线评测（当前 {resolved_version_id} 为 {version.get('status')}）"
        )
    resolved_tag = str(dataset_tag or "ALL").strip() or "ALL"
    resolved_top_k = max(1, min(int(top_k or DEFAULT_EVAL_TOP_K), 100))
    es_index_name = str(version["es_index_name"])
    triggered_by = _resolve_actor(admin_user)
    cases = _load_eval_cases(resolved_tag)

    eval_id = str(uuid.uuid4())
    item_records: list[dict[str, Any]] = []
    latencies: list[float] = []

    for case in cases:
        case_id = str(case.get("case_id"))
        question = str(case.get("question") or "").strip()
        expected_ids = extract_expected_pool_ids(case.get("expected_dsl_json"))
        started = time.perf_counter()
        recalled_ids: list[str] = []
        latency_ms = 0.0
        debug_response: dict[str, Any] = {}
        error_message = ""
        try:
            debug_response = ai_client.debug_recall_sync(
                question,
                es_index_name=es_index_name,
                top_k=resolved_top_k,
                bm25_weight=version.get("bm25_weight"),
                vector_weight=version.get("vector_weight"),
                rrf_k=version.get("rrf_k"),
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            raw_total_ms = debug_response.get("total_ms")
            try:
                latency_ms = float(raw_total_ms) if raw_total_ms is not None else elapsed_ms
            except (TypeError, ValueError):
                latency_ms = elapsed_ms
            recalled_ids = _extract_recalled_ids(debug_response)
        except Exception as exc:  # noqa: BLE001 - 单题召回失败记录诊断并继续批次
            latency_ms = (time.perf_counter() - started) * 1000.0
            error_message = str(exc)
            logger.warning("离线评测召回失败（%s）：%s", question[:30], exc)
        latencies.append(float(latency_ms))
        breakdown = _channel_breakdown(
            debug_response,
            es_index_name=es_index_name,
            latency_ms=float(latency_ms),
        )
        if error_message:
            breakdown["error"] = error_message
        case_metrics = compute_case_metrics(expected_ids, recalled_ids)
        item_records.append(
            {
                "eval_id": eval_id,
                "case_id": case_id,
                "question": question,
                "expected_pool_ids": expected_ids,
                "recalled_pool_ids": recalled_ids,
                "hit_at_5": case_metrics["hit_at_5"],
                "hit_at_10": case_metrics["hit_at_10"],
                "reciprocal_rank": case_metrics["reciprocal_rank"],
                "channel_breakdown_json": breakdown,
            }
        )

    total_queries = len(item_records)
    if total_queries:
        recall_at_5 = round(
            sum(
                compute_case_metrics(item["expected_pool_ids"], item["recalled_pool_ids"])[
                    "recall_at_5"
                ]
                for item in item_records
            )
            / total_queries,
            6,
        )
        recall_at_10 = round(
            sum(
                compute_case_metrics(item["expected_pool_ids"], item["recalled_pool_ids"])[
                    "recall_at_10"
                ]
                for item in item_records
            )
            / total_queries,
            6,
        )
        mrr = round(
            sum(float(item["reciprocal_rank"]) for item in item_records) / total_queries,
            6,
        )
        ndcg_at_10 = round(
            sum(
                compute_case_metrics(item["expected_pool_ids"], item["recalled_pool_ids"])[
                    "ndcg_at_10"
                ]
                for item in item_records
            )
            / total_queries,
            6,
        )
        avg_latency_ms = round(sum(latencies) / total_queries, 4)
    else:
        recall_at_5 = 0.0
        recall_at_10 = 0.0
        mrr = 0.0
        ndcg_at_10 = 0.0
        avg_latency_ms = 0.0

    run_metrics = {
        "recall_at_5": recall_at_5,
        "recall_at_10": recall_at_10,
        "mrr": mrr,
        "ndcg_at_10": ndcg_at_10,
        "avg_latency_ms": avg_latency_ms,
        "dataset_tag": resolved_tag,
        "total_queries": total_queries,
        "eval_id": eval_id,
    }
    auto_mark_best_applied = False
    conn = get_meta_conn()
    try:
        run_row = conn.execute(
            "INSERT INTO rag_eval_run "
            "(eval_id, version_id, dataset_tag, total_queries, recall_at_5, "
            " recall_at_10, mrr, ndcg_at_10, avg_latency_ms, triggered_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                eval_id,
                resolved_version_id,
                resolved_tag,
                total_queries,
                recall_at_5,
                recall_at_10,
                mrr,
                ndcg_at_10,
                avg_latency_ms,
                triggered_by,
            ),
        ).fetchone()
        for item in item_records:
            item_row = conn.execute(
                "INSERT INTO rag_eval_item "
                "(eval_id, case_id, question, expected_pool_ids, recalled_pool_ids, "
                " hit_at_5, hit_at_10, reciprocal_rank, channel_breakdown_json) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING item_id",
                (
                    eval_id,
                    item["case_id"],
                    item["question"],
                    item["expected_pool_ids"],
                    item["recalled_pool_ids"],
                    item["hit_at_5"],
                    item["hit_at_10"],
                    item["reciprocal_rank"],
                    Jsonb(item["channel_breakdown_json"]),
                ),
            ).fetchone()
            item["item_id"] = int(item_row["item_id"])
        conn.execute(
            "UPDATE rag_index_version SET metrics_json = %s WHERE version_id = %s",
            (Jsonb(run_metrics), resolved_version_id),
        )
        if auto_mark_best and _should_auto_mark_best(
            conn, resolved_version_id, run_metrics
        ):
            conn.execute("UPDATE rag_index_version SET is_best = FALSE WHERE is_best = TRUE")
            conn.execute(
                "UPDATE rag_index_version SET is_best = TRUE WHERE version_id = %s",
                (resolved_version_id,),
            )
            auto_mark_best_applied = True
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    result = _row_to_eval_run(run_row)
    result["items"] = item_records
    result["auto_mark_best_applied"] = bool(auto_mark_best_applied)
    return result


def list_eval_runs(
    version_id: str | None = None,
    dataset_tag: str | None = None,
    page: int = 1,
    page_size: int = 20,
    *,
    limit: int | None = None,
) -> dict[str, Any]:
    """分页查询召回评测报告列表。"""
    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(100, int(limit if limit is not None else page_size or 20)))
    clauses: list[str] = []
    params: list[Any] = []
    if version_id and str(version_id).strip():
        clauses.append("version_id = %s")
        params.append(str(version_id).strip())
    if dataset_tag and str(dataset_tag).strip():
        clauses.append("dataset_tag = %s")
        params.append(str(dataset_tag).strip())
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = get_meta_conn()
    try:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS cnt FROM rag_eval_run{where}", params
            ).fetchone()["cnt"]
        )
        rows = conn.execute(
            f"SELECT * FROM rag_eval_run{where} "
            "ORDER BY created_at DESC, eval_id DESC LIMIT %s OFFSET %s",
            (*params, safe_size, (safe_page - 1) * safe_size),
        ).fetchall()
        return {"items": [_row_to_eval_run(row) for row in rows], "total": total}
    finally:
        conn.close()


def get_eval_run(eval_id: str) -> dict[str, Any]:
    """返回单次召回评测报告详情（含逐题明细）。"""
    resolved_id = str(eval_id or "").strip()
    if not resolved_id:
        raise RagEvalValidationError("eval_id 不能为空")
    conn = get_meta_conn()
    try:
        run_row = conn.execute(
            "SELECT * FROM rag_eval_run WHERE eval_id::text = %s",
            (resolved_id,),
        ).fetchone()
        if run_row is None:
            raise RagEvalNotFoundError(f"召回评测报告不存在：{resolved_id}")
        item_rows = conn.execute(
            "SELECT * FROM rag_eval_item WHERE eval_id::text = %s "
            "ORDER BY item_id ASC",
            (resolved_id,),
        ).fetchall()
    finally:
        conn.close()
    result = _row_to_eval_run(run_row)
    result["items"] = [_row_to_eval_item(row) for row in item_rows]
    result["auto_mark_best_applied"] = False
    return result


# ---------------------------------------------------------------------------
# 对比学习三元组挖掘与脱敏导出
# ---------------------------------------------------------------------------


def _resolve_export_version(
    version_id: str | None,
    es_index_name: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    if es_index_name and str(es_index_name).strip():
        if version_id:
            try:
                version = rag_index_service.get_version(str(version_id).strip())
                return str(es_index_name).strip(), version
            except RagIndexNotFoundError as exc:
                raise RagEvalNotFoundError(str(exc)) from exc
        return str(es_index_name).strip(), None
    if version_id and str(version_id).strip():
        try:
            version = rag_index_service.get_version(str(version_id).strip())
        except RagIndexNotFoundError as exc:
            raise RagEvalNotFoundError(str(exc)) from exc
        if version.get("status") != "READY":
            raise RagEvalValidationError(
                f"仅 READY 状态的索引版本可导出三元组（当前 {version_id} 为 {version.get('status')}）"
            )
        return str(version["es_index_name"]), version

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM rag_index_version WHERE is_active = TRUE "
            "ORDER BY created_at DESC, version_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM rag_index_version WHERE is_best = TRUE "
                "ORDER BY created_at DESC, version_id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM rag_index_version WHERE status = 'READY' "
                "ORDER BY created_at DESC, version_id DESC LIMIT 1"
            ).fetchone()
    finally:
        conn.close()
    if row is not None:
        row_dict = dict(row)
        return str(row_dict["es_index_name"]), {
            "version_id": str(row_dict["version_id"]),
            "es_index_name": str(row_dict["es_index_name"]),
            "bm25_weight": float(row_dict.get("bm25_weight") or 0.4),
            "vector_weight": float(row_dict.get("vector_weight") or 0.6),
            "rrf_k": int(row_dict.get("rrf_k") or 60),
        }
    settings = get_settings()
    alias = str(getattr(settings, "RAG_ACTIVE_ALIAS", "") or "coke_semantic_active")
    return alias, None


def _load_export_cases(dataset_tag: str, max_cases: int) -> list[dict[str, Any]]:
    limit = max(1, min(10000, int(max_cases or 500)))
    tag = str(dataset_tag or "ALL").strip() or "ALL"
    clauses = ["status = 'VERIFIED'"]
    params: list[Any] = []
    if tag.upper() != "ALL":
        clauses.append("%s = ANY(tags)")
        params.append(tag)
    conn = get_meta_conn()
    try:
        golden_rows = conn.execute(
            "SELECT case_id, question, expected_dsl_json "
            "FROM ai_golden_dataset WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at ASC, case_id ASC LIMIT %s",
            (*params, limit),
        ).fetchall()
        audit_rows = conn.execute(
            "SELECT log_id, question, corrected_dsl_json "
            "FROM query_audit_log "
            "WHERE annotation_status = 'CORRECTED' "
            "  AND corrected_dsl_json IS NOT NULL "
            "ORDER BY log_id DESC LIMIT %s",
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    cases: list[dict[str, Any]] = []
    for row in golden_rows:
        cases.append(
            {
                "source": "golden",
                "source_id": str(row.get("case_id")),
                "question": str(row.get("question") or ""),
                "expected_dsl_json": row.get("expected_dsl_json"),
            }
        )
    for row in audit_rows:
        cases.append(
            {
                "source": "audit",
                "source_id": str(row.get("log_id")),
                "question": str(row.get("question") or ""),
                "expected_dsl_json": row.get("corrected_dsl_json"),
            }
        )
    return cases[:limit]


def export_embedding_triplets(
    version_id: str | None = None,
    dataset_tag: str = "ALL",
    max_cases: int = 500,
    admin_user: Any = None,
    *,
    es_index_name: str | None = None,
) -> Iterator[str]:
    """流式导出 PII 脱敏后的对比学习三元组 JSONL 行生成器。"""
    del admin_user  # 保留审计入参签名兼容
    resolved_tag = str(dataset_tag or "ALL").strip() or "ALL"
    resolved_limit = max(1, min(10000, int(max_cases or 500)))
    index_name, version = _resolve_export_version(version_id, es_index_name)
    cards = rag_index_service.build_semantic_cards()
    card_by_pool = {str(card["pool_id"]): card for card in cards}
    cases = _load_export_cases(resolved_tag, resolved_limit)

    def _generate() -> Iterator[str]:
        emitted_lines = 0
        for case in cases:
            if emitted_lines >= resolved_limit:
                return
            question_raw = str(case.get("question") or "").strip()
            if not question_raw:
                continue
            expected_ids = extract_expected_pool_ids(case.get("expected_dsl_json"))
            positive_cards = [
                (pool_id, card_by_pool[pool_id])
                for pool_id in expected_ids
                if pool_id in card_by_pool
            ]
            if not positive_cards:
                continue

            negative_pool_ids: list[str] = []
            hard_negatives: list[str] = []
            try:
                debug_response = ai_client.debug_recall_sync(
                    question_raw,
                    es_index_name=index_name,
                    top_k=DEFAULT_TRIPLET_TOP_K,
                    bm25_weight=version.get("bm25_weight") if version else None,
                    vector_weight=version.get("vector_weight") if version else None,
                    rrf_k=version.get("rrf_k") if version else None,
                )
                recalled_ids = _extract_recalled_ids(debug_response)
                for pool_id in recalled_ids:
                    if (
                        not pool_id
                        or pool_id in expected_ids
                        or pool_id in negative_pool_ids
                        or pool_id not in card_by_pool
                    ):
                        continue
                    negative_pool_ids.append(pool_id)
                    hard_negatives.append(
                        str(card_by_pool[pool_id].get("card_text") or "")
                    )
                    if len(negative_pool_ids) >= DEFAULT_MAX_HARD_NEGATIVES:
                        break
            except Exception as exc:  # noqa: BLE001 - 误召回挖掘失败不阻断正样本导出
                logger.warning("三元组难负样本挖掘失败（%s）：%s", question_raw[:30], exc)

            query_redacted = annotation_service.redact_text(question_raw)
            negatives_redacted = [
                annotation_service.redact_text(text) for text in hard_negatives
            ]
            for pool_id, card in positive_cards:
                if emitted_lines >= resolved_limit:
                    return
                positive_text = annotation_service.redact_text(
                    str(card.get("card_text") or "")
                )
                record = {
                    "query": query_redacted,
                    "positive": positive_text,
                    "hard_negatives": negatives_redacted,
                    "positive_pool_ids": [pool_id],
                    "negative_pool_ids": list(negative_pool_ids),
                }
                line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                # 最终输出行再做一次脱敏防御，确保占位符不破坏 JSON 合法性
                yield annotation_service.redact_text(line) + "\n"
                emitted_lines += 1

    return _generate()


__all__ = [
    "RagEvalError",
    "RagEvalNotFoundError",
    "RagEvalValidationError",
    "extract_expected_pool_ids",
    "compute_case_metrics",
    "run_rag_evaluation",
    "list_eval_runs",
    "get_eval_run",
    "export_embedding_triplets",
]
