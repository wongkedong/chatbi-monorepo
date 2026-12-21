"""Phase 5B Task 1 验收测试：关系结构化、跨库红线、解释拼装与批量建池。"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.models.dsl import QueryDSL
from app.security.auth import build_auth_headers as auth_headers
from app.services.sql_compiler import compile_sql
from app.services.sql_router import route_query

CK_DS_ID = "ds_phase5b_ck"
CK_OBJ_ID = "obj_phase5b_ck_test"
VAL_OBJ_ID = "obj_phase5b_val"
FLOW_OBJ_ID = "obj_phase5b_flow"
BATCH_POOL_IDS = [
    "pool_p5b_batch_aum",
    "pool_p5b_batch_nav",
    "pool_p5b_batch_share",
    "pool_p5b_batch_code",
    "pool_p5b_batch_date",
]


@pytest.fixture(scope="module", autouse=True)
def seeded_databases() -> Iterator[None]:
    init_all()
    yield
    init_all()


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(app, headers=auth_headers("admin")) as test_client:
        yield test_client


def _cleanup() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM meta_join_edge WHERE left_obj_id IN (%s, %s, %s) "
            "OR right_obj_id IN (%s, %s, %s)",
            (VAL_OBJ_ID, FLOW_OBJ_ID, CK_OBJ_ID, VAL_OBJ_ID, FLOW_OBJ_ID, CK_OBJ_ID),
        )
        conn.execute(
            "DELETE FROM meta_pool_mapping WHERE pool_id LIKE 'pool_p5b_%%'"
        )
        conn.execute("DELETE FROM meta_field_pool WHERE pool_id LIKE 'pool_p5b_%%'")
        conn.execute(
            "DELETE FROM meta_data_object WHERE obj_id IN (%s, %s, %s)",
            (VAL_OBJ_ID, FLOW_OBJ_ID, CK_OBJ_ID),
        )
        conn.execute("DELETE FROM meta_datasource WHERE ds_id = %s", (CK_DS_ID,))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DoD 1：PG 对象与 CK 对象跨库建关系返回 400 拦截
# ---------------------------------------------------------------------------


def test_01_cross_datasource_relation_rejected(client: TestClient) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'clickhouse', '127.0.0.1', 8123, 'chatbi_ck', "
            " 'ck_ro', '', %s, FALSE, 'ACTIVE') "
            "ON CONFLICT (ds_id) DO NOTHING",
            (CK_DS_ID, "Phase5B CK 测试数据源", Jsonb({})),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, "
            " layer_weight, latest_biz_date, status, domain_id, datasource_id) "
            "VALUES (%s, %s, '', 'ck_tbl', 'SELECT 1 AS prod_code', 'UNKNOWN', "
            " 10, NULL, 'ACTIVE', 'dom_product', %s) "
            "ON CONFLICT (obj_id) DO NOTHING",
            (CK_OBJ_ID, "CK 测试对象", CK_DS_ID),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        for path in ("/api/v1/meta/edges", "/api/v1/meta/relations"):
            response = client.post(
                path,
                json={
                    "left_obj_id": "obj_prod_valuation",
                    "right_obj_id": CK_OBJ_ID,
                    "cardinality": "1:1",
                    "join_keys": [
                        {"left_field": "prod_code", "right_field": "prod_code"}
                    ],
                },
            )
            assert response.status_code == 400, response.text
            assert "不支持跨物理数据源建立 JOIN 关系" in response.json()["detail"]
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "DELETE FROM meta_join_edge WHERE right_obj_id = %s", (CK_OBJ_ID,)
            )
            conn.execute(
                "DELETE FROM meta_data_object WHERE obj_id = %s", (CK_OBJ_ID,)
            )
            conn.execute("DELETE FROM meta_datasource WHERE ds_id = %s", (CK_DS_ID,))
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# DoD 2：N:M + COMMON_WATERMARK 自动拼装 join_explanations 人话解释
# ---------------------------------------------------------------------------


def test_02_auto_join_explanations_for_nm_common_watermark(
    client: TestClient,
) -> None:
    _cleanup()
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, "
            " layer_weight, latest_biz_date, rls_policy_key, status, domain_id) "
            "VALUES (%s, %s, '', 'dws_prod_val_daily', 'SELECT * FROM dws_prod_val_daily', "
            " 'PRODUCT_DATE', 2, %s, NULL, 'ACTIVE', 'dom_product')",
            (VAL_OBJ_ID, "产品日度估值表", date(2026, 12, 18)),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, "
            " layer_weight, latest_biz_date, rls_policy_key, status, domain_id) "
            "VALUES (%s, %s, '', 'dws_prod_flow_daily', 'SELECT * FROM dws_prod_flow_daily', "
            " 'PRODUCT_DATE_FLOW', 4, %s, NULL, 'ACTIVE', 'dom_product')",
            (FLOW_OBJ_ID, "产品申赎流水表", date(2026, 12, 18)),
        )
        pools = [
            (
                "pool_p5b_prod_code", "产品代码", "STRING", False, False,
                "ADDITIVE", "dom_product",
            ),
            (
                "pool_p5b_trade_date", "交易日期", "DATE", True, False,
                "ADDITIVE", "dom_product",
            ),
            (
                "pool_p5b_holding", "持仓份额", "NUMBER", False, False,
                "SEMI_ADDITIVE_LAST", "dom_product",
            ),
            (
                "pool_p5b_flow_amount", "申赎金额", "NUMBER", False, False,
                "ADDITIVE", "dom_product",
            ),
        ]
        for pool_id, pool_name, data_type, is_time_axis, is_primary, additivity, domain_id in pools:
            conn.execute(
                "INSERT INTO meta_field_pool "
                "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, "
                " is_time_axis, synonyms, status, domain_id, pool_kind, additivity) "
                "VALUES (%s, %s, '', %s, NULL, 'SOFT', %s, '{}', 'ACTIVE', %s, 'BASE', %s)",
                (pool_id, pool_name, data_type, is_time_axis, domain_id, additivity),
            )
        mappings = [
            ("pool_p5b_prod_code", VAL_OBJ_ID, "prod_code", True),
            ("pool_p5b_prod_code", FLOW_OBJ_ID, "prod_code", False),
            ("pool_p5b_trade_date", VAL_OBJ_ID, "trade_date", True),
            ("pool_p5b_trade_date", FLOW_OBJ_ID, "trade_date", False),
            ("pool_p5b_holding", VAL_OBJ_ID, "holding_share", True),
            ("pool_p5b_flow_amount", FLOW_OBJ_ID, "amount", True),
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
                "VALUES (%s, %s, %s, %s)",
                mappings,
            )
        conn.commit()
    finally:
        conn.close()

    created = client.post(
        "/api/v1/meta/relations",
        json={
            "left_obj_id": VAL_OBJ_ID,
            "right_obj_id": FLOW_OBJ_ID,
            "cardinality": "N:M",
            "join_type": "LEFT",
            "relation_label": "同日申赎流水",
            "time_align_mode": "COMMON_WATERMARK",
            "route_priority": "PREFERRED",
            "description": "估值与申赎流水按产品与交易日关联",
            "join_keys": [
                {"left_field": "prod_code", "right_field": "prod_code"},
                {"left_field": "trade_date", "right_field": "trade_date"},
            ],
        },
    )
    assert created.status_code == 200, created.text
    edge = created.json()
    assert edge["cardinality"] == "N:M"
    assert edge["join_type"] == "LEFT"
    assert edge["relation_label"] == "同日申赎流水"
    assert edge["time_align_mode"] == "COMMON_WATERMARK"
    assert edge["route_priority"] == "PREFERRED"

    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_p5b_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_p5b_holding", "agg": "SUM", "alias": "持仓份额"},
            {"pool_id": "pool_p5b_flow_amount", "agg": "SUM", "alias": "累计申赎金额"},
        ],
        time_range={"time_pool_id": "pool_p5b_trade_date", "type": "LATEST"},
        limit=100,
    )
    plan = route_query(dsl)
    assert not plan.is_downgraded
    assert set(plan.objects) == {VAL_OBJ_ID, FLOW_OBJ_ID}
    assert len(plan.joins) == 1
    assert plan.joins[0].cardinality == "N:M"

    result = compile_sql(dsl, plan, "admin")
    explanations = result.caliber_card["join_explanations"]
    assert len(explanations) == 1
    explanation = explanations[0]
    assert explanation["source_name"] == "产品日度估值表"
    assert explanation["target_name"] == "产品申赎流水表"
    assert explanation["cardinality"] == "N:M"
    assert explanation["join_type"] == "LEFT JOIN"
    assert explanation["relation_label"] == "同日申赎流水"
    assert explanation["join_keys"] == [
        "prod_code = prod_code",
        "trade_date = trade_date",
    ]
    assert explanation["anti_fanout_enabled"] is True
    assert explanation["time_align_mode"] == "COMMON_WATERMARK"
    human_text = explanation["human_text"]
    assert "多对多 · 左连接" in human_text
    assert "明细先聚合防重复计算" in human_text
    assert "公共交易日水位线对齐" in human_text

    _cleanup()


# ---------------------------------------------------------------------------
# DoD 3：批量建池接口原子落库，非管理员返回 403
# ---------------------------------------------------------------------------


def test_03_batch_create_pools_admin_only(client: TestClient) -> None:
    _cleanup()
    payload: dict[str, Any] = {
        "object_id": "obj_prod_valuation",
        "domain_id": "dom_product",
        "items": [
            {
                "physical_col": "aum",
                "pool_id": BATCH_POOL_IDS[0],
                "pool_name": "资产规模",
                "data_type": "NUMERIC",
                "agg_rule": "SEMI_ADDITIVE_LAST",
                "is_primary": True,
            },
            {
                "physical_col": "nav",
                "pool_id": BATCH_POOL_IDS[1],
                "pool_name": "单位净值",
                "data_type": "NUMERIC",
                "agg_rule": "SEMI_ADDITIVE_LAST",
                "is_primary": True,
            },
            {
                "physical_col": "holding_share",
                "pool_id": BATCH_POOL_IDS[2],
                "pool_name": "持仓份额",
                "data_type": "NUMERIC",
                "agg_rule": "SEMI_ADDITIVE_LAST",
                "is_primary": True,
            },
            {
                "physical_col": "prod_code",
                "pool_id": BATCH_POOL_IDS[3],
                "pool_name": "产品代码",
                "data_type": "STRING",
                "agg_rule": "ADDITIVE",
                "is_primary": True,
            },
            {
                "physical_col": "trade_date",
                "pool_id": BATCH_POOL_IDS[4],
                "pool_name": "交易日期",
                "data_type": "DATE",
                "agg_rule": "ADDITIVE",
                "is_primary": True,
            },
        ],
    }

    try:
        denied = client.post(
            "/api/v1/meta/objects/batch-create-pools",
            json=payload,
            headers=auth_headers("mgr_a"),
        )
        assert denied.status_code == 403, denied.text
        conn = get_meta_conn()
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_field_pool WHERE pool_id = ANY(%s)",
                (BATCH_POOL_IDS,),
            ).fetchone()["cnt"]
            assert count == 0
        finally:
            conn.close()

        response = client.post(
            "/api/v1/meta/objects/batch-create-pools",
            json=payload,
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["created_pools"] == 5
        assert data["created_mappings"] == 5
        assert data["skipped"] == []

        conn = get_meta_conn()
        try:
            pools = conn.execute(
                "SELECT * FROM meta_field_pool WHERE pool_id = ANY(%s)",
                (BATCH_POOL_IDS,),
            ).fetchall()
            assert len(pools) == 5
            pool_aum = next(p for p in pools if p["pool_id"] == BATCH_POOL_IDS[0])
            assert pool_aum["pool_name"] == "资产规模"
            assert pool_aum["additivity"] == "SEMI_ADDITIVE_LAST"
            mappings = conn.execute(
                "SELECT * FROM meta_pool_mapping WHERE pool_id = ANY(%s)",
                (BATCH_POOL_IDS,),
            ).fetchall()
            assert len(mappings) == 5
            assert all(m["obj_id"] == "obj_prod_valuation" for m in mappings)
        finally:
            conn.close()

        repeat = client.post(
            "/api/v1/meta/objects/batch-create-pools",
            json=payload,
        )
        assert repeat.status_code == 200, repeat.text
        repeated = repeat.json()
        assert repeated["created_pools"] == 0
        assert repeated["created_mappings"] == 0
        assert len(repeated["skipped"]) == 5
    finally:
        _cleanup()
