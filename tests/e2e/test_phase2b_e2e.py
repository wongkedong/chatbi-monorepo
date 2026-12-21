"""Phase 2B Task 6：Prometheus 可观测性、MySQL 信用风险零代码接入与全栈 12 项 E2E。

针对统一网关 ``http://localhost:8080`` 与 Prometheus ``http://localhost:9090`` 执行黑盒验收：
1. 无 Token 访问返回 401；
2. mgr_a 写元数据返回 403，admin Mock-SSO 登录成功；
3. 连续 4 轮多轮追问条件零丢失；
4. rollback/2 后分叉追问不继承回溯前条件；
5. Reset 清空上下文后开启 NEW_QUERY；
6. /rerun-dsl 微调条件写回会话，下一轮自然语言追问正确继承；
7. Redis 热点缓存命中且跨用户不串缓存；
8. 通过网关 API 零代码灌入 MySQL 信用风险配置包并立即问数；
9. 跨 PostgreSQL 与 MySQL 联合提问被精准拦截；
10. mgr_a / mgr_b 查询 MySQL 发行人严格按部门 RLS 隔离；
11. 脱敏前置：mgr_a 表格与 NLG 均无明文，compliance_01 返回明文；
12. /metrics 包含 chatbi_* 指标，且 cokeai 无法解析或连接数据库/Redis 主机。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
RISK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_mysql_risk_bundle.json"

PRODUCT_QUESTION = "查一下目前各产品的产品名称、产品类型和持仓份额"
CREDIT_QUESTION = "查信用风险发行人的发行人名称、外部评级和信用敞口"
CREDIT_PII_QUESTION = (
    "查信用风险发行人的发行人名称、联系人姓名、联系人手机号和法定代表人身份证号"
)
CREDIT_TOP3_QUESTION = "查信用风险敞口前3的发行人名称、外部评级、联系人手机号和信用敞口"

CREDIT_ISSUERS = {
    "华信实业集团有限公司",
    "鼎盛能源股份有限公司",
    "蓝海科技集团有限公司",
    "中融建设集团有限公司",
}
MARKET_ISSUERS = {
    "东方物流控股有限公司",
    "星辰医药集团有限公司",
    "金桥资本投资有限公司",
    "远航港口运营有限公司",
}
EXPECTED_TOP3 = [
    "华信实业集团有限公司",
    "鼎盛能源股份有限公司",
    "蓝海科技集团有限公司",
]
EXPECTED_CREDIT_PII = {
    "华信实业集团有限公司": (
        "张三",
        "13800138001",
        "110101198001010011",
    ),
    "鼎盛能源股份有限公司": (
        "李四",
        "13900139002",
        "310101198502020022",
    ),
    "蓝海科技集团有限公司": (
        "王五",
        "13700137003",
        "440101199003030033",
    ),
    "中融建设集团有限公司": (
        "赵六",
        "13600136004",
        "320101198807070044",
    ),
    "东方物流控股有限公司": (
        "孙七",
        "13500135005",
        "330101199105050055",
    ),
    "星辰医药集团有限公司": (
        "周八",
        "13400134006",
        "510101198309090066",
    ),
    "金桥资本投资有限公司": (
        "吴九",
        "13300133007",
        "420101199212120077",
    ),
    "远航港口运营有限公司": (
        "郑十",
        "13200132008",
        "370101198704040088",
    ),
}

_AUTH_TOKENS: dict[str, str] = {}
_BUNDLE_PROVISIONED = False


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


def _cleanup_risk_bundle(client: httpx.Client) -> None:
    """清理通过配置 API 注入的 MySQL 信用风险专题元数据，保证 E2E 可重复执行。"""
    bundle = json.loads(RISK_BUNDLE_PATH.read_text(encoding="utf-8"))
    for shot in bundle.get("few_shots", []):
        _delete_quiet(client, f"/api/v1/meta/few-shots/{shot['shot_id']}")

    obj_ids = {item["obj_id"] for item in bundle.get("objects", [])}
    try:
        edges = client.get("/api/v1/meta/edges").json()
    except Exception:  # noqa: BLE001
        edges = []
    for edge in edges:
        if {edge.get("left_obj_id"), edge.get("right_obj_id")} & obj_ids:
            _delete_quiet(client, f"/api/v1/meta/edges/{edge['edge_id']}")

    for obj_id in obj_ids:
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}")
    for pool in bundle.get("pools", []):
        _delete_quiet(client, f"/api/v1/meta/pools/{pool['pool_id']}")
    _delete_quiet(client, f"/api/v1/meta/domains/{bundle['domain']['domain_id']}")
    for rule in bundle.get("rls_rules", []):
        _delete_quiet(client, f"/api/v1/meta/rls-rules/{rule['policy_key']}")
    _delete_quiet(client, f"/api/v1/meta/datasources/{bundle['datasource']['ds_id']}")


@pytest.fixture(scope="module", autouse=True)
def provisioned_risk_bundle_cleanup(client: httpx.Client) -> Any:
    global _BUNDLE_PROVISIONED
    yield
    _cleanup_risk_bundle(client)
    _BUNDLE_PROVISIONED = False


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
        payload: Any = (
            "[DONE]"
            if raw_data == "[DONE]"
            else (json.loads(raw_data) if raw_data else None)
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
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question}
    if session_id:
        payload["session_id"] = session_id
    response = client.post(
        "/api/v1/query/ask",
        json=payload,
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _stream_ask(
    client: httpx.Client,
    question: str,
    user_id: str = "admin",
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question}
    if session_id:
        payload["session_id"] = session_id
    events = _sse(client, "/api/v1/query/ask/stream", payload, user_id=user_id)
    names = [name for name, _ in events]
    assert "result" in names, events
    assert "error" not in names, events
    return next(data for name, data in events if name == "result")


def _create_session(client: httpx.Client, user_id: str = "admin") -> str:
    response = client.post(
        "/api/v1/sessions",
        json={"title": "Phase 2B E2E"},
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


def _select_ids(dsl: dict[str, Any]) -> set[str]:
    return {str(item["pool_id"]) for item in dsl.get("select") or []}


def _condition(dsl: dict[str, Any], pool_id: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in (dsl.get("filters") or {}).get("conditions") or []
            if item.get("pool_id") == pool_id
        ),
        None,
    )


def _rows_by_issuer_name(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("发行人名称")): row for row in rows}


def _run_four_turns(client: httpx.Client) -> tuple[str, list[dict[str, Any]]]:
    session_id = _create_session(client)
    questions = [
        PRODUCT_QUESTION,
        "剔除固收",
        "只看前2",
        "追加近一月收益率",
    ]
    results = [
        _stream_ask(client, question, session_id=session_id)
        for question in questions
    ]
    return session_id, results


def _provision_risk_bundle(client: httpx.Client) -> dict[str, Any]:
    """通过网关配置 API 幂等灌入 configs/datasource_mysql_risk_bundle.json。"""
    global _BUNDLE_PROVISIONED
    bundle = json.loads(RISK_BUNDLE_PATH.read_text(encoding="utf-8"))
    if _BUNDLE_PROVISIONED:
        return bundle

    def post_checked(path: str, payload: dict[str, Any]) -> Any:
        response = client.post(path, json=payload, headers=_auth_headers(client, "admin"))
        assert response.status_code == 200, (
            f"POST {path} 失败：{response.status_code} {response.text}"
        )
        return response.json()

    # 1) 数据源
    datasource = bundle["datasource"]
    datasources = client.get("/api/v1/meta/datasources").json()
    if not any(item.get("ds_id") == datasource["ds_id"] for item in datasources):
        post_checked("/api/v1/meta/datasources", datasource)

    # 2) 通用 RLS 规则
    rls_rules = client.get("/api/v1/meta/rls-rules").json()
    existing_rules = {item.get("policy_key") for item in rls_rules}
    for rule in bundle.get("rls_rules", []):
        if rule["policy_key"] not in existing_rules:
            post_checked("/api/v1/meta/rls-rules", rule)

    # 3) 业务域
    domain = bundle["domain"]
    domains = client.get("/api/v1/meta/domains").json()
    if not any(item.get("domain_id") == domain["domain_id"] for item in domains):
        post_checked("/api/v1/meta/domains", domain)

    # 4) 数据对象
    objects = client.get("/api/v1/meta/objects").json()
    existing_objs = {item.get("obj_id") for item in objects}
    for obj in bundle["objects"]:
        if obj["obj_id"] not in existing_objs:
            post_checked("/api/v1/meta/objects", obj)

    # 5) 字段池
    pools = client.get("/api/v1/meta/pools").json()
    existing_pools = {item.get("pool_id") for item in pools}
    for pool in bundle["pools"]:
        if pool["pool_id"] not in existing_pools:
            post_checked("/api/v1/meta/pools", pool)

    # 6) 映射
    mappings = client.get("/api/v1/meta/mappings").json()
    existing_mappings = {
        (item.get("pool_id"), item.get("obj_id"), item.get("field_name"))
        for item in mappings
    }
    for mapping in bundle["mappings"]:
        key = (mapping["pool_id"], mapping["obj_id"], mapping["field_name"])
        if key not in existing_mappings:
            post_checked("/api/v1/meta/mappings", mapping)

    # 7) 关联拓扑边
    edges = client.get("/api/v1/meta/edges").json()
    existing_edges = {
        (item.get("left_obj_id"), item.get("right_obj_id")) for item in edges
    }
    for edge in bundle["edges"]:
        if (edge["left_obj_id"], edge["right_obj_id"]) not in existing_edges:
            post_checked("/api/v1/meta/edges", edge)

    # 8) Few-Shot
    shots = client.get("/api/v1/meta/few-shots").json()
    existing_shots = {item.get("shot_id") for item in shots}
    for shot in bundle.get("few_shots", []):
        if shot["shot_id"] not in existing_shots:
            post_checked("/api/v1/meta/few-shots", shot)

    # 9) 触发一次全量快照 + ES 实体索引同步，确保 cokeai 立即感知（无需重启容器）
    sync_resp = client.post(
        "/api/v1/meta/sync-ai", headers=_auth_headers(client, "admin")
    )
    assert sync_resp.status_code == 200, sync_resp.text
    assert sync_resp.json().get("success") is True, sync_resp.text
    _BUNDLE_PROVISIONED = True
    return bundle


# ---------------------------------------------------------------------------
# 场景 1～2：鉴权与 RBAC
# ---------------------------------------------------------------------------


def test_01_no_token_returns_401() -> None:
    """场景 1：无 Token 访问受保护接口返回 401。"""
    timeout = httpx.Timeout(30.0, connect=5.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as anon:
        pools_resp = anon.get("/api/v1/meta/pools")
        assert pools_resp.status_code == 401, pools_resp.text
        ask_resp = anon.post(
            "/api/v1/query/ask",
            json={"question": "查一下目前各产品的产品代码和持仓份额"},
        )
        assert ask_resp.status_code == 401, ask_resp.text
        invalid_resp = anon.get(
            "/api/v1/meta/pools",
            headers={"Authorization": "Bearer not-a-valid-jwt"},
        )
        assert invalid_resp.status_code == 401, invalid_resp.text


def test_02_mgr_write_forbidden_and_admin_login_success(client: httpx.Client) -> None:
    """场景 2：mgr_a 写元数据 403；admin Mock-SSO 登录成功并签发可用 JWT。"""
    mgr_headers = _auth_headers(client, "mgr_a")
    forbidden = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_mgr_forbidden_e2e",
            "pool_name": "越权字段池",
            "domain_id": "dom_product",
        },
        headers=mgr_headers,
    )
    assert forbidden.status_code == 403, forbidden.text
    forbidden_obj = client.put(
        "/api/v1/meta/objects/obj_prod_master",
        json={"obj_desc": "越权修改"},
        headers=mgr_headers,
    )
    assert forbidden_obj.status_code == 403, forbidden_obj.text

    timeout = httpx.Timeout(30.0, connect=5.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as anon:
        login = anon.post(
            "/api/v1/auth/sso/mock-login",
            json={"user_id": "admin"},
        )
        assert login.status_code == 200, login.text
        body = login.json()
        assert body["access_token"]
        assert body["token_type"] == "bearer"
        assert body["user"]["user_id"] == "admin"
        assert "ADMIN" in body["user"]["roles"]
        me = anon.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {body['access_token']}"},
        )
        assert me.status_code == 200, me.text
        assert me.json()["user_id"] == "admin"
        assert "ADMIN" in me.json()["roles"]


# ---------------------------------------------------------------------------
# 场景 3～5：多轮状态机、回溯分叉与重置
# ---------------------------------------------------------------------------


def test_03_four_turn_followups_preserve_conditions(client: httpx.Client) -> None:
    """场景 3：连续 4 轮多轮追问条件零丢失。"""
    _, results = _run_four_turns(client)
    first, second, third, fourth = results

    assert first["turn_index"] == 1
    assert first["intent_type"] == "NEW_QUERY"
    assert first["row_count"] == 6
    assert _select_ids(first["dsl_json"]) == {
        "pool_prod_name",
        "pool_prod_type",
        "pool_holding_share",
    }

    assert second["turn_index"] == 2
    assert second["intent_type"] == "MODIFY_PREVIOUS"
    second_cond = _condition(second["dsl_json"], "pool_prod_type")
    assert second_cond is not None
    assert second_cond["op"] == "NOT_IN"
    assert second_cond["value"] == ["固收类"]
    assert _select_ids(second["dsl_json"]) == _select_ids(first["dsl_json"])
    assert second.get("change_notes")

    assert third["turn_index"] == 3
    assert third["intent_type"] == "MODIFY_PREVIOUS"
    assert third["dsl_json"]["limit"] == 2
    assert _condition(third["dsl_json"], "pool_prod_type")["op"] == "NOT_IN"
    assert third["dsl_json"].get("order_by")
    assert third["dsl_json"]["order_by"][0]["pool_id"] == "pool_holding_share"

    assert fourth["turn_index"] == 4
    assert fourth["intent_type"] == "MODIFY_PREVIOUS"
    assert "pool_return_1m" in _select_ids(fourth["dsl_json"])
    assert fourth["dsl_json"]["limit"] == 2
    retained = _condition(fourth["dsl_json"], "pool_prod_type")
    assert retained is not None
    assert retained["op"] == "NOT_IN"
    assert retained["value"] == ["固收类"]
    assert fourth["dsl_json"]["order_by"][0]["pool_id"] == "pool_holding_share"


def test_04_rollback_fork_followup(client: httpx.Client) -> None:
    """场景 4：rollback/2 后分叉追问不继承被回溯轮次的条件。"""
    session_id, results = _run_four_turns(client)
    second = results[1]

    rollback = client.post(
        f"/api/v1/sessions/{session_id}/rollback/2",
        headers=_auth_headers(client, "admin"),
    )
    assert rollback.status_code == 200, rollback.text
    rollback_data = rollback.json()
    assert rollback_data["success"] is True
    assert len(rollback_data["turns"]) == 2
    assert rollback_data["active_dsl"] == second["dsl_json"]
    assert rollback_data["active_question"] == "剔除固收"

    # 从第 2 轮分叉：追加收益率，不继承回溯前第 3 轮的 Top2，也不丢失剔除条件
    forked = _stream_ask(
        client, "追加近一月收益率", session_id=session_id
    )
    assert forked["turn_index"] == 3
    assert forked["intent_type"] == "MODIFY_PREVIOUS"
    assert "pool_return_1m" in _select_ids(forked["dsl_json"])
    assert forked["dsl_json"].get("limit") == 1000
    cond = _condition(forked["dsl_json"], "pool_prod_type")
    assert cond is not None
    assert cond["op"] == "NOT_IN"
    assert cond["value"] == ["固收类"]


def test_05_reset_starts_new_query(client: httpx.Client) -> None:
    """场景 5：Reset 清空 active_dsl 后下一轮为 NEW_QUERY 且不继承旧条件。"""
    session_id = _create_session(client)
    first = _stream_ask(client, PRODUCT_QUESTION, session_id=session_id)
    second = _stream_ask(client, "剔除固收", session_id=session_id)
    assert second["turn_index"] == 2
    assert _condition(second["dsl_json"], "pool_prod_type") is not None

    reset = client.post(
        f"/api/v1/sessions/{session_id}/reset",
        headers=_auth_headers(client, "admin"),
    )
    assert reset.status_code == 200, reset.text
    reset_data = reset.json()
    assert reset_data["active_dsl"] is None
    assert reset_data["active_question"] is None
    assert reset_data["active_turn_index"] is None
    assert len(reset_data["turns"]) == 2

    fresh = _stream_ask(
        client,
        "查一下目前各产品的产品代码和持仓份额",
        session_id=session_id,
    )
    assert fresh["intent_type"] == "NEW_QUERY"
    assert fresh["turn_index"] == 3
    assert _condition(fresh["dsl_json"], "pool_prod_type") is None
    assert _select_ids(fresh["dsl_json"]) == {
        "pool_prod_code",
        "pool_holding_share",
    }
    assert fresh["row_count"] == 6
    assert first["turn_index"] == 1


# ---------------------------------------------------------------------------
# 场景 6：/rerun-dsl 写回继承
# ---------------------------------------------------------------------------


def test_06_rerun_dsl_writeback_inherited_by_next_turn(client: httpx.Client) -> None:
    """场景 6：/rerun-dsl 微调条件后，下一轮自然语言追问正确继承。"""
    session_id = _create_session(client)
    first = _stream_ask(client, PRODUCT_QUESTION, session_id=session_id)

    rerun_dsl = copy.deepcopy(first["dsl_json"])
    rerun_dsl["filters"]["conditions"] = [
        {
            "pool_id": "pool_prod_type",
            "agg": "NONE",
            "op": "EQ",
            "value": ["权益类"],
        }
    ]
    events = _sse(
        client,
        "/api/v1/query/rerun-dsl",
        {
            "dsl": rerun_dsl,
            "session_id": session_id,
            "source_trace_id": first["trace_id"],
            "reason": "CAPSULE_EDIT",
        },
    )
    rerun_names = [name for name, _ in events]
    assert "result" in rerun_names, events
    assert "error" not in rerun_names, events
    rerun_result = next(data for name, data in events if name == "result")
    assert rerun_result["row_count"] == 2

    context = client.get(
        f"/api/v1/sessions/{session_id}",
        headers=_auth_headers(client, "admin"),
    )
    assert context.status_code == 200, context.text
    active_condition = _condition(context.json()["active_dsl"], "pool_prod_type")
    assert active_condition is not None
    assert active_condition["op"] == "EQ"
    assert active_condition["value"] == ["权益类"]

    follow_up = _stream_ask(
        client, "追加近一月收益率", session_id=session_id
    )
    assert follow_up["intent_type"] == "MODIFY_PREVIOUS"
    assert "pool_return_1m" in _select_ids(follow_up["dsl_json"])
    inherited = _condition(follow_up["dsl_json"], "pool_prod_type")
    assert inherited is not None
    assert inherited["op"] == "EQ"
    assert inherited["value"] == ["权益类"]
    assert follow_up["row_count"] == 2


# ---------------------------------------------------------------------------
# 场景 7：热点缓存与跨用户隔离
# ---------------------------------------------------------------------------


def test_07_hot_cache_hit_and_user_isolation(client: httpx.Client) -> None:
    """场景 7：重复查询命中 Redis 热点缓存，且 mgr_a/mgr_b/admin 缓存互不串。"""
    # 通过唯一阈值生成不同 DSL，确保本用例首轮必为缓存未命中（可重复执行）；
    # 使用免 LLM 的 /rerun-dsl 固定 DSL，避免真实模型输出波动影响缓存键。
    threshold = 30_000_000 + (time.time_ns() % 9_000_000)
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_holding_share", "agg": "NONE", "alias": "持仓份额"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_holding_share",
                    "agg": "NONE",
                    "op": "GTE",
                    "value": [threshold],
                }
            ],
        },
        "order_by": [],
        "limit": 1000,
    }

    def rerun(user_id: str) -> dict[str, Any]:
        events = _sse(
            client,
            "/api/v1/query/rerun-dsl",
            {"dsl": dsl, "reason": "CAPSULE_EDIT"},
            user_id=user_id,
        )
        names = [name for name, _ in events]
        assert "result" in names, events
        assert "error" not in names, events
        return next(data for name, data in events if name == "result")

    first = rerun("admin")
    assert first["cache_hit"] is False
    assert first["row_count"] == 6
    admin_codes = {str(row["产品代码"]) for row in first["rows"]}
    assert admin_codes == {"Y001", "Y002", "Y003", "Y004", "Y005", "Y006"}

    second = rerun("admin")
    assert second["cache_hit"] is True
    assert second["rows"] == first["rows"]
    assert second["row_count"] == 6

    result_a = rerun("mgr_a")
    assert result_a["cache_hit"] is False
    assert result_a["row_count"] == 4
    codes_a = {str(row["产品代码"]) for row in result_a["rows"]}
    assert codes_a == {"Y001", "Y002", "Y003", "Y004"}

    result_b = rerun("mgr_b")
    assert result_b["cache_hit"] is False
    assert result_b["row_count"] == 2
    codes_b = {str(row["产品代码"]) for row in result_b["rows"]}
    assert codes_b == {"Y005", "Y006"}
    assert codes_a.isdisjoint(codes_b)

    again_a = rerun("mgr_a")
    assert again_a["cache_hit"] is True
    assert again_a["rows"] == result_a["rows"]
    assert {str(row["产品代码"]) for row in again_a["rows"]} == codes_a
    assert again_a["rows"] != result_b["rows"]
    assert "MGR_B" not in str(again_a["debug_sql"])


# ---------------------------------------------------------------------------
# 场景 8～11：MySQL 信用风险零代码接入、跨库守卫、部门 RLS 与脱敏前置
# ---------------------------------------------------------------------------


def test_08_zero_code_mysql_risk_bundle(client: httpx.Client) -> None:
    """场景 8：通过网关 API 灌入 MySQL 风险专题配置包，连通性测试通过并立即问数。"""
    _provision_risk_bundle(client)

    datasource_detail = client.get(
        "/api/v1/meta/datasources/ds_mysql_risk",
        headers=_auth_headers(client, "admin"),
    )
    assert datasource_detail.status_code == 200, datasource_detail.text
    assert datasource_detail.json()["password"] == "******"
    assert "risk_ro_pwd" not in datasource_detail.text

    tested = client.post(
        "/api/v1/meta/datasources/ds_mysql_risk/test",
        headers=_auth_headers(client, "admin"),
    )
    assert tested.status_code == 200, tested.text
    test_body = tested.json()
    assert test_body["success"] is True
    assert test_body["ok"] is True
    assert test_body["dialect"] == "mysql"

    data = _ask(client, CREDIT_TOP3_QUESTION)
    assert data["status"] == "SUCCESS", data.get("error")
    assert data["row_count"] == 3
    card = data["caliber_card"]
    assert card["datasource_id"] == "ds_mysql_risk"
    assert card["dialect"] == "mysql"
    assert "MySQL" in str(card.get("datasource_name") or "")
    assert "信用风险" in str(card.get("domain_name") or "")
    assert card["effective_date"] == "2026-12-18"

    compiled_sql = data["compiled_sql"] or ""
    assert "LIMIT 3" in compiled_sql
    assert "`" in compiled_sql
    assert '"' not in compiled_sql
    assert "JOIN" in compiled_sql.upper()

    names = [str(row["发行人名称"]) for row in data["rows"]]
    assert names == EXPECTED_TOP3
    exposures = [float(row["信用敞口"]) for row in data["rows"]]
    assert exposures == sorted(exposures, reverse=True)
    assert exposures[0] == pytest.approx(1_250_000_000.0)
    assert {row["外部评级"] for row in data["rows"]} >= {"AAA", "AA+", "AA"}
    assert data["masked_columns"] == []


def test_09_cross_database_join_blocked(client: httpx.Client) -> None:
    """场景 9：跨 PostgreSQL 与 MySQL 联合提问被跨物理数据源守卫精准拦截。"""
    _provision_risk_bundle(client)

    # 自然语言联合提问不得返回成功结果：Mock 模式直达路由守卫返回 ERROR，
    # OpenAI 模式可能先由模型澄清（NEED_CLARIFICATION），同样不执行跨库 SQL。
    question = "查各产品的持仓份额和发行人信用风险敞口"
    data = _ask(client, question)
    assert data["status"] in {"ERROR", "NEED_CLARIFICATION", "OUT_OF_SCOPE"}
    assert data["status"] != "SUCCESS"
    assert data["row_count"] == 0
    assert data["rows"] == []
    assert data["compiled_sql"] is None
    if data["status"] == "ERROR":
        error = str(data.get("error") or "")
        assert "跨物理数据源" in error
        assert "ds_default_pg" in error
        assert "ds_mysql_risk" in error
    else:
        assert data.get("clarification_msg")

    # 确定性验证路由守卫：直接将跨 PG/MySQL 字段池的 DSL 送入 /rerun-dsl
    cross_dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
            {"pool_id": "pool_credit_exposure", "agg": "SUM", "alias": "信用敞口"},
        ],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 10,
    }
    events = _sse(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": cross_dsl, "reason": "CAPSULE_EDIT"},
    )
    names = [name for name, _ in events]
    assert "error" in names, events
    assert "result" not in names, events
    error_payload = next(data for name, data in events if name == "error")
    assert error_payload["code"] == "SQL_BLOCKED"
    error_message = str(error_payload.get("message") or "")
    assert "跨物理数据源" in error_message
    assert "ds_default_pg" in error_message
    assert "ds_mysql_risk" in error_message


def test_10_department_rls_isolation(client: httpx.Client) -> None:
    """场景 10：mgr_a（DEPT_CREDIT）与 mgr_b（DEPT_MARKET）严格按部门隔离。"""
    _provision_risk_bundle(client)

    data_a = _ask(client, CREDIT_QUESTION, "mgr_a")
    data_b = _ask(client, CREDIT_QUESTION, "mgr_b")
    assert data_a["status"] == "SUCCESS", data_a.get("error")
    assert data_b["status"] == "SUCCESS", data_b.get("error")
    assert data_a["row_count"] == 4
    assert data_b["row_count"] == 4

    names_a = {str(row["发行人名称"]) for row in data_a["rows"]}
    names_b = {str(row["发行人名称"]) for row in data_b["rows"]}
    assert names_a == CREDIT_ISSUERS
    assert names_b == MARKET_ISSUERS
    assert names_a.isdisjoint(names_b)

    sql_a = data_a["compiled_sql"] or ""
    sql_b = data_b["compiled_sql"] or ""
    assert "dept_code IN ('DEPT_CREDIT')" in sql_a
    assert "dept_code IN ('DEPT_MARKET')" in sql_b
    assert "DEPT_MARKET" not in sql_a
    assert "DEPT_CREDIT" not in sql_b
    assert "dept_code IN ('DEPT_CREDIT')" in str(data_a["caliber_card"]["rls_scope"])
    assert "dept_code IN ('DEPT_MARKET')" in str(data_b["caliber_card"]["rls_scope"])
    for row in data_a["rows"]:
        assert float(row["信用敞口"]) > 0
    for row in data_b["rows"]:
        assert float(row["信用敞口"]) > 0

    admin_data = _ask(client, CREDIT_QUESTION, "admin")
    assert admin_data["status"] == "SUCCESS", admin_data.get("error")
    assert admin_data["row_count"] == 8
    assert {str(row["发行人名称"]) for row in admin_data["rows"]} == (
        CREDIT_ISSUERS | MARKET_ISSUERS
    )
    assert "dept_code IN (" not in (admin_data["compiled_sql"] or "")


def test_11_masking_before_table_and_nlg(client: httpx.Client) -> None:
    """场景 11：mgr_a 表格与 NLG 均无明文；compliance_01 返回明文。"""
    _provision_risk_bundle(client)

    masked = _ask(client, CREDIT_PII_QUESTION, "mgr_a")
    assert masked["status"] == "SUCCESS", masked.get("error")
    assert masked["row_count"] == 4
    assert set(masked["masked_columns"]) == {
        "联系人姓名",
        "联系人手机号",
        "法定代表人身份证号",
    }
    masked_by_name = _rows_by_issuer_name(masked["rows"])
    assert set(masked_by_name) == CREDIT_ISSUERS

    raw_credit_pii: list[str] = []
    for issuer_name, (raw_name, raw_phone, raw_id) in EXPECTED_CREDIT_PII.items():
        if issuer_name not in CREDIT_ISSUERS:
            continue
        raw_credit_pii.extend([raw_name, raw_phone, raw_id])
        row = masked_by_name[issuer_name]
        assert row["联系人姓名"] != raw_name and "*" in str(row["联系人姓名"])
        assert row["联系人手机号"] != raw_phone and "*" in str(row["联系人手机号"])
        assert row["法定代表人身份证号"] != raw_id and "*" in str(
            row["法定代表人身份证号"]
        )

    table_text = json.dumps(masked["rows"], ensure_ascii=False)
    summary = str(masked["summary"])
    assert summary
    for plaintext in raw_credit_pii:
        assert plaintext not in table_text
        assert plaintext not in summary

    compliance = _ask(client, CREDIT_PII_QUESTION, "compliance_01")
    assert compliance["status"] == "SUCCESS", compliance.get("error")
    assert compliance["row_count"] == 8
    assert compliance["masked_columns"] == []
    compliance_by_name = _rows_by_issuer_name(compliance["rows"])
    assert set(compliance_by_name) == CREDIT_ISSUERS | MARKET_ISSUERS
    for issuer_name, (raw_name, raw_phone, raw_id) in EXPECTED_CREDIT_PII.items():
        row = compliance_by_name[issuer_name]
        assert row["联系人姓名"] == raw_name
        assert row["联系人手机号"] == raw_phone
        assert row["法定代表人身份证号"] == raw_id
    assert str(compliance.get("summary") or "").strip()


# ---------------------------------------------------------------------------
# 场景 12：Prometheus 指标与 cokeai 网络隔离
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


def _fetch_service_metrics(service: str, port: int) -> str:
    result = _compose_exec(
        service,
        [
            "python",
            "-c",
            (
                "import urllib.request; "
                f"print(urllib.request.urlopen('http://127.0.0.1:{port}/metrics', timeout=5)"
                ".read().decode('utf-8'))"
            ),
        ],
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_12_metrics_and_cokeai_network_isolation() -> None:
    """场景 12：/metrics 含 chatbi_* 指标；cokeai 无法解析或连接 postgres/mysql-risk/redis。"""
    catalog_metrics = _fetch_service_metrics("cokecatalog", 8000)
    ai_metrics = _fetch_service_metrics("cokeai", 8001)
    for metrics_text in (catalog_metrics, ai_metrics):
        assert "chatbi_query_total" in metrics_text
        assert "chatbi_llm_latency_seconds" in metrics_text
        assert "chatbi_sql_exec_seconds" in metrics_text
    assert 'chatbi_query_total{' in catalog_metrics
    assert "status=" in catalog_metrics and "dialect=" in catalog_metrics
    assert "cache_hit=" in catalog_metrics
    assert "chatbi_sql_exec_seconds_count" in catalog_metrics
    assert "chatbi_llm_latency_seconds_count" in ai_metrics

    timeout = httpx.Timeout(10.0, connect=3.0)
    with httpx.Client(timeout=timeout, trust_env=False) as prom:
        healthy = prom.get(f"{PROMETHEUS_URL}/-/healthy")
        assert healthy.status_code == 200, healthy.text
        targets_resp = prom.get(f"{PROMETHEUS_URL}/api/v1/targets")
        assert targets_resp.status_code == 200, targets_resp.text
        active_targets = targets_resp.json().get("data", {}).get("activeTargets", [])
        jobs = {str(target.get("labels", {}).get("job")) for target in active_targets}
        assert {"cokecatalog", "cokeai"} <= jobs, jobs

    for host, port in (("postgres", 5432), ("mysql-risk", 3306), ("redis", 6379)):
        resolve = _compose_exec(
            "cokeai",
            [
                "python",
                "-c",
                (
                    "import socket, sys; "
                    "socket.getaddrinfo(sys.argv[1], int(sys.argv[2]))"
                ),
                host,
                str(port),
            ],
        )
        assert resolve.returncode != 0, (
            f"cokeai 容器竟然可以解析 {host}:{port}，网络隔离失效：{resolve.stdout}"
        )
        connect = _compose_exec(
            "cokeai",
            [
                "python",
                "-c",
                (
                    "import socket, sys; "
                    "s = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=2); "
                    "s.close()"
                ),
                host,
                str(port),
            ],
        )
        assert connect.returncode != 0, (
            f"cokeai 容器竟然可以连接 {host}:{port}，网络隔离失效：{connect.stdout}"
        )

    env_result = _compose_exec("cokeai", ["printenv"])
    assert env_result.returncode == 0, env_result.stderr
    env_keys = {
        line.split("=", 1)[0].strip().upper()
        for line in env_result.stdout.splitlines()
        if "=" in line
    }
    forbidden_prefixes = (
        "POSTGRES_",
        "META_DB_",
        "WH_",
        "PG",
        "MYSQL_",
        "REDIS",
    )
    leaked = [key for key in env_keys if key.startswith(forbidden_prefixes)]
    assert leaked == [], f"cokeai 容器存在数据库/Redis 环境变量：{sorted(leaked)}"
