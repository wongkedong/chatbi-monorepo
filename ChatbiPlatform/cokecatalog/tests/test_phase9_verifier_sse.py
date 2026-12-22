"""Phase 9 Task 3 验收测试：逐句数值核验器、异步 SSE 管线与审计/快照持久化。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db import redis_client
from app.db.database import get_meta_conn
from app.main import app
from app.models.dsl import QueryDSL
from app.security.auth import build_auth_headers
from app.services import ai_client, query_orchestrator, summary_verifier
from app.services.summary_verifier import (
    SentenceBuffer,
    render_deterministic_template,
    verify_sentence,
)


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
        "has_row_level_rls": True,
    }


def _parse_sse(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not event_name:
            continue
        raw_data = "\n".join(data_lines)
        payload: Any = None
        if raw_data and raw_data != "[DONE]":
            try:
                payload = json.loads(raw_data)
            except json.JSONDecodeError:
                payload = raw_data
        events.append((event_name, payload))
    return events


def _valid_summary_sentences(fact_pack: dict[str, Any]) -> list[str]:
    rls_text = str(fact_pack.get("rls_scope_text") or "").strip()
    scope = str(fact_pack.get("aggregation_scope") or "FULL_MEMORY").upper()
    total_rows = fact_pack.get("total_rows")
    displayed_rows = fact_pack.get("displayed_rows")
    if scope == "FULL_COMPANION_AGG":
        first = (
            f"{rls_text}，本次统计范围为全量 {total_rows} 条记录，"
            "已执行同源伴随全局聚合精确汇总。"
        )
    elif scope == "SAMPLE_TOP_N":
        first = f"{rls_text}，本次统计范围仅基于前 {displayed_rows} 条样本。"
    else:
        first = (
            f"{rls_text}，本次统计范围为全量 {total_rows} 条记录，"
            f"本次查询共返回 {total_rows} 条结果。"
        )
    sentences = [first]
    for profile in (fact_pack.get("metrics_profile") or [])[:1]:
        pieces: list[str] = []
        if profile.get("sum_display"):
            pieces.append(f"合计为 {profile['sum_display']}")
        max_item = profile.get("max_item") or {}
        min_item = profile.get("min_item") or {}
        if max_item.get("value_display"):
            pieces.append(
                f"最高为{max_item.get('entity') or ''}的 {max_item['value_display']}"
            )
        if min_item.get("value_display"):
            pieces.append(
                f"最低为{min_item.get('entity') or ''}的 {min_item['value_display']}"
            )
        if pieces:
            sentences.append(f"{profile['field_name']}{'，'.join(pieces)}。")
    if len(sentences) == 1:
        sentences.append("本次结果无更多指标。")
    return sentences


def _patch_parse_ready(
    monkeypatch: pytest.MonkeyPatch, dsl: QueryDSL
) -> None:
    async def fake_parse_with_ai(*args: Any, **kwargs: Any) -> Any:
        return [], dsl.model_dump(mode="json"), dsl, "NEW_QUERY", [], {}

    monkeypatch.setattr(query_orchestrator, "_parse_with_ai", fake_parse_with_ai)


def _valid_stream_patch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_stream_summary(
        *,
        fact_pack: dict[str, Any],
        model_version: str | None = None,
        correction_feedback: str | None = None,
    ) -> AsyncIterator[str]:
        calls.append(
            {
                "model_version": model_version,
                "correction_feedback": correction_feedback,
            }
        )
        for sentence in _valid_summary_sentences(fact_pack):
            yield sentence

    monkeypatch.setattr(ai_client, "stream_summary", fake_stream_summary)
    return calls


def _latest_audit(trace_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM query_audit_log WHERE trace_id = %s ORDER BY log_id DESC LIMIT 1",
            (trace_id,),
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _snapshot_row(snapshot_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM query_snapshot WHERE snapshot_id = %s", (snapshot_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def reset_cache_and_stream_state() -> Iterator[None]:
    redis_client.clear_result_cache()
    yield
    redis_client.clear_result_cache()


# ---------------------------------------------------------------------------
# 1. 核验器单元：分句缓冲、数字幻觉与 RLS 越界词拦截、确定性模板
# ---------------------------------------------------------------------------


def test_sentence_buffer_splits_chinese_delimiters_across_chunks() -> None:
    buffer = SentenceBuffer()
    assert buffer.feed("第一句") == []
    assert buffer.feed("完成。第二句；") == ["第一句完成。", "第二句；"]
    assert buffer.feed("第三句\n第四") == ["第三句"]
    assert buffer.flush() == ["第四"]
    assert buffer.flush() == []
    assert summary_verifier.split_summary_sentences("甲。乙！丙") == ["甲。", "乙！", "丙"]


def test_verify_sentence_blocks_hallucinated_number_and_rls_banned_words() -> None:
    fact_pack = _sample_fact_pack()
    valid_sentence = (
        "当前数据仅包含您的权限范围（管辖基金经理：张伟），"
        "本次统计范围为全量 4,250 条记录；"
        "持仓份额合计为 1.23亿份（精确值 123,456,789.45份），"
        "最高为稳健成长1号的 1,850.00万份，前三大集中度为 38.42%。"
    )
    valid = verify_sentence(valid_sentence, fact_pack)
    assert valid.verified is True
    assert bool(valid) is True

    hallucinated = valid_sentence.replace("1.23亿份", "12.3亿份")
    bad_number = verify_sentence(hallucinated, fact_pack)
    assert bad_number.verified is False
    assert bool(bad_number) is False
    assert "12.3" in bad_number.reason
    assert "12.3" in bad_number.correction_feedback
    assert bad_number.invalid_numbers

    out_of_scope = valid_sentence.replace(
        "当前数据仅包含您的权限范围（管辖基金经理：张伟）",
        "全公司持仓情况一览",
    ) + "全市场排名第一。"
    bad_scope = verify_sentence(out_of_scope, fact_pack)
    assert bad_scope.verified is False
    assert "全公司" in bad_scope.banned_words
    assert "全市场" in bad_scope.banned_words

    # 全量授权口径不触发越界词拦截
    full_pack = dict(fact_pack)
    full_pack["rls_scope_text"] = "当前为全量授权口径（受本次筛选条件约束）"
    full_pack["has_row_level_rls"] = False
    assert verify_sentence("全公司范围内共 4,250 条记录。", full_pack).verified is True


def test_deterministic_template_fallback_is_verified_and_complete() -> None:
    fact_pack = _sample_fact_pack()
    template = render_deterministic_template(fact_pack)
    assert fact_pack["rls_scope_text"] in template
    assert "全量 4,250 条记录" in template
    assert "1.23亿份" in template
    assert "稳健成长1号" in template
    sentences = summary_verifier.split_summary_sentences(template)
    assert 2 <= len(sentences) <= 4
    for sentence in sentences:
        verdict = verify_sentence(sentence, fact_pack)
        assert verdict.verified, (sentence, verdict.reason)

    sample_pack = dict(fact_pack)
    sample_pack["aggregation_scope"] = "SAMPLE_TOP_N"
    sample_pack["displayed_rows"] = 1000
    sample_pack["total_rows"] = 1000
    sample_pack["metrics_profile"] = [
        {
            "field_name": "近1月收益率",
            "additive_type": "RATIO",
            "sum_display": None,
            "max_item": {"entity": "成长优选权益", "value_display": "5.20%"},
            "min_item": {"entity": "增益纯债债券", "value_display": "-0.80%"},
        }
    ]
    sample_template = render_deterministic_template(sample_pack)
    assert "仅基于前 1,000 条样本" in sample_template
    assert "全量" not in sample_template.split("。")[0]
    assert "未做求和与简单平均" in sample_template


# ---------------------------------------------------------------------------
# 2. 正常多行结果：result -> summary_start -> summary_chunk -> summary_done
# ---------------------------------------------------------------------------


def test_stream_summary_events_order_and_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "order_by": [
                {
                    "pool_id": "pool_holding_share",
                    "agg": "NONE",
                    "direction": "DESC",
                }
            ],
            "limit": 100,
        }
    )
    _patch_parse_ready(monkeypatch, dsl)
    calls = _valid_stream_patch(monkeypatch)

    client = TestClient(app)
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品名称和持仓份额"},
        headers=build_auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    events = _parse_sse(response.text)
    names = [name for name, _payload in events]
    assert "error" not in names
    assert names[-1] == "done"

    result_payload = next(payload for name, payload in events if name == "result")
    assert result_payload["row_count"] == 6
    summary_start_payload = next(
        payload for name, payload in events if name == "summary_start"
    )
    summary_chunk_payloads = [
        payload for name, payload in events if name == "summary_chunk"
    ]
    summary_done_payload = next(
        payload for name, payload in events if name == "summary_done"
    )

    result_index = names.index("result")
    start_index = names.index("summary_start")
    chunk_indices = [i for i, name in enumerate(names) if name == "summary_chunk"]
    done_summary_index = names.index("summary_done")
    assert result_index < start_index < min(chunk_indices)
    assert max(chunk_indices) < done_summary_index
    assert done_summary_index < len(names) - 1
    assert summary_chunk_payloads and all(
        payload["verified"] is True and payload["sentence"]
        for payload in summary_chunk_payloads
    )
    assert summary_start_payload["aggregation_scope"] == "FULL_MEMORY"
    assert summary_start_payload["total_rows"] == 6
    assert summary_start_payload["rls_scope_text"] == (
        "当前为全量授权口径（受本次筛选条件约束）"
    )
    assert summary_done_payload["summary_mode"] == "LLM_VERIFIED"
    assert summary_done_payload["verified"] is True
    assert summary_done_payload["aggregation_scope"] == "FULL_MEMORY"
    assert summary_done_payload["rls_scope_text"] == (
        "当前为全量授权口径（受本次筛选条件约束）"
    )
    assert len(calls) == 1 and calls[0]["correction_feedback"] is None

    summary_text = "".join(
        payload["sentence"] for payload in summary_chunk_payloads
    )
    trace_id = result_payload["trace_id"]
    audit = _latest_audit(trace_id)
    assert audit["status"] == "SUCCESS"
    assert audit["summary_text"] == summary_text
    assert audit["summary_mode"] == "LLM_VERIFIED"
    assert audit["is_truncated"] is False
    assert audit["aggregation_scope"] == "FULL_MEMORY"
    assert audit["rls_scope_text"] == summary_start_payload["rls_scope_text"]
    assert audit["answer_summary"] == summary_text

    snapshot = _snapshot_row(result_payload["snapshot_id"])
    assert snapshot["summary_text"] == summary_text
    assert snapshot["summary"] == summary_text
    assert snapshot["summary_mode"] == "LLM_VERIFIED"
    assert snapshot["is_truncated"] is False
    assert snapshot["aggregation_scope"] == "FULL_MEMORY"
    assert snapshot["rls_scope_text"] == summary_start_payload["rls_scope_text"]


# ---------------------------------------------------------------------------
# 3. 截断伴随全局聚合 + RLS 声明落库
# ---------------------------------------------------------------------------


def test_stream_truncated_companion_aggregation_and_rls_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "order_by": [
                {
                    "pool_id": "pool_holding_share",
                    "agg": "NONE",
                    "direction": "DESC",
                }
            ],
            "limit": 2,
        }
    )
    _patch_parse_ready(monkeypatch, dsl)
    _valid_stream_patch(monkeypatch)

    client = TestClient(app)
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品名称和持仓份额"},
        headers=build_auth_headers("mgr_a"),
    )
    assert response.status_code == 200, response.text
    events = _parse_sse(response.text)
    names = [name for name, _payload in events]
    assert "error" not in names, [data for name, data in events if name == "error"]
    result_payload = next(payload for name, payload in events if name == "result")
    assert result_payload["row_count"] == 2
    assert result_payload["is_truncated"] is True

    summary_start_payload = next(
        payload for name, payload in events if name == "summary_start"
    )
    assert summary_start_payload["aggregation_scope"] == "FULL_COMPANION_AGG"
    assert summary_start_payload["total_rows"] == 4
    assert "MGR_A" in summary_start_payload["rls_scope_text"]
    assert "权限范围" in summary_start_payload["rls_scope_text"]

    summary_done_payload = next(
        payload for name, payload in events if name == "summary_done"
    )
    assert summary_done_payload["summary_mode"] == "LLM_VERIFIED"
    assert summary_done_payload["aggregation_scope"] == "FULL_COMPANION_AGG"
    assert "MGR_A" in summary_done_payload["rls_scope_text"]

    summary_text = "".join(
        payload["sentence"]
        for name, payload in events
        if name == "summary_chunk"
    )
    assert "持仓份额" in summary_text
    audit = _latest_audit(result_payload["trace_id"])
    assert audit["is_truncated"] is True
    assert audit["aggregation_scope"] == "FULL_COMPANION_AGG"
    assert "MGR_A" in audit["rls_scope_text"]
    assert audit["summary_text"] == summary_text

    snapshot = _snapshot_row(result_payload["snapshot_id"])
    assert snapshot["is_truncated"] is True
    assert snapshot["aggregation_scope"] == "FULL_COMPANION_AGG"
    assert "MGR_A" in snapshot["rls_scope_text"]
    assert snapshot["summary_text"] == summary_text


# ---------------------------------------------------------------------------
# 4. 幻觉/越界词拦截：重写成功 与 二次失败模板降级
# ---------------------------------------------------------------------------


def test_stream_hallucination_triggers_one_rewrite_and_blocks_bad_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "order_by": [
                {
                    "pool_id": "pool_holding_share",
                    "agg": "NONE",
                    "direction": "DESC",
                }
            ],
            "limit": 100,
        }
    )
    _patch_parse_ready(monkeypatch, dsl)
    calls: list[str | None] = []

    async def fake_stream_summary(
        *,
        fact_pack: dict[str, Any],
        model_version: str | None = None,
        correction_feedback: str | None = None,
    ) -> AsyncIterator[str]:
        calls.append(correction_feedback)
        valid_sentences = _valid_summary_sentences(fact_pack)
        if len(calls) == 1:
            yield valid_sentences[0]
            yield "持仓份额合计为 12.3亿份。"
        else:
            for sentence in valid_sentences:
                yield sentence

    monkeypatch.setattr(ai_client, "stream_summary", fake_stream_summary)
    client = TestClient(app)
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品名称和持仓份额"},
        headers=build_auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    assert "12.3亿份" not in response.text
    events = _parse_sse(response.text)
    summary_done_payload = next(
        payload for name, payload in events if name == "summary_done"
    )
    assert summary_done_payload["summary_mode"] == "LLM_VERIFIED"
    assert summary_done_payload["verified"] is True
    assert len(calls) == 2
    assert calls[1] and "12.3" in calls[1]

    chunks = [
        payload["sentence"] for name, payload in events if name == "summary_chunk"
    ]
    assert chunks and all("12.3" not in sentence for sentence in chunks)
    result_payload = next(payload for name, payload in events if name == "result")
    audit = _latest_audit(result_payload["trace_id"])
    assert audit["summary_mode"] == "LLM_VERIFIED"
    assert "12.3亿份" not in (audit["summary_text"] or "")


def test_stream_wrong_twice_falls_back_to_deterministic_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "order_by": [
                {
                    "pool_id": "pool_holding_share",
                    "agg": "NONE",
                    "direction": "DESC",
                }
            ],
            "limit": 100,
        }
    )
    _patch_parse_ready(monkeypatch, dsl)
    calls: list[str | None] = []

    async def fake_bad_stream_summary(
        *,
        fact_pack: dict[str, Any],
        model_version: str | None = None,
        correction_feedback: str | None = None,
    ) -> AsyncIterator[str]:
        calls.append(correction_feedback)
        yield "全公司持仓统计如下。"
        yield "持仓份额合计为 12.3亿份。"

    monkeypatch.setattr(ai_client, "stream_summary", fake_bad_stream_summary)
    client = TestClient(app)
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下目前各产品的产品名称和持仓份额"},
        headers=build_auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    assert "全公司" not in response.text
    assert "12.3亿份" not in response.text
    events = _parse_sse(response.text)
    names = [name for name, _payload in events]
    assert names.index("result") < names.index("summary_start")
    assert "summary_chunk" in names
    summary_done_payload = next(
        payload for name, payload in events if name == "summary_done"
    )
    assert summary_done_payload["summary_mode"] == "TEMPLATE_FALLBACK"
    assert summary_done_payload["verified"] is True
    assert len(calls) == 2
    assert calls[1] and ("全公司" in calls[1] or "12.3" in calls[1])

    chunks = [
        payload["sentence"] for name, payload in events if name == "summary_chunk"
    ]
    assert chunks
    assert any("全量" in sentence or "仅基于前" in sentence for sentence in chunks)
    result_payload = next(payload for name, payload in events if name == "result")
    audit = _latest_audit(result_payload["trace_id"])
    assert audit["summary_mode"] == "TEMPLATE_FALLBACK"
    assert audit["summary_text"] == "".join(chunks)
    assert audit["summary_text"] and "全量" in audit["summary_text"]
    snapshot = _snapshot_row(result_payload["snapshot_id"])
    assert snapshot["summary_mode"] == "TEMPLATE_FALLBACK"
    assert snapshot["summary_text"] == "".join(chunks)


# ---------------------------------------------------------------------------
# 5. 0 行与单行单标量自动跳过 LLM 总结
# ---------------------------------------------------------------------------


def test_stream_zero_rows_and_single_scalar_skip_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zero_dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_name", "agg": "NONE"},
                {"pool_id": "pool_holding_share", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {
                "logic": "AND",
                "conditions": [
                    {
                        "pool_id": "pool_prod_code",
                        "agg": "NONE",
                        "op": "EQ",
                        "value": ["Y999"],
                    }
                ],
            },
            "order_by": [],
            "limit": 100,
        }
    )
    scalar_dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_holding_share", "agg": "NONE"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {
                "logic": "AND",
                "conditions": [
                    {
                        "pool_id": "pool_prod_code",
                        "agg": "NONE",
                        "op": "EQ",
                        "value": ["Y001"],
                    }
                ],
            },
            "order_by": [],
            "limit": 100,
        }
    )
    call_count = {"value": 0}

    async def forbidden_stream_summary(**kwargs: Any) -> AsyncIterator[str]:
        call_count["value"] += 1
        yield "不应被调用。"
        if False:
            yield ""

    monkeypatch.setattr(ai_client, "stream_summary", forbidden_stream_summary)
    client = TestClient(app)

    for dsl, expected_rows in ((zero_dsl, 0), (scalar_dsl, 1)):
        _patch_parse_ready(monkeypatch, dsl)
        response = client.post(
            "/api/v1/query/ask/stream",
            json={"question": "跳过总结场景"},
            headers=build_auth_headers("admin"),
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        names = [name for name, _payload in events]
        assert "error" not in names
        result_payload = next(
            payload for name, payload in events if name == "result"
        )
        assert result_payload["row_count"] == expected_rows
        assert "summary_start" not in names
        assert "summary_chunk" not in names
        summary_done_payload = next(
            payload for name, payload in events if name == "summary_done"
        )
        assert summary_done_payload["summary_mode"] == "SKIPPED"
        assert names.index("result") < names.index("summary_done")
        assert names[-1] == "done"
        audit = _latest_audit(result_payload["trace_id"])
        assert audit["summary_mode"] == "SKIPPED"
        assert audit["summary_text"] == ""
        assert audit["rls_scope_text"]
        snapshot = _snapshot_row(result_payload["snapshot_id"])
        assert snapshot["summary_mode"] == "SKIPPED"
        assert snapshot["rls_scope_text"]
    assert call_count["value"] == 0
