"""Phase 9 Task 2 验收测试：cokeai 受控 NLG 流式总结与零数据库/Redis 直连守卫。"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Iterator

import pytest
from fastapi.testclient import TestClient

COKEAI_ROOT = Path(__file__).resolve().parents[1]
if str(COKEAI_ROOT) not in sys.path:
    sys.path.insert(0, str(COKEAI_ROOT))

from app.config import get_settings
from app.main import app
from app.services import model_router, summary_service


def _internal_headers() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().INTERNAL_TOKEN}


def _sample_fact_pack() -> dict[str, Any]:
    return {
        "question": "查一下最近权益类产品的持仓情况，帮我总结一下",
        "rls_scope_text": "当前数据仅包含您的权限范围（管辖基金经理：张伟）",
        "aggregation_scope": "FULL_COMPANION_AGG",
        "is_truncated": True,
        "displayed_rows": 1000,
        "total_rows": 4250,
        "time_basis": "截至 2026-12-18（单一最新交易日截面）",
        "metrics_profile": [
            {
                "field_name": "持仓份额",
                "additive_type": "SEMI_ADDITIVE",
                "sum_display": "1.23亿份（精确值 123,456,789.45份）",
                "avg_display": "2.90万份",
                "max_item": {
                    "entity": "稳健成长1号",
                    "value_display": "1,850.00万份",
                },
                "min_item": {
                    "entity": "价值优选3号",
                    "value_display": "12.50万份",
                },
                "top3_concentration_display": "38.42%",
            }
        ],
        "valid_number_pool": [
            "1.23",
            "123456789.45",
            "2.90",
            "1850.00",
            "12.50",
            "38.42",
            "4250",
            "1000",
        ],
        "sample_rows": [
            {"产品名称": "稳健成长1号", "持仓份额": 18500000},
            {"产品名称": "价值优选3号", "持仓份额": 125000},
        ],
    }


def _parse_sse_deltas(text: str) -> tuple[list[str], str]:
    deltas: list[str] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            raw_data = line[len("data:") :].strip()
            if not raw_data or raw_data == "[DONE]":
                continue
            payload = json.loads(raw_data)
            delta = payload.get("delta")
            if isinstance(delta, str):
                deltas.append(delta)
    return deltas, "".join(deltas)


@pytest.fixture(autouse=True)
def reset_hooks() -> Iterator[None]:
    summary_service.reset_summary_mock_simulation()
    yield
    summary_service.reset_summary_mock_simulation()


def test_summary_stream_requires_internal_token() -> None:
    client = TestClient(app)
    unauthorized = client.post(
        "/internal/v1/summary/stream",
        json={"fact_pack": _sample_fact_pack()},
    )
    assert unauthorized.status_code == 401


def test_summary_stream_mock_contains_rls_and_scope_in_first_sentence() -> None:
    client = TestClient(app)
    fact_pack = _sample_fact_pack()
    response = client.post(
        "/internal/v1/summary/stream",
        headers=_internal_headers(),
        json={"fact_pack": fact_pack, "model_version": "qwen2.5-7b-summary"},
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")

    deltas, summary = _parse_sse_deltas(response.text)
    assert deltas, "流式总结不得为空"
    first_sentence = deltas[0]
    assert fact_pack["rls_scope_text"] in first_sentence
    assert "全量" in first_sentence
    assert "4,250" in first_sentence
    assert fact_pack["rls_scope_text"] in summary
    assert "1.23亿份（精确值 123,456,789.45份）" in summary
    assert "2.90万份" in summary
    assert "稳健成长1号" in summary
    assert "1,850.00万份" in summary
    assert "价值优选3号" in summary
    assert "12.50万份" in summary
    assert "38.42%" in summary
    assert 2 <= summary.count("。") <= 4
    assert "SELECT" not in summary.upper()


def test_summary_stream_sample_scope_and_no_multiday_or_ratio_sum() -> None:
    fact_pack = _sample_fact_pack()
    fact_pack["aggregation_scope"] = "SAMPLE_TOP_N"
    fact_pack["displayed_rows"] = 1000
    fact_pack["total_rows"] = 1000
    fact_pack["metrics_profile"] = [
        {
            "field_name": "持仓份额",
            "additive_type": "SEMI_ADDITIVE",
            "sum_display": None,
            "avg_display": None,
            "max_item": {
                "entity": "稳健成长1号",
                "value_display": "1,850.00万份",
            },
            "min_item": {
                "entity": "价值优选3号",
                "value_display": "12.50万份",
            },
            "top3_concentration_display": None,
        },
        {
            "field_name": "近1月收益率",
            "additive_type": "RATIO",
            "sum_display": None,
            "avg_display": None,
            "max_item": {
                "entity": "成长优选权益",
                "value_display": "5.20%",
            },
            "min_item": {
                "entity": "增益纯债债券",
                "value_display": "-0.80%",
            },
            "positive_count": 4,
            "negative_count": 2,
        },
    ]
    summary = summary_service.build_mock_summary(fact_pack)
    sentences = summary_service.stream_summary_sentences(summary)
    assert len(sentences) >= 2
    first = sentences[0]
    assert fact_pack["rls_scope_text"] in first
    assert "仅基于前 1,000 条样本" in first
    assert "全量" not in first
    assert "持仓份额合计" not in summary
    assert "近1月收益率合计" not in summary
    assert "合计为" not in summary
    assert "未做跨日合计" in summary
    assert "未做求和与简单平均" in summary
    assert "1,850.00万份" in summary
    assert "5.20%" in summary


def test_build_summary_prompt_enforces_playback_rules_and_feedback() -> None:
    fact_pack = _sample_fact_pack()
    feedback = "第一句数字错误：1.23亿份被改写成 12.3亿份，请原样引用 Fact Pack"
    messages = summary_service.build_summary_messages(
        fact_pack,
        correction_feedback=feedback,
        model_version="qwen2.5-7b-summary",
    )
    assert len(messages) == 2
    system_prompt = messages[0]["content"]
    assert messages[0]["role"] == "system"
    for keyword in (
        "rls_scope_text",
        "全公司",
        "全市场",
        "加减乘除",
        "万/亿",
        "2～4",
        "correction_feedback",
        "投资或操作建议",
        "SAMPLE_TOP_N",
        "SEMI_ADDITIVE",
    ):
        assert keyword in system_prompt
    user_payload = json.loads(messages[1]["content"])
    assert user_payload["fact_pack"]["rls_scope_text"] == fact_pack["rls_scope_text"]
    assert user_payload["correction_feedback"] == feedback
    assert user_payload["model_version"] == "qwen2.5-7b-summary"

    no_feedback_payload = json.loads(
        summary_service.build_summary_messages(fact_pack)[1]["content"]
    )
    assert "correction_feedback" not in no_feedback_payload


def test_mock_hallucination_hook_and_correction_rewrite() -> None:
    fact_pack = _sample_fact_pack()

    def _inject_hallucination(text: str, _fact_pack: dict[str, Any]) -> str:
        return text.replace("1.23亿份", "12.3亿份")

    summary_service.configure_summary_mock_simulation(
        hallucination_hook=_inject_hallucination
    )
    hallucinated = summary_service.build_mock_summary(fact_pack)
    assert "12.3亿份" in hallucinated

    client = TestClient(app)
    response = client.post(
        "/internal/v1/summary/stream",
        headers=_internal_headers(),
        json={"fact_pack": fact_pack},
    )
    assert response.status_code == 200, response.text
    _deltas, streamed = _parse_sse_deltas(response.text)
    assert "12.3亿份" in streamed
    assert "1.23亿份" not in streamed

    # 带 correction_feedback 的纠错重写必须返回修正后的正确总结
    corrected_response = client.post(
        "/internal/v1/summary/stream",
        headers=_internal_headers(),
        json={
            "fact_pack": fact_pack,
            "correction_feedback": "数字 12.3亿份 不在 Fact Pack 中，请原样引用",
        },
    )
    assert corrected_response.status_code == 200, corrected_response.text
    _deltas2, corrected = _parse_sse_deltas(corrected_response.text)
    assert "1.23亿份" in corrected
    assert "12.3亿份" not in corrected


def test_openai_streaming_path_uses_summary_model_and_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    closed: dict[str, bool] = {"value": False}

    class FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            captured.update(kwargs)

            async def _gen() -> AsyncIterator[Any]:
                for text in ("当前数据仅包含您的权限范围（管辖基金经理：张伟）；", "本次统计范围为全量 4,250 条记录。"):
                    yield SimpleNamespace(
                        choices=[SimpleNamespace(delta=SimpleNamespace(content=text))]
                    )

            return _gen()

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["client_kwargs"] = kwargs
            self.chat = SimpleNamespace(completions=FakeCompletions())

        async def close(self) -> None:
            closed["value"] = True

    monkeypatch.setattr(
        summary_service,
        "get_settings",
        lambda: SimpleNamespace(
            LLM_MODE="openai",
            LLM_BASE_URL="http://127.0.0.1:8000/v1",
            LLM_API_KEY="EMPTY",
            LLM_MODEL="default-27b",
        ),
    )
    monkeypatch.setattr(summary_service, "AsyncOpenAI", FakeClient)

    async def _collect() -> list[str]:
        chunks: list[str] = []
        async for delta in summary_service.stream_summary(
            _sample_fact_pack(),
            model_version="qwen2.5-7b-summary",
        ):
            chunks.append(delta)
        return chunks

    chunks = asyncio.run(_collect())
    assert "".join(chunks) == (
        "当前数据仅包含您的权限范围（管辖基金经理：张伟）；"
        "本次统计范围为全量 4,250 条记录。"
    )
    assert captured["model"] == "qwen2.5-7b-summary"
    assert captured["temperature"] == 0.0
    assert captured["stream"] is True
    assert captured["messages"][0]["role"] == "system"
    assert "rls_scope_text" in captured["messages"][0]["content"]
    assert closed["value"] is True


def test_openai_stream_failure_before_first_chunk_falls_back_to_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingCompletions:
        async def create(self, **kwargs: Any) -> Any:
            raise RuntimeError("vLLM endpoint unavailable")

    class FailingClient:
        def __init__(self, **kwargs: Any) -> None:
            self.chat = SimpleNamespace(completions=FailingCompletions())

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        summary_service,
        "get_settings",
        lambda: SimpleNamespace(
            LLM_MODE="openai",
            LLM_BASE_URL="http://127.0.0.1:8000/v1",
            LLM_API_KEY="EMPTY",
            LLM_MODEL="default-27b",
        ),
    )
    monkeypatch.setattr(summary_service, "AsyncOpenAI", FailingClient)
    fact_pack = _sample_fact_pack()

    async def _collect() -> str:
        parts: list[str] = []
        async for delta in summary_service.stream_summary(fact_pack):
            parts.append(delta)
        return "".join(parts)

    summary = asyncio.run(_collect())
    assert fact_pack["rls_scope_text"] in summary
    assert "1.23亿份" in summary


def test_cokeai_has_zero_database_or_redis_driver_dependencies() -> None:
    requirements = (COKEAI_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    forbidden_requirement_tokens = (
        "psycopg",
        "redis",
        "pymysql",
        "clickhouse",
        "sqlalchemy",
        "asyncpg",
        "pymongo",
        "mysqlclient",
    )
    for token in forbidden_requirement_tokens:
        assert token not in requirements, f"cokeai 依赖清单不得包含 {token}"

    forbidden_imports = {
        "psycopg",
        "psycopg2",
        "redis",
        "pymysql",
        "clickhouse_connect",
        "sqlalchemy",
        "asyncpg",
        "pymongo",
    }
    service_files = list((COKEAI_ROOT / "app").rglob("*.py"))
    assert service_files
    for path in service_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module.split(".")[0]]
            else:
                continue
            for module_name in modules:
                assert module_name not in forbidden_imports, (
                    f"{path} 不得导入数据库/Redis 驱动：{module_name}"
                )
                assert module_name != "db", f"{path} 不得访问业务数据库层"

    summary_source = (
        COKEAI_ROOT / "app" / "services" / "summary_service.py"
    ).read_text(encoding="utf-8")
    assert "import redis" not in summary_source.lower()
    assert "import psycopg" not in summary_source.lower()


def test_model_router_preserves_summary_binding_without_stealing_parse_route() -> None:
    try:
        model_router.reload_routes(
            [
                {
                    "route_id": "base-27b",
                    "display_name": "基座",
                    "adapter_model_name": "base-27b",
                    "prompt_mode": "FULL",
                    "traffic_weight": 100,
                    "is_fallback": True,
                    "is_enabled": True,
                    "summary_model_version": "qwen2.5-7b-summary",
                    "summary_enabled": True,
                }
            ]
        )
        selected = model_router.select_route("查一下各产品持仓份额", routing_key="k")
        assert selected["route_id"] == "base-27b"
        assert selected["adapter_model_name"] == "base-27b"
        summary_config = model_router.get_summary_route_config()
        assert summary_config["enabled"] is True
        assert summary_config["model_version"] == "qwen2.5-7b-summary"
    finally:
        model_router.reload_routes([])
