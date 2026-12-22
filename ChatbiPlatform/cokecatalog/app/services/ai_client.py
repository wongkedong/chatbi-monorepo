"""cokeai 内部 HTTP 客户端：DSL 解析、流式 NLG 与索引热刷新通知。"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


class AIServiceError(RuntimeError):
    """调用 cokeai 失败。"""

    def __init__(self, message: str, *, code: str = "INTERNAL_ERROR") -> None:
        super().__init__(message)
        self.code = code


class AIServiceTimeout(AIServiceError):
    """调用 cokeai 超时。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="AI_TIMEOUT")


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _ai_url(path: str) -> str:
    base = get_settings().AI_SERVICE_URL.rstrip("/")
    return f"{base}{path}"


async def reload_index(
    pools: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """通知 cokeai 刷新全量快照索引（兼容旧的仅 pools 列表入参）。"""
    if isinstance(pools, dict):
        payload: dict[str, Any] = pools
    else:
        payload = {"pools": pools} if pools else {}
    timeout = httpx.Timeout(10.0, connect=3.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/index/reload"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"通知 cokeai 刷新索引超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"通知 cokeai 刷新索引失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 刷新索引响应不是合法 JSON") from exc
    return data if isinstance(data, dict) else {"status": "ok"}


async def notify_reload(
    pools: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> bool:
    """尽力通知 cokeai 刷新索引；失败记录告警但不阻断元数据写入。"""
    try:
        result = await reload_index(pools)
        return result.get("status") == "ok"
    except AIServiceError as exc:
        logger.warning("cokeai 索引热刷新通知失败：%s", exc)
        return False


async def ground_entity(
    entity_index_key: str,
    raw_value: str,
    top_k: int = 5,
) -> dict[str, Any]:
    """调用 cokeai 高基数实体值对齐接口。"""
    settings = get_settings()
    timeout = httpx.Timeout(min(settings.AI_SERVICE_TIMEOUT, 15.0), connect=3.0)
    payload = {
        "entity_index_key": entity_index_key,
        "raw_value": raw_value,
        "top_k": top_k,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/entity/ground"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 实体对齐超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 实体对齐失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 实体对齐响应不是合法 JSON") from exc
    if not isinstance(data, dict) or "match_status" not in data:
        raise AIServiceError("cokeai 实体对齐响应缺少 match_status 字段")
    return data


async def parse_dsl(
    trace_id: str,
    question: str,
    top_k: int = 15,
    previous_dsl: dict[str, Any] | None = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    engine_mode: str | None = None,
    sc_votes: int | None = None,
) -> dict[str, Any]:
    """调用 cokeai 执行语义字段召回 + 受控 QueryDSL 解析（透传多轮上下文）。"""
    settings = get_settings()
    timeout = httpx.Timeout(settings.AI_SERVICE_TIMEOUT, connect=5.0)
    payload: dict[str, Any] = {"trace_id": trace_id, "question": question, "top_k": top_k}
    if previous_dsl is not None:
        payload["previous_dsl"] = previous_dsl
    if previous_question is not None:
        payload["previous_question"] = previous_question
    if history_brief is not None:
        payload["history_brief"] = history_brief
    if force_model_version is not None:
        payload["force_model_version"] = force_model_version
    if routing_key is not None:
        payload["routing_key"] = routing_key
    if engine_mode is not None:
        payload["engine_mode"] = engine_mode
    if sc_votes is not None:
        payload["sc_votes"] = int(sc_votes)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/semantic/parse-dsl"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 语义解析超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 语义解析失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 语义解析响应不是合法 JSON") from exc
    if not isinstance(data, dict) or "dsl" not in data:
        raise AIServiceError("cokeai 语义解析响应缺少 dsl 字段")
    return data


async def preview_prompt(
    question: str,
    previous_dsl: dict[str, Any] | None = None,
    prompt_mode: str = "FULL",
    top_k: int = 15,
) -> dict[str, Any]:
    """调用 cokeai /internal/v1/prompt/preview 获取与线上推理一致的 Prompt。"""
    settings = get_settings()
    timeout = httpx.Timeout(min(settings.AI_SERVICE_TIMEOUT, 15.0), connect=3.0)
    payload: dict[str, Any] = {
        "question": question,
        "previous_dsl": previous_dsl,
        "prompt_mode": prompt_mode,
        "top_k": top_k,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/prompt/preview"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai Prompt 预览超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai Prompt 预览失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai Prompt 预览响应不是合法 JSON") from exc
    if not isinstance(data, dict) or not data.get("system_prompt") or not data.get("user_prompt"):
        raise AIServiceError("cokeai Prompt 预览响应缺少 system_prompt/user_prompt 字段")
    return data


def preview_prompt_sync(
    question: str,
    previous_dsl: dict[str, Any] | None = None,
    prompt_mode: str = "FULL",
    top_k: int = 15,
) -> dict[str, Any]:
    """同步版 Prompt 预览（供 JSONL 流式导出生成器在同步上下文中调用）。"""
    settings = get_settings()
    timeout = httpx.Timeout(min(settings.AI_SERVICE_TIMEOUT, 15.0), connect=3.0)
    payload: dict[str, Any] = {
        "question": question,
        "previous_dsl": previous_dsl,
        "prompt_mode": prompt_mode,
        "top_k": top_k,
    }
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.post(
                _ai_url("/internal/v1/prompt/preview"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai Prompt 预览超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai Prompt 预览失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai Prompt 预览响应不是合法 JSON") from exc
    if not isinstance(data, dict) or not data.get("system_prompt") or not data.get("user_prompt"):
        raise AIServiceError("cokeai Prompt 预览响应缺少 system_prompt/user_prompt 字段")
    return data


def _build_debug_recall_payload(
    question: str,
    *,
    es_index_name: str | None = None,
    top_k: int = 15,
    bm25_weight: float | None = None,
    vector_weight: float | None = None,
    value_weight: float | None = None,
    rrf_k: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "question": str(question or "").strip(),
        "top_k": int(top_k or 15),
    }
    if es_index_name:
        payload["es_index_name"] = str(es_index_name).strip()
    if bm25_weight is not None:
        payload["bm25_weight"] = float(bm25_weight)
    if vector_weight is not None:
        payload["vector_weight"] = float(vector_weight)
    if value_weight is not None:
        payload["value_weight"] = float(value_weight)
    if rrf_k is not None:
        payload["rrf_k"] = int(rrf_k)
    return payload


def _validate_debug_recall_response(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise AIServiceError("cokeai 召回调试响应不是 JSON 对象")
    if "final_results" not in data and "recommended_pools" not in data:
        raise AIServiceError("cokeai 召回调试响应缺少最终推荐列表")
    return data


def debug_recall_sync(
    question: str,
    *,
    es_index_name: str | None = None,
    top_k: int = 15,
    bm25_weight: float | None = None,
    vector_weight: float | None = None,
    value_weight: float | None = None,
    rrf_k: int | None = None,
) -> dict[str, Any]:
    """同步调用 cokeai 三路混合召回调试接口（供离线评测与三元组挖掘使用）。"""
    settings = get_settings()
    timeout = httpx.Timeout(min(float(settings.AI_SERVICE_TIMEOUT or 60.0), 60.0), connect=3.0)
    payload = _build_debug_recall_payload(
        question,
        es_index_name=es_index_name,
        top_k=top_k,
        bm25_weight=bm25_weight,
        vector_weight=vector_weight,
        value_weight=value_weight,
        rrf_k=rrf_k,
    )
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.post(
                _ai_url("/internal/v1/rag/debug-recall"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 召回调试超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 召回调试失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 召回调试响应不是合法 JSON") from exc
    return _validate_debug_recall_response(data)


async def debug_recall(
    question: str,
    *,
    es_index_name: str | None = None,
    top_k: int = 15,
    bm25_weight: float | None = None,
    vector_weight: float | None = None,
    value_weight: float | None = None,
    rrf_k: int | None = None,
) -> dict[str, Any]:
    """异步调用 cokeai 三路混合召回调试接口。"""
    settings = get_settings()
    timeout = httpx.Timeout(min(float(settings.AI_SERVICE_TIMEOUT or 60.0), 60.0), connect=3.0)
    payload = _build_debug_recall_payload(
        question,
        es_index_name=es_index_name,
        top_k=top_k,
        bm25_weight=bm25_weight,
        vector_weight=vector_weight,
        value_weight=value_weight,
        rrf_k=rrf_k,
    )
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/rag/debug-recall"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 召回调试超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 召回调试失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 召回调试响应不是合法 JSON") from exc
    return _validate_debug_recall_response(data)


async def stream_nlg(
    *,
    trace_id: str,
    question: str,
    caliber_card: dict[str, Any] | None,
    columns: list[str],
    rows_preview: list[dict[str, Any]],
) -> AsyncIterator[str]:
    """调用 cokeai /semantic/nlg-stream 并逐段产出 NLG delta 文本。"""
    settings = get_settings()
    timeout = httpx.Timeout(settings.AI_STREAM_TIMEOUT, connect=5.0)
    payload = {
        "trace_id": trace_id,
        "question": question,
        "caliber_card": caliber_card or {},
        "columns": columns,
        "rows_preview": rows_preview,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream(
                "POST",
                _ai_url("/internal/v1/semantic/nlg-stream"),
                json=payload,
                headers=_internal_headers(),
            ) as response:
                response.raise_for_status()
                async for raw_line in response.aiter_lines():
                    line = (raw_line or "").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    delta = event.get("delta") if isinstance(event, dict) else None
                    if delta:
                        yield str(delta)
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 流式解读超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 流式解读失败：{exc}") from exc


async def stream_summary(
    *,
    fact_pack: dict[str, Any],
    model_version: str | None = None,
    correction_feedback: str | None = None,
) -> AsyncIterator[str]:
    """调用 cokeai /internal/v1/summary/stream，逐句产出受控总结 delta 文本。"""
    settings = get_settings()
    timeout = httpx.Timeout(settings.AI_STREAM_TIMEOUT, connect=5.0)
    payload: dict[str, Any] = {"fact_pack": fact_pack or {}}
    if model_version:
        payload["model_version"] = str(model_version)
    if correction_feedback:
        payload["correction_feedback"] = str(correction_feedback)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream(
                "POST",
                _ai_url("/internal/v1/summary/stream"),
                json=payload,
                headers=_internal_headers(),
            ) as response:
                response.raise_for_status()
                async for raw_line in response.aiter_lines():
                    line = (raw_line or "").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[len("data:") :].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    delta = event.get("delta") if isinstance(event, dict) else None
                    if delta:
                        yield str(delta)
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 受控总结流式调用超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 受控总结流式调用失败：{exc}") from exc


async def generate_nlg_summary(
    *,
    trace_id: str,
    question: str,
    caliber_card: dict[str, Any] | None,
    columns: list[str],
    rows: list[dict[str, Any]],
) -> str:
    """消费 cokeai 流式 NLG，拼接为完整摘要（供同步接口使用）。"""
    pieces: list[str] = []
    async for delta in stream_nlg(
        trace_id=trace_id,
        question=question,
        caliber_card=caliber_card,
        columns=columns,
        rows_preview=rows[:20],
    ):
        pieces.append(delta)
    return "".join(pieces)


async def recommend_chart(
    *,
    question: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    caliber_card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """调用 cokeai 确定性图表推荐接口，返回 ChartSpec 字典。"""
    settings = get_settings()
    timeout = httpx.Timeout(min(settings.AI_SERVICE_TIMEOUT, 15.0), connect=3.0)
    payload = {
        "question": question,
        "columns": columns,
        "rows": rows[:50],
        "rows_preview": rows[:20],
        "caliber_card": caliber_card or {},
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/chart/recommend"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 图表推荐超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 图表推荐失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 图表推荐响应不是合法 JSON") from exc
    if not isinstance(data, dict) or "chart_type" not in data:
        raise AIServiceError("cokeai 图表推荐响应缺少 chart_type 字段")
    return data


async def generate_analysis_code(
    *,
    objective: str,
    rows_preview: list[Any],
    columns: list[str] | None = None,
) -> str:
    """调用 cokeai 生成受限沙箱可执行的 analyze(df) 归因脚本。"""
    settings = get_settings()
    timeout = httpx.Timeout(settings.AI_SERVICE_TIMEOUT, connect=5.0)
    payload = {
        "objective": objective,
        "rows_preview": rows_preview[:20],
        "columns": list(columns or []),
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                _ai_url("/internal/v1/semantic/generate-analysis-code"),
                json=payload,
                headers=_internal_headers(),
            )
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise AIServiceTimeout(f"cokeai 归因代码生成超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise AIServiceError(f"cokeai 归因代码生成失败：{exc}") from exc
    except ValueError as exc:
        raise AIServiceError("cokeai 归因代码生成响应不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise AIServiceError("cokeai 归因代码生成响应不是 JSON 对象")
    code = data.get("code") or data.get("analysis_code")
    if not isinstance(code, str) or not code.strip():
        raise AIServiceError("cokeai 归因代码生成响应缺少 code 字段")
    return code
