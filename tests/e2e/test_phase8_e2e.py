"""Phase 8 Task 5 全栈黑盒 E2E 验收测试（针对 http://localhost:8080）。

覆盖：
1. 两段式 POST /query/parse + POST /query/execute 落库执行与越权 403；
2. S2SQL 嵌套查询（HAVING / CASE WHEN）编译与内层本体 CTE RLS 隔离；
3. 跨物理数据源与无关系实体 S2SQL 安全拦截；
4. 成功问答脱敏记忆回流 PENDING 与管理员审核转正 Few-Shot；
5. 前序 Phase 7B 字典物理值落译/回译与 RLS 零退化。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]

CK_DS_ID = "ds_p8e2e_ck"
CK_OBJ_ID = "obj_p8e2e_ck_trade"
CK_POOL_SIDE = "pool_p8e2e_ck_side"
CK_POOL_AMOUNT = "pool_p8e2e_ck_amount"
ENT_A = "ent_p8e2e_a"
ENT_B = "ent_p8e2e_b"
OBJ_A = "obj_p8e2e_a"
OBJ_B = "obj_p8e2e_b"
POOL_A = "pool_p8e2e_a_name"
POOL_B = "pool_p8e2e_b_share"
PHONE_QUESTION = "查一下目前各产品的产品代码和持仓份额，联系人手机号13800138000"
RAW_PHONE = "13800138000"

_TOKENS: dict[str, str] = {}
_STATE: dict[str, Any] = {"built_rag_version": None, "prev_rag_version": None}
E2E_RAG_VERSION = "p8e2e"


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _TOKENS:
        response = client.post(
            "/api/v1/auth/sso/mock-login", json={"user_id": user_id}
        )
        assert response.status_code == 200, response.text
        _TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_TOKENS[user_id]}"}


def _parse_sse(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not name:
            continue
        raw = "\n".join(data_lines)
        payload: Any = None
        if raw and raw != "[DONE]":
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
        events.append((name, payload))
    return events


def _quiet_delete(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _sync_ai(client: httpx.Client) -> None:
    try:
        client.post("/api/v1/meta/sync-ai", json={}, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _cleanup(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    try:
        mappings = client.get("/api/v1/meta/mappings", headers=admin).json()
        for mapping in mappings or []:
            if str(mapping.get("pool_id") or "").startswith("pool_p8e2e_"):
                _quiet_delete(client, f"/api/v1/meta/mappings/{mapping['mapping_id']}")
    except Exception:  # noqa: BLE001
        pass
    for pool_id in (CK_POOL_SIDE, CK_POOL_AMOUNT, POOL_A, POOL_B):
        _quiet_delete(client, f"/api/v1/meta/pools/{pool_id}")
    for obj_id in (CK_OBJ_ID, OBJ_A, OBJ_B):
        _quiet_delete(client, f"/api/v1/meta/objects/{obj_id}")
    for entity_id in (ENT_A, ENT_B):
        _quiet_delete(client, f"/api/v1/assets/entities/{entity_id}")
    _quiet_delete(client, f"/api/v1/meta/datasources/{CK_DS_ID}")
    built_rag = _STATE.get("built_rag_version")
    if built_rag:
        try:
            versions = client.get("/api/v1/rag/versions", headers=admin).json()
            prev = _STATE.get("prev_rag_version") or next(
                (
                    item["version_id"]
                    for item in versions
                    if item.get("version_id") != built_rag
                    and item.get("status") == "READY"
                ),
                None,
            )
            if prev:
                client.post(
                    f"/api/v1/rag/versions/{prev}/activate", headers=admin
                )
            _quiet_delete(client, f"/api/v1/rag/versions/{built_rag}")
            _STATE["built_rag_version"] = None
        except Exception:  # noqa: BLE001
            pass
    _sync_ai(client)


def _create_metadata(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    _cleanup(client)

    response = client.post(
        "/api/v1/meta/datasources",
        headers=admin,
        json={
            "ds_id": CK_DS_ID,
            "ds_name": "Phase8 E2E ClickHouse",
            "dialect": "clickhouse",
            "host": "clickhouse-trade",
            "port": 8123,
            "database_name": "trade_ck",
            "username": "ck_ro",
            "password": "ck_ro_pass",
            "extra_params_json": {},
            "is_default": False,
            "status": "ACTIVE",
        },
    )
    assert response.status_code == 200, response.text

    response = client.post(
        "/api/v1/meta/objects",
        headers=admin,
        json={
            "obj_id": CK_OBJ_ID,
            "obj_name": "Phase8 E2E CK 逐笔成交",
            "obj_desc": "ClickHouse 逐笔成交 E2E 测试对象",
            "table_name": "dwd_trade_execution",
            "sql_template": (
                "SELECT exec_id, prod_code, trade_date, side, trade_amount, fee_amount, "
                "desk_id FROM dwd_trade_execution"
            ),
            "grain": "EXEC",
            "layer_weight": 10,
            "latest_biz_date": "2026-12-18",
            "rls_policy_key": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": CK_DS_ID,
        },
    )
    assert response.status_code == 200, response.text

    for payload in (
        {
            "pool_id": CK_POOL_SIDE,
            "pool_name": "买卖方向",
            "pool_desc": "Phase8 E2E 买卖方向（绑定标准字典）",
            "data_type": "STRING",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["交易方向", "方向"],
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "dict_id": "dict_trade_side",
        },
        {
            "pool_id": CK_POOL_AMOUNT,
            "pool_name": "成交金额",
            "pool_desc": "Phase8 E2E ClickHouse 成交金额",
            "data_type": "NUMBER",
            "unit": "元",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["成交额", "成交金额"],
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
        },
    ):
        resp = client.post("/api/v1/meta/pools", headers=admin, json=payload)
        assert resp.status_code == 200, resp.text

    for pool_id, obj_id, field_name in (
        (CK_POOL_SIDE, CK_OBJ_ID, "side"),
        (CK_POOL_AMOUNT, CK_OBJ_ID, "trade_amount"),
    ):
        resp = client.post(
            "/api/v1/meta/mappings",
            headers=admin,
            json={
                "pool_id": pool_id,
                "obj_id": obj_id,
                "field_name": field_name,
                "is_primary": True,
            },
        )
        assert resp.status_code == 200, resp.text

    # 无关系双实体探针（用于 S2SQL 路由白名单拦截）
    for entity_id, entity_name in (
        (ENT_A, "Phase8 探针实体甲"),
        (ENT_B, "Phase8 探针实体乙"),
    ):
        resp = client.post(
            "/api/v1/assets/entities",
            headers=admin,
            json={
                "entity_id": entity_id,
                "entity_name": entity_name,
                "entity_type": "MASTER",
                "business_key_name": "prod_code",
                "business_key_type": "STRING",
                "display_field_name": "prod_name",
                "domain_id": "dom_product",
                "description": entity_name,
                "is_active": True,
            },
        )
        assert resp.status_code == 200, resp.text

    for obj_id, obj_name, sql_template, latest in (
        (OBJ_A, "Phase8 探针对象甲", "SELECT prod_code, prod_name FROM dwd_prod_info", None),
        (
            OBJ_B,
            "Phase8 探针对象乙",
            "SELECT prod_code, holding_share FROM dws_prod_val_daily WHERE trade_date = DATE '2026-12-18'",
            "2026-12-18",
        ),
    ):
        resp = client.post(
            "/api/v1/meta/objects",
            headers=admin,
            json={
                "obj_id": obj_id,
                "obj_name": obj_name,
                "obj_desc": obj_name,
                "table_name": "dwd_prod_info" if obj_id == OBJ_A else "dws_prod_val_daily",
                "sql_template": sql_template,
                "grain": "PRODUCT",
                "layer_weight": 10,
                "latest_biz_date": latest,
                "rls_policy_key": None,
                "status": "ACTIVE",
                "domain_id": "dom_product",
                "datasource_id": "ds_default_pg",
            },
        )
        assert resp.status_code == 200, resp.text

    for entity_id, obj_id in ((ENT_A, OBJ_A), (ENT_B, OBJ_B)):
        resp = client.post(
            f"/api/v1/assets/entities/{entity_id}/bindings",
            headers=admin,
            json={
                "object_id": obj_id,
                "binding_role": "ANCHOR",
                "business_key_col": "prod_code",
                "grain_cols": [],
            },
        )
        assert resp.status_code == 200, resp.text

    for payload in (
        {
            "pool_id": POOL_A,
            "pool_name": "P8Alpha",
            "pool_desc": "Phase8 无关系实体探针甲",
            "data_type": "STRING",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["P8Alpha"],
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "entity_id": ENT_A,
        },
        {
            "pool_id": POOL_B,
            "pool_name": "P8Beta",
            "pool_desc": "Phase8 无关系实体探针乙",
            "data_type": "NUMBER",
            "unit": "份",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["P8Beta"],
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "entity_id": ENT_B,
        },
    ):
        resp = client.post("/api/v1/meta/pools", headers=admin, json=payload)
        assert resp.status_code == 200, resp.text

    for pool_id, obj_id, field_name in (
        (POOL_A, OBJ_A, "prod_name"),
        (POOL_B, OBJ_B, "holding_share"),
    ):
        resp = client.post(
            "/api/v1/meta/mappings",
            headers=admin,
            json={
                "pool_id": pool_id,
                "obj_id": obj_id,
                "field_name": field_name,
                "is_primary": True,
            },
        )
        assert resp.status_code == 200, resp.text

    # 构建仅覆盖当前元数据字段池的临时语义索引版本，避免历史数据集 ES 索引残留召回污染
    try:
        versions = client.get("/api/v1/rag/versions", headers=admin).json()
        active = next(
            (
                item
                for item in versions or []
                if item.get("is_active") or item.get("status") == "ACTIVE"
            ),
            None,
        )
        _STATE["prev_rag_version"] = active.get("version_id") if active else None
    except Exception:  # noqa: BLE001
        _STATE["prev_rag_version"] = None
    _quiet_delete(client, f"/api/v1/rag/versions/{E2E_RAG_VERSION}")
    build_resp = client.post(
        "/api/v1/rag/versions/build",
        headers=admin,
        json={
            "version_id": E2E_RAG_VERSION,
            "embedding_model": "/models/bge-small-finance-v2",
            "embedding_dim": 512,
            "notes": "Phase8 E2E lightweight pools",
        },
    )
    assert build_resp.status_code == 200, build_resp.text
    activate_resp = client.post(
        f"/api/v1/rag/versions/{E2E_RAG_VERSION}/activate", headers=admin
    )
    assert activate_resp.status_code == 200, activate_resp.text
    _STATE["built_rag_version"] = E2E_RAG_VERSION
    _sync_ai(client)


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    timeout = httpx.Timeout(120.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        _create_metadata(http_client)
        yield http_client
        _cleanup(http_client)


def test_01_two_stage_parse_execute_and_cross_user_forbidden(client: httpx.Client) -> None:
    parsed = client.post(
        "/api/v1/query/parse",
        headers=_headers(client, "admin"),
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
    )
    assert parsed.status_code == 200, parsed.text
    data = parsed.json()
    assert data["query_id"] and data["parse_id"]
    assert data["engine_mode"] == "DSL"
    assert data["status"] == "READY"
    assert data["physical_sql"] and "cte_" in data["physical_sql"]
    assert data["caliber_card"]

    executed = client.post(
        "/api/v1/query/execute",
        headers=_headers(client, "admin"),
        json={"query_id": data["query_id"], "parse_id": data["parse_id"]},
    )
    assert executed.status_code == 200, executed.text
    result = executed.json()
    assert result["status"] == "SUCCESS"
    assert result["row_count"] == 6
    assert result["summary"]

    mgr_parsed = client.post(
        "/api/v1/query/parse",
        headers=_headers(client, "mgr_a"),
        json={"question": "查一下目前各产品的产品代码和持仓份额"},
    )
    assert mgr_parsed.status_code == 200, mgr_parsed.text
    mgr_data = mgr_parsed.json()
    forbidden = client.post(
        "/api/v1/query/execute",
        headers=_headers(client, "mgr_b"),
        json={"query_id": mgr_data["query_id"], "parse_id": mgr_data["parse_id"]},
    )
    assert forbidden.status_code == 403, forbidden.text


def test_02_s2sql_nested_cte_rls_isolated(client: httpx.Client) -> None:
    question = "查一下目前各产品的产品代码和持仓份额"
    parsed = client.post(
        "/api/v1/query/parse",
        headers=_headers(client, "mgr_a"),
        json={
            "question": question,
            "force_engine_mode": "S2SQL",
            "force_sc_votes": 3,
        },
    )
    assert parsed.status_code == 200, parsed.text
    data = parsed.json()
    assert data["engine_mode"] == "S2SQL"
    assert data["sc_votes"] == 3
    assert data["parsed_s2sql"] and data["corrected_s2sql"]
    assert data["physical_sql"]
    assert "__coke_ontology_base" in data["physical_sql"]
    assert "manager_id IN ('MGR_A')" in data["physical_sql"]
    assert "MGR_B" not in data["physical_sql"]

    executed = client.post(
        "/api/v1/query/execute",
        headers=_headers(client, "mgr_a"),
        json={"query_id": data["query_id"], "parse_id": data["parse_id"]},
    )
    assert executed.status_code == 200, executed.text
    result = executed.json()
    assert result["status"] == "SUCCESS"
    assert result["row_count"] > 0
    body = json.dumps(result["rows"], ensure_ascii=False, default=str)
    assert "Y005" not in body and "Y006" not in body
    assert result["engine_mode"] == "S2SQL"


def test_03_unrelated_entities_and_cross_datasource_blocked(client: httpx.Client) -> None:
    unrelated_question = "查询P8Alpha和P8Beta"
    unrelated = client.post(
        "/api/v1/query/parse",
        headers=_headers(client, "admin"),
        json={
            "question": unrelated_question,
            "force_engine_mode": "S2SQL",
        },
    )
    assert unrelated.status_code == 400, unrelated.text
    assert "未配置业务关联" in str(unrelated.json().get("detail") or "")

    cross_question = "查一下各产品的产品名称和成交金额"
    cross = client.post(
        "/api/v1/query/parse",
        headers=_headers(client, "admin"),
        json={
            "question": cross_question,
            "force_engine_mode": "S2SQL",
        },
    )
    assert cross.status_code == 400, cross.text
    detail = str(cross.json().get("detail") or "")
    assert "物理数据源" in detail or "同库查询" in detail or "同一物理数据源" in detail


def test_04_memory_redaction_pending_and_admin_approval(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    raw_phone = "139" + str(int(time.time() * 1000))[-8:]
    marker = f"E2E记忆探针{int(time.time() * 1000):x}"
    phone_question = (
        f"{marker} 查一下目前各产品的产品代码和持仓份额，联系人手机号{raw_phone}"
    )
    asked = client.post(
        "/api/v1/query/ask",
        headers=admin,
        json={"question": phone_question},
    )
    assert asked.status_code == 200, asked.text
    data = asked.json()
    assert data["status"] == "SUCCESS", data
    assert data["row_count"] > 0

    memories = client.get(
        "/api/v1/modelops/memories",
        headers=admin,
        params={"status": "PENDING"},
    )
    assert memories.status_code == 200, memories.text
    items = memories.json()
    matched = [
        item
        for item in items
        if marker in str(item.get("question") or "")
    ]
    assert matched, "成功问答后应自动落库 PENDING 候选记忆"
    candidate = matched[0]
    serialized = json.dumps(candidate, ensure_ascii=False)
    assert raw_phone not in serialized
    assert "[PHONE_REDACTED]" in str(candidate["question"])
    memory_id = candidate["memory_id"]

    forbidden = client.get("/api/v1/modelops/memories", headers=_headers(client, "mgr_a"))
    assert forbidden.status_code == 403

    approved = client.post(
        f"/api/v1/modelops/memories/{memory_id}/approve", headers=admin
    )
    assert approved.status_code == 200, approved.text
    approved_data = approved.json()
    assert approved_data["status"] == "APPROVED"
    shot_id = approved_data["shot_id"]
    assert shot_id

    shots = client.get("/api/v1/meta/few-shots", headers=admin)
    assert shots.status_code == 200, shots.text
    shot = next((item for item in shots.json() if item.get("shot_id") == shot_id), None)
    assert shot is not None
    assert raw_phone not in json.dumps(shot, ensure_ascii=False, default=str)


def test_05_phase7b_dictionary_and_rls_zero_regression(client: httpx.Client) -> None:
    # Phase 7B：ClickHouse 字典物理值 BUY 落译 + 结果反向中文回译
    ck_dsl = {
        "status": "READY",
        "select": [
            {"pool_id": CK_POOL_SIDE, "agg": "NONE", "alias": "交易方向"},
            {
                "pool_id": CK_POOL_AMOUNT,
                "agg": "NONE",
                "alias": "成交金额",
            },
        ],
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": CK_POOL_SIDE,
                    "agg": "NONE",
                    "op": "EQ",
                    "value": ["BUY"],
                }
            ],
        },
        "limit": 5,
    }
    response = client.post(
        "/api/v1/query/rerun-dsl",
        headers=_headers(client, "admin"),
        json={"dsl": ck_dsl},
    )
    assert response.status_code == 200, response.text
    events = _parse_sse(response.text)
    result = next((payload for name, payload in events if name == "result"), None)
    assert result is not None, [name for name, _ in events]
    assert "'BUY'" in result["debug_sql"]
    assert result["rows"]
    assert {row.get("交易方向") for row in result["rows"]} == {"买入"}

    # RLS 零退化：mgr_a 仅返回其名下 4 只产品，admin 返回全部 6 只
    rls_dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "NONE", "alias": "持仓份额"},
        ],
        "limit": 20,
    }
    admin_resp = client.post(
        "/api/v1/query/rerun-dsl",
        headers=_headers(client, "admin"),
        json={"dsl": rls_dsl},
    )
    admin_events = _parse_sse(admin_resp.text)
    admin_result = next((p for n, p in admin_events if n == "result"), None)
    assert admin_result is not None and admin_result["row_count"] == 6

    mgr_resp = client.post(
        "/api/v1/query/rerun-dsl",
        headers=_headers(client, "mgr_a"),
        json={"dsl": rls_dsl},
    )
    mgr_events = _parse_sse(mgr_resp.text)
    mgr_result = next((p for n, p in mgr_events if n == "result"), None)
    assert mgr_result is not None and mgr_result["row_count"] == 4
    assert "manager_id IN ('MGR_A')" in mgr_result["debug_sql"]
