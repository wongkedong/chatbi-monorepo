"""Phase 7A Task 2 验收测试：业务实体、实体关系与物理映射反查 API。

覆盖 DoD：
1. 非管理员调用 /api/v1/assets/* 与 /api/v1/mapping/overview 均返回 403；
2. 同一对实体（资管产品 → 机构主体）间创建 托管于 / 发行于 两条独立角色关系（含触发词），
   支持查询 / 更新 / 删除，非法关系配置返回 400；关系变更触发血缘刷新与 cokeai 快照热同步；
3. /api/v1/mapping/overview 准确返回按数据源分组的物理对象映射汇总，并精准识别孤立物理对象。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.database import close_pools, get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.services import meta_service

ADMIN_HEADERS = build_auth_headers("admin")
MGR_HEADERS = build_auth_headers("mgr_a")

FAKE_CK_DS_ID = "ds_ck_phase7a_api"
ORPHAN_PG_OBJECT = "obj_orphan_phase7a_pg"
ORPHAN_CK_OBJECT = "obj_orphan_phase7a_ck"
TEMP_ENTITY_ID = "ent_phase7a_api_tmp"


def _seed_api_fixtures() -> None:
    """准备映射反查夹具：PG 孤立对象 + 伪造 CK 数据源及其孤立对象。"""
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'clickhouse', '127.0.0.1', 8123, 'trade_ck', 'ck_ro', "
            " 'placeholder', %s, FALSE, 'ACTIVE')",
            (FAKE_CK_DS_ID, "Phase7A CK 反查测试源", Jsonb({})),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, '未绑定任何实体的 PG 孤立物理对象', 'dwd_prod_info', "
            " 'SELECT prod_name, risk_level FROM dwd_prod_info', 'PRODUCT', 10, NULL, "
            " NULL, 'ACTIVE', 'dom_product', 'ds_default_pg')",
            (ORPHAN_PG_OBJECT, "PG 孤立物理对象"),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, '未绑定任何实体的 CK 孤立物理对象', 'dwd_trade_execution', "
            " 'SELECT * FROM dwd_trade_execution', 'EXEC', 10, NULL, NULL, 'ACTIVE', "
            " 'dom_product', %s)",
            (ORPHAN_CK_OBJECT, "CK 孤立物理对象", FAKE_CK_DS_ID),
        )
        # 为字典计数验证临时绑定标准字典
        conn.execute(
            "UPDATE meta_field_pool SET dict_id = 'dict_prod_type' "
            "WHERE pool_id = 'pool_prod_name'"
        )
        conn.commit()
    finally:
        conn.close()


def _cleanup_entity_relations_and_entity(client: TestClient) -> None:
    relations = client.get("/api/v1/assets/entity-relations").json()
    if isinstance(relations, list):
        for item in relations:
            if item.get("relation_label") in {"托管于", "发行于"}:
                client.delete(f"/api/v1/assets/entity-relations/{item['relation_id']}")
    if client.get(f"/api/v1/assets/entities/{TEMP_ENTITY_ID}").status_code == 200:
        client.delete(f"/api/v1/assets/entities/{TEMP_ENTITY_ID}")


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
    init_all()
    _seed_api_fixtures()
    with TestClient(app, headers=ADMIN_HEADERS) as client:
        try:
            yield client
        finally:
            _cleanup_entity_relations_and_entity(client)
            init_all()
            close_pools()


# ---------------------------------------------------------------------------
# DoD 1：非管理员访问 /api/v1/assets/* 与 /api/v1/mapping/overview 均返回 403
# ---------------------------------------------------------------------------


def test_non_admin_requests_return_403(prepared_stack: TestClient) -> None:
    endpoints: list[tuple[str, str, dict[str, Any] | None]] = [
        ("get", "/api/v1/assets/entities", None),
        (
            "post",
            "/api/v1/assets/entities",
            {
                "entity_id": "ent_forbidden",
                "entity_name": "越权实体",
                "entity_type": "MASTER",
                "business_key_name": "产品代码",
            },
        ),
        ("get", "/api/v1/assets/entities/ent_product", None),
        ("put", "/api/v1/assets/entities/ent_product", {"description": "越权修改"}),
        ("delete", "/api/v1/assets/entities/ent_product", None),
        ("get", "/api/v1/assets/entities/ent_product/bindings", None),
        (
            "post",
            "/api/v1/assets/entities/ent_product/bindings",
            {
                "object_id": "obj_prod_valuation",
                "binding_role": "SNAPSHOT",
                "business_key_col": "prod_code",
            },
        ),
        ("get", "/api/v1/assets/entity-relations", None),
        (
            "post",
            "/api/v1/assets/entity-relations",
            {
                "source_entity_id": "ent_product",
                "target_entity_id": "ent_org",
                "relation_label": "越权关系",
                "join_keys": [{"source_key": "prod_code", "target_key": "org_code"}],
            },
        ),
        ("get", "/api/v1/mapping/overview", None),
    ]
    for method, url, body in endpoints:
        response = prepared_stack.request(
            method.upper(), url, json=body, headers=MGR_HEADERS
        )
        assert response.status_code == 403, (
            f"非管理员 {method.upper()} {url} 应返回 403，实际 {response.status_code}: {response.text}"
        )

    # 同路径管理员身份可正常访问（验证权限体系本身生效）
    assert prepared_stack.get("/api/v1/assets/entities").status_code == 200
    assert prepared_stack.get("/api/v1/mapping/overview").status_code == 200


# ---------------------------------------------------------------------------
# 实体 CRUD、分桶视图与绑定管理（1:N 防呆复用 Task 1 校验）
# ---------------------------------------------------------------------------


def test_entity_crud_buckets_and_binding_management(prepared_stack: TestClient) -> None:
    listed = prepared_stack.get("/api/v1/assets/entities")
    assert listed.status_code == 200
    entities = {item["entity_id"]: item for item in listed.json()}
    assert {"ent_product", "ent_manager", "ent_limit", "ent_org", "ent_security", "ent_trade_exec"} <= set(entities)

    # 分桶视图：ent_product 在 PG 下 1 个 ANCHOR + 2 个 SNAPSHOT
    product = prepared_stack.get("/api/v1/assets/entities/ent_product")
    assert product.status_code == 200
    detail = product.json()
    buckets = {bucket["datasource_id"]: bucket for bucket in detail["datasource_buckets"]}
    pg_bucket = buckets["ds_default_pg"]
    assert pg_bucket["dialect"] == "postgres"
    assert [item["object_id"] for item in pg_bucket["anchor"]] == ["obj_prod_master"]
    assert {item["object_id"] for item in pg_bucket["snapshots"]} == {
        "obj_prod_valuation",
        "obj_prod_perf",
    }
    assert all(item["health_status"] is not None for item in pg_bucket["anchor"])

    # 创建临时实体
    create_resp = prepared_stack.post(
        "/api/v1/assets/entities",
        json={
            "entity_id": TEMP_ENTITY_ID,
            "entity_name": "Phase7A 临时实体",
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
            "business_key_type": "STRING",
            "domain_id": "dom_product",
            "description": "Task 2 CRUD 验收",
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    created = create_resp.json()
    assert created["entity_id"] == TEMP_ENTITY_ID
    assert created["datasource_buckets"] == []

    # 重复创建返回 400
    duplicate = prepared_stack.post(
        "/api/v1/assets/entities",
        json={
            "entity_id": TEMP_ENTITY_ID,
            "entity_name": "重复实体",
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
        },
    )
    assert duplicate.status_code == 400

    # 更新实体
    updated = prepared_stack.put(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}",
        json={"entity_name": "Phase7A 临时实体（已更新）", "description": "更新后的描述"},
    )
    assert updated.status_code == 200
    assert updated.json()["entity_name"] == "Phase7A 临时实体（已更新）"

    # 绑定第 1 个 ANCHOR
    first_bind = prepared_stack.post(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings",
        json={
            "object_id": "obj_prod_master",
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
            "grain_cols": [],
        },
    )
    assert first_bind.status_code == 200, first_bind.text
    first_binding = first_bind.json()
    assert first_binding["binding_role"] == "ANCHOR"
    assert first_binding["datasource_id"] == "ds_default_pg"
    assert first_binding["object_name"] == "产品主数据"

    # 同实体同源第 2 个 ANCHOR 被 400 拦截
    second_anchor = prepared_stack.post(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings",
        json={
            "object_id": "obj_prod_valuation",
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
        },
    )
    assert second_anchor.status_code == 400
    assert "ANCHOR" in second_anchor.json()["detail"]

    # 缺业务键列对象绑定被 400 拦截（孤立 PG 对象无 prod_code）
    missing_key = prepared_stack.post(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings",
        json={
            "object_id": ORPHAN_PG_OBJECT,
            "binding_role": "SNAPSHOT",
            "business_key_col": "prod_code",
        },
    )
    assert missing_key.status_code == 400

    # 修改角色：将已有绑定降级为 SNAPSHOT 后，可再挂载新的 ANCHOR
    updated_binding = prepared_stack.put(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings/{first_binding['binding_id']}",
        json={"binding_role": "SNAPSHOT"},
    )
    assert updated_binding.status_code == 200
    assert updated_binding.json()["binding_role"] == "SNAPSHOT"

    new_anchor = prepared_stack.post(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings",
        json={
            "object_id": "obj_prod_valuation",
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
            "grain_cols": ["trade_date"],
        },
    )
    assert new_anchor.status_code == 200, new_anchor.text
    anchor_binding = new_anchor.json()
    assert anchor_binding["binding_role"] == "ANCHOR"
    assert anchor_binding["grain_cols"] == ["trade_date"]

    # 详情按数据源分桶返回 ANCHOR / SNAPSHOT
    detail_resp = prepared_stack.get(f"/api/v1/assets/entities/{TEMP_ENTITY_ID}")
    assert detail_resp.status_code == 200
    temp_buckets = detail_resp.json()["datasource_buckets"]
    assert len(temp_buckets) == 1
    assert [item["object_id"] for item in temp_buckets[0]["anchor"]] == ["obj_prod_valuation"]
    assert [item["object_id"] for item in temp_buckets[0]["snapshots"]] == ["obj_prod_master"]

    # 解绑（路径参数）与解绑（query 参数）
    del_resp = prepared_stack.delete(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings/{first_binding['binding_id']}"
    )
    assert del_resp.status_code == 200
    del_query = prepared_stack.delete(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings",
        params={"binding_id": anchor_binding["binding_id"]},
    )
    assert del_query.status_code == 200

    # 删除不存在的绑定返回 404
    missing_del = prepared_stack.delete(
        f"/api/v1/assets/entities/{TEMP_ENTITY_ID}/bindings/{anchor_binding['binding_id']}"
    )
    assert missing_del.status_code == 404

    # 删除临时实体
    entity_del = prepared_stack.delete(f"/api/v1/assets/entities/{TEMP_ENTITY_ID}")
    assert entity_del.status_code == 200
    assert entity_del.json()["success"] is True
    assert prepared_stack.get(f"/api/v1/assets/entities/{TEMP_ENTITY_ID}").status_code == 404


# ---------------------------------------------------------------------------
# DoD 2：同对实体多角色关系（托管于 / 发行于）+ 触发词 + 热同步
# ---------------------------------------------------------------------------


def test_multi_role_entity_relations_and_return_codes(
    prepared_stack: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_calls: list[str] = []

    async def _fake_notify() -> bool:
        sync_calls.append("reload")
        return True

    monkeypatch.setattr(meta_service, "notify_ai_index_changed", _fake_notify)

    custody_payload = {
        "source_entity_id": "ent_product",
        "target_entity_id": "ent_org",
        "cardinality": "N:1",
        "join_type": "LEFT",
        "relation_label": "托管于",
        "trigger_keywords": ["托管", "托管行"],
        "join_keys": [
            {"source_key": "custodian_code", "target_key": "org_code"}
        ],
        "join_keys_json": [
            {"source_key": "custodian_code", "target_key": "org_code"}
        ],
        "time_align_mode": "NONE",
    }
    custody = prepared_stack.post("/api/v1/assets/entity-relations", json=custody_payload)
    assert custody.status_code == 200, custody.text
    custody_data = custody.json()
    custody_id = custody_data["relation_id"]
    assert custody_data["relation_label"] == "托管于"
    assert custody_data["trigger_keywords"] == ["托管", "托管行"]
    assert custody_data["source_entity_id"] == "ent_product"
    assert custody_data["target_entity_id"] == "ent_org"
    assert custody_data["join_keys"] == [
        {"source_key": "custodian_code", "target_key": "org_code"}
    ]
    assert custody_data["source_entity_name"] == "资管产品"
    assert custody_data["target_entity_name"] == "机构主体"

    issue_payload = {
        "source_entity_id": "ent_product",
        "target_entity_id": "ent_org",
        "cardinality": "N:1",
        "relation_label": "发行于",
        "trigger_keywords": ["发行", "发行人"],
        "join_keys_json": json_dumps([{"source_key": "issuer_code", "target_key": "org_code"}]),
    }
    issue = prepared_stack.post("/api/v1/assets/entity-relations", json=issue_payload)
    assert issue.status_code == 200, issue.text
    issue_data = issue.json()
    issue_id = issue_data["relation_id"]
    assert issue_data["relation_label"] == "发行于"
    assert issue_data["trigger_keywords"] == ["发行", "发行人"]
    assert issue_id != custody_id

    # 同一对实体间并存两条独立角色关系
    listed = prepared_stack.get(
        "/api/v1/assets/entity-relations",
        params={"source_entity_id": "ent_product", "target_entity_id": "ent_org"},
    )
    assert listed.status_code == 200
    rows = listed.json()
    pair_labels = {item["relation_label"] for item in rows if item["relation_id"] in {custody_id, issue_id}}
    assert pair_labels == {"托管于", "发行于"}

    # 详情读取
    detail = prepared_stack.get(f"/api/v1/assets/entity-relations/{custody_id}")
    assert detail.status_code == 200
    assert detail.json()["trigger_keywords"] == ["托管", "托管行"]

    # 更新触发词与基数
    updated = prepared_stack.put(
        f"/api/v1/assets/entity-relations/{custody_id}",
        json={
            "trigger_keywords": ["托管", "托管行", "托管人"],
            "cardinality": "1:N",
            "time_align_mode": "COMMON_WATERMARK",
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["trigger_keywords"] == ["托管", "托管行", "托管人"]
    assert updated.json()["cardinality"] == "1:N"
    assert updated.json()["time_align_mode"] == "COMMON_WATERMARK"

    # 关系变更后已触发 cokeai 快照热同步
    assert len(sync_calls) >= 3

    # 非法配置校验：基数非法 / 关联键为空 / 实体不存在 均返回 400
    bad_cardinality = prepared_stack.post(
        "/api/v1/assets/entity-relations",
        json={
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "M:1",
            "relation_label": "非法基数",
            "join_keys": [{"source_key": "a", "target_key": "b"}],
        },
    )
    assert bad_cardinality.status_code == 400

    empty_join_keys = prepared_stack.post(
        "/api/v1/assets/entity-relations",
        json={
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "1:N",
            "relation_label": "空关联键",
            "join_keys": [],
        },
    )
    assert empty_join_keys.status_code == 400

    missing_entity = prepared_stack.post(
        "/api/v1/assets/entity-relations",
        json={
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_not_exist",
            "cardinality": "1:N",
            "relation_label": "非法实体",
            "join_keys": [{"source_key": "a", "target_key": "b"}],
        },
    )
    assert missing_entity.status_code == 400

    # 删除两条关系
    assert prepared_stack.delete(f"/api/v1/assets/entity-relations/{custody_id}").status_code == 200
    assert prepared_stack.delete(f"/api/v1/assets/entity-relations/{issue_id}").status_code == 200
    assert prepared_stack.get(f"/api/v1/assets/entity-relations/{custody_id}").status_code == 404


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------------------
# DoD 3：物理映射反查总览（按数据源分组 + 孤立物理对象预警）
# ---------------------------------------------------------------------------


def test_mapping_overview_groups_and_orphan_detection(prepared_stack: TestClient) -> None:
    response = prepared_stack.get("/api/v1/mapping/overview")
    assert response.status_code == 200, response.text
    overview = response.json()

    assert overview["total_objects"] >= 5
    assert overview["orphan_count"] >= 2

    groups = {group["datasource_id"]: group for group in overview["datasources"]}
    assert "ds_default_pg" in groups
    assert FAKE_CK_DS_ID in groups

    pg_group = groups["ds_default_pg"]
    assert pg_group["dialect"] == "postgres"
    assert pg_group["ds_name"]
    pg_objects = {obj["obj_id"]: obj for obj in pg_group["objects"]}
    assert {"obj_prod_master", "obj_prod_valuation", "obj_prod_perf", ORPHAN_PG_OBJECT} <= set(pg_objects)

    master_obj = pg_objects["obj_prod_master"]
    assert master_obj["is_orphan"] is False
    bound_refs = {
        (ref["entity_id"], ref["binding_role"], ref["business_key_col"])
        for ref in master_obj["bound_entities"]
    }
    assert ("ent_product", "ANCHOR", "prod_code") in bound_refs
    assert master_obj["semantic_field_count"] >= 1
    assert master_obj["dictionary_count"] >= 1
    assert master_obj["health_status"]

    valuation_obj = pg_objects["obj_prod_valuation"]
    assert valuation_obj["is_orphan"] is False
    assert any(
        ref["entity_id"] == "ent_product" and ref["binding_role"] == "SNAPSHOT"
        for ref in valuation_obj["bound_entities"]
    )

    orphan_pg = pg_objects[ORPHAN_PG_OBJECT]
    assert orphan_pg["is_orphan"] is True
    assert orphan_pg["bound_entities"] == []

    ck_group = groups[FAKE_CK_DS_ID]
    assert ck_group["dialect"] == "clickhouse"
    ck_objects = {obj["obj_id"]: obj for obj in ck_group["objects"]}
    assert ORPHAN_CK_OBJECT in ck_objects
    assert ck_objects[ORPHAN_CK_OBJECT]["is_orphan"] is True
    assert ck_group["orphan_count"] == 1

    # PG 组孤立计数准确
    expected_pg_orphans = sum(1 for obj in pg_group["objects"] if obj["is_orphan"])
    assert pg_group["orphan_count"] == expected_pg_orphans
    assert expected_pg_orphans == 1

    # 按 datasource_id 过滤
    filtered = prepared_stack.get(
        "/api/v1/mapping/overview", params={"datasource_id": "ds_default_pg"}
    )
    assert filtered.status_code == 200
    filtered_data = filtered.json()
    assert [group["datasource_id"] for group in filtered_data["datasources"]] == ["ds_default_pg"]
    assert all(
        obj["datasource_id"] == "ds_default_pg"
        for group in filtered_data["datasources"]
        for obj in group["objects"]
    )
    assert filtered_data["total_objects"] == len(pg_group["objects"])
    assert filtered_data["orphan_count"] == expected_pg_orphans
