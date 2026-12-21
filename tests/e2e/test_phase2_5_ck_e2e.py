"""Phase 2.5 Task 4：ClickHouse 高频交易流水零代码扩域与全栈 8 项黑盒 E2E。

针对统一网关 ``http://localhost:8080`` 执行验收（不修改一行后端/AI/前端代码）：
1. 零代码注册与连通性测试：admin 通过网关 API 灌入 datasource_ck_trade_bundle.json，
   POST /api/v1/meta/datasources/ds_ck_trade/test 返回成功，不重启任何容器；
2. CK 自然语言出数与衍生公式防除零：sqlglot 转译 ClickHouse 执行成功，公式精确、
   无 NaN/Inf 报错，口径胶囊展示 ClickHouse 方言；
3. 多轮追问继承：“只看买入方向且排前 2 名” → MODIFY_PREVIOUS 且结果正确；
4. RLS 按交易台隔离：mgr_a(DESK_A) 与 mgr_b(DESK_B) 数据严格隔离、无交集；
5. 敏感列脱敏前置：mgr_a 表格脱敏且 NLG 解读绝不含明文手机号；compliance_01 返回明文；
6. CK ↔ PG 跨物理库 JOIN 拦截清晰报错；
7. Redis 缓存命中 cache_hit == True，/metrics 记录 chatbi_query_total{dialect="clickhouse"}；
8. 网络隔离复核：cokeai 容器无法解析或连接 clickhouse-trade。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
CK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"

CK_DS_ID = "ds_ck_trade"
CK_DOMAIN_ID = "dom_trade_flow"

TRADE_RATE_QUESTION = "查目前各产品的总成交金额、手续费和手续费率"
TRADE_FOLLOWUP_QUESTION = "只看买入方向且排前 2 名"
TRADE_DESK_QUESTION = "查各台桌的成交金额和手续费"
TRADE_PHONE_QUESTION = "查交易员姓名、交易员手机号和成交金额"
TRADE_CROSS_QUESTION = "查各产品的产品名称和成交金额"

# 2026-12-18（公共最新交易日）CK 精确聚合期望值
EXPECTED_PRODUCT_ROWS: dict[str, tuple[float, float, float]] = {
    "600519.SH": (11_440_000.0, 3432.00, 3.0),
    "601318.SH": (5_491_200.0, 1647.36, 3.0),
    "000001.SZ": (3_660_800.0, 1098.24, 3.0),
}
EXPECTED_BUY_TOP2: list[tuple[str, float, float, float]] = [
    ("600519.SH", 5_940_000.0, 1782.00, 3.0),
    ("601318.SH", 2_851_200.0, 855.36, 3.0),
]
EXPECTED_DESK_SUMS: dict[str, tuple[float, float]] = {
    "DESK_A": (10_296_000.0, 3088.80),
    "DESK_B": (10_296_000.0, 3088.80),
}
EXPECTED_TRADERS: dict[str, tuple[str, str]] = {
    # 交易员 -> (台桌, 明文手机号)
    "张伟": ("DESK_A", "13800138001"),
    "李娜": ("DESK_A", "13900139002"),
    "王强": ("DESK_A", "13700137003"),
    "赵敏": ("DESK_B", "13600136004"),
    "孙悦": ("DESK_B", "13500135005"),
    "周杰": ("DESK_B", "13400134006"),
}

_AUTH_TOKENS: dict[str, str] = {}
_BUNDLE_PROVISIONED = False
_TRADE_SESSION: str | None = None
_TRADE_FIRST: dict[str, Any] | None = None


def _auth_headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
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


def _restore_rls_desk_baseline(client: httpx.Client) -> None:
    """还原种子 rls_desk 规则为基线配置（仅 ADMIN 旁路）。"""
    try:
        client.put(
            "/api/v1/meta/rls-rules/rls_desk",
            json={
                "policy_name": "合规限额交易台数据权限隔离",
                "rule_name": "合规限额交易台数据权限隔离",
                "filter_expr": "desk_id IN (:allowed_values)",
                "description": "按当前登录用户可访问的交易台列表过滤 desk_id",
                "value_type": "STRING",
                "allow_bypass_roles": ["ADMIN"],
                "user_attr_key": "allowed_desk_ids",
                "status": "ACTIVE",
                "is_active": True,
            },
            headers=_auth_headers(client, "admin"),
        )
    except Exception:  # noqa: BLE001 - 清理阶段容错
        pass


def _cleanup_ck_bundle(client: httpx.Client) -> None:
    """清理通过配置 API 注入的 ClickHouse 交易流水专题元数据，保证 E2E 可重复执行。"""
    bundle = json.loads(CK_BUNDLE_PATH.read_text(encoding="utf-8"))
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
    _delete_quiet(client, f"/api/v1/meta/datasources/{bundle['datasource']['ds_id']}")
    # rls_desk 为种子规则，不删除，仅还原为基线（仅 ADMIN 旁路）
    _restore_rls_desk_baseline(client)


@pytest.fixture(scope="module", autouse=True)
def provisioned_ck_bundle_cleanup(client: httpx.Client) -> Any:
    global _BUNDLE_PROVISIONED, _TRADE_SESSION, _TRADE_FIRST
    yield
    _cleanup_ck_bundle(client)
    _BUNDLE_PROVISIONED = False
    _TRADE_SESSION = None
    _TRADE_FIRST = None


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


def _create_session(client: httpx.Client, user_id: str = "admin") -> str:
    response = client.post(
        "/api/v1/sessions",
        json={"title": "Phase 2.5 CK E2E"},
        headers=_auth_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


def _condition(dsl: dict[str, Any], pool_id: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in ((dsl.get("filters") or {}).get("conditions") or [])
            if item.get("pool_id") == pool_id
        ),
        None,
    )


def _rows_by(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    return {str(row.get(key)): row for row in rows}


def _provision_ck_bundle(client: httpx.Client) -> dict[str, Any]:
    """通过网关配置 API 幂等灌入 configs/datasource_ck_trade_bundle.json。"""
    global _BUNDLE_PROVISIONED
    bundle = json.loads(CK_BUNDLE_PATH.read_text(encoding="utf-8"))
    if _BUNDLE_PROVISIONED:
        return bundle

    admin_headers = _auth_headers(client, "admin")

    def post_checked(path: str, payload: dict[str, Any]) -> Any:
        response = client.post(path, json=payload, headers=admin_headers)
        assert response.status_code == 200, (
            f"POST {path} 失败：{response.status_code} {response.text}"
        )
        return response.json()

    def put_checked(path: str, payload: dict[str, Any]) -> Any:
        response = client.put(path, json=payload, headers=admin_headers)
        assert response.status_code == 200, (
            f"PUT {path} 失败：{response.status_code} {response.text}"
        )
        return response.json()

    # 1) 数据源
    datasource = bundle["datasource"]
    datasources = client.get("/api/v1/meta/datasources").json()
    if not any(item.get("ds_id") == datasource["ds_id"] for item in datasources):
        post_checked("/api/v1/meta/datasources", datasource)

    # 2) 复用的通用 RLS 规则 rls_desk：已存在则按配置包声明更新，否则新建
    rules = {
        item.get("policy_key"): item
        for item in client.get("/api/v1/meta/rls-rules").json()
    }
    for rule in bundle.get("rls_rules", []):
        if rule["policy_key"] in rules:
            put_checked(f"/api/v1/meta/rls-rules/{rule['policy_key']}", rule)
        else:
            post_checked("/api/v1/meta/rls-rules", rule)

    # 3) 业务域
    domain = bundle["domain"]
    domains = client.get("/api/v1/meta/domains").json()
    if not any(item.get("domain_id") == domain["domain_id"] for item in domains):
        post_checked("/api/v1/meta/domains", domain)

    # 4) 数据对象（创建时即触发 ClickHouse Dry-Run：EXPLAIN AST + LIMIT 0）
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

    # 9) 触发一次全量快照 + 实体索引同步，确保 cokeai 立即感知（不重启任何容器）
    sync_resp = client.post("/api/v1/meta/sync-ai", headers=admin_headers)
    assert sync_resp.status_code == 200, sync_resp.text
    assert sync_resp.json().get("success") is True, sync_resp.text
    _BUNDLE_PROVISIONED = True
    return bundle


def _ensure_trade_session(
    client: httpx.Client,
) -> tuple[str, dict[str, Any]]:
    """确保场景 2 的会话已存在并完成首轮交易流水问数（缓存首轮结果）。"""
    global _TRADE_SESSION, _TRADE_FIRST
    if _TRADE_SESSION and _TRADE_FIRST is not None:
        return _TRADE_SESSION, _TRADE_FIRST
    session_id = _create_session(client)
    first = _ask(client, TRADE_RATE_QUESTION, session_id=session_id)
    assert first["status"] == "SUCCESS", first.get("error")
    _TRADE_SESSION = session_id
    _TRADE_FIRST = first
    return session_id, first


# ---------------------------------------------------------------------------
# 场景 1：零代码注册与连通性测试
# ---------------------------------------------------------------------------


def test_01_zero_code_register_and_connectivity(client: httpx.Client) -> None:
    _provision_ck_bundle(client)
    admin_headers = _auth_headers(client, "admin")

    detail = client.get(f"/api/v1/meta/datasources/{CK_DS_ID}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["dialect"] == "clickhouse"
    assert detail_body["host"] == "clickhouse-trade"
    assert int(detail_body["port"]) == 8123
    assert detail_body["database_name"] == "trade_ck"
    assert detail_body["username"] == "ck_ro"
    assert detail_body["password"] == "******"
    assert "ck_ro_pass" not in detail.text

    tested = client.post(
        f"/api/v1/meta/datasources/{CK_DS_ID}/test", headers=admin_headers
    )
    assert tested.status_code == 200, tested.text
    test_body = tested.json()
    assert test_body["success"] is True
    assert test_body["ok"] is True
    assert test_body["dialect"] == "clickhouse"
    assert test_body["error"] is None

    # 元数据已通过 API 动态注册（数据对象 + 公式池 + 脱敏池）
    objects = {item["obj_id"]: item for item in client.get("/api/v1/meta/objects").json()}
    assert "obj_trade_execution" in objects
    assert "obj_trade_flow_daily" in objects
    assert objects["obj_trade_execution"]["datasource_id"] == CK_DS_ID
    assert objects["obj_trade_flow_daily"]["datasource_id"] == CK_DS_ID
    assert objects["obj_trade_execution"]["rls_policy_key"] == "rls_desk"

    pools = {item["pool_id"]: item for item in client.get("/api/v1/meta/pools").json()}
    assert pools["pool_fee_rate"]["pool_kind"] == "FORMULA"
    assert "NULLIF" in str(pools["pool_fee_rate"]["formula_expr"])
    assert pools["pool_trader_phone"]["masking_rule"] == "PHONE"
    assert set(pools["pool_trader_phone"]["unmask_roles"]) == {
        "ADMIN",
        "COMPLIANCE_OFFICER",
    }


# ---------------------------------------------------------------------------
# 场景 2：CK 自然语言出数与衍生公式防除零
# ---------------------------------------------------------------------------


def test_02_ck_nl_query_formula_and_caliber(client: httpx.Client) -> None:
    _provision_ck_bundle(client)
    _, data = _ensure_trade_session(client)

    assert data["status"] == "SUCCESS", data.get("error")
    assert data["intent_type"] == "NEW_QUERY"
    assert data["turn_index"] == 1
    assert data["row_count"] == 3
    assert data["columns"] == ["产品代码", "成交金额", "手续费", "手续费率"]

    by_product = _rows_by(data["rows"], "产品代码")
    assert set(by_product) == set(EXPECTED_PRODUCT_ROWS)
    for prod, (amount, fee, rate) in EXPECTED_PRODUCT_ROWS.items():
        row = by_product[prod]
        assert float(row["成交金额"]) == pytest.approx(amount, abs=0.01)
        assert float(row["手续费"]) == pytest.approx(fee, abs=0.01)
        assert float(row["手续费率"]) == pytest.approx(rate, abs=0.01)
        assert row["手续费率"] is not None

    # 无 NaN/Inf：响应可被严格 JSON 序列化且无穷大/NaN 已被清洗
    json.dumps(data, ensure_ascii=False, allow_nan=False)

    card = data["caliber_card"]
    assert card["dialect"] == "clickhouse"
    assert card["datasource_id"] == CK_DS_ID
    assert "ClickHouse" in str(card.get("datasource_name") or "")
    assert "交易" in str(card.get("domain_name") or "")
    assert card["effective_date"] == "2026-12-18"

    compiled_sql = data["compiled_sql"] or ""
    assert "cte_obj_trade_execution" in compiled_sql
    assert "NULLIF" in compiled_sql.upper()
    assert "LIMIT" in compiled_sql.upper()
    # ClickHouse 方言：双引号标识符，未出现 MySQL 反引号
    assert '"' in compiled_sql
    assert "`" not in compiled_sql


# ---------------------------------------------------------------------------
# 场景 3：多轮追问继承
# ---------------------------------------------------------------------------


def test_03_multiturn_followup_inheritance(client: httpx.Client) -> None:
    _provision_ck_bundle(client)
    session_id, _ = _ensure_trade_session(client)
    follow = _ask(client, TRADE_FOLLOWUP_QUESTION, session_id=session_id)

    assert follow["status"] == "SUCCESS", follow.get("error")
    assert follow["intent_type"] == "MODIFY_PREVIOUS"
    assert follow["turn_index"] == 2

    dsl = follow["dsl"]
    select_ids = [item["pool_id"] for item in dsl["select"]]
    assert select_ids == [
        "pool_ck_prod_code",
        "pool_trade_amount",
        "pool_fee_amount",
        "pool_fee_rate",
    ]
    side_condition = _condition(dsl, "pool_ck_side")
    assert side_condition is not None
    assert side_condition["op"] == "EQ"
    assert side_condition["value"] == ["买入"]
    assert dsl["limit"] == 2
    assert dsl["order_by"]
    assert dsl["order_by"][0]["pool_id"] == "pool_trade_amount"
    assert dsl["order_by"][0]["direction"] == "DESC"

    assert follow["row_count"] == 2
    assert [row["产品代码"] for row in follow["rows"]] == [
        "600519.SH",
        "601318.SH",
    ]
    for row, (prod, amount, fee, rate) in zip(follow["rows"], EXPECTED_BUY_TOP2):
        assert row["产品代码"] == prod
        assert float(row["成交金额"]) == pytest.approx(amount, abs=0.01)
        assert float(row["手续费"]) == pytest.approx(fee, abs=0.01)
        assert float(row["手续费率"]) == pytest.approx(rate, abs=0.01)

    compiled_sql = follow["compiled_sql"] or ""
    # 枚举值已翻译为物理码 BUY，且 LIMIT 2 生效
    assert "'BUY'" in compiled_sql
    assert "LIMIT 2" in compiled_sql.upper()


# ---------------------------------------------------------------------------
# 场景 4：RLS 按交易台隔离
# ---------------------------------------------------------------------------


def test_04_desk_rls_isolation(client: httpx.Client) -> None:
    _provision_ck_bundle(client)
    data_a = _ask(client, TRADE_DESK_QUESTION, "mgr_a")
    data_b = _ask(client, TRADE_DESK_QUESTION, "mgr_b")
    assert data_a["status"] == "SUCCESS", data_a.get("error")
    assert data_b["status"] == "SUCCESS", data_b.get("error")

    assert data_a["row_count"] == 1
    assert data_b["row_count"] == 1
    desks_a = {str(row["台桌"]) for row in data_a["rows"]}
    desks_b = {str(row["台桌"]) for row in data_b["rows"]}
    assert desks_a == {"DESK_A"}
    assert desks_b == {"DESK_B"}
    assert desks_a.isdisjoint(desks_b)

    for data, desk in ((data_a, "DESK_A"), (data_b, "DESK_B")):
        amount, fee = EXPECTED_DESK_SUMS[desk]
        row = data["rows"][0]
        assert float(row["成交金额"]) == pytest.approx(amount, abs=0.01)
        assert float(row["手续费"]) == pytest.approx(fee, abs=0.01)
        assert f"desk_id IN ('{desk}')" in (data["compiled_sql"] or "")
        assert f"desk_id IN ('{desk}')" in str(
            data["caliber_card"]["rls_scope"]
        )

    sql_a = data_a["compiled_sql"] or ""
    sql_b = data_b["compiled_sql"] or ""
    assert "DESK_B" not in sql_a
    assert "DESK_A" not in sql_b

    admin_data = _ask(client, TRADE_DESK_QUESTION, "admin")
    assert admin_data["status"] == "SUCCESS", admin_data.get("error")
    assert admin_data["row_count"] == 2
    assert {str(row["台桌"]) for row in admin_data["rows"]} == {"DESK_A", "DESK_B"}
    assert "desk_id IN (" not in (admin_data["compiled_sql"] or "")


# ---------------------------------------------------------------------------
# 场景 5：敏感列脱敏前置
# ---------------------------------------------------------------------------


def test_05_masking_before_table_and_nlg(client: httpx.Client) -> None:
    _provision_ck_bundle(client)
    masked = _ask(client, TRADE_PHONE_QUESTION, "mgr_a")
    assert masked["status"] == "SUCCESS", masked.get("error")
    assert masked["row_count"] == 3
    assert masked["masked_columns"] == ["交易员手机号"]

    masked_rows = _rows_by(masked["rows"], "交易员")
    desk_a_traders = {
        name: raw_phone
        for name, (desk, raw_phone) in EXPECTED_TRADERS.items()
        if desk == "DESK_A"
    }
    assert set(masked_rows) == set(desk_a_traders)
    for name, raw_phone in desk_a_traders.items():
        value = str(masked_rows[name]["交易员手机号"])
        assert value != raw_phone
        assert "*" in value
        assert value == f"{raw_phone[:3]}****{raw_phone[-4:]}"

    table_text = json.dumps(masked["rows"], ensure_ascii=False)
    summary = str(masked.get("summary") or "")
    assert summary
    for _, (_, raw_phone) in EXPECTED_TRADERS.items():
        assert raw_phone not in table_text
        assert raw_phone not in summary

    compliance = _ask(client, TRADE_PHONE_QUESTION, "compliance_01")
    assert compliance["status"] == "SUCCESS", compliance.get("error")
    assert compliance["row_count"] == 6
    assert compliance["masked_columns"] == []
    compliance_rows = _rows_by(compliance["rows"], "交易员")
    assert set(compliance_rows) == set(EXPECTED_TRADERS)
    for name, (_, raw_phone) in EXPECTED_TRADERS.items():
        assert compliance_rows[name]["交易员手机号"] == raw_phone
    assert str(compliance.get("summary") or "").strip()


# ---------------------------------------------------------------------------
# 场景 6：CK ↔ PG 跨物理库 JOIN 拦截
# ---------------------------------------------------------------------------


def test_06_cross_pg_ck_join_blocked(client: httpx.Client) -> None:
    _provision_ck_bundle(client)
    data = _ask(client, TRADE_CROSS_QUESTION)
    assert data["status"] != "SUCCESS"
    assert data["row_count"] == 0
    assert data["rows"] == []
    assert data["compiled_sql"] is None
    if data["status"] == "ERROR":
        error = str(data.get("error") or "")
        assert "跨物理数据源" in error
        assert "ds_default_pg" in error
        assert CK_DS_ID in error
    else:
        assert data["status"] in {"NEED_CLARIFICATION", "OUT_OF_SCOPE"}
        assert data.get("clarification_msg") or data.get("error")

    # 确定性验证路由守卫：直接将跨 PG/CK 字段池 DSL 送入 /rerun-dsl
    cross_dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_trade_amount", "agg": "SUM", "alias": "成交金额"},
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
    error_payload = next(payload for name, payload in events if name == "error")
    assert error_payload["code"] == "SQL_BLOCKED"
    error_message = str(error_payload.get("message") or "")
    assert "跨物理数据源" in error_message
    assert "ds_default_pg" in error_message
    assert CK_DS_ID in error_message


# ---------------------------------------------------------------------------
# 场景 7：Redis 缓存与 Prometheus 指标
# ---------------------------------------------------------------------------


def _rerun_dsl(
    client: httpx.Client, dsl: dict[str, Any], user_id: str = "admin"
) -> dict[str, Any]:
    events = _sse(
        client,
        "/api/v1/query/rerun-dsl",
        {"dsl": dsl, "reason": "CAPSULE_EDIT"},
        user_id=user_id,
    )
    names = [name for name, _ in events]
    assert "result" in names, events
    assert "error" not in names, events
    return next(payload for name, payload in events if name == "result")


def test_07_redis_cache_and_prometheus_metrics(client: httpx.Client) -> None:
    _provision_ck_bundle(client)

    # 唯一阈值生成不同 DSL，确保首轮必为缓存未命中（可重复执行）
    threshold = 1_000_000 + (time.time_ns() % 900_000)
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_ck_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_trade_amount", "agg": "SUM", "alias": "成交金额"},
        ],
        "time_range": {"time_pool_id": "pool_ck_trade_date", "type": "LATEST"},
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_trade_amount",
                    "agg": "NONE",
                    "op": "GTE",
                    "value": [threshold],
                }
            ],
        },
        "order_by": [],
        "limit": 1000,
    }
    first = _rerun_dsl(client, dsl)
    assert first["cache_hit"] is False
    assert first["row_count"] >= 1
    second = _rerun_dsl(client, dsl)
    assert second["cache_hit"] is True
    assert second["rows"] == first["rows"]
    assert second["row_count"] == first["row_count"]

    # 自然语言重复问询同样命中缓存
    again = _ask(client, TRADE_RATE_QUESTION)
    assert again["status"] == "SUCCESS", again.get("error")
    assert again["cache_hit"] is True
    assert again["row_count"] == 3

    # Prometheus /metrics：chatbi_query_total 记录到 dialect="clickhouse"
    catalog_metrics = _fetch_service_metrics("cokecatalog", 8000)
    assert "chatbi_query_total" in catalog_metrics
    assert "dialect=\"clickhouse\"" in catalog_metrics
    assert "chatbi_query_total{" in catalog_metrics
    assert "cache_hit=" in catalog_metrics
    assert "chatbi_sql_exec_seconds" in catalog_metrics


# ---------------------------------------------------------------------------
# 场景 8：网络隔离复核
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


def test_08_cokeai_cannot_reach_clickhouse_trade() -> None:
    resolve = _compose_exec(
        "cokeai",
        [
            "python",
            "-c",
            (
                "import socket, sys; "
                "socket.getaddrinfo(sys.argv[1], int(sys.argv[2]))"
            ),
            "clickhouse-trade",
            "8123",
        ],
    )
    assert resolve.returncode != 0, (
        f"cokeai 容器竟然可以解析 clickhouse-trade:8123，网络隔离失效：{resolve.stdout}"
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
            "clickhouse-trade",
            "8123",
        ],
    )
    assert connect.returncode != 0, (
        f"cokeai 容器竟然可以连接 clickhouse-trade:8123，网络隔离失效：{connect.stdout}"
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
        "CLICKHOUSE_",
        "CK_",
    )
    leaked = [key for key in env_keys if key.startswith(forbidden_prefixes)]
    assert leaked == [], f"cokeai 容器存在数据库环境变量：{sorted(leaked)}"
