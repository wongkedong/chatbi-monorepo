"""Prometheus 业务指标定义与观测辅助（cokecatalog）。"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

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

# Phase 3B-1 治理巡检指标
OBJECT_HEALTH_STATUS = Gauge(
    "chatbi_object_health_status",
    "ChatBI 数据对象健康状态（1=HEALTHY, 0=WARNING, -1=BROKEN）",
    ["ds_id", "dialect", "object_id"],
)
BROKEN_OBJECTS_COUNT = Gauge(
    "chatbi_broken_objects_count",
    "ChatBI 各数据源方言熔断对象数量",
    ["dialect"],
)
INSPECTION_RUNS_TOTAL = Counter(
    "chatbi_inspection_runs_total",
    "ChatBI 自动/手动巡检执行次数（按触发方式与结果）",
    ["trigger_type", "result"],
)

# 预先创建基线时间序列，保证首次请求前 /metrics 即包含自定义指标族。
QUERY_TOTAL.labels(status="success", dialect="postgres", cache_hit="false")
for _dialect in ("postgres", "mysql", "clickhouse"):
    BROKEN_OBJECTS_COUNT.labels(dialect=_dialect).set(0)
INSPECTION_RUNS_TOTAL.labels(trigger_type="manual", result="success").inc(0)
INSPECTION_RUNS_TOTAL.labels(trigger_type="schedule", result="success").inc(0)

_HEALTH_STATUS_VALUES = {"HEALTHY": 1.0, "WARNING": 0.0, "BROKEN": -1.0}


def _normalize_label(value: object, fallback: str = "unknown") -> str:
    text = str(value or "").strip().lower()
    return text or fallback


def observe_query(
    status: str,
    dialect: str | None = None,
    cache_hit: bool = False,
) -> None:
    """记录一次查询请求的终态、目标方言与缓存命中情况。"""
    QUERY_TOTAL.labels(
        status=_normalize_label(status, "unknown"),
        dialect=_normalize_label(dialect, "unknown"),
        cache_hit="true" if cache_hit else "false",
    ).inc()


def observe_llm_latency(seconds: float) -> None:
    """记录一次模型语义解析或 NLG 调用耗时。"""
    if seconds >= 0:
        LLM_LATENCY_SECONDS.observe(float(seconds))


def observe_sql_exec(seconds: float) -> None:
    """记录一次只读 SQL 执行耗时。"""
    if seconds >= 0:
        SQL_EXEC_SECONDS.observe(float(seconds))


def set_object_health_status(
    ds_id: str,
    dialect: str,
    object_id: str,
    health_status: str,
) -> None:
    """更新单个数据对象健康状态指标。"""
    status = str(health_status or "HEALTHY").strip().upper()
    value = _HEALTH_STATUS_VALUES.get(status, 0.0)
    OBJECT_HEALTH_STATUS.labels(
        ds_id=_normalize_label(ds_id, "unknown"),
        dialect=_normalize_label(dialect, "postgres"),
        object_id=str(object_id or "unknown"),
    ).set(value)


def set_broken_objects_count(dialect: str, count: int) -> None:
    """更新指定方言的熔断对象计数指标。"""
    BROKEN_OBJECTS_COUNT.labels(
        dialect=_normalize_label(dialect, "postgres")
    ).set(max(0, int(count)))


def observe_inspection_run(trigger_type: str, result: str) -> None:
    """记录一次巡检批次结果。"""
    INSPECTION_RUNS_TOTAL.labels(
        trigger_type=_normalize_label(trigger_type, "manual"),
        result=_normalize_label(result, "success"),
    ).inc()


def render_metrics() -> tuple[bytes, str]:
    """返回 Prometheus 文本格式指标与 Content-Type。"""
    return generate_latest(), CONTENT_TYPE_LATEST


__all__ = [
    "QUERY_TOTAL",
    "LLM_LATENCY_SECONDS",
    "SQL_EXEC_SECONDS",
    "OBJECT_HEALTH_STATUS",
    "BROKEN_OBJECTS_COUNT",
    "INSPECTION_RUNS_TOTAL",
    "observe_query",
    "observe_llm_latency",
    "observe_sql_exec",
    "set_object_health_status",
    "set_broken_objects_count",
    "observe_inspection_run",
    "render_metrics",
]
