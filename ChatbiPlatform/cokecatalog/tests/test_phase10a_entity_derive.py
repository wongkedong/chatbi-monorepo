"""Phase 10A Task 1 验收测试：迁移幂等、实体完整生命周期、字段分组与单轨关系派生。

覆盖 DoD：
1. 重复执行 phase10a.sql 幂等无报错，默认字段分组、产品语义字段分组归属与 3 条示范业务规则入库；
2. 实体新建/编辑/删除（引用实体关系或语义字段时返回 409 并列出引用项），字段分组 CRUD 且
   删除分组仅将字段 group_id 置空；
3. 创建/更新/删除实体关系时自动派生同步同库 meta_object_relation（支持默认业务键与
   physical_override_json），绝不产生跨物理数据源边。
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
from app.db.init_seed import PHASE10A_MIGRATION_SQL, init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.services import meta_service

ADMIN_HEADERS = build_auth_headers("admin")

FAKE_CK_DS_ID = "ds_phase10a_fake_ck"
TEMP_OBJ_A = "obj_phase10a_master_tmp"
TEMP_OBJ_B = "obj_phase10a_val_tmp"
TEMP_OBJ_CK = "obj_phase10a_ck_tmp"

LIFE_ENT_A = "ent_phase10a_life_a"
LIFE_ENT_B = "ent_phase10a_life_b"
LIFE_GROUP_ID = "grp_phase10a_life_tmp"
LIFE_POOL_ID = "pool_phase10a_life_tmp"
LIFE_REL_ID = "rel_phase10a_life_tmp"

SRC_ENT = "ent_phase10a_src"
TGT_ENT = "ent_phase10a_tgt"
REL_DEFAULT_ID = "rel_phase10a_default"
REL_OVERRIDE_ID = "rel_phase10a_override"
REL_CROSS_ID = "rel_phase10a_cross"

ALL_TEMP_ENTITIES = (LIFE_ENT_A, LIFE_ENT_B, SRC_ENT, TGT_ENT)
ALL_TEMP_RELATIONS = (LIFE_REL_ID, REL_DEFAULT_ID, REL_OVERRIDE_ID, REL_CROSS_ID)


def _seed_temp_objects() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, 'Phase10A CK 测试源', 'clickhouse', '127.0.0.1', 8123, "
            " 'trade_ck', 'ck_ro', 'placeholder', %s, FALSE, 'ACTIVE') "
            "ON CONFLICT (ds_id) DO NOTHING",
            (FAKE_CK_DS_ID, Jsonb({})),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, 'Phase10A 产品主数据临时对象', '', 'dwd_prod_info', "
            " 'SELECT * FROM dwd_prod_info', 'PRODUCT', 100, NULL, NULL, 'ACTIVE', "
            " 'dom_product', 'ds_default_pg') ON CONFLICT (obj_id) DO NOTHING",
            (TEMP_OBJ_A,),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, 'Phase10A 产品估值临时对象', '', 'dws_prod_val_daily', "
            " 'SELECT * FROM dws_prod_val_daily', 'PRODUCT_DATE', 101, NULL, NULL, "
            " 'ACTIVE', 'dom_product', 'ds_default_pg') ON CONFLICT (obj_id) DO NOTHING",
            (TEMP_OBJ_B,),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, 'Phase10A CK 临时对象', '', 'dwd_trade_execution', "
            " 'SELECT 1 AS prod_code', 'EXEC', 102, NULL, NULL, 'ACTIVE', "
            " 'dom_product', %s) ON CONFLICT (obj_id) DO NOTHING",
            (TEMP_OBJ_CK, FAKE_CK_DS_ID),
        )
        conn.commit()
    finally:
        conn.close()


def _cleanup_temp_data() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM meta_join_edge WHERE derived_from_entity_relation_id = ANY(%s)",
            (list(ALL_TEMP_RELATIONS),),
        )
        conn.execute(
            "DELETE FROM meta_entity_relation WHERE relation_id = ANY(%s) "
            "OR source_entity_id = ANY(%s) OR target_entity_id = ANY(%s)",
            (
                list(ALL_TEMP_RELATIONS),
                list(ALL_TEMP_ENTITIES),
                list(ALL_TEMP_ENTITIES),
            ),
        )
        conn.execute(
            "DELETE FROM meta_field_pool WHERE pool_id = %s", (LIFE_POOL_ID,)
        )
        conn.execute(
            "DELETE FROM meta_field_group WHERE group_id = %s", (LIFE_GROUP_ID,)
        )
        conn.execute(
            "DELETE FROM meta_entity_object_binding WHERE entity_id = ANY(%s)",
            (list(ALL_TEMP_ENTITIES),),
        )
        conn.execute(
            "DELETE FROM meta_entity WHERE entity_id = ANY(%s)",
            (list(ALL_TEMP_ENTITIES),),
        )
        conn.execute(
            "DELETE FROM meta_data_object WHERE obj_id = ANY(%s)",
            ([TEMP_OBJ_A, TEMP_OBJ_B, TEMP_OBJ_CK],),
        )
        conn.execute("DELETE FROM meta_datasource WHERE ds_id = %s", (FAKE_CK_DS_ID,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
    init_all()
    _cleanup_temp_data()
    _seed_temp_objects()
    monkeypatch = pytest.MonkeyPatch()

    async def _fake_notify() -> bool:
        return True

    monkeypatch.setattr(meta_service, "notify_ai_index_changed", _fake_notify)
    with TestClient(app, headers=ADMIN_HEADERS) as client:
        try:
            yield client
        finally:
            monkeypatch.undo()
            _cleanup_temp_data()
            init_all()
            close_pools()


def _count(table: str, where: str = "", params: tuple[Any, ...] = ()) -> int:
    conn = get_meta_conn()
    try:
        sql = f"SELECT COUNT(*) AS cnt FROM {table}"
        if where:
            sql += f" WHERE {where}"
        return int(conn.execute(sql, params).fetchone()["cnt"])
    finally:
        conn.close()


def _columns(table: str) -> dict[str, dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT column_name, data_type, udt_name, column_default "
            "FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = %s",
            (table,),
        ).fetchall()
        return {row["column_name"]: dict(row) for row in rows}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DoD 1：迁移幂等、字段分组与示范业务规则
# ---------------------------------------------------------------------------


def test_phase10a_migration_tables_columns_and_seed_data() -> None:
    assert _count("meta_field_group", "group_id = ANY(%s)", (["grp_prod_basic", "grp_prod_val", "grp_prod_risk"],)) == 3
    assert _count("meta_business_rule") >= 3

    field_group_cols = _columns("meta_field_group")
    for column in (
        "group_id",
        "entity_id",
        "group_name",
        "trigger_keywords",
        "sort_order",
        "description",
    ):
        assert column in field_group_cols, f"meta_field_group 缺少列 {column}"
    assert field_group_cols["trigger_keywords"]["udt_name"] == "_text"

    rule_cols = _columns("meta_business_rule")
    for column in (
        "rule_id",
        "rule_name",
        "rule_type",
        "domain_id",
        "entity_id",
        "trigger_keywords",
        "filter_expr_json",
        "rule_prompt_text",
        "is_active",
        "updated_at",
    ):
        assert column in rule_cols, f"meta_business_rule 缺少列 {column}"
    assert rule_cols["filter_expr_json"]["data_type"] == "jsonb"

    pool_cols = _columns("meta_field_pool")
    assert "group_id" in pool_cols
    assert "ai_visible" in pool_cols
    assert "is_join_only" in pool_cols

    relation_cols = _columns("meta_entity_relation")
    assert relation_cols["physical_override_json"]["data_type"] == "jsonb"

    conn = get_meta_conn()
    try:
        groups = {
            row["group_id"]: row
            for row in conn.execute(
                "SELECT * FROM meta_field_group WHERE entity_id = 'ent_product' "
                "ORDER BY sort_order"
            ).fetchall()
        }
        assert set(groups) == {"grp_prod_basic", "grp_prod_val", "grp_prod_risk"}
        assert groups["grp_prod_basic"]["group_name"] == "基本信息"
        assert groups["grp_prod_val"]["group_name"] == "估值与持仓"
        assert groups["grp_prod_val"]["trigger_keywords"] == ["估值", "净值", "持仓"]
        assert groups["grp_prod_risk"]["group_name"] == "风险指标"
        assert groups["grp_prod_risk"]["trigger_keywords"] == ["风险", "风控", "回撤"]

        pools = {
            row["pool_id"]: row
            for row in conn.execute(
                "SELECT pool_id, group_id, ai_visible, is_join_only "
                "FROM meta_field_pool ORDER BY pool_id"
            ).fetchall()
        }
        assert pools["pool_prod_code"]["group_id"] == "grp_prod_basic"
        assert pools["pool_prod_name"]["group_id"] == "grp_prod_basic"
        assert pools["pool_prod_type"]["group_id"] == "grp_prod_basic"
        assert pools["pool_risk_level"]["group_id"] == "grp_prod_basic"
        assert pools["pool_manager_name"]["group_id"] == "grp_prod_basic"
        assert pools["pool_trade_date"]["group_id"] == "grp_prod_val"
        assert pools["pool_holding_share"]["group_id"] == "grp_prod_val"
        assert pools["pool_nav"]["group_id"] == "grp_prod_val"
        assert pools["pool_aum"]["group_id"] == "grp_prod_val"
        assert pools["pool_calc_nav"]["group_id"] == "grp_prod_val"
        assert pools["pool_return_1m"]["group_id"] == "grp_prod_risk"
        assert pools["pool_return_ytd"]["group_id"] == "grp_prod_risk"
        assert pools["pool_max_drawdown"]["group_id"] == "grp_prod_risk"
        assert all(bool(row["ai_visible"]) for row in pools.values())
        assert all(not bool(row["is_join_only"]) for row in pools.values())
        assert all(row["group_id"] for row in pools.values())

        rules = {
            row["rule_id"]: row
            for row in conn.execute("SELECT * FROM meta_business_rule").fetchall()
        }
        assert {"rule_active_prod", "rule_latest_trade_date", "rule_ytd_convention"} <= set(rules)
        assert rules["rule_active_prod"]["rule_type"] == "NAMED_FILTER"
        assert rules["rule_latest_trade_date"]["rule_type"] == "DEFAULT_SCOPE"
        assert rules["rule_ytd_convention"]["rule_type"] == "TERM_CONVENTION"
        assert "存续产品" in rules["rule_active_prod"]["trigger_keywords"]
        assert rules["rule_active_prod"]["rule_prompt_text"]
        assert isinstance(rules["rule_active_prod"]["filter_expr_json"], dict)
        assert bool(rules["rule_active_prod"]["is_active"])
    finally:
        conn.close()

    # 直接重复执行迁移脚本两次：无报错且不产生重复数据
    for _ in range(2):
        conn = get_meta_conn()
        try:
            conn.execute(PHASE10A_MIGRATION_SQL.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

    assert _count("meta_field_group", "group_id = ANY(%s)", (["grp_prod_basic", "grp_prod_val", "grp_prod_risk"],)) == 3
    assert _count("meta_business_rule") == 3


# ---------------------------------------------------------------------------
# DoD 2：实体完整生命周期、引用拦截与字段分组 CRUD
# ---------------------------------------------------------------------------


def test_entity_crud_reference_guard_and_field_groups(
    prepared_stack: TestClient,
) -> None:
    # 非存在业务域拦截
    bad_domain = prepared_stack.post(
        "/api/v1/assets/entities",
        json={
            "entity_id": LIFE_ENT_A,
            "entity_name": "非法域实体",
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
            "domain_id": "dom_not_exist",
        },
    )
    assert bad_domain.status_code == 400
    assert "业务域不存在" in bad_domain.json()["detail"]

    # 新建两个实体
    for entity_id, name in ((LIFE_ENT_A, "Phase10A 生命周期A"), (LIFE_ENT_B, "Phase10A 生命周期B")):
        created = prepared_stack.post(
            "/api/v1/assets/entities",
            json={
                "entity_id": entity_id,
                "entity_name": name,
                "entity_type": "MASTER",
                "business_key_name": "产品代码",
                "business_key_type": "STRING",
                "domain_id": "dom_product",
                "description": "Phase10A Task1 生命周期验收",
            },
        )
        assert created.status_code == 200, created.text
        assert created.json()["entity_id"] == entity_id
        assert created.json()["domain_id"] == "dom_product"

    # 重复 entity_id 返回 400
    duplicate = prepared_stack.post(
        "/api/v1/assets/entities",
        json={
            "entity_id": LIFE_ENT_A,
            "entity_name": "重复实体",
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
            "domain_id": "dom_product",
        },
    )
    assert duplicate.status_code == 400

    # 编辑实体
    updated = prepared_stack.put(
        f"/api/v1/assets/entities/{LIFE_ENT_A}",
        json={"entity_name": "Phase10A 生命周期A（已编辑）", "description": "编辑成功"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["entity_name"] == "Phase10A 生命周期A（已编辑）"

    # 字段分组 CRUD
    created_group = prepared_stack.post(
        f"/api/v1/assets/entities/{LIFE_ENT_A}/groups",
        json={
            "group_id": LIFE_GROUP_ID,
            "group_name": "临时主题分组",
            "trigger_keywords": ["临时", "主题", "临时"],
            "sort_order": 9,
            "description": "字段分组 CRUD 验收",
        },
    )
    assert created_group.status_code == 200, created_group.text
    group_data = created_group.json()
    assert group_data["group_id"] == LIFE_GROUP_ID
    assert group_data["entity_id"] == LIFE_ENT_A
    assert group_data["trigger_keywords"] == ["临时", "主题"]

    duplicate_group = prepared_stack.post(
        f"/api/v1/assets/entities/{LIFE_ENT_A}/groups",
        json={
            "group_id": LIFE_GROUP_ID,
            "group_name": "重复分组",
        },
    )
    assert duplicate_group.status_code == 400

    listed_groups = prepared_stack.get(f"/api/v1/assets/entities/{LIFE_ENT_A}/groups")
    assert listed_groups.status_code == 200
    assert [item["group_id"] for item in listed_groups.json()] == [LIFE_GROUP_ID]

    updated_group = prepared_stack.put(
        f"/api/v1/assets/entities/{LIFE_ENT_A}/groups/{LIFE_GROUP_ID}",
        json={
            "group_name": "临时主题分组（已编辑）",
            "trigger_keywords": ["更新触发词"],
            "sort_order": 2,
        },
    )
    assert updated_group.status_code == 200, updated_group.text
    assert updated_group.json()["group_name"] == "临时主题分组（已编辑）"
    assert updated_group.json()["trigger_keywords"] == ["更新触发词"]
    assert updated_group.json()["sort_order"] == 2

    # 语义字段归入该分组，删除分组后字段保留且 group_id 置空
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, lock_level, is_time_axis, "
            " synonyms, status, domain_id, entity_id, group_id) "
            "VALUES (%s, '生命周期临时字段', '', 'STRING', 'SOFT', FALSE, '{}', "
            " 'ACTIVE', 'dom_product', %s, %s)",
            (LIFE_POOL_ID, LIFE_ENT_A, LIFE_GROUP_ID),
        )
        conn.commit()
    finally:
        conn.close()

    deleted_group = prepared_stack.delete(
        f"/api/v1/assets/entities/{LIFE_ENT_A}/groups/{LIFE_GROUP_ID}"
    )
    assert deleted_group.status_code == 200, deleted_group.text
    assert deleted_group.json()["success"] is True

    conn = get_meta_conn()
    try:
        field_row = conn.execute(
            "SELECT pool_id, group_id FROM meta_field_pool WHERE pool_id = %s",
            (LIFE_POOL_ID,),
        ).fetchone()
    finally:
        conn.close()
    assert field_row is not None, "删除字段分组不得级联删除语义字段"
    assert field_row["group_id"] is None
    assert prepared_stack.get(f"/api/v1/assets/entities/{LIFE_ENT_A}/groups").json() == []

    missing_group = prepared_stack.delete(
        f"/api/v1/assets/entities/{LIFE_ENT_A}/groups/{LIFE_GROUP_ID}"
    )
    assert missing_group.status_code == 404

    # 创建实体关系后删除实体被 409 拦截并列出引用项
    rel_resp = prepared_stack.post(
        "/api/v1/assets/entity-relations",
        json={
            "relation_id": LIFE_REL_ID,
            "source_entity_id": LIFE_ENT_A,
            "target_entity_id": LIFE_ENT_B,
            "cardinality": "1:N",
            "relation_label": "生命周期引用关系",
            "join_keys": [{"source_key": "prod_code", "target_key": "prod_code"}],
        },
    )
    assert rel_resp.status_code == 200, rel_resp.text

    blocked_by_relation = prepared_stack.delete(
        f"/api/v1/assets/entities/{LIFE_ENT_A}"
    )
    assert blocked_by_relation.status_code == 409
    detail = blocked_by_relation.json()["detail"]
    assert "实体关系" in detail
    assert LIFE_REL_ID in detail

    # 解除关系但保留语义字段 -> 仍返回 409 且列出语义字段
    assert (
        prepared_stack.delete(f"/api/v1/assets/entity-relations/{LIFE_REL_ID}").status_code
        == 200
    )
    blocked_by_field = prepared_stack.delete(f"/api/v1/assets/entities/{LIFE_ENT_A}")
    assert blocked_by_field.status_code == 409
    field_detail = blocked_by_field.json()["detail"]
    assert "语义字段" in field_detail
    assert LIFE_POOL_ID in field_detail

    # 清理语义字段后实体可正常删除
    conn = get_meta_conn()
    try:
        conn.execute("DELETE FROM meta_field_pool WHERE pool_id = %s", (LIFE_POOL_ID,))
        conn.commit()
    finally:
        conn.close()
    assert prepared_stack.delete(f"/api/v1/assets/entities/{LIFE_ENT_A}").status_code == 200
    assert prepared_stack.delete(f"/api/v1/assets/entities/{LIFE_ENT_B}").status_code == 200
    assert prepared_stack.get(f"/api/v1/assets/entities/{LIFE_ENT_A}").status_code == 404


# ---------------------------------------------------------------------------
# DoD 3：单轨关系自动派生同步（默认业务键 + 物理列覆盖，绝不跨库）
# ---------------------------------------------------------------------------


def _create_entity_via_api(client: TestClient, entity_id: str, entity_name: str) -> None:
    resp = client.post(
        "/api/v1/assets/entities",
        json={
            "entity_id": entity_id,
            "entity_name": entity_name,
            "entity_type": "MASTER",
            "business_key_name": "产品代码",
            "business_key_type": "STRING",
            "domain_id": "dom_product",
        },
    )
    assert resp.status_code == 200, resp.text


def _derived_edges(relation_id: str) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT r.*, o1.datasource_id AS left_ds, o2.datasource_id AS right_ds "
            "FROM meta_object_relation r "
            "LEFT JOIN meta_data_object o1 ON o1.obj_id = r.left_obj_id "
            "LEFT JOIN meta_data_object o2 ON o2.obj_id = r.right_obj_id "
            "WHERE r.derived_from_entity_relation_id = %s ORDER BY r.edge_id",
            (relation_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def test_entity_relation_derives_same_datasource_object_relation(
    prepared_stack: TestClient,
) -> None:
    _create_entity_via_api(prepared_stack, SRC_ENT, "Phase10A 派生源实体")
    _create_entity_via_api(prepared_stack, TGT_ENT, "Phase10A 派生目标实体")

    # 通过 API 挂载 PG ANCHOR（服务层会真实校验物理列与类型）
    src_bind = prepared_stack.post(
        f"/api/v1/assets/entities/{SRC_ENT}/bindings",
        json={
            "object_id": TEMP_OBJ_A,
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
        },
    )
    assert src_bind.status_code == 200, src_bind.text
    tgt_bind = prepared_stack.post(
        f"/api/v1/assets/entities/{TGT_ENT}/bindings",
        json={
            "object_id": TEMP_OBJ_B,
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
        },
    )
    assert tgt_bind.status_code == 200, tgt_bind.text

    # 目标实体额外挂载一个 CK 数据源对象，用于验证绝不派生跨库边
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_entity_object_binding "
            "(entity_id, object_id, datasource_id, binding_role, business_key_col, "
            " grain_cols_json) VALUES (%s, %s, %s, 'ANCHOR', 'prod_code', %s)",
            (TGT_ENT, TEMP_OBJ_CK, FAKE_CK_DS_ID, Jsonb([])),
        )
        conn.commit()
    finally:
        conn.close()

    # 1) 默认业务键关系：逻辑键为实体业务键名称，自动解析为物理列 prod_code
    default_rel = prepared_stack.post(
        "/api/v1/assets/entity-relations",
        json={
            "relation_id": REL_DEFAULT_ID,
            "source_entity_id": SRC_ENT,
            "target_entity_id": TGT_ENT,
            "cardinality": "1:N",
            "join_type": "LEFT",
            "relation_label": "产品估值归属",
            "join_keys": [{"source_key": "产品代码", "target_key": "产品代码"}],
        },
    )
    assert default_rel.status_code == 200, default_rel.text
    assert default_rel.json()["physical_override_json"] == {}

    edges = _derived_edges(REL_DEFAULT_ID)
    assert len(edges) == 1, f"应仅派生同库一条物理对象关系，实际：{edges}"
    edge = edges[0]
    assert edge["left_obj_id"] == TEMP_OBJ_A
    assert edge["right_obj_id"] == TEMP_OBJ_B
    assert edge["cardinality"] == "1:N"
    assert edge["join_type"] == "LEFT"
    assert edge["relation_label"] == "产品估值归属"
    assert edge["join_keys"] == [{"left_field": "prod_code", "right_field": "prod_code"}]
    assert edge["left_ds"] == edge["right_ds"] == "ds_default_pg"

    # 全库所有派生边均不得跨物理数据源，且不涉及 CK 对象
    conn = get_meta_conn()
    try:
        cross_rows = conn.execute(
            "SELECT r.edge_id FROM meta_object_relation r "
            "JOIN meta_data_object o1 ON o1.obj_id = r.left_obj_id "
            "JOIN meta_data_object o2 ON o2.obj_id = r.right_obj_id "
            "WHERE r.derived_from_entity_relation_id IS NOT NULL "
            "  AND o1.datasource_id <> o2.datasource_id"
        ).fetchall()
        assert cross_rows == []
        ck_derived = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_object_relation "
            "WHERE derived_from_entity_relation_id = %s "
            "  AND (left_obj_id = %s OR right_obj_id = %s)",
            (REL_DEFAULT_ID, TEMP_OBJ_CK, TEMP_OBJ_CK),
        ).fetchone()["cnt"]
        assert int(ck_derived) == 0
    finally:
        conn.close()

    # 2) 更新关系：指定 physical_override_json 物理列覆盖配对并再次同步
    override_payload = {
        "ds_default_pg": [
            {"source_field": "manager_name", "target_field": "manager_id"}
        ]
    }
    override_rel = prepared_stack.put(
        f"/api/v1/assets/entity-relations/{REL_DEFAULT_ID}",
        json={
            "relation_id": REL_DEFAULT_ID,
            "cardinality": "N:1",
            "relation_label": "产品估值归属（覆盖）",
            "physical_override_json": override_payload,
        },
    )
    assert override_rel.status_code == 200, override_rel.text
    assert override_rel.json()["physical_override_json"] == override_payload

    updated_edges = _derived_edges(REL_DEFAULT_ID)
    assert len(updated_edges) == 1
    assert updated_edges[0]["left_obj_id"] == TEMP_OBJ_A
    assert updated_edges[0]["right_obj_id"] == TEMP_OBJ_B
    assert updated_edges[0]["cardinality"] == "N:1"
    assert updated_edges[0]["relation_label"] == "产品估值归属（覆盖）"
    assert updated_edges[0]["join_keys"] == [
        {"left_field": "manager_name", "right_field": "manager_id"}
    ]
    assert updated_edges[0]["left_ds"] == "ds_default_pg"
    assert updated_edges[0]["right_ds"] == "ds_default_pg"

    # 3) 删除实体关系后派生边自动清理
    deleted = prepared_stack.delete(
        f"/api/v1/assets/entity-relations/{REL_DEFAULT_ID}"
    )
    assert deleted.status_code == 200, deleted.text
    assert _derived_edges(REL_DEFAULT_ID) == []

    # 4) 源实体仅 PG 绑定、目标实体仅 CK 绑定时无共同数据源 -> 绝不产生跨库边
    ck_entity = "ent_phase10a_ck_only"
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_entity "
            "(entity_id, entity_name, entity_type, business_key_name, "
            " business_key_type, domain_id, is_active) "
            "VALUES (%s, 'Phase10A 仅CK实体', 'MASTER', '产品代码', 'STRING', "
            " 'dom_product', TRUE) ON CONFLICT (entity_id) DO NOTHING",
            (ck_entity,),
        )
        conn.execute(
            "INSERT INTO meta_entity_object_binding "
            "(entity_id, object_id, datasource_id, binding_role, business_key_col, "
            " grain_cols_json) VALUES (%s, %s, %s, 'ANCHOR', 'prod_code', %s) "
            "ON CONFLICT (entity_id, object_id) DO NOTHING",
            (ck_entity, TEMP_OBJ_CK, FAKE_CK_DS_ID, Jsonb([])),
        )
        conn.commit()
    finally:
        conn.close()
    try:
        cross_rel = prepared_stack.post(
            "/api/v1/assets/entity-relations",
            json={
                "relation_id": REL_CROSS_ID,
                "source_entity_id": SRC_ENT,
                "target_entity_id": ck_entity,
                "cardinality": "1:N",
                "relation_label": "跨库关系不应派生",
                "join_keys": [{"source_key": "prod_code", "target_key": "prod_code"}],
            },
        )
        assert cross_rel.status_code == 200, cross_rel.text
        assert _derived_edges(REL_CROSS_ID) == []
        assert (
            prepared_stack.delete(f"/api/v1/assets/entity-relations/{REL_CROSS_ID}").status_code
            == 200
        )
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "DELETE FROM meta_entity_object_binding WHERE entity_id = %s",
                (ck_entity,),
            )
            conn.execute("DELETE FROM meta_entity WHERE entity_id = %s", (ck_entity,))
            conn.commit()
        finally:
            conn.close()
