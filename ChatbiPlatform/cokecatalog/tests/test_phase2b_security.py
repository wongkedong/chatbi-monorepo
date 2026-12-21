"""Phase 2B Task 3 验收测试：JWT/SSO 鉴权、通用 RLS Fail-Closed 与脱敏前置。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.models.dsl import QueryDSL
from app.security.auth import (
    AuthUser,
    build_auth_headers,
    create_access_token,
)
from app.services import masking_service, meta_service, query_orchestrator
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query

MYSQL_DS_ID = "ds_mysql_risk"
SECURITY_DOMAIN = "dom_security_test"
PII_PHONE = "13800138001"
PII_ID_CARD = "110101198001010011"
PII_NAME = "张三"


def _insert_security_metadata(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meta_domain "
            "(domain_id, domain_name, entity_name, description, prompt_hints, status) "
            "VALUES (%s, '安全验收域', '发行人', '掩码与部门 RLS 验收测试域', "
            "'发行人、手机号、身份证号、部门', 'ACTIVE')",
            (SECURITY_DOMAIN,),
        )
        cur.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                "obj_sec_issuer",
                "安全测试发行人信息",
                "MySQL 发行人信息（含手机号、身份证号敏感列，绑定 rls_dept）",
                "dwd_issuer_info",
                "SELECT * FROM dwd_issuer_info",
                "ISSUER",
                10,
                None,
                "rls_dept",
                "ACTIVE",
                SECURITY_DOMAIN,
                MYSQL_DS_ID,
            ),
        )
        pools: list[tuple[Any, ...]] = [
            (
                "pool_sec_issuer_id",
                "发行人编号",
                "发行人唯一编号",
                "STRING",
                None,
                "HARD",
                False,
                ["发行人代码"],
                "NONE",
                [],
            ),
            (
                "pool_sec_issuer_name",
                "发行人名称",
                "发行人中文全称",
                "STRING",
                None,
                "HARD",
                False,
                ["企业名称"],
                "NONE",
                [],
            ),
            (
                "pool_sec_contact_name",
                "联系人姓名",
                "发行人联系人姓名（NAME 脱敏）",
                "STRING",
                None,
                "HARD",
                False,
                ["联系人"],
                "NAME",
                ["ADMIN", "COMPLIANCE_OFFICER"],
            ),
            (
                "pool_sec_contact_phone",
                "联系人手机号",
                "发行人联系人手机号（PHONE 脱敏）",
                "STRING",
                None,
                "HARD",
                False,
                ["手机号", "联系电话"],
                "PHONE",
                ["ADMIN", "COMPLIANCE_OFFICER"],
            ),
            (
                "pool_sec_id_card",
                "法定代表人身份证号",
                "发行人法定代表人身份证号（ID_CARD 脱敏）",
                "STRING",
                None,
                "HARD",
                False,
                ["身份证", "身份证号"],
                "ID_CARD",
                ["ADMIN", "COMPLIANCE_OFFICER"],
            ),
            (
                "pool_sec_dept_code",
                "所属部门",
                "发行人所属部门编码（RLS 部门隔离字段）",
                "STRING",
                None,
                "SOFT",
                False,
                ["部门", "部门编码"],
                "NONE",
                [],
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, masking_rule, unmask_roles, status, domain_id, pool_kind, additivity) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s, 'BASE', 'ADDITIVE')",
            [
                (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    lock_level,
                    is_time_axis,
                    synonyms,
                    masking_rule,
                    unmask_roles,
                    SECURITY_DOMAIN,
                )
                for (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    lock_level,
                    is_time_axis,
                    synonyms,
                    masking_rule,
                    unmask_roles,
                ) in pools
            ],
        )
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            [
                ("pool_sec_issuer_id", "obj_sec_issuer", "issuer_id", True),
                ("pool_sec_issuer_name", "obj_sec_issuer", "issuer_name", True),
                ("pool_sec_contact_name", "obj_sec_issuer", "contact_name", True),
                ("pool_sec_contact_phone", "obj_sec_issuer", "contact_phone", True),
                ("pool_sec_id_card", "obj_sec_issuer", "legal_id_card", True),
                ("pool_sec_dept_code", "obj_sec_issuer", "dept_code", True),
            ],
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def security_metadata() -> Any:
    """模块级：重建基线并注入 MySQL 发行人安全测试数据源、脱敏与 rls_dept 元数据。"""
    settings = get_settings()
    init_all()
    ds_manager.close_all_pools()
    meta_service.create_datasource(
        {
            "ds_id": MYSQL_DS_ID,
            "ds_name": "MySQL 信用风险模拟库",
            "dialect": "mysql",
            "host": settings.MYSQL_RISK_HOST,
            "port": settings.MYSQL_RISK_PORT,
            "database_name": settings.MYSQL_RISK_DB,
            "username": settings.MYSQL_RISK_RO_USER,
            "password": settings.MYSQL_RISK_RO_PASSWORD,
            "extra_params_json": {},
            "is_default": False,
            "status": "ACTIVE",
        }
    )
    meta_service.create_rls_rule(
        {
            "policy_key": "rls_dept",
            "policy_name": "部门数据权限隔离",
            "rule_name": "部门数据权限隔离",
            "filter_expr": "dept_code IN (:allowed_values)",
            "description": "按当前用户可访问的部门编码过滤 dept_code",
            "value_type": "STRING",
            "allow_bypass_roles": ["ADMIN"],
            "user_attr_key": "allowed_dept_codes",
            "status": "ACTIVE",
            "is_active": True,
        }
    )
    conn = get_meta_conn()
    try:
        _insert_security_metadata(conn)
    finally:
        conn.close()
    yield
    ds_manager.close_all_pools()
    init_all()


@pytest.fixture(scope="module")
def client() -> Any:
    with TestClient(app) as test_client:
        yield test_client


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


def _issuer_dsl(issuer_id: str | None = "ISS001") -> QueryDSL:
    conditions: list[dict[str, Any]] = []
    if issuer_id:
        conditions.append(
            {
                "pool_id": "pool_sec_issuer_id",
                "agg": "NONE",
                "op": "EQ",
                "value": [issuer_id],
            }
        )
    return QueryDSL(
        select=[
            {"pool_id": "pool_sec_issuer_id", "agg": "NONE", "alias": "发行人编号"},
            {"pool_id": "pool_sec_issuer_name", "agg": "NONE", "alias": "发行人名称"},
            {"pool_id": "pool_sec_contact_name", "agg": "NONE", "alias": "联系人姓名"},
            {"pool_id": "pool_sec_contact_phone", "agg": "NONE", "alias": "联系人手机号"},
            {"pool_id": "pool_sec_id_card", "agg": "NONE", "alias": "法定代表人身份证号"},
        ],
        filters={"logic": "AND", "conditions": conditions},
        order_by=[
            {"pool_id": "pool_sec_issuer_id", "agg": "NONE", "direction": "ASC"}
        ],
        limit=20,
    )


# ---------------------------------------------------------------------------
# 1. JWT/SSO 鉴权、RBAC 菜单/写权限与审计门禁
# ---------------------------------------------------------------------------


def test_auth_endpoints_and_rbac_guards(client: TestClient) -> None:
    # 公开演示账号列表：内置 4 个企业演示身份
    users_resp = client.get("/api/v1/auth/sso/users")
    assert users_resp.status_code == 200, users_resp.text
    users = users_resp.json()
    assert {u["user_id"] for u in users} == {
        "admin",
        "mgr_a",
        "mgr_b",
        "compliance_01",
    }
    by_id = {u["user_id"]: u for u in users}
    assert "ADMIN" in by_id["admin"]["roles"]
    assert "FUND_MANAGER" in by_id["mgr_a"]["roles"]
    assert by_id["mgr_a"]["attributes"]["allowed_manager_ids"] == ["MGR_A"]
    assert by_id["compliance_01"]["attributes"]["allowed_dept_codes"] == [
        "DEPT_CREDIT",
        "DEPT_MARKET",
    ]

    # 无 JWT / 非法 JWT 返回 401
    assert client.get("/api/v1/meta/pools").status_code == 401
    assert client.post(
        "/api/v1/query/ask", json={"question": "查一下目前各产品的产品代码和持仓份额"}
    ).status_code == 401
    assert client.get(
        "/api/v1/meta/pools", headers={"Authorization": "Bearer not-a-jwt"}
    ).status_code == 401
    assert client.get(
        "/api/v1/meta/pools", headers={"Authorization": "Basic abc"}
    ).status_code == 401

    # admin Mock-SSO 登录签发真实 JWT
    login = client.post(
        "/api/v1/auth/sso/mock-login", json={"user_id": "admin"}
    )
    assert login.status_code == 200, login.text
    login_data = login.json()
    assert login_data["access_token"]
    assert login_data["token_type"] == "bearer"
    assert login_data["user"]["user_id"] == "admin"
    admin_headers = {"Authorization": f"Bearer {login_data['access_token']}"}

    me = client.get("/api/v1/auth/me", headers=admin_headers)
    assert me.status_code == 200, me.text
    me_data = me.json()
    assert me_data["user_id"] == "admin"
    assert "ADMIN" in me_data["roles"]

    # admin 可访问元数据与审计写/管理接口
    assert client.get("/api/v1/meta/pools", headers=admin_headers).status_code == 200
    assert client.get("/api/v1/audit/logs", headers=admin_headers).status_code == 200

    # mgr_a 登录成功，但写元数据与审计接口返回 403
    mgr_login = client.post(
        "/api/v1/auth/sso/mock-login", json={"user_id": "mgr_a"}
    )
    assert mgr_login.status_code == 200, mgr_login.text
    mgr_headers = {
        "Authorization": f"Bearer {mgr_login.json()['access_token']}"
    }
    assert client.get("/api/v1/meta/pools", headers=mgr_headers).status_code == 200
    create_pool = client.post(
        "/api/v1/meta/pools",
        json={
            "pool_id": "pool_forbidden_test",
            "pool_name": "越权字段池",
            "domain_id": "dom_product",
        },
        headers=mgr_headers,
    )
    assert create_pool.status_code == 403
    update_object = client.put(
        "/api/v1/meta/objects/obj_prod_master",
        json={"obj_desc": "越权修改"},
        headers=mgr_headers,
    )
    assert update_object.status_code == 403
    delete_pool = client.delete(
        "/api/v1/meta/pools/pool_prod_name", headers=mgr_headers
    )
    assert delete_pool.status_code == 403
    assert client.get("/api/v1/audit/logs", headers=mgr_headers).status_code == 403

    # compliance 账号也可登录
    comp_login = client.post(
        "/api/v1/auth/sso/mock-login", json={"user_id": "compliance_01"}
    )
    assert comp_login.status_code == 200
    assert comp_login.json()["user"]["roles"] == ["COMPLIANCE_OFFICER"]


def test_datasource_and_rls_admin_crud(client: TestClient) -> None:
    settings = get_settings()
    admin_headers = build_auth_headers("admin")
    mgr_headers = build_auth_headers("mgr_a")

    # 默认数据源与安全测试 MySQL 数据源的 GET 响应密码恒掩码
    ds_list = client.get("/api/v1/meta/datasources", headers=admin_headers)
    assert ds_list.status_code == 200, ds_list.text
    assert settings.WH_RO_PASSWORD not in ds_list.text
    assert settings.MYSQL_RISK_RO_PASSWORD not in ds_list.text
    by_id = {item["ds_id"]: item for item in ds_list.json()}
    assert by_id["ds_default_pg"]["password"] == "******"
    assert by_id[MYSQL_DS_ID]["password"] == "******"
    assert "encrypted_password" not in by_id[MYSQL_DS_ID]

    # 创建临时 MySQL 数据源（管理员），响应密码掩码
    temp_id = "ds_sec_tmp_mysql"
    payload = {
        "ds_id": temp_id,
        "ds_name": "临时安全测试 MySQL",
        "dialect": "mysql",
        "host": settings.MYSQL_RISK_HOST,
        "port": settings.MYSQL_RISK_PORT,
        "database_name": settings.MYSQL_RISK_DB,
        "username": settings.MYSQL_RISK_RO_USER,
        "password": settings.MYSQL_RISK_RO_PASSWORD,
        "extra_params_json": {"charset": "utf8mb4"},
        "is_default": False,
        "status": "ACTIVE",
    }
    created = client.post(
        "/api/v1/meta/datasources", json=payload, headers=admin_headers
    )
    assert created.status_code == 200, created.text
    created_body = created.json()
    assert created_body["ds_id"] == temp_id
    assert created_body["password"] == "******"
    assert settings.MYSQL_RISK_RO_PASSWORD not in created.text
    assert "encrypted_password" not in created_body

    # 非管理员写数据源返回 403
    forbidden = client.post(
        "/api/v1/meta/datasources",
        json={**payload, "ds_id": "ds_mgr_forbidden"},
        headers=mgr_headers,
    )
    assert forbidden.status_code == 403

    detail = client.get(f"/api/v1/meta/datasources/{temp_id}", headers=admin_headers)
    assert detail.status_code == 200
    assert detail.json()["password"] == "******"
    assert settings.MYSQL_RISK_RO_PASSWORD not in detail.text

    tested = client.post(
        f"/api/v1/meta/datasources/{temp_id}/test", headers=admin_headers
    )
    assert tested.status_code == 200, tested.text
    tested_body = tested.json()
    assert tested_body["success"] is True
    assert tested_body["ok"] is True
    assert tested_body["dialect"] == "mysql"

    updated = client.put(
        f"/api/v1/meta/datasources/{temp_id}",
        json={"ds_name": "临时安全测试 MySQL(已更新)", "password": "******"},
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["ds_name"] == "临时安全测试 MySQL(已更新)"
    assert updated.json()["password"] == "******"

    deleted = client.delete(
        f"/api/v1/meta/datasources/{temp_id}", headers=admin_headers
    )
    assert deleted.status_code == 200, deleted.text
    assert client.get(
        f"/api/v1/meta/datasources/{temp_id}", headers=admin_headers
    ).status_code == 404

    # RLS 规则 CRUD（按 policy_key 与 rule_id 均可访问）
    rls_list = client.get("/api/v1/meta/rls-rules", headers=admin_headers)
    assert rls_list.status_code == 200, rls_list.text
    rules = {item["policy_key"]: item for item in rls_list.json()}
    assert "rls_dept" in rules
    assert rules["rls_dept"]["user_attr_key"] == "allowed_dept_codes"
    assert rules["rls_dept"]["allow_bypass_roles"] == ["ADMIN"]

    temp_rule = {
        "policy_key": "rls_sec_tmp",
        "rule_name": "临时测试规则",
        "filter_expr": "dept_code IN (:allowed_values)",
        "description": "仅用于 CRUD 验收",
        "value_type": "STRING",
        "allow_bypass_roles": ["ADMIN"],
        "user_attr_key": "allowed_dept_codes",
        "status": "ACTIVE",
        "is_active": True,
    }
    created_rule = client.post(
        "/api/v1/meta/rls-rules", json=temp_rule, headers=admin_headers
    )
    assert created_rule.status_code == 200, created_rule.text
    rule_body = created_rule.json()
    assert rule_body["policy_key"] == "rls_sec_tmp"
    assert rule_body["rule_name"] == "临时测试规则"
    rule_id = rule_body["rule_id"]

    assert client.get(
        "/api/v1/meta/rls-rules/rls_sec_tmp", headers=admin_headers
    ).status_code == 200
    updated_rule = client.put(
        f"/api/v1/meta/rls-rules/{rule_id}",
        json={"description": "已更新的说明"},
        headers=admin_headers,
    )
    assert updated_rule.status_code == 200, updated_rule.text
    assert updated_rule.json()["description"] == "已更新的说明"
    assert client.delete(
        "/api/v1/meta/rls-rules/rls_sec_tmp", headers=admin_headers
    ).status_code == 200
    assert client.get(
        "/api/v1/meta/rls-rules/rls_sec_tmp", headers=admin_headers
    ).status_code == 404


# ---------------------------------------------------------------------------
# 2. 通用 RLS：动态属性绑定 + Fail-Closed
# ---------------------------------------------------------------------------


def test_generic_rls_dynamic_attributes_and_fail_closed() -> None:
    dsl = _issuer_dsl("ISS001")
    plan = route_query(dsl)
    assert plan.datasource_id == MYSQL_DS_ID

    # 缺少 allowed_dept_codes 属性的 JWT：Fail-Closed 注入 AND 1 = 0，返回 0 行
    no_attr_user = AuthUser(
        user_id="no_dept_attr",
        display_name="缺少部门属性用户",
        roles=["FUND_MANAGER"],
        attributes={},
    )
    fail_closed = compile_sql(dsl, plan, no_attr_user)
    assert "AND 1 = 0" in fail_closed.sql
    assert "DEPT_CREDIT" not in fail_closed.sql
    assert fail_closed.caliber_card["rls_scope"] == "1 = 0"
    _, empty_rows = execute_compiled_sql(
        fail_closed.sql, fail_closed.datasource_id
    )
    assert empty_rows == []

    # 空列表属性同样 Fail-Closed
    empty_attr_user = AuthUser(
        user_id="empty_dept_attr",
        roles=["FUND_MANAGER"],
        attributes={"allowed_dept_codes": []},
    )
    empty_compiled = compile_sql(dsl, plan, empty_attr_user)
    assert "AND 1 = 0" in empty_compiled.sql

    # mgr_a（allowed_dept_codes=["DEPT_CREDIT"]）按部门动态渲染并命中 1 行
    mgr_a_compiled = compile_sql(dsl, plan, "mgr_a")
    assert "dept_code IN ('DEPT_CREDIT')" in mgr_a_compiled.sql
    assert "AND 1 = 0" not in mgr_a_compiled.sql
    _, rows_a = execute_compiled_sql(
        mgr_a_compiled.sql, mgr_a_compiled.datasource_id
    )
    assert len(rows_a) == 1
    assert rows_a[0]["发行人编号"] == "ISS001"

    # compliance_01 具备两个部门属性，动态渲染为 IN ('DEPT_CREDIT', 'DEPT_MARKET')
    compliance = AuthUser(
        user_id="compliance_01",
        roles=["COMPLIANCE_OFFICER"],
        attributes={"allowed_dept_codes": ["DEPT_CREDIT", "DEPT_MARKET"]},
    )
    compliance_dsl = _issuer_dsl(None)
    compliance_plan = route_query(compliance_dsl)
    compliance_compiled = compile_sql(compliance_dsl, compliance_plan, compliance)
    assert "dept_code IN ('DEPT_CREDIT', 'DEPT_MARKET')" in compliance_compiled.sql
    _, rows_compliance = execute_compiled_sql(
        compliance_compiled.sql, compliance_compiled.datasource_id
    )
    assert len(rows_compliance) == 8

    # ADMIN 命中 allow_bypass_roles 放行，不注入 RLS 谓词
    admin_compiled = compile_sql(compliance_dsl, compliance_plan, "admin")
    assert "dept_code IN" not in admin_compiled.sql
    assert admin_compiled.caliber_card["rls_scope"] == "ALL"
    _, rows_admin = execute_compiled_sql(
        admin_compiled.sql, admin_compiled.datasource_id
    )
    assert len(rows_admin) == 8


# ---------------------------------------------------------------------------
# 3. 脱敏前置：表格与 NLG rows_preview 均不得含明文
# ---------------------------------------------------------------------------


def test_masking_engine_rules_are_deterministic() -> None:
    assert masking_service.mask_value("13800138001", "PHONE") == "138****8001"
    assert masking_service.mask_value("110101198001010011", "ID_CARD") != "110101198001010011"
    assert "*" in masking_service.mask_value("110101198001010011", "ID_CARD")
    assert masking_service.mask_value("张三", "NAME") == "张*"
    assert masking_service.mask_value("zhangsan@example.com", "EMAIL") == "z***@example.com"
    hashed1 = masking_service.mask_value("secret-value", "HASH")
    hashed2 = masking_service.mask_value("secret-value", "HASH")
    assert hashed1 == hashed2
    assert len(hashed1) == 64 and hashed1 != "secret-value"
    assert masking_service.mask_value(None, "PHONE") is None
    assert masking_service.mask_value("unchanged", "NONE") == "unchanged"


def test_masking_before_response_and_nlg_rows_preview(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsl_payload = _issuer_dsl("ISS001").model_dump(mode="json")
    captured_previews: list[list[dict[str, Any]]] = []

    async def _fake_parse_dsl(trace_id: str, question: str, top_k: int = 15) -> dict[str, Any]:
        return {
            "recalled_pools": [
                {"pool_id": "pool_sec_issuer_id"},
                {"pool_id": "pool_sec_issuer_name"},
                {"pool_id": "pool_sec_contact_name"},
                {"pool_id": "pool_sec_contact_phone"},
                {"pool_id": "pool_sec_id_card"},
            ],
            "dsl": dsl_payload,
        }

    async def _fake_stream_nlg(**kwargs: Any):
        captured_previews.append(kwargs.get("rows_preview") or [])
        yield "已完成脱敏解读。"

    monkeypatch.setattr(query_orchestrator.ai_client, "parse_dsl", _fake_parse_dsl)
    monkeypatch.setattr(query_orchestrator.ai_client, "stream_nlg", _fake_stream_nlg)

    # ---------- mgr_a（FUND_MANAGER，不在 unmask_roles）应全程脱敏 ----------
    mgr_headers = build_auth_headers("mgr_a")
    resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下发行人敏感联系信息"},
        headers=mgr_headers,
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    result_payload = next(data for name, data in events if name == "result")
    assert result_payload["row_count"] == 1
    row = result_payload["rows"][0]
    assert row["发行人名称"] == "华信实业集团有限公司"  # NONE 规则保持明文
    assert row["联系人姓名"] == "张*"
    assert row["联系人手机号"] == "138****8001"
    assert row["法定代表人身份证号"].startswith("1101")
    assert row["法定代表人身份证号"].endswith("0011")
    assert "*" in row["法定代表人身份证号"]
    assert set(result_payload["masked_columns"]) == {
        "联系人姓名",
        "联系人手机号",
        "法定代表人身份证号",
    }
    result_text = json.dumps(result_payload, ensure_ascii=False)
    for plaintext in (PII_PHONE, PII_ID_CARD, PII_NAME):
        assert plaintext not in result_text

    # 发往 cokeai 的 rows_preview 绝不含明文
    assert captured_previews, "cokeai NLG 未收到 rows_preview"
    preview = captured_previews[-1]
    assert len(preview) == 1
    assert preview[0]["联系人手机号"] == "138****8001"
    assert preview[0]["联系人姓名"] == "张*"
    assert "*" in preview[0]["法定代表人身份证号"]
    preview_text = json.dumps(preview, ensure_ascii=False)
    for plaintext in (PII_PHONE, PII_ID_CARD, PII_NAME):
        assert plaintext not in preview_text

    # ---------- compliance_01（COMPLIANCE_OFFICER 命中 unmask_roles）明文 ----------
    compliance_headers = build_auth_headers("compliance_01")
    comp_resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下发行人敏感联系信息"},
        headers=compliance_headers,
    )
    assert comp_resp.status_code == 200, comp_resp.text
    comp_events = _parse_sse(comp_resp.text)
    comp_result = next(data for name, data in comp_events if name == "result")
    comp_row = comp_result["rows"][0]
    assert comp_row["联系人姓名"] == PII_NAME
    assert comp_row["联系人手机号"] == PII_PHONE
    assert comp_row["法定代表人身份证号"] == PII_ID_CARD
    assert comp_result["masked_columns"] == []
    assert captured_previews[-1][0]["联系人手机号"] == PII_PHONE

    # ---------- admin（ADMIN 命中 unmask_roles）明文 ----------
    admin_headers = build_auth_headers("admin")
    admin_resp = client.post(
        "/api/v1/query/ask/stream",
        json={"question": "查一下发行人敏感联系信息"},
        headers=admin_headers,
    )
    assert admin_resp.status_code == 200, admin_resp.text
    admin_events = _parse_sse(admin_resp.text)
    admin_result = next(data for name, data in admin_events if name == "result")
    admin_row = admin_result["rows"][0]
    assert admin_row["联系人手机号"] == PII_PHONE
    assert admin_row["法定代表人身份证号"] == PII_ID_CARD
    assert admin_result["masked_columns"] == []
    assert captured_previews[-1][0]["联系人手机号"] == PII_PHONE
