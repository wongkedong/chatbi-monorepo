"""Phase 2A Task 6：零代码扩域（合规限额专题）与全栈 12 项黑盒 E2E 验收。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_PATH = REPO_ROOT / "configs" / "domain_limit_bundle.json"

PRODUCT_NAMES = {
    "Y001": "Y产品(稳健权益)",
    "Y002": "蓝筹精选混合",
    "Y003": "稳健固收一号",
    "Y004": "均衡配置精选",
    "Y005": "增益纯债债券",
    "Y006": "成长优选权益",
}
HOLDING_SHARES_1218 = {
    "Y001": 122_250_000,
    "Y002": 78_380_000,
    "Y003": 202_880_000,
    "Y004": 60_810_000,
    "Y005": 148_650_000,
    "Y006": 45_990_000,
}
SUBSCRIBE_AMOUNT_1218 = {
    "Y001": 2_736_000,
    "Y002": 2_756_000,
    "Y003": 2_776_000,
    "Y004": 2_796_000,
    "Y005": 2_816_000,
    "Y006": 2_836_000,
}
LIMIT_RATES_1218 = {
    "权益产品持仓集中度限额": 64.0,
    "蓝筹精选单一产品风险限额": 90.0,
    "固收组合久期敞口限额": 110.0,
    "纯债产品信用债敞口限额": 55.0,
    "成长优选权益敞口限额": 88.0,
    "混合策略组合风险限额": 104.0,
}
DESK_A_LIMITS = {
    "权益产品持仓集中度限额",
    "蓝筹精选单一产品风险限额",
    "固收组合久期敞口限额",
}
DESK_B_LIMITS = {
    "纯债产品信用债敞口限额",
    "成长优选权益敞口限额",
    "混合策略组合风险限额",
}


_AUTH_TOKENS: dict[str, str] = {}


def _auth_headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    """通过 Mock-SSO 登录获取并缓存 JWT，返回 Authorization 请求头。"""
    if user_id not in _AUTH_TOKENS:
        response = client.post(
            "/api/v1/auth/sso/mock-login",
            json={"user_id": user_id},
        )
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


@pytest.fixture(scope="module")
def client() -> httpx.Client:
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        http_client.headers.update(_auth_headers(http_client, "admin"))
        yield http_client


def _delete_quiet(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path)
    except Exception:  # noqa: BLE001 - 清理阶段忽略网络异常
        pass


def _cleanup_provisioned_metadata(client: httpx.Client) -> None:
    """清理本模块通过配置 API 注入的专题元数据，保持 E2E 可重复执行。"""
    bundle = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
    for shot in [
        "shot_prod_flow_nm",
        "shot_prod_semi_additive_5d",
        "shot_prod_disambiguate_entity",
        "shot_prod_date_1219",
        *[item["shot_id"] for item in bundle.get("few_shots", [])],
    ]:
        _delete_quiet(client, f"/api/v1/meta/few-shots/{shot}")
    for config in bundle.get("entity_configs", []):
        _delete_quiet(client, f"/api/v1/meta/entities/{config['entity_index_key']}")
    for obj_id in ["obj_prod_flow", "obj_limit_rule", "obj_limit_usage"]:
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}")
    for pool_id in [
        "pool_flow_type",
        "pool_flow_amount",
        *[item["pool_id"] for item in bundle.get("pools", [])],
    ]:
        _delete_quiet(client, f"/api/v1/meta/pools/{pool_id}")
    for edge in client.get("/api/v1/meta/edges").json():
        if {edge.get("left_obj_id"), edge.get("right_obj_id")} in (
            {"obj_prod_flow", "obj_prod_valuation"},
            {"obj_limit_rule", "obj_limit_usage"},
        ):
            _delete_quiet(client, f"/api/v1/meta/edges/{edge['edge_id']}")
    _delete_quiet(client, f"/api/v1/meta/domains/{bundle['domain']['domain_id']}")


@pytest.fixture(scope="module", autouse=True)
def provisioned_metadata_cleanup(client: httpx.Client) -> Any:
    yield
    _cleanup_provisioned_metadata(client)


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


def _sse(
    client: httpx.Client,
    path: str,
    payload: dict[str, Any],
    user_id: str = "admin",
) -> list[tuple[str, Any]]:
    response = client.post(path, json=payload, headers=_auth_headers(client, user_id))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return parse_sse(response.text)


def _ask(
    client: httpx.Client,
    question: str,
    user_id: str = "admin",
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/ask",
        json={"question": question},
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _row_value(row: dict[str, Any], keyword: str) -> Any:
    for key, value in row.items():
        if keyword in str(key):
            return value
    raise AssertionError(f"结果行中未找到包含“{keyword}”的列：{row}")


def _rows_by_product_name(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(_row_value(row, "名称"))
        result[name] = row
    return result


# ---------------------------------------------------------------------------
# 外部配置 API：幂等 provision 产品申赎流水与合规限额专题
# ---------------------------------------------------------------------------


def _post_checked(client: httpx.Client, path: str, payload: dict[str, Any]) -> Any:
    response = client.post(path, json=payload)
    assert response.status_code == 200, f"POST {path} 失败：{response.status_code} {response.text}"
    return response.json()


def _ensure_few_shot(client: httpx.Client, shot: dict[str, Any]) -> None:
    shots = client.get("/api/v1/meta/few-shots").json()
    if any(item.get("shot_id") == shot["shot_id"] for item in shots):
        return
    _post_checked(client, "/api/v1/meta/few-shots", shot)


def ensure_product_flow_metadata(client: httpx.Client) -> None:
    """通过配置 API 幂等注册产品申赎流水对象（N:M 防膨胀场景）。"""
    objects = client.get("/api/v1/meta/objects").json()
    if not any(obj.get("obj_id") == "obj_prod_flow" for obj in objects):
        _post_checked(
            client,
            "/api/v1/meta/objects",
            {
                "obj_id": "obj_prod_flow",
                "obj_name": "产品申赎流水",
                "obj_desc": "产品每日申赎流水明细，粒度：产品×交易日×流水",
                "table_name": "dws_prod_flow_daily",
                "sql_template": "SELECT flow_id, prod_code, trade_date, flow_type, amount, manager_id FROM dws_prod_flow_daily",
                "grain": "PRODUCT_DATE_FLOW",
                "layer_weight": 4,
                "latest_biz_date": "2026-12-18",
                "rls_policy_key": "rls_fund_manager",
                "status": "ACTIVE",
                "domain_id": "dom_product",
            },
        )

    pools = client.get("/api/v1/meta/pools").json()
    flow_pools = [
        {
            "pool_id": "pool_flow_type",
            "pool_name": "申赎类型",
            "pool_desc": "资金流向类型：申购、赎回",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["类型", "流水类型", "申赎方向", "资金方向"],
            "enum_values": {"申购": "SUBSCRIBE", "赎回": "REDEEM"},
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
        },
        {
            "pool_id": "pool_flow_amount",
            "pool_name": "申赎流水金额",
            "pool_desc": "单笔申赎流水发生金额（元）",
            "data_type": "NUMBER",
            "unit": "元",
            "lock_level": "HARD",
            "is_time_axis": False,
            "synonyms": ["申购流水金额", "申购金额", "赎回金额", "流水金额", "申赎金额"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
        },
    ]
    existing_pool_ids = {pool.get("pool_id") for pool in pools}
    for pool in flow_pools:
        if pool["pool_id"] not in existing_pool_ids:
            _post_checked(client, "/api/v1/meta/pools", pool)

    mappings = client.get("/api/v1/meta/mappings").json()
    mapping_keys = {
        (item.get("pool_id"), item.get("obj_id"), item.get("field_name"))
        for item in mappings
    }
    flow_mappings = [
        ("pool_flow_type", "obj_prod_flow", "flow_type", True),
        ("pool_flow_amount", "obj_prod_flow", "amount", True),
        ("pool_prod_code", "obj_prod_flow", "prod_code", False),
        ("pool_trade_date", "obj_prod_flow", "trade_date", False),
    ]
    for pool_id, obj_id, field_name, is_primary in flow_mappings:
        if (pool_id, obj_id, field_name) not in mapping_keys:
            _post_checked(
                client,
                "/api/v1/meta/mappings",
                {
                    "pool_id": pool_id,
                    "obj_id": obj_id,
                    "field_name": field_name,
                    "is_primary": is_primary,
                },
            )

    edges = client.get("/api/v1/meta/edges").json()
    if not any(
        edge.get("left_obj_id") == "obj_prod_valuation"
        and edge.get("right_obj_id") == "obj_prod_flow"
        for edge in edges
    ):
        _post_checked(
            client,
            "/api/v1/meta/edges",
            {
                "left_obj_id": "obj_prod_valuation",
                "right_obj_id": "obj_prod_flow",
                "cardinality": "N:M",
                "description": "估值持仓与申赎流水按产品+交易日关联（N:M 防膨胀）",
                "join_keys": [
                    {"left_field": "prod_code", "right_field": "prod_code"},
                    {"left_field": "trade_date", "right_field": "trade_date"},
                ],
            },
        )

    _ensure_few_shot(
        client,
        {
            "shot_id": "shot_prod_flow_nm",
            "domain_id": "dom_product",
            "question": "查目前各产品的产品名称、持仓份额和申购流水金额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
                    {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
                    {"pool_id": "pool_flow_amount", "agg": "SUM", "alias": "申购流水金额"},
                ],
                "time_range": {
                    "time_pool_id": "pool_trade_date",
                    "type": "LATEST",
                    "relative_unit": None,
                    "relative_value": None,
                    "start_date": None,
                    "end_date": None,
                },
                "filters": {
                    "logic": "AND",
                    "conditions": [
                        {
                            "pool_id": "pool_flow_type",
                            "agg": "NONE",
                            "op": "EQ",
                            "value": ["申购"],
                        }
                    ],
                },
                "order_by": [
                    {"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}
                ],
                "limit": 100,
            },
            "note": "跨估值与申赎流水，先聚合防 N:M 膨胀",
            "status": "ACTIVE",
        },
    )


def ensure_product_semi_additive_few_shot(client: httpx.Client) -> None:
    _ensure_few_shot(
        client,
        {
            "shot_id": "shot_prod_semi_additive_5d",
            "domain_id": "dom_product",
            "question": "查近5个交易日权益类产品总持仓份额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "总持仓份额"}
                ],
                "time_range": {
                    "time_pool_id": "pool_trade_date",
                    "type": "RELATIVE",
                    "relative_unit": "TRADING_DAY",
                    "relative_value": 5,
                    "start_date": None,
                    "end_date": None,
                },
                "filters": {
                    "logic": "AND",
                    "conditions": [
                        {
                            "pool_id": "pool_prod_type",
                            "agg": "NONE",
                            "op": "EQ",
                            "value": ["权益类"],
                        }
                    ],
                },
                "order_by": [],
                "limit": 100,
            },
            "note": "半可加指标跨多日取期末时点",
            "status": "ACTIVE",
        },
    )


def ensure_product_disambiguate_few_shot(client: httpx.Client) -> None:
    _ensure_few_shot(
        client,
        {
            "shot_id": "shot_prod_disambiguate_entity",
            "domain_id": "dom_product",
            "question": "查一下稳健的持仓份额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"}
                ],
                "time_range": {
                    "time_pool_id": "pool_trade_date",
                    "type": "LATEST",
                    "relative_unit": None,
                    "relative_value": None,
                    "start_date": None,
                    "end_date": None,
                },
                "filters": {
                    "logic": "AND",
                    "conditions": [
                        {
                            "pool_id": "pool_prod_name",
                            "agg": "NONE",
                            "op": "EQ",
                            "value": ["稳健"],
                        }
                    ],
                },
                "order_by": [],
                "limit": 100,
            },
            "note": "模糊实体名填写绑定实体索引键字段池的原始名称，由确定性对齐服务消歧",
            "status": "ACTIVE",
        },
    )


def ensure_product_date_few_shot(client: httpx.Client) -> None:
    _ensure_few_shot(
        client,
        {
            "shot_id": "shot_prod_date_1219",
            "domain_id": "dom_product",
            "question": "查一下2026-12-19各产品的产品名称和持仓份额",
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
                    {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
                ],
                "time_range": {
                    "time_pool_id": "pool_trade_date",
                    "type": "ABSOLUTE",
                    "relative_unit": None,
                    "relative_value": None,
                    "start_date": "2026-12-19",
                    "end_date": "2026-12-19",
                },
                "filters": {"logic": "AND", "conditions": []},
                "order_by": [
                    {"pool_id": "pool_prod_name", "agg": "NONE", "direction": "ASC"}
                ],
                "limit": 100,
            },
            "note": "非交易日 0 结果自诊断样例",
            "status": "ACTIVE",
        },
    )


def ensure_limit_bundle(client: httpx.Client) -> dict[str, Any]:
    """通过网关配置 API 幂等灌入 configs/domain_limit_bundle.json（不重启容器）。"""
    bundle = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))

    domain = bundle["domain"]
    domains = client.get("/api/v1/meta/domains").json()
    if not any(item.get("domain_id") == domain["domain_id"] for item in domains):
        _post_checked(client, "/api/v1/meta/domains", domain)

    objects = client.get("/api/v1/meta/objects").json()
    existing_objs = {item.get("obj_id") for item in objects}
    for obj in bundle["objects"]:
        if obj["obj_id"] not in existing_objs:
            _post_checked(client, "/api/v1/meta/objects", obj)

    pools = client.get("/api/v1/meta/pools").json()
    existing_pools = {item.get("pool_id") for item in pools}
    for pool in bundle["pools"]:
        if pool["pool_id"] not in existing_pools:
            _post_checked(client, "/api/v1/meta/pools", pool)

    mappings = client.get("/api/v1/meta/mappings").json()
    existing_mappings = {
        (item.get("pool_id"), item.get("obj_id"), item.get("field_name"))
        for item in mappings
    }
    for mapping in bundle["mappings"]:
        key = (mapping["pool_id"], mapping["obj_id"], mapping["field_name"])
        if key not in existing_mappings:
            _post_checked(client, "/api/v1/meta/mappings", mapping)

    edges = client.get("/api/v1/meta/edges").json()
    existing_edges = {
        (edge.get("left_obj_id"), edge.get("right_obj_id")) for edge in edges
    }
    for edge in bundle["edges"]:
        if (edge["left_obj_id"], edge["right_obj_id"]) not in existing_edges:
            _post_checked(client, "/api/v1/meta/edges", edge)

    configs = client.get("/api/v1/meta/entities").json()
    existing_keys = {item.get("entity_index_key") for item in configs}
    for config in bundle["entity_configs"]:
        if config["entity_index_key"] not in existing_keys:
            _post_checked(client, "/api/v1/meta/entities", config)

    for shot in bundle["few_shots"]:
        _ensure_few_shot(client, shot)

    return bundle


# ---------------------------------------------------------------------------
# 场景 1～4：Phase 1.5 核心回归
# ---------------------------------------------------------------------------


def test_01_single_table_zero_join_downgrade(client: httpx.Client) -> None:
    data = _ask(client, "查一下目前各产品的产品代码和持仓份额")
    assert data["status"] == "SUCCESS", data.get("error")
    assert data["row_count"] == 6
    assert "JOIN" not in (data["compiled_sql"] or "").upper()
    assert data["caliber_card"]["is_downgraded"] is True
    assert data["caliber_card"]["effective_date"] == "2026-12-18"
    by_code = {_row_value(row, "代码"): _row_value(row, "份额") for row in data["rows"]}
    assert by_code["Y001"] == 122_250_000


def test_02_common_watermark_alignment(client: httpx.Client) -> None:
    data = _ask(client, "查目前所有产品的名称、持仓份额和近一月收益率")
    assert data["status"] == "SUCCESS", data.get("error")
    assert data["caliber_card"]["effective_date"] == "2026-12-17"
    assert data["row_count"] == 6
    assert (data["compiled_sql"] or "").count("\"trade_date\" = '2026-12-17'") == 2
    by_name = _rows_by_product_name(data["rows"])
    assert _row_value(by_name["Y产品(稳健权益)"], "持仓份额") == 122_000_000
    assert _row_value(by_name["Y产品(稳健权益)"], "近1月收益率") == pytest.approx(1.20)


def test_03_product_rls_isolation(client: httpx.Client) -> None:
    question = "查一下目前各产品的产品代码和持仓份额"
    data_a = _ask(client, question, "mgr_a")
    data_b = _ask(client, question, "mgr_b")
    assert data_a["status"] == "SUCCESS" and data_b["status"] == "SUCCESS"
    assert data_a["row_count"] == 4 and data_b["row_count"] == 2
    codes_a = {_row_value(row, "代码") for row in data_a["rows"]}
    codes_b = {_row_value(row, "代码") for row in data_b["rows"]}
    assert codes_a == {"Y001", "Y002", "Y003", "Y004"}
    assert codes_b == {"Y005", "Y006"}
    assert codes_a.isdisjoint(codes_b)
    assert "manager_id IN ('MGR_A')" in (data_a["compiled_sql"] or "")
    assert "manager_id IN ('MGR_B')" in (data_b["compiled_sql"] or "")


def test_04_sse_stream_contract(client: httpx.Client) -> None:
    events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": "查一下目前各产品的产品代码和持仓份额"},
    )
    names = [name for name, _ in events]
    assert names[0] == "stage"
    assert "result" in names
    assert "done" in names and names[-1] == "done"
    assert "error" not in names and "clarify" not in names
    result_index = names.index("result")
    summary_indices = [idx for idx, name in enumerate(names) if name == "summary_delta"]
    assert len(summary_indices) >= 2
    assert all(result_index < idx < len(names) - 1 for idx in summary_indices)
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["row_count"] == 6
    assert result_payload["dsl_json"]["status"] == "READY"
    assert "JOIN" not in (result_payload["debug_sql"] or "").upper()


# ---------------------------------------------------------------------------
# 场景 5：精确实体值对齐
# ---------------------------------------------------------------------------


def test_05_exact_entity_grounding_y_product(client: httpx.Client) -> None:
    data = _ask(client, "查一下Y产品目前的持仓份额")
    assert data["status"] == "SUCCESS", data.get("error")
    assert data["row_count"] == 1
    assert _row_value(data["rows"][0], "持仓份额") == 122_250_000
    sql = data["compiled_sql"] or ""
    assert "\"prod_code\" = 'Y001'" in sql
    notes = data["caliber_card"]["grounding_notes"]
    assert notes and any("Y产品" in note and "Y001" in note for note in notes)
    dsl_conds = data["dsl"]["filters"]["conditions"]
    assert any(
        cond["pool_id"] == "pool_prod_code" and cond["value"] == ["Y001"]
        for cond in dsl_conds
    )


# ---------------------------------------------------------------------------
# 场景 6：多候选消歧 + 免 LLM 重查
# ---------------------------------------------------------------------------


def test_06_ambiguous_entity_disambiguate_and_rerun(client: httpx.Client) -> None:
    ensure_product_disambiguate_few_shot(client)
    events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": "查一下稳健的持仓份额"},
    )
    names = [name for name, _ in events]
    assert "disambiguate" in names
    assert "result" not in names
    assert names[-1] == "done"
    disambiguate = next(data for name, data in events if name == "disambiguate")
    assert disambiguate["message"]
    ambiguous = disambiguate["ambiguous_filters"]
    assert len(ambiguous) == 1
    item = ambiguous[0]
    assert item["raw_value"] == "稳健"
    candidate_codes = {cand["code"] for cand in item["candidates"]}
    assert {"Y001", "Y003"} <= candidate_codes
    assert disambiguate["pending_dsl"]["filters"]["conditions"]

    patched = json.loads(json.dumps(disambiguate["pending_dsl"], ensure_ascii=False))
    patched["filters"]["conditions"][item["filter_index"]]["pool_id"] = item[
        "target_code_pool_id"
    ]
    patched["filters"]["conditions"][item["filter_index"]]["op"] = "EQ"
    patched["filters"]["conditions"][item["filter_index"]]["value"] = ["Y001"]
    rerun_events = _sse(
        client,
        "/api/v1/query/rerun-dsl",
        {
            "dsl": patched,
            "source_trace_id": disambiguate["trace_id"],
            "reason": "DISAMBIGUATE",
        },
    )
    rerun_names = [name for name, _ in rerun_events]
    assert "result" in rerun_names and "summary_delta" in rerun_names
    assert rerun_names[-1] == "done" and "error" not in rerun_names
    rerun_result = next(data for name, data in rerun_events if name == "result")
    assert rerun_result["row_count"] == 1
    assert _row_value(rerun_result["rows"][0], "持仓份额") == 122_250_000


# ---------------------------------------------------------------------------
# 场景 7：N:M 先聚合防膨胀
# ---------------------------------------------------------------------------


def test_07_nm_pre_aggregation_no_fanout(client: httpx.Client) -> None:
    ensure_product_flow_metadata(client)
    data = _ask(client, "查目前各产品的产品名称、持仓份额和申购流水金额")
    assert data["status"] == "SUCCESS", data.get("error")
    card = data["caliber_card"]
    assert card["fanout_protected"] is True
    sql = data["compiled_sql"] or ""
    assert "agg_cte_obj_prod_flow" in sql
    assert "agg_cte_obj_prod_valuation" in sql
    assert data["row_count"] == 6
    by_name = _rows_by_product_name(data["rows"])
    for code, name in PRODUCT_NAMES.items():
        row = by_name[name]
        assert _row_value(row, "持仓份额") == HOLDING_SHARES_1218[code], (
            f"{name} 持仓份额被流水膨胀：{row}"
        )
        assert _row_value(row, "申购") == SUBSCRIBE_AMOUNT_1218[code]


# ---------------------------------------------------------------------------
# 场景 8：半可加跨期期末时点保护
# ---------------------------------------------------------------------------


def test_08_semi_additive_period_end_protection(client: httpx.Client) -> None:
    ensure_product_semi_additive_few_shot(client)
    data = _ask(client, "查近5个交易日权益类产品总持仓份额")
    assert data["status"] == "SUCCESS", data.get("error")
    assert data["row_count"] == 1
    assert _row_value(data["rows"][0], "持仓份额") == 168_240_000
    sql = data["compiled_sql"] or ""
    assert "\"trade_date\" BETWEEN '2026-12-14' AND '2026-12-18'" in sql
    assert "\"trade_date\" = '2026-12-18'" in sql
    notes = data["caliber_card"]["semi_additive_notes"]
    assert notes and any("2026-12-18" in note for note in notes)
    assert "SUM(" in sql.upper()


# ---------------------------------------------------------------------------
# 场景 9：0 结果自诊断与一键修复
# ---------------------------------------------------------------------------


def test_09_zero_result_diagnosis_and_patched_rerun(client: httpx.Client) -> None:
    ensure_product_date_few_shot(client)
    events = _sse(
        client,
        "/api/v1/query/ask/stream",
        {"question": "查一下2026-12-19各产品的产品名称和持仓份额"},
    )
    names = [name for name, _ in events]
    assert "result" in names and "error" not in names
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["row_count"] == 0
    diagnosis = result_payload["zero_result_diagnosis"]
    reasons = diagnosis["reasons"]
    assert any(
        reason.get("type") == "NON_TRADING_DAY" and "2026-12-19" in json.dumps(reason, ensure_ascii=False)
        for reason in reasons
    )
    actions = [
        action
        for action in diagnosis["suggested_actions"]
        if action.get("patched_dsl")
    ]
    assert actions
    patched_dsl = actions[0]["patched_dsl"]
    assert patched_dsl["time_range"]["start_date"] == "2026-12-18"
    assert patched_dsl["time_range"]["end_date"] == "2026-12-18"

    rerun_events = _sse(
        client,
        "/api/v1/query/rerun-dsl",
        {
            "dsl": patched_dsl,
            "source_trace_id": result_payload["trace_id"],
            "reason": "ZERO_RESULT_FIX",
        },
    )
    rerun_result = next(data for name, data in rerun_events if name == "result")
    assert rerun_result["row_count"] == 6
    by_name = _rows_by_product_name(rerun_result["rows"])
    assert _row_value(by_name["Y产品(稳健权益)"], "持仓份额") == 122_250_000


# ---------------------------------------------------------------------------
# 场景 10：零代码动态接入合规限额专题
# ---------------------------------------------------------------------------


def test_10_zero_code_limit_domain_bundle(client: httpx.Client) -> None:
    ensure_limit_bundle(client)
    question = "查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率"
    data = _ask(client, question)
    assert data["status"] == "SUCCESS", data.get("error")
    card = data["caliber_card"]
    assert "合规限额监控" in str(card.get("domain_name") or "")
    sql = data["compiled_sql"] or ""
    assert "ROUND(" in sql and "NULLIF(SUM(" in sql
    # 2026-12-18 使用率 >=80% 的记录：2 条预警 + 2 条超限
    assert data["row_count"] == 4
    by_name: dict[str, dict[str, Any]] = {}
    for row in data["rows"]:
        name = str(_row_value(row, "限额名称"))
        by_name[name] = row
    expected = {
        "固收组合久期敞口限额": 110.0,
        "混合策略组合风险限额": 104.0,
        "蓝筹精选单一产品风险限额": 90.0,
        "成长优选权益敞口限额": 88.0,
    }
    assert set(by_name) == set(expected)
    for name, rate in expected.items():
        row = by_name[name]
        assert _row_value(row, "使用率") == pytest.approx(rate)
        cap = _row_value(row, "上限")
        exposure = _row_value(row, "敞口")
        assert float(cap) > 0 and float(exposure) > 0
        assert float(exposure) / float(cap) * 100 == pytest.approx(rate, abs=0.02)
    # 预警（>=80%）与超限（>=100%）均存在
    rates = [_row_value(row, "使用率") for row in data["rows"]]
    assert any(80 <= float(r) < 100 for r in rates)
    assert any(float(r) >= 100 for r in rates)


# ---------------------------------------------------------------------------
# 场景 11：跨实体多维 RLS 隔离
# ---------------------------------------------------------------------------


def test_11_cross_entity_desk_rls_isolation(client: httpx.Client) -> None:
    ensure_limit_bundle(client)
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_limit_name", "agg": "NONE", "alias": "限额名称"},
            {"pool_id": "pool_limit_usage_rate", "agg": "NONE", "alias": "限额使用率"},
        ],
        "time_range": {"time_pool_id": "pool_limit_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [
            {"pool_id": "pool_limit_usage_rate", "agg": "NONE", "direction": "DESC"}
        ],
        "limit": 100,
    }
    results: dict[str, dict[str, Any]] = {}
    for user_id in ("admin", "mgr_a", "mgr_b"):
        events = _sse(
            client,
            "/api/v1/query/rerun-dsl",
            {"dsl": dsl, "reason": "CAPSULE_EDIT"},
            user_id=user_id,
        )
        result_payload = next(data for name, data in events if name == "result")
        assert result_payload["row_count"] > 0
        results[user_id] = result_payload

    admin_rows = results["admin"]["rows"]
    a_rows = results["mgr_a"]["rows"]
    b_rows = results["mgr_b"]["rows"]
    assert len(admin_rows) == 6
    names_admin = {str(_row_value(row, "限额名称")) for row in admin_rows}
    names_a = {str(_row_value(row, "限额名称")) for row in a_rows}
    names_b = {str(_row_value(row, "限额名称")) for row in b_rows}
    assert names_a == DESK_A_LIMITS
    assert names_b == DESK_B_LIMITS
    assert names_a.isdisjoint(names_b)
    assert names_a | names_b == names_admin
    assert "desk_id IN ('DESK_A')" in results["mgr_a"]["debug_sql"]
    assert "desk_id IN ('DESK_B')" in results["mgr_b"]["debug_sql"]
    assert "desk_id IN (" not in results["admin"]["debug_sql"]
    assert results["mgr_a"]["caliber_card"]["rls_scope"] == "desk_id IN ('DESK_A')"
    assert results["mgr_b"]["caliber_card"]["rls_scope"] == "desk_id IN ('DESK_B')"
    for row in a_rows:
        rate = float(_row_value(row, "限额使用率"))
        name = str(_row_value(row, "限额名称"))
        assert rate == pytest.approx(LIMIT_RATES_1218[name])
    for row in b_rows:
        rate = float(_row_value(row, "限额使用率"))
        name = str(_row_value(row, "限额名称"))
        assert rate == pytest.approx(LIMIT_RATES_1218[name])

    # 经自然语言问数（主入口）同样按交易台隔离
    question = "查目前限额使用率大于等于80%的限额名称和限额使用率"
    ask_a = _ask(client, question, "mgr_a")
    ask_b = _ask(client, question, "mgr_b")
    assert ask_a["status"] == "SUCCESS" and ask_b["status"] == "SUCCESS"
    assert 0 < ask_a["row_count"] <= 3
    assert 0 < ask_b["row_count"] <= 3
    names_ask_a = {str(_row_value(row, "限额名称")) for row in ask_a["rows"]}
    names_ask_b = {str(_row_value(row, "限额名称")) for row in ask_b["rows"]}
    assert names_ask_a <= DESK_A_LIMITS
    assert names_ask_b <= DESK_B_LIMITS
    assert names_ask_a.isdisjoint(names_ask_b)
    assert "desk_id IN ('DESK_A')" in (ask_a["compiled_sql"] or "")
    assert "desk_id IN ('DESK_B')" in (ask_b["compiled_sql"] or "")


# ---------------------------------------------------------------------------
# 场景 12：网络隔离复核（ES 可达但 PostgreSQL 不可达）
# ---------------------------------------------------------------------------


def _compose_exec(service: str, command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "exec", "-T", service, *command],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def test_12_ai_service_reaches_es_but_not_postgres() -> None:
    es_result = _compose_exec(
        "cokeai",
        [
            "python",
            "-c",
            "import urllib.request; r=urllib.request.urlopen('http://elasticsearch:9200', timeout=5); print(r.status)",
        ],
    )
    assert es_result.returncode == 0, es_result.stderr
    assert "200" in es_result.stdout

    resolve_result = _compose_exec(
        "cokeai",
        ["python", "-c", "import socket; socket.getaddrinfo('postgres', 5432)"],
    )
    assert resolve_result.returncode != 0, "cokeai 不应能解析 postgres 主机名"

    connect_result = _compose_exec(
        "cokeai",
        [
            "python",
            "-c",
            "import socket; s=socket.create_connection(('postgres', 5432), timeout=2); s.close()",
        ],
    )
    assert connect_result.returncode != 0, "cokeai 不应能连接 postgres:5432"

    env_result = _compose_exec("cokeai", ["printenv"])
    assert env_result.returncode == 0, env_result.stderr
    env_keys = {
        line.split("=", 1)[0].strip().upper()
        for line in env_result.stdout.splitlines()
        if "=" in line
    }
    assert not any(
        key.startswith(("POSTGRES_", "META_DB_", "WH_", "PG"))
        for key in env_keys
    ), f"cokeai 容器泄漏数据库环境变量：{sorted(env_keys)}"
