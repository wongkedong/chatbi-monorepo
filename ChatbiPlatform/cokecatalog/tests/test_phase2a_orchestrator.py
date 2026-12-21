"""Phase 2A Task 4 验收测试：配置化元数据 API、实体消歧、免 LLM 重查与 0 结果自诊断。"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.init_seed import init_all
from app.security.auth import build_auth_headers as auth_headers
from app.main import app
from app.services import ai_client, meta_service, query_orchestrator


def parse_sse(text: str) -> list[tuple[str, Any]]:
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
        payload: Any = "[DONE]" if raw_data == "[DONE]" else (
            json.loads(raw_data) if raw_data else None
        )
        events.append((event_name, payload))
    return events


def _sse_post(
    client: TestClient,
    path: str,
    payload: dict[str, Any],
    user_id: str = "admin",
) -> list[tuple[str, Any]]:
    response = client.post(path, json=payload, headers=auth_headers(user_id))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return parse_sse(response.text)


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Any:
    """模块级：重置双库、推送全量快照（含实体记录同步 ES）并创建测试客户端。"""
    init_all()
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    with TestClient(app, headers=auth_headers("admin")) as client:
        yield client


# ---------------------------------------------------------------------------
# 1. 配置化元数据 API + 全量快照契约
# ---------------------------------------------------------------------------


def test_01_config_metadata_crud_formula_validation_and_snapshot(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    auth = {"X-Internal-Token": get_settings().INTERNAL_TOKEN}

    # ---- 业务域 CRUD ----
    domains = client.get("/api/v1/meta/domains")
    assert domains.status_code == 200
    assert any(item["domain_id"] == "dom_product" for item in domains.json())

    created_domain = client.post(
        "/api/v1/meta/domains",
        json={
            "domain_id": "dom_tmp_test",
            "domain_name": "临时业务域",
            "entity_name": "临时对象",
            "description": "仅用于 API 冒烟",
            "prompt_hints": "临时口径提示",
        },
    )
    assert created_domain.status_code == 200, created_domain.text
    assert created_domain.json()["domain_id"] == "dom_tmp_test"
    updated_domain = client.put(
        "/api/v1/meta/domains/dom_tmp_test",
        json={"prompt_hints": "已更新的临时口径"},
    )
    assert updated_domain.status_code == 200, updated_domain.text
    assert updated_domain.json()["prompt_hints"] == "已更新的临时口径"

    # ---- 动态 Few-Shot CRUD ----
    created_shot = client.post(
        "/api/v1/meta/few-shots",
        json={
            "shot_id": "shot_tmp_test",
            "domain_id": "dom_tmp_test",
            "question": "临时样例问题",
            "dsl_json": {
                "status": "READY",
                "select": [{"pool_id": "pool_prod_code", "agg": "NONE"}],
                "limit": 10,
            },
            "note": "临时样例",
        },
    )
    assert created_shot.status_code == 200, created_shot.text
    assert created_shot.json()["dsl_json"]["status"] == "READY"
    updated_shot = client.put(
        "/api/v1/meta/few-shots/shot_tmp_test", json={"note": "例句已更新"}
    )
    assert updated_shot.status_code == 200, updated_shot.text
    assert updated_shot.json()["note"] == "例句已更新"
    listed_shots = client.get("/api/v1/meta/few-shots", params={"domain_id": "dom_tmp_test"})
    assert listed_shots.status_code == 200
    assert [item["shot_id"] for item in listed_shots.json()] == ["shot_tmp_test"]
    assert client.delete("/api/v1/meta/few-shots/shot_tmp_test").status_code == 200

    # ---- 字段池扩展字段 + FORMULA 依赖与循环校验 ----
    bad_formula = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_tmp_bad_formula",
            "pool_name": "坏公式",
            "pool_kind": "FORMULA",
            "formula_expr": "SUM(${pool_not_exists})",
            "formula_deps": ["pool_not_exists"],
        },
    )
    assert bad_formula.status_code == 400

    base_attr = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_tmp_attr",
            "pool_name": "临时半可加指标",
            "data_type": "NUMBER",
            "domain_id": "dom_product",
            "additivity": "SEMI_ADDITIVE_LAST",
            "entity_index_key": "idx_product",
            "synonyms": ["临时指标"],
        },
    )
    assert base_attr.status_code == 200, base_attr.text
    assert base_attr.json()["domain_id"] == "dom_product"
    assert base_attr.json()["additivity"] == "SEMI_ADDITIVE_LAST"
    assert base_attr.json()["entity_index_key"] == "idx_product"
    assert base_attr.json()["pool_kind"] == "BASE"
    assert client.delete("/api/v1/meta/pools/pool_tmp_attr").status_code == 200

    formula_a = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_tmp_formula_a",
            "pool_name": "临时衍生A",
            "data_type": "NUMBER",
            "domain_id": "dom_product",
            "pool_kind": "FORMULA",
            "formula_expr": "ROUND(SUM(${pool_aum}) / NULLIF(SUM(${pool_holding_share}), 0), 4)",
            "formula_deps": ["pool_aum", "pool_holding_share"],
            "additivity": "NON_ADDITIVE",
        },
    )
    assert formula_a.status_code == 200, formula_a.text
    assert formula_a.json()["formula_deps"] == ["pool_aum", "pool_holding_share"]
    formula_b = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_tmp_formula_b",
            "pool_name": "临时衍生B",
            "data_type": "NUMBER",
            "pool_kind": "FORMULA",
            "formula_expr": "ROUND(${pool_tmp_formula_a} * 100, 2)",
            "formula_deps": ["pool_tmp_formula_a"],
        },
    )
    assert formula_b.status_code == 200, formula_b.text

    cyclic = client.put(
        "/api/v1/meta/pools/pool_tmp_formula_a",
        json={
            "formula_expr": "ROUND(${pool_tmp_formula_b}, 2)",
            "formula_deps": ["pool_tmp_formula_b"],
        },
    )
    assert cyclic.status_code == 400
    assert "循环" in cyclic.json()["detail"]
    assert client.delete("/api/v1/meta/pools/pool_tmp_formula_b").status_code == 200
    assert client.delete("/api/v1/meta/pools/pool_tmp_formula_a").status_code == 200

    # ---- 实体索引配置 CRUD ----
    created_entity = client.post(
        "/api/v1/meta/entities",
        json={
            "entity_index_key": "idx_tmp_entity",
            "domain_id": "dom_product",
            "display_name": "临时产品实体",
            "source_object_id": "obj_prod_master",
            "code_col": "prod_code",
            "name_col": "prod_name",
            "alias_cols": [],
            "target_code_pool_id": "pool_prod_code",
        },
    )
    assert created_entity.status_code == 200, created_entity.text
    updated_entity = client.put(
        "/api/v1/meta/entities/idx_tmp_entity",
        json={"display_name": "临时产品实体(更新)"},
    )
    assert updated_entity.status_code == 200, updated_entity.text
    assert updated_entity.json()["display_name"] == "临时产品实体(更新)"
    assert client.delete("/api/v1/meta/entities/idx_tmp_entity").status_code == 200
    assert client.delete("/api/v1/meta/domains/dom_tmp_test").status_code == 200

    # ---- 全量快照内部接口鉴权与契约 ----
    assert client.get("/internal/v1/meta/snapshot").status_code == 401
    assert (
        client.get(
            "/internal/v1/meta/snapshot", headers={"X-Internal-Token": "wrong-token"}
        ).status_code
        == 401
    )
    snapshot_resp = client.get("/internal/v1/meta/snapshot", headers=auth)
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    snapshot = snapshot_resp.json()
    assert set(snapshot.keys()) >= {"domains", "pools", "few_shots", "entities"}
    assert any(item["domain_id"] == "dom_product" for item in snapshot["domains"])
    pool_by_id = {pool["pool_id"]: pool for pool in snapshot["pools"]}
    assert len(pool_by_id) == 13
    assert pool_by_id["pool_calc_nav"]["pool_kind"] == "FORMULA"
    assert "${pool_aum}" in pool_by_id["pool_calc_nav"]["formula_expr"]
    assert pool_by_id["pool_holding_share"]["additivity"] == "SEMI_ADDITIVE_LAST"
    assert pool_by_id["pool_prod_name"]["entity_index_key"] == "idx_product"
    assert len(snapshot["few_shots"]) == 3
    entity_by_key = {
        item["entity_index_key"]: item for item in snapshot["entities"]
    }
    assert "idx_product" in entity_by_key
    product_records = entity_by_key["idx_product"]["records"]
    assert len(product_records) == 6
    record_map = {item["code"]: item for item in product_records}
    assert record_map["Y001"]["name"] == "Y产品(稳健权益)"
    assert isinstance(record_map["Y001"]["aliases"], list)


# ---------------------------------------------------------------------------
# 2. 精确实体自动改写并出数
# ---------------------------------------------------------------------------


def test_02_exact_entity_grounding_rewrites_dsl_and_returns_rows(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    response = client.post(
        "/api/v1/query/ask",
        json={"question": "查一下Y产品目前的持仓份额"},
        headers=auth_headers("admin"),
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "SUCCESS", data.get("error")
    assert data["row_count"] == 1
    assert data["rows"][0]["持仓份额"] == 122_250_000
    compiled_sql = data["compiled_sql"] or ""
    assert "\"prod_code\" = 'Y001'" in compiled_sql
    assert "pool_prod_name" not in compiled_sql

    # DSL 中的过滤条件已被改写为目标编码字段池 + 规范编码
    conds = data["dsl"]["filters"]["conditions"]
    assert conds
    assert conds[0]["pool_id"] == "pool_prod_code"
    assert conds[0]["op"] == "EQ"
    assert conds[0]["value"] == ["Y001"]

    card = data["caliber_card"]
    notes = card["grounding_notes"]
    assert notes and any("Y产品" in note and "Y001" in note for note in notes)
    assert card["domain_name"] == "产品域"
    assert "semi_additive_notes" in card
    assert card["fanout_protected"] is False
    assert "editable_filters" in card
    assert card["editable_filters"][0]["pool_id"] == "pool_prod_code"


# ---------------------------------------------------------------------------
# 3. 多候选消歧事件 + 点选候选后 /rerun-dsl 继续出数
# ---------------------------------------------------------------------------


def test_03_ambiguous_entity_emits_disambiguate_and_rerun_candidate(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    events = _sse_post(
        client,
        "/api/v1/query/ask/stream",
        {"question": "查一下稳健的持仓份额"},
        user_id="admin",
    )
    names = [name for name, _ in events]
    assert names[0] == "stage"
    assert "disambiguate" in names
    assert "result" not in names
    assert names[-1] == "done"

    payload = next(data for name, data in events if name == "disambiguate")
    assert payload["trace_id"]
    assert payload["message"]
    ambiguous = payload["ambiguous_filters"]
    assert len(ambiguous) == 1
    item = ambiguous[0]
    assert item["filter_index"] == 0
    assert item["pool_id"] == "pool_prod_name"
    assert item["target_code_pool_id"] == "pool_prod_code"
    assert item["raw_value"] == "稳健"
    assert {cand["code"] for cand in item["candidates"]} == {"Y001", "Y003"}
    pending = payload["pending_dsl"]
    assert pending["filters"]["conditions"][0]["pool_id"] == "pool_prod_name"
    assert pending["filters"]["conditions"][0]["value"] == ["稳健"]

    # 模拟用户点选 Y001：改写 DSL 后调用 /rerun-dsl 免 LLM 重查
    patched = json.loads(json.dumps(pending, ensure_ascii=False))
    patched["filters"]["conditions"][0]["pool_id"] = item["target_code_pool_id"]
    patched["filters"]["conditions"][0]["op"] = "EQ"
    patched["filters"]["conditions"][0]["value"] = ["Y001"]
    rerun_events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {
            "dsl": patched,
            "source_trace_id": payload["trace_id"],
            "reason": "DISAMBIGUATE",
        },
        user_id="admin",
    )
    rerun_names = [name for name, _ in rerun_events]
    assert "result" in rerun_names
    assert "summary_delta" in rerun_names
    assert rerun_names[-1] == "done"
    assert "error" not in rerun_names
    result_payload = next(data for name, data in rerun_events if name == "result")
    assert result_payload["row_count"] == 1
    assert result_payload["rows"][0]["持仓份额"] == 122_250_000


# ---------------------------------------------------------------------------
# 4. /rerun-dsl 免 LLM 快速出数且强制注入 RLS
# ---------------------------------------------------------------------------


def test_04_rerun_dsl_skips_llm_and_enforces_rls(
    prepared_stack: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = prepared_stack

    async def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("rerun-dsl 不允许调用 LLM 或实体对齐服务")

    monkeypatch.setattr(ai_client, "parse_dsl", _forbidden)
    monkeypatch.setattr(ai_client, "stream_nlg", _forbidden)
    monkeypatch.setattr(ai_client, "generate_nlg_summary", _forbidden)
    monkeypatch.setattr(ai_client, "ground_entity", _forbidden)

    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        "limit": 100,
    }

    started = time.perf_counter()
    admin_events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": dsl, "source_trace_id": "no-source", "reason": "CAPSULE_EDIT"},
        user_id="admin",
    )
    elapsed = time.perf_counter() - started
    admin_result = next(data for name, data in admin_events if name == "result")
    assert admin_events[-1][0] == "done"
    assert admin_result["row_count"] == 6
    assert admin_result["rows"][0]["产品代码"] == "Y001"
    assert admin_result["rows"][0]["持仓份额"] == 122_250_000
    assert admin_result["caliber_card"]["grounding_notes"] == []
    assert isinstance(admin_result["caliber_card"]["editable_filters"], list)
    assert elapsed < 5.0, f"免 LLM 重查耗时过长：{elapsed:.2f}s"

    # mgr_a / mgr_b：同一 DSL 经由 /rerun-dsl 必须强制注入对应角色 RLS
    a_events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": dsl, "reason": "CAPSULE_EDIT"},
        user_id="mgr_a",
    )
    a_result = next(data for name, data in a_events if name == "result")
    assert a_result["row_count"] == 4
    assert {row["产品代码"] for row in a_result["rows"]} == {"Y001", "Y002", "Y003", "Y004"}
    assert "manager_id IN ('MGR_A')" in a_result["debug_sql"]

    b_events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": dsl, "reason": "CAPSULE_EDIT"},
        user_id="mgr_b",
    )
    b_result = next(data for name, data in b_events if name == "result")
    assert b_result["row_count"] == 2
    assert {row["产品代码"] for row in b_result["rows"]} == {"Y005", "Y006"}
    assert "manager_id IN ('MGR_B')" in b_result["debug_sql"]
    assert "manager_id" not in admin_result["debug_sql"]


# ---------------------------------------------------------------------------
# 5. 周六 2026-12-19 0 结果 -> 非交易日诊断 + patched_dsl 重查 2026-12-18
# ---------------------------------------------------------------------------


def test_05_zero_result_non_trading_day_diagnosis_and_patched_rerun(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    question = "查一下2026-12-19各产品的产品名称和持仓份额"
    events = _sse_post(
        client,
        "/api/v1/query/ask/stream",
        {"question": question},
        user_id="admin",
    )
    names = [name for name, _ in events]
    assert "result" in names
    assert "error" not in names
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["row_count"] == 0
    diagnosis = result_payload["zero_result_diagnosis"]
    assert diagnosis["reasons"]
    non_trading = [
        reason for reason in diagnosis["reasons"] if reason.get("type") == "NON_TRADING_DAY"
    ]
    assert len(non_trading) == 1
    assert non_trading[0]["date"] == "2026-12-19"
    assert non_trading[0]["suggested_date"] == "2026-12-18"
    switch_actions = [
        action
        for action in diagnosis["suggested_actions"]
        if action["action"] == "SWITCH_TO_PREVIOUS_TRADING_DAY"
    ]
    assert len(switch_actions) == 1
    patched_dsl = switch_actions[0]["patched_dsl"]
    assert patched_dsl["time_range"]["type"] == "ABSOLUTE"
    assert patched_dsl["time_range"]["start_date"] == "2026-12-18"
    assert patched_dsl["time_range"]["end_date"] == "2026-12-18"

    rerun_events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {
            "dsl": patched_dsl,
            "source_trace_id": result_payload["trace_id"],
            "reason": "ZERO_RESULT_FIX",
        },
        user_id="admin",
    )
    rerun_result = next(data for name, data in rerun_events if name == "result")
    assert rerun_result["row_count"] == 6
    by_name = {row["产品名称"]: row for row in rerun_result["rows"]}
    assert by_name["Y产品(稳健权益)"]["持仓份额"] == 122_250_000

    # 同步问数接口同样附带 zero_result_diagnosis
    sync_resp = client.post(
        "/api/v1/query/ask", json={"question": question}, headers=auth_headers("admin")
    )
    assert sync_resp.status_code == 200, sync_resp.text
    sync_data = sync_resp.json()
    assert sync_data["status"] == "SUCCESS"
    assert sync_data["row_count"] == 0
    assert sync_data["zero_result_diagnosis"]["reasons"]


# ---------------------------------------------------------------------------
# 6. 过严筛选探测强制 RLS + 未对齐实体归因
# ---------------------------------------------------------------------------


def test_06_over_strict_filter_probe_enforces_rls(prepared_stack: TestClient) -> None:
    client = prepared_stack
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {
            "logic": "AND",
            "conditions": [
                {"pool_id": "pool_prod_code", "agg": "NONE", "op": "EQ", "value": ["Y001"]}
            ],
        },
        "limit": 100,
    }
    # mgr_b 无权查看 Y001：主查询 0 行；探测剥离条件后只能看到自己权限内的 2 行，不得泄露 6 行
    events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": dsl, "reason": "CAPSULE_EDIT"},
        user_id="mgr_b",
    )
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["row_count"] == 0
    diagnosis = result_payload["zero_result_diagnosis"]
    strict_reasons = [
        reason for reason in diagnosis["reasons"] if reason.get("type") == "OVER_STRICT_FILTER"
    ]
    assert len(strict_reasons) == 1
    assert strict_reasons[0]["filter_index"] == 0
    assert strict_reasons[0]["pool_id"] == "pool_prod_code"
    assert strict_reasons[0]["probe_row_count"] == 2
    remove_actions = [
        action for action in diagnosis["suggested_actions"] if action["action"] == "REMOVE_FILTER"
    ]
    assert len(remove_actions) == 1
    patched_dsl = remove_actions[0]["patched_dsl"]
    assert patched_dsl["filters"]["conditions"] == []

    rerun_events = _sse_post(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": patched_dsl, "reason": "ZERO_RESULT_FIX"},
        user_id="mgr_b",
    )
    rerun_result = next(data for name, data in rerun_events if name == "result")
    assert rerun_result["row_count"] == 2
    assert {row["产品代码"] for row in rerun_result["rows"]} == {"Y005", "Y006"}
    assert "manager_id IN ('MGR_B')" in rerun_result["debug_sql"]


def test_07_unaligned_entity_marked_not_found_in_diagnosis(
    prepared_stack: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = prepared_stack

    async def _not_found(entity_index_key: str, raw_value: str, top_k: int = 5) -> dict[str, Any]:
        return {
            "match_status": "NOT_FOUND",
            "resolved_code": None,
            "resolved_name": None,
            "candidates": [],
        }

    monkeypatch.setattr(query_orchestrator.ai_client, "ground_entity", _not_found)
    events = _sse_post(
        client,
        "/api/v1/query/ask/stream",
        {"question": "查一下Y产品目前的持仓份额"},
        user_id="admin",
    )
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["row_count"] == 0, {
        "dsl": result_payload.get("dsl_json"),
        "sql": result_payload.get("debug_sql"),
        "rows": result_payload.get("rows"),
        "kinds": [name for name, _ in events],
    }
    diagnosis = result_payload["zero_result_diagnosis"]
    unaligned = [
        reason
        for reason in diagnosis["reasons"]
        if reason.get("type") == "ENTITY_NOT_ALIGNED"
    ]
    assert len(unaligned) == 1
    assert unaligned[0]["stage"] == "ENTITY_GROUNDING"
    assert unaligned[0]["status"] == "NOT_FOUND"
    assert unaligned[0]["raw_value"] == "Y产品"
