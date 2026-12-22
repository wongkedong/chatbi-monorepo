"""Phase 10A Task 5：全栈黑盒 E2E 验收（针对 http://localhost:8080）。

覆盖 6 大场景：
1. RBAC 权限守卫：mgr_a 访问业务口径规则与业务实体写接口均返回 403；
2. 实体新建/编辑、字段分组维护与引用防呆删除（存在语义字段引用时 409，清理后成功删除）；
3. 单轨实体关系自动向下派生同库物理关联且绝不产生跨库边；
4. 防重名物理列智能导入预检（同实体快照列 BIND_SECONDARY、跨实体事件外键 MARK_JOIN_ONLY）；
5. 业务口径与规则 CRUD 及 /internal/v1/meta/snapshot 即时同步 field_groups 与 business_rules；
6. cokeai / cokesandbox 零数据库直连隔离与前端静态资源正常加载。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "chatbi-internal-token")
CK_DS_ID = "ds_ck_trade"
CK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"

TEST_ENTITY_ID = "ent_test_bond"
SRC_ENTITY_ID = "ent_p10a_e2e_src"
TGT_ENTITY_ID = "ent_p10a_e2e_tgt"
TEST_ENTITY_IDS = (TEST_ENTITY_ID, SRC_ENTITY_ID, TGT_ENTITY_ID)

POOL_ID = "pool_p10a_e2e_bond_face"

OBJ_SRC_ID = "obj_p10a_e2e_src"
OBJ_TGT_ID = "obj_p10a_e2e_tgt"
OBJ_TGT_CK_ID = "obj_p10a_e2e_tgt_ck"
OBJ_SNAPSHOT_ID = "obj_p10a_e2e_snapshot"
OBJ_EVENT_ID = "obj_p10a_e2e_event"
TEST_OBJECT_IDS = (
    OBJ_SRC_ID,
    OBJ_TGT_ID,
    OBJ_TGT_CK_ID,
    OBJ_SNAPSHOT_ID,
    OBJ_EVENT_ID,
)

RULE_NAMED_ID = "rule_p10a_e2e_named"
RULE_SCOPE_ID = "rule_p10a_e2e_scope"
TEST_RULE_IDS = (RULE_NAMED_ID, RULE_SCOPE_ID)

E2E_RELATION_LABEL = "同一产品估值归属"

_AUTH_TOKENS: dict[str, str] = {}
_STATE: dict[str, Any] = {"created_ck_datasource": False}


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post("/api/v1/auth/sso/mock-login", json={"user_id": user_id})
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


def _delete_quiet(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _run_cmd(
    args: list[str], timeout: int = 60, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=str(REPO_ROOT),
    )


def _psql_meta(sql: str) -> str:
    proc = _run_cmd(
        [
            "docker",
            "exec",
            "chatbi-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "chatbi_meta",
            "-t",
            "-A",
            "-F",
            "|",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ],
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc.stdout.strip()


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _snapshot(client: httpx.Client) -> dict[str, Any]:
    """内部快照端点仅在内网暴露，经 cokecatalog 容器内自校验。"""
    script = '''
import json, os, urllib.request
req = urllib.request.Request(
    "http://127.0.0.1:8000/internal/v1/meta/snapshot",
    headers={"X-Internal-Token": os.environ.get("INTERNAL_TOKEN", "chatbi-internal-token")},
)
with urllib.request.urlopen(req, timeout=15) as resp:
    print(resp.read().decode("utf-8"))
'''
    proc = _docker_exec("cokecatalog", script)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _ensure_ck_datasource(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    existing = {
        item["ds_id"]
        for item in client.get("/api/v1/meta/datasources", headers=admin).json()
    }
    if CK_DS_ID in existing:
        return
    bundle = json.loads(CK_BUNDLE_PATH.read_text(encoding="utf-8"))
    payload = dict(bundle["datasource"])
    payload.setdefault("password", payload.get("password", ""))
    response = client.post("/api/v1/meta/datasources", json=payload, headers=admin)
    assert response.status_code == 200, response.text
    _STATE["created_ck_datasource"] = True


def _cleanup_fixtures(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    # 1) 清理测试实体关系（同时触发派生边自动清理）
    try:
        relations = client.get("/api/v1/assets/entity-relations", headers=admin).json()
        for relation in relations or []:
            if relation.get("relation_label") == E2E_RELATION_LABEL or (
                relation.get("source_entity_id") in TEST_ENTITY_IDS
                or relation.get("target_entity_id") in TEST_ENTITY_IDS
            ):
                _delete_quiet(
                    client, f"/api/v1/assets/entity-relations/{relation['relation_id']}"
                )
    except Exception:  # noqa: BLE001
        pass

    # 2) 清理测试语义字段与业务口径规则
    _delete_quiet(client, f"/api/v1/meta/pools/{POOL_ID}")
    for rule_id in TEST_RULE_IDS:
        _delete_quiet(client, f"/api/v1/assets/business-rules/{rule_id}")

    # 3) 清理测试实体（引用已解除后应可正常删除，字段分组随实体级联清理）
    for entity_id in TEST_ENTITY_IDS:
        _delete_quiet(client, f"/api/v1/assets/entities/{entity_id}")

    # 4) 清理测试物理对象及其残留绑定
    for entity_id in ("ent_product", "ent_trade_exec"):
        try:
            resp = client.get(
                f"/api/v1/assets/entities/{entity_id}/bindings", headers=admin
            )
            if resp.status_code == 200:
                for binding in resp.json():
                    if binding.get("object_id") in TEST_OBJECT_IDS:
                        _delete_quiet(
                            client,
                            f"/api/v1/assets/entities/{entity_id}/bindings/{binding['binding_id']}",
                        )
        except Exception:  # noqa: BLE001
            pass
    for obj_id in TEST_OBJECT_IDS:
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}")

    # 5) 若本次测试创建了临时 ClickHouse 数据源则回收
    if _STATE.get("created_ck_datasource"):
        _delete_quiet(client, f"/api/v1/meta/datasources/{CK_DS_ID}")
        _STATE["created_ck_datasource"] = False


def _create_entity(client: httpx.Client, entity_id: str, entity_name: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/assets/entities",
        headers=_headers(client, "admin"),
        json={
            "entity_id": entity_id,
            "entity_name": entity_name,
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
            "business_key_type": "STRING",
            "domain_id": "dom_product",
            "description": "Phase 10A E2E 专用测试实体",
            "is_active": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _create_pg_object(
    client: httpx.Client, obj_id: str, obj_name: str, sql_template: str
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/meta/objects",
        headers=_headers(client, "admin"),
        json={
            "obj_id": obj_id,
            "obj_name": obj_name,
            "obj_desc": "Phase 10A E2E 专用物理对象",
            "table_name": "e2e_test_object",
            "sql_template": sql_template,
            "grain": "PRODUCT",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        _cleanup_fixtures(http_client)
        try:
            yield http_client
        finally:
            _cleanup_fixtures(http_client)


# ---------------------------------------------------------------------------
# 场景 1：RBAC 权限守卫
# ---------------------------------------------------------------------------


def test_01_rbac_guard_blocks_mgr_a_asset_writes(client: httpx.Client) -> None:
    mgr = _headers(client, "mgr_a")
    rules_resp = client.get("/api/v1/assets/business-rules", headers=mgr)
    assert rules_resp.status_code == 403, rules_resp.text

    entity_resp = client.post(
        "/api/v1/assets/entities",
        headers=mgr,
        json={
            "entity_id": "ent_p10a_e2e_forbidden",
            "entity_name": "越权测试实体",
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
        },
    )
    assert entity_resp.status_code == 403, entity_resp.text

    admin = _headers(client, "admin")
    assert client.get("/api/v1/assets/business-rules", headers=admin).status_code == 200
    assert client.get("/api/v1/assets/entities", headers=admin).status_code == 200


# ---------------------------------------------------------------------------
# 场景 2：实体新建、编辑、字段分组维护与引用防呆删除
# ---------------------------------------------------------------------------


def test_02_entity_lifecycle_groups_and_reference_guard(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    created = _create_entity(client, TEST_ENTITY_ID, "测试信用债")
    assert created["entity_id"] == TEST_ENTITY_ID
    assert created["entity_name"] == "测试信用债"

    updated = client.put(
        f"/api/v1/assets/entities/{TEST_ENTITY_ID}",
        headers=admin,
        json={"entity_name": "测试信用债（已编辑）", "description": "E2E 编辑后描述"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["entity_name"] == "测试信用债（已编辑）"

    # 创建两个字段分组：基本信息 / 信用风险
    groups: list[dict[str, Any]] = []
    for group_name, keywords, sort_order in (
        ("基本信息", ["基本信息", "债券概况"], 1),
        ("信用风险", ["信用风险", "评级"], 2),
    ):
        response = client.post(
            f"/api/v1/assets/entities/{TEST_ENTITY_ID}/groups",
            headers=admin,
            json={
                "group_name": group_name,
                "trigger_keywords": keywords,
                "sort_order": sort_order,
                "description": f"Phase 10A E2E {group_name} 分组",
            },
        )
        assert response.status_code == 200, response.text
        groups.append(response.json())
    basic_group_id = groups[0]["group_id"]
    listed_groups = client.get(
        f"/api/v1/assets/entities/{TEST_ENTITY_ID}/groups", headers=admin
    )
    assert listed_groups.status_code == 200
    assert [item["group_name"] for item in listed_groups.json()] == [
        "基本信息",
        "信用风险",
    ]

    # 挂接语义字段到该实体
    pool_resp = client.post(
        "/api/v1/meta/pools",
        headers=admin,
        json={
            "pool_id": POOL_ID,
            "pool_name": "债券面值",
            "pool_desc": "Phase 10A E2E 语义字段",
            "data_type": "NUMBER",
            "unit": "元",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["票面金额"],
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "scope_type": "SHARED_POOL",
            "entity_id": TEST_ENTITY_ID,
            "group_id": basic_group_id,
            "ai_visible": True,
            "is_join_only": False,
            "column_comment": "债券面值",
        },
    )
    assert pool_resp.status_code == 200, pool_resp.text

    # 快照即时包含新增字段分组（基本信息 / 信用风险）
    snapshot_groups = _snapshot(client).get("field_groups") or []
    assert {
        (item.get("entity_id"), item.get("group_name")) for item in snapshot_groups
    } >= {
        (TEST_ENTITY_ID, "基本信息"),
        (TEST_ENTITY_ID, "信用风险"),
    }

    # 仍被语义字段引用时删除实体返回 409 并列出引用项
    blocked = client.delete(f"/api/v1/assets/entities/{TEST_ENTITY_ID}", headers=admin)
    assert blocked.status_code == 409, blocked.text
    detail = str(blocked.json().get("detail", ""))
    assert POOL_ID in detail
    assert "语义字段" in detail

    # 清理语义字段引用后实体成功删除（字段分组随之级联清理）
    assert client.delete(f"/api/v1/meta/pools/{POOL_ID}", headers=admin).status_code == 200
    deleted = client.delete(f"/api/v1/assets/entities/{TEST_ENTITY_ID}", headers=admin)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["success"] is True
    assert client.get(f"/api/v1/assets/entities/{TEST_ENTITY_ID}", headers=admin).status_code == 404


# ---------------------------------------------------------------------------
# 场景 3：单轨实体关系自动向下派生物理关联（同库且无跨库边）
# ---------------------------------------------------------------------------


def test_03_entity_relation_derives_same_datasource_object_relation(
    client: httpx.Client,
) -> None:
    admin = _headers(client, "admin")
    _ensure_ck_datasource(client)

    _create_entity(client, SRC_ENTITY_ID, "Phase10A E2E 派生源实体")
    _create_entity(client, TGT_ENTITY_ID, "Phase10A E2E 派生目标实体")

    _create_pg_object(
        client,
        OBJ_SRC_ID,
        "E2E 派生源对象",
        "SELECT prod_code /*产品代码*/, prod_name /*产品名称*/ FROM dwd_prod_info",
    )
    _create_pg_object(
        client,
        OBJ_TGT_ID,
        "E2E 派生目标对象",
        "SELECT prod_code /*产品代码*/, trade_date /*交易日期*/, "
        "holding_share /*持仓份额*/ FROM dws_prod_val_daily",
    )
    ck_obj = client.post(
        "/api/v1/meta/objects",
        headers=admin,
        json={
            "obj_id": OBJ_TGT_CK_ID,
            "obj_name": "E2E 跨库 CK 目标对象",
            "obj_desc": "用于验证派生同步绝不产生跨库物理边",
            "table_name": "dwd_trade_execution",
            "sql_template": (
                "SELECT exec_id /*成交编号*/, prod_code /*产品代码*/, "
                "trade_date /*交易日期*/, side /*买卖方向*/ FROM dwd_trade_execution"
            ),
            "grain": "EXEC",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": CK_DS_ID,
        },
    )
    assert ck_obj.status_code == 200, ck_obj.text

    bindings = (
        (SRC_ENTITY_ID, OBJ_SRC_ID, "ANCHOR", "prod_code"),
        (TGT_ENTITY_ID, OBJ_TGT_ID, "ANCHOR", "prod_code"),
        (TGT_ENTITY_ID, OBJ_TGT_CK_ID, "ANCHOR", "prod_code"),
    )
    for entity_id, object_id, role, key_col in bindings:
        response = client.post(
            f"/api/v1/assets/entities/{entity_id}/bindings",
            headers=admin,
            json={
                "object_id": object_id,
                "binding_role": role,
                "business_key_col": key_col,
            },
        )
        assert response.status_code == 200, response.text

    relation_resp = client.post(
        "/api/v1/assets/entity-relations",
        headers=admin,
        json={
            "source_entity_id": SRC_ENTITY_ID,
            "target_entity_id": TGT_ENTITY_ID,
            "cardinality": "1:N",
            "join_type": "LEFT",
            "relation_label": E2E_RELATION_LABEL,
            "trigger_keywords": ["估值归属"],
            "join_keys": [{"source_key": "产品代码", "target_key": "产品代码"}],
            "time_align_mode": "NONE",
            "is_active": True,
        },
    )
    assert relation_resp.status_code == 200, relation_resp.text
    relation_id = relation_resp.json()["relation_id"]

    # 底层 meta_object_relation 自动同步生成同库物理关联边
    rows_raw = _psql_meta(
        "SELECT r.edge_id, r.left_obj_id, r.right_obj_id, r.join_keys::text, "
        "COALESCE(o1.datasource_id, ''), COALESCE(o2.datasource_id, '') "
        "FROM meta_object_relation r "
        "LEFT JOIN meta_data_object o1 ON o1.obj_id = r.left_obj_id "
        "LEFT JOIN meta_data_object o2 ON o2.obj_id = r.right_obj_id "
        f"WHERE r.derived_from_entity_relation_id = '{relation_id}' "
        "ORDER BY r.edge_id"
    )
    rows = [line.split("|") for line in rows_raw.splitlines() if line.strip()]
    assert len(rows) == 1, rows_raw
    _edge_id, left_obj_id, right_obj_id, join_keys_text, left_ds, right_ds = rows[0]
    assert left_obj_id == OBJ_SRC_ID
    assert right_obj_id == OBJ_TGT_ID
    assert json.loads(join_keys_text) == [
        {"left_field": "prod_code", "right_field": "prod_code"}
    ]
    assert left_ds == right_ds == "ds_default_pg"
    assert OBJ_TGT_CK_ID not in {left_obj_id, right_obj_id}

    # 全库派生边均不得跨物理数据源
    cross_count = _psql_meta(
        "SELECT COUNT(*) FROM meta_object_relation r "
        "JOIN meta_data_object o1 ON o1.obj_id = r.left_obj_id "
        "JOIN meta_data_object o2 ON o2.obj_id = r.right_obj_id "
        "WHERE r.derived_from_entity_relation_id IS NOT NULL "
        "  AND o1.datasource_id <> o2.datasource_id"
    )
    assert cross_count == "0", f"存在跨库派生边：{cross_count}"

    # 删除关系后派生边自动清理
    deleted = client.delete(
        f"/api/v1/assets/entity-relations/{relation_id}", headers=admin
    )
    assert deleted.status_code == 200, deleted.text
    remain = _psql_meta(
        "SELECT COUNT(*) FROM meta_object_relation "
        f"WHERE derived_from_entity_relation_id = '{relation_id}'"
    )
    assert remain == "0"


# ---------------------------------------------------------------------------
# 场景 4：防重名物理列智能导入预检
# ---------------------------------------------------------------------------


def test_04_import_preview_dedup_and_join_only_recommendations(
    client: httpx.Client,
) -> None:
    admin = _headers(client, "admin")

    # 同实体快照表挂载在 ent_product 下：prod_code 应推荐 BIND_SECONDARY
    _create_pg_object(
        client,
        OBJ_SNAPSHOT_ID,
        "E2E 产品快照对象",
        "SELECT prod_code /*产品代码*/, holding_share /*持仓份额*/, "
        "holding_share AS id /*技术主键*/, holding_share AS biz_new_metric /*全新指标*/ "
        "FROM dws_prod_val_daily",
    )
    snapshot_bind = client.post(
        "/api/v1/assets/entities/ent_product/bindings",
        headers=admin,
        json={
            "object_id": OBJ_SNAPSHOT_ID,
            "binding_role": "SNAPSHOT",
            "business_key_col": "prod_code",
            "grain_cols": ["trade_date"],
        },
    )
    assert snapshot_bind.status_code == 200, snapshot_bind.text

    preview_resp = client.post(
        f"/api/v1/meta/objects/{OBJ_SNAPSHOT_ID}/import-preview", headers=admin
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    by_col = {item["physical_col"]: item for item in preview.get("columns") or []}
    assert by_col["prod_code"]["action"] == "BIND_SECONDARY", by_col["prod_code"]
    assert by_col["prod_code"].get("recommended_action") in (None, "BIND_SECONDARY")
    assert by_col["prod_code"]["pool_id"] == "pool_prod_code"
    assert by_col["prod_code"]["action"] != "CREATE_NEW"
    assert by_col["biz_new_metric"]["action"] == "CREATE_NEW"

    # 跨实体事件表挂载在 ent_trade_exec 下：prod_code 外键应推荐 MARK_JOIN_ONLY
    _create_pg_object(
        client,
        OBJ_EVENT_ID,
        "E2E 逐笔成交事件对象",
        "SELECT prod_code /*产品代码*/, prod_code AS exec_id /*成交编号*/, "
        "holding_share /*成交金额*/ FROM dws_prod_val_daily",
    )
    event_bind = client.post(
        "/api/v1/assets/entities/ent_trade_exec/bindings",
        headers=admin,
        json={
            "object_id": OBJ_EVENT_ID,
            "binding_role": "ANCHOR",
            "business_key_col": "exec_id",
            "grain_cols": ["exec_id"],
        },
    )
    assert event_bind.status_code == 200, event_bind.text

    event_preview_resp = client.post(
        f"/api/v1/meta/objects/{OBJ_EVENT_ID}/import-preview", headers=admin
    )
    assert event_preview_resp.status_code == 200, event_preview_resp.text
    event_by_col = {
        item["physical_col"]: item
        for item in event_preview_resp.json().get("columns") or []
    }
    assert event_by_col["prod_code"]["action"] == "MARK_JOIN_ONLY", event_by_col["prod_code"]
    assert event_by_col["prod_code"]["ai_visible"] is False
    assert event_by_col["prod_code"]["is_join_only"] is True


# ---------------------------------------------------------------------------
# 场景 5：业务口径与规则 CRUD 及快照同步
# ---------------------------------------------------------------------------


def test_05_business_rules_crud_and_snapshot_sync(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    named_resp = client.post(
        "/api/v1/assets/business-rules",
        headers=admin,
        json={
            "rule_id": RULE_NAMED_ID,
            "rule_name": "E2E 命名筛选规则",
            "rule_type": "NAMED_FILTER",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["E2E筛选", "测试筛选"],
            "filter_expr_json": {
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_prod_type", "op": "EQ", "value": ["权益"]}
                ],
            },
            "rule_prompt_text": "仅筛选权益类产品（Phase 10A E2E）。",
            "is_active": True,
        },
    )
    assert named_resp.status_code == 200, named_resp.text

    scope_resp = client.post(
        "/api/v1/assets/business-rules",
        headers=admin,
        json={
            "rule_id": RULE_SCOPE_ID,
            "rule_name": "E2E 实体默认口径",
            "rule_type": "DEFAULT_SCOPE",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["E2E最新交易日"],
            "filter_expr_json": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "rule_prompt_text": "未指定日期时默认锁定最新交易日（Phase 10A E2E）。",
            "is_active": True,
        },
    )
    assert scope_resp.status_code == 200, scope_resp.text

    listed = client.get(
        "/api/v1/assets/business-rules",
        headers=admin,
        params={"rule_type": "NAMED_FILTER"},
    )
    assert listed.status_code == 200, listed.text
    assert any(item["rule_id"] == RULE_NAMED_ID for item in listed.json())

    snapshot = _snapshot(client)
    assert "field_groups" in snapshot and "business_rules" in snapshot

    groups = {item["group_id"]: item for item in snapshot.get("field_groups") or []}
    assert {"grp_prod_basic", "grp_prod_val", "grp_prod_risk"} <= set(groups)
    assert groups["grp_prod_val"]["entity_id"] == "ent_product"

    rules = {item["rule_id"]: item for item in snapshot.get("business_rules") or []}
    assert {RULE_NAMED_ID, RULE_SCOPE_ID} <= set(rules)
    assert rules[RULE_NAMED_ID]["rule_type"] == "NAMED_FILTER"
    assert rules[RULE_SCOPE_ID]["rule_type"] == "DEFAULT_SCOPE"
    assert "rule_active_prod" in rules

    fields = snapshot.get("pools") or snapshot.get("fields") or []
    field_map = {item["pool_id"]: item for item in fields}
    assert "pool_prod_code" in field_map
    assert "group_id" in field_map["pool_prod_code"]
    assert "ai_visible" in field_map["pool_prod_code"]
    assert "is_join_only" in field_map["pool_prod_code"]

    # 规则删除后快照即时移除
    assert (
        client.delete(f"/api/v1/assets/business-rules/{RULE_NAMED_ID}", headers=admin).status_code
        == 200
    )
    snapshot_after = _snapshot(client)
    rule_ids_after = {item["rule_id"] for item in snapshot_after.get("business_rules") or []}
    assert RULE_NAMED_ID not in rule_ids_after
    assert RULE_SCOPE_ID in rule_ids_after


# ---------------------------------------------------------------------------
# 场景 6：旧路由/前序能力零退化、前端静态资源与隔离边界
# ---------------------------------------------------------------------------


def test_06_frontend_static_assets_and_isolation_boundaries(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    # 前序核心资产接口可用
    assert client.get("/api/v1/assets/entities/ent_product", headers=admin).status_code == 200
    assert client.get("/api/v1/mapping/overview", headers=admin).status_code == 200
    assert client.get("/api/v1/meta/objects", headers=admin).status_code == 200

    # 前端静态资源正常加载（首页 + 构建产物 JS/CSS）
    index_resp = httpx.get(f"{BASE_URL}/", timeout=10.0, trust_env=False)
    assert index_resp.status_code == 200, index_resp.text[:300]
    html = index_resp.text
    assert "<html" in html.lower() and "<script" in html.lower()
    asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
    assert asset_paths, f"index.html 未引用构建产物：{html[:500]}"
    for asset in asset_paths:
        asset_resp = httpx.get(f"{BASE_URL}{asset}", timeout=15.0, trust_env=False)
        assert asset_resp.status_code == 200, f"静态资源 {asset} 加载失败"
        assert len(asset_resp.content) > 1000, f"静态资源 {asset} 内容异常为空"

    # cokeai / cokesandbox 依然零数据库与 Redis 直连，网络隔离边界保持不变
    cokeai_net = _run_cmd(
        ["docker", "inspect", "cokeai", "--format", "{{json .NetworkSettings.Networks}}"],
        timeout=30,
    )
    assert cokeai_net.returncode == 0, cokeai_net.stderr
    cokeai_networks = json.loads(cokeai_net.stdout.strip())
    assert len(cokeai_networks) == 1, cokeai_networks
    assert next(iter(cokeai_networks)).endswith("internal_ai_net")

    prohibited_script = """
import json, os, socket
keys = [
    key for key in os.environ
    if key.startswith(('POSTGRES_', 'META_DB_', 'WH_', 'REDIS_URL', 'MYSQL_', 'CLICKHOUSE_'))
]
result = {'env_keys': keys}
for host, port in [('postgres', 5432), ('redis', 6379), ('mysql-risk', 3306), ('clickhouse-trade', 8123)]:
    try:
        conn = socket.create_connection((host, port), timeout=1)
        conn.close()
        result[host] = 'connected'
    except Exception:
        result[host] = 'blocked'
print(json.dumps(result))
"""
    for container in ("cokeai", "cokesandbox"):
        proc = _docker_exec(container, prohibited_script)
        assert proc.returncode == 0, proc.stderr
        outcome = json.loads(proc.stdout.strip().splitlines()[-1])
        assert outcome.get("env_keys") == [], (container, outcome)
        for host in ("postgres", "redis", "mysql-risk", "clickhouse-trade"):
            assert outcome.get(host) == "blocked", (container, outcome)

    sandbox_net = _run_cmd(
        ["docker", "inspect", "cokesandbox", "--format", "{{json .NetworkSettings.Networks}}"],
        timeout=30,
    )
    assert sandbox_net.returncode == 0, sandbox_net.stderr
    sandbox_networks = json.loads(sandbox_net.stdout.strip())
    assert len(sandbox_networks) == 1
    sandbox_net_name = next(iter(sandbox_networks))
    internal = _run_cmd(
        ["docker", "network", "inspect", sandbox_net_name, "--format", "{{.Internal}}"],
        timeout=30,
    )
    assert internal.returncode == 0, internal.stderr
    assert internal.stdout.strip().lower() == "true"
