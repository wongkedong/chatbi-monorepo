"""Prometheus 业务指标定义与观测辅助（cokeai）。"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Histogram,
    generate_latest,
)

# cokecatalog 负责统计查询总量与 SQL 执行耗时；cokeai 侧保留同名指标族
# 以统一 /metrics 契约，实际观测由各自职责范围记录。
QUERY_TOTAL = Counter(
    "chatbi_query_total",
    "ChatBI 查询请求总数（按状态、方言与缓存命中标记）",
    ["status", "dialect", "cache_hit"],
)
LLM_LATENCY_SECONDS = Histogram(
    "chatbi_llm_latency_seconds",
    "ChatBI 调用语义/解读模型耗时（秒）",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
SQL_EXEC_SECONDS = Histogram(
    "chatbi_sql_exec_seconds",
    "ChatBI 只读 SQL 执行耗时（秒）",
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 15.0),
)

# Phase 3B-2 分模型版本 / Prompt 模式遥测指标
LLM_REQUESTS_TOTAL = Counter(
    "cokeai_llm_requests_total",
    "cokeai 语义解析 LLM 请求总数（按模型版本、Prompt 模式与状态）",
    ["model_version", "prompt_mode", "status"],
)
LLM_TOKENS_TOTAL = Counter(
    "cokeai_llm_tokens_total",
    "cokeai LLM Token 消耗总数（按模型版本、Prompt 模式与类型）",
    ["model_version", "prompt_mode", "token_type"],
)
LLM_VERSION_LATENCY_SECONDS = Histogram(
    "cokeai_llm_latency_seconds",
    "cokeai LLM 请求延迟（秒，按模型版本与 Prompt 模式）",
    ["model_version", "prompt_mode"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

QUERY_TOTAL.labels(status="success", dialect="unknown", cache_hit="false")


def observe_llm_call(
    *,
    model_version: str,
    prompt_mode: str,
    status: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_seconds: float,
) -> None:
    """记录一次带模型版本维度的 LLM 调用令牌、延迟与请求计数。"""
    model = str(model_version or "base-27b")
    mode = str(prompt_mode or "FULL").upper()
    result_status = str(status or "success")
    LLM_REQUESTS_TOTAL.labels(
        model_version=model, prompt_mode=mode, status=result_status
    ).inc()
    LLM_TOKENS_TOTAL.labels(
        model_version=model, prompt_mode=mode, token_type="prompt"
    ).inc(max(0, int(prompt_tokens or 0)))
    LLM_TOKENS_TOTAL.labels(
        model_version=model, prompt_mode=mode, token_type="completion"
    ).inc(max(0, int(completion_tokens or 0)))
    if latency_seconds >= 0:
        LLM_VERSION_LATENCY_SECONDS.labels(
            model_version=model, prompt_mode=mode
        ).observe(float(latency_seconds))


def observe_llm_latency(seconds: float) -> None:
    """记录一次模型语义解析或 NLG 生成耗时。"""
    if seconds >= 0:
        LLM_LATENCY_SECONDS.observe(float(seconds))


def render_metrics() -> tuple[bytes, str]:
    """返回 Prometheus 文本格式指标与 Content-Type。"""
    return generate_latest(), CONTENT_TYPE_LATEST


__all__ = [
    "QUERY_TOTAL",
    "LLM_LATENCY_SECONDS",
    "SQL_EXEC_SECONDS",
    "LLM_REQUESTS_TOTAL",
    "LLM_TOKENS_TOTAL",
    "LLM_VERSION_LATENCY_SECONDS",
    "observe_llm_latency",
    "observe_llm_call",
    "render_metrics",
]
