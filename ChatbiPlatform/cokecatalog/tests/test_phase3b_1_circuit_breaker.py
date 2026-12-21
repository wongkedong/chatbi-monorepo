"""Phase 3B-1 Task 3 验收测试：熔断对象隔离、备选映射故障转移、订阅阻断与 SSE 降级。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db.database import close_pools, get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.models.dsl import QueryDSL
from app.security.auth import build_auth_headers
from app.services import (
    ai_client,
    im_adapter,
    meta_service,
    query_orchestrator,
    subscription_service,
)
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query


def _headers(user_id: str) -> dict[str, str]:
    return build_auth_headers(user_id)


def _sse_events(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        if not event_name:
            continue
        raw_data = "\n".join(data_lines)
        payload: Any = (
            "[DONE]"
            if raw_data == "[DONE]"
            else (json.loads(raw_data) if raw_data else None)
        )
        events.append((event_name, payload))
    return events


async def _collect_events(
    iterator: AsyncIterator[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    return [item async for item in iterator]


def _set_object_health(obj_id: str, health_status: str) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE meta_data_object SET health_status = %s WHERE obj_id = %s",
            (health_status, obj_id),
        )
        conn.commit()
    finally:
        conn.close()


def _sync_snapshot_to_ai() -> dict[str, Any]:
    snapshot = meta_service.get_full_snapshot()
    try:
        asyncio.run(ai_client.reload_index(snapshot))
    except Exception:  # noqa: BLE001 - 本地 cokeai 未启动时由后续断言暴露
        raise
    return snapshot


@pytest.fixture(scope="module", autouse=True)
def seeded_databases() -> Iterator[None]:
    init_all()
    ds_manager.close_all_pools()
    _sync_snapshot_to_ai()
    yield
    ds_manager.close_all_pools()
    init_all()


@pytest.fixture()
def restore_health() -> Iterator[None]:
    yield
    # 任何用例失败后也恢复关键数据对象健康态，避免污染其他测试模块
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE meta_data_object SET health_status = 'HEALTHY', "
            "health_message = NULL WHERE health_status <> 'HEALTHY'"
        )
        conn.commit()
    finally:
        conn.close()
    try:
        _sync_snapshot_to_ai()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 1. 快照分离：健康 pools 与 broken_pools（基础池映射 + 公式池依赖递归）
# ---------------------------------------------------------------------------


def test_snapshot_separates_healthy_and_broken_pools(restore_health: None) -> None:
    baseline = meta_service.get_full_snapshot()
    assert baseline["broken_pools"] == []
    baseline_pool_ids = {pool["pool_id"] for pool in baseline["pools"]}
    assert {"pool_holding_share", "pool_aum", "pool_nav", "pool_calc_nav"} <= baseline_pool_ids

    _set_object_health("obj_prod_valuation", "BROKEN")
    snapshot = meta_service.get_full_snapshot()
    pool_ids = {pool["pool_id"] for pool in snapshot["pools"]}
    broken_entries = {pool["pool_id"]: pool for pool in snapshot["broken_pools"]}

    # 唯一映射到 BROKEN 对象的字段池被移入 broken_pools
    for pool_id in ("pool_holding_share", "pool_aum", "pool_nav"):
        assert pool_id not in pool_ids
        assert pool_id in broken_entries
        entry = broken_entries[pool_id]
        assert {
            "pool_id",
            "pool_name",
            "synonyms",
            "domain_id",
            "reason",
        } <= set(entry.keys())
        assert entry["reason"]
        assert "obj_prod_valuation" in str(entry["reason"])
    # 依赖熔断基础池的衍生公式池同步熔断
    assert "pool_calc_nav" not in pool_ids
    assert "pool_calc_nav" in broken_entries
    assert "pool_holding_share" in str(broken_entries["pool_calc_nav"]["reason"]) or (
        "pool_aum" in str(broken_entries["pool_calc_nav"]["reason"])
    )
    # 存在健康备选映射的字段池仍保持可用
    assert "pool_trade_date" in pool_ids
    assert "pool_prod_code" in pool_ids
    assert "pool_prod_code" not in broken_entries

    # 内部快照接口返回 pools 与 broken_pools
    with TestClient(app) as client:
        response = client.get(
            "/internal/v1/meta/snapshot",
            headers={"X-Internal-Token": get_settings().INTERNAL_TOKEN},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert "broken_pools" in data
        assert all(
            item["pool_id"] != "pool_holding_share" for item in data["pools"]
        )
        assert any(
            item["pool_id"] == "pool_holding_share" and item.get("reason")
            for item in data["broken_pools"]
        )


# ---------------------------------------------------------------------------
# 2. 唯一映射对象 BROKEN 并同步后：cokeai 返回 MAINTENANCE_DEGRADED
# ---------------------------------------------------------------------------


def test_broken_metric_returns_maintenance_degraded_then_recovers(
    restore_health: None,
) -> None:
    _set_object_health("obj_prod_valuation", "BROKEN")
    snapshot = _sync_snapshot_to_ai()
    assert all(
        item["pool_id"] != "pool_holding_share" for item in snapshot["pools"]
    )
    assert any(
        item["pool_id"] == "pool_holding_share"
        for item in snapshot["broken_pools"]
    )

    with TestClient(app) as client:
        degraded_resp = client.post(
            "/api/v1/query/ask/stream",
            json={"question": "查一下目前权益类产品的持仓份额"},
            headers=_headers("admin"),
        )
        assert degraded_resp.status_code == 200, degraded_resp.text
        events = _sse_events(degraded_resp.text)
        event_names = [name for name, _ in events]
        assert "maintenance_degraded" in event_names
        assert "result" not in event_names
        degraded_payload = next(
            data for name, data in events if name == "maintenance_degraded"
        )
        assert degraded_payload["trace_id"]
        assert degraded_payload["status"] == "MAINTENANCE_DEGRADED"
        assert degraded_payload["message"]
        assert degraded_payload["degraded_pools"]
        assert any(
            pool.get("pool_id") == "pool_holding_share"
            and pool.get("reason")
            for pool in degraded_payload["degraded_pools"]
        )
        done_payload = next(data for name, data in events if name == "done")
        assert done_payload["exec_status"] == "DEGRADED"

        # 审计日志记为 DEGRADED
        conn = get_meta_conn()
        try:
            audit = conn.execute(
                "SELECT status, answer_summary FROM query_audit_log "
                "WHERE trace_id = %s ORDER BY log_id DESC LIMIT 1",
                (degraded_payload["trace_id"],),
            ).fetchone()
        finally:
            conn.close()
        assert audit is not None
        assert audit["status"] == "DEGRADED"
        assert degraded_payload["message"] in str(audit["answer_summary"])

        # 同步 /query/ask 同样返回 MAINTENANCE_DEGRADED 与 degraded_pools
        sync_resp = client.post(
            "/api/v1/query/ask",
            json={"question": "查一下目前各产品的持仓份额"},
            headers=_headers("admin"),
        )
        assert sync_resp.status_code == 200, sync_resp.text
        sync_data = sync_resp.json()
        assert sync_data["status"] == "MAINTENANCE_DEGRADED"
        assert sync_data["degraded_pools"]
        assert sync_data["summary"]

    # 恢复健康并重新同步后，正常出数
    _set_object_health("obj_prod_valuation", "HEALTHY")
    _sync_snapshot_to_ai()
    with TestClient(app) as client:
        recovered_resp = client.post(
            "/api/v1/query/ask/stream",
            json={"question": "查一下目前权益类产品的持仓份额"},
            headers=_headers("admin"),
        )
        assert recovered_resp.status_code == 200, recovered_resp.text
        recovered_events = _sse_events(recovered_resp.text)
        recovered_names = [name for name, _ in recovered_events]
        assert "maintenance_degraded" not in recovered_names
        assert "result" in recovered_names
        result_payload = next(
            data for name, data in recovered_events if name == "result"
        )
        assert result_payload["row_count"] >= 1


# ---------------------------------------------------------------------------
# 3. 主/备双映射字段池：主映射对象熔断后自动故障转移并记录 failover_notes
# ---------------------------------------------------------------------------


def test_router_failover_to_healthy_secondary_mapping(restore_health: None) -> None:
    _set_object_health("obj_prod_master", "BROKEN")
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {"logic": "AND", "conditions": []},
            "order_by": [{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
            "limit": 100,
        }
    )
    plan = route_query(dsl)
    assert "obj_prod_master" not in plan.objects
    assert set(plan.objects) <= {"obj_prod_valuation", "obj_prod_perf"}
    assert plan.failover_notes, "主映射对象熔断时必须记录 failover_notes"
    note = plan.failover_notes[0]
    assert note["pool_id"] == "pool_prod_code"
    assert note["from_obj_id"] == "obj_prod_master"
    assert note["to_obj_id"] in plan.objects
    assert note["to_field"] == "prod_code"
    assert note["reason"]
    assert plan.effective_mappings["pool_prod_code"]["obj_id"] == note["to_obj_id"]

    compiled = compile_sql(dsl, plan, "admin")
    card_notes = compiled.caliber_card.get("failover_notes") or []
    assert card_notes
    assert card_notes[0]["pool_id"] == "pool_prod_code"
    assert card_notes[0]["from_obj_id"] == "obj_prod_master"
    assert card_notes[0]["to_obj_id"] == note["to_obj_id"]
    assert "obj_prod_master" not in compiled.caliber_card["source_object_ids"]

    columns, rows = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert "产品代码" in columns
    assert len(rows) == 6
    codes = {str(row["产品代码"]) for row in rows}
    assert {"Y001", "Y002", "Y003", "Y004", "Y005", "Y006"} <= codes


def test_router_raises_degraded_metric_error_when_no_healthy_mapping(
    restore_health: None,
) -> None:
    _set_object_health("obj_prod_valuation", "BROKEN")
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [{"pool_id": "pool_calc_nav", "agg": "NONE"}],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        }
    )
    with pytest.raises(Exception) as excinfo:
        route_query(dsl)
    exc = excinfo.value
    assert exc.__class__.__name__ == "DegradedMetricError"
    message = str(exc)
    assert "pool_aum" in message or "pool_holding_share" in message or "资产规模" in message or "持仓份额" in message
    degraded_pools = getattr(exc, "degraded_pools", [])
    degraded_ids = {item["pool_id"] for item in degraded_pools}
    assert degraded_ids & {"pool_aum", "pool_holding_share"}
    assert "pool_calc_nav" in degraded_ids, "关联衍生公式池应一并出现在 degraded_pools"
    assert all(item.get("reason") for item in degraded_pools)


# ---------------------------------------------------------------------------
# 4. 定时订阅依赖对象熔断时阻断推数并记录治理失败日志
# ---------------------------------------------------------------------------


def test_subscription_run_now_blocked_when_object_broken(
    restore_health: None,
) -> None:
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 100,
    }
    sub = subscription_service.create_subscription(
        "admin",
        {
            "sub_name": "熔断保护测试订阅",
            "question": "查一下目前各产品的持仓份额",
            "dsl_json": dsl,
            "cron_expr": "*/5 * * * *",
            "channel_type": "mock_webhook",
            "webhook_url": "https://example.com/hook/sub-breaker",
        },
    )
    sub_id = str(sub["sub_id"])
    try:
        _set_object_health("obj_prod_valuation", "BROKEN")
        im_adapter.clear_mock_sink_messages()
        result = asyncio.run(
            subscription_service.run_subscription_now(sub_id, "admin")
        )
        assert result["success"] is False
        assert result["push_status"] == "FAILED"
        assert result["error_msg"] == "依赖指标已熔断维护"
        assert result["row_count"] == 0
        assert result["snapshot_id"] is None
        assert result["rows"] == []
        assert result["degraded_pools"]
        assert any(
            pool["pool_id"] == "pool_holding_share"
            for pool in result["degraded_pools"]
        )
        # 阻断时不发送任何 IM 卡片
        assert im_adapter.get_mock_sink_messages() == []

        logs = subscription_service.list_subscription_logs(sub_id, "admin")
        assert logs
        latest = logs[0]
        assert latest["push_status"] == "FAILED"
        assert latest["error_msg"] == "依赖指标已熔断维护"
        assert latest["row_count"] == 0
        assert latest["snapshot_id"] is None
        detail = subscription_service.get_subscription(sub_id, "admin")
        assert detail["last_status"] == "FAILED"
    finally:
        subscription_service.delete_subscription(sub_id, "admin")


# ---------------------------------------------------------------------------
# 5. 编排层收到 DegradedMetricError：SSE maintenance_degraded + done + 审计 DEGRADED
# ---------------------------------------------------------------------------


def test_orchestrator_handles_degraded_metric_error_event_and_audit(
    restore_health: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_object_health("obj_prod_valuation", "BROKEN")
    dsl = QueryDSL.model_validate(
        {
            "status": "READY",
            "select": [
                {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
                {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
            ],
            "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "filters": {"logic": "AND", "conditions": []},
            "order_by": [],
            "limit": 100,
        }
    )

    async def fake_parse_with_ai(*args: Any, **kwargs: Any) -> Any:
        # 模拟 cokeai 未感知熔断池，仍返回 READY DSL，迫使路由器抛出 DegradedMetricError
        payload = dsl.model_dump(mode="json")
        return [], payload, dsl, "NEW_QUERY", []

    monkeypatch.setattr(query_orchestrator, "_parse_with_ai", fake_parse_with_ai)

    events = asyncio.run(
        _collect_events(query_orchestrator.stream_ask_events("查一下持仓份额", "admin"))
    )
    names = [name for name, _ in events]
    assert "maintenance_degraded" in names
    assert "error" not in names
    degraded_payload = next(
        data for name, data in events if name == "maintenance_degraded"
    )
    assert degraded_payload["status"] == "MAINTENANCE_DEGRADED"
    assert degraded_payload["trace_id"]
    assert degraded_payload["message"]
    assert any(
        item["pool_id"] == "pool_holding_share"
        for item in degraded_payload["degraded_pools"]
    )
    done_payload = next(data for name, data in events if name == "done")
    assert done_payload["exec_status"] == "DEGRADED"
    assert done_payload["trace_id"] == degraded_payload["trace_id"]

    conn = get_meta_conn()
    try:
        audit = conn.execute(
            "SELECT status, answer_summary FROM query_audit_log "
            "WHERE trace_id = %s ORDER BY log_id DESC LIMIT 1",
            (degraded_payload["trace_id"],),
        ).fetchone()
    finally:
        conn.close()
    assert audit is not None
    assert audit["status"] == "DEGRADED"

    # 同步 ask 同样返回 MAINTENANCE_DEGRADED 与 degraded_pools
    sync_result = asyncio.run(query_orchestrator.ask("查一下持仓份额", "admin"))
    assert sync_result.status == "MAINTENANCE_DEGRADED"
    assert sync_result.degraded_pools
    assert any(
        item["pool_id"] == "pool_holding_share"
        for item in sync_result.degraded_pools
    )
