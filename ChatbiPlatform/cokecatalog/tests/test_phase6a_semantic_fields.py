"""Phase 6A Task 3 验收测试：禁 SELECT * 三方言注释展开与语义字段一键导入。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers as auth_headers
from app.services import ai_client, meta_service, sql_expander

MYSQL_DS_ID = "ds_mysql_risk"
CK_DS_ID = "ds_ck_trade"


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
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
            "extra_params_json": {"charset": "utf8mb4"},
            "is_default": False,
            "status": "ACTIVE",
        }
    )
    meta_service.create_datasource(
        {
            "ds_id": CK_DS_ID,
            "ds_name": "ClickHouse 高频交易流水模拟库",
            "dialect": "clickhouse",
            "host": settings.CLICKHOUSE_TRADE_HOST,
            "port": settings.CLICKHOUSE_TRADE_HTTP_PORT,
            "database_name": settings.CLICKHOUSE_TRADE_DB,
            "username": settings.CLICKHOUSE_TRADE_RO_USER,
            "password": settings.CLICKHOUSE_TRADE_RO_PASSWORD,
            "extra_params_json": {},
            "is_default": False,
            "status": "ACTIVE",
        }
    )
    with TestClient(app, headers=auth_headers("admin")) as client:
        try:
            yield client
        finally:
            # 清理本模块动态创建的语义字段并同步 cokeai 快照，避免污染后续测试模块
            init_all()
            ds_manager.close_all_pools()
            try:
                asyncio.run(
                    ai_client.reload_index(meta_service.get_full_snapshot())
                )
            except Exception:  # noqa: BLE001
                pass


def _col_map(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item["physical_col"]): item for item in payload.get("columns") or []
    }


# ---------------------------------------------------------------------------
# DoD 1：含 SELECT * 的 SQL 调用正式保存接口必须 400 拦截
# ---------------------------------------------------------------------------


def test_select_star_save_is_blocked_with_400(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")

    star_create = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": "obj_p6a_star_create",
            "obj_name": "星号拦截对象",
            "table_name": "dws_prod_val_daily",
            "sql_template": "SELECT * FROM dws_prod_val_daily",
            "grain": "PRODUCT_DATE",
        },
        headers=headers,
    )
    assert star_create.status_code == 400, star_create.text
    detail = star_create.json()["detail"]
    assert "SELECT *" in detail
    assert "自动展开" in detail or "显式字段" in detail

    alias_star = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": "obj_p6a_star_alias",
            "obj_name": "t.* 拦截对象",
            "table_name": "dws_prod_val_daily",
            "sql_template": "SELECT t.* FROM dws_prod_val_daily t",
            "grain": "PRODUCT_DATE",
        },
        headers=headers,
    )
    assert alias_star.status_code == 400, alias_star.text

    explicit = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": "obj_p6a_update_guard",
            "obj_name": "更新拦截对象",
            "table_name": "dws_prod_val_daily",
            "sql_template": (
                "SELECT prod_code /*产品代码*/, holding_share /*持仓份额*/ "
                "FROM dws_prod_val_daily"
            ),
            "grain": "PRODUCT_DATE",
        },
        headers=headers,
    )
    assert explicit.status_code == 200, explicit.text
    star_update = client.put(
        "/api/v1/meta/objects/obj_p6a_update_guard",
        json={"sql_template": "SELECT * FROM dws_prod_val_daily"},
        headers=headers,
    )
    assert star_update.status_code == 400, star_update.text
    assert "SELECT *" in star_update.json()["detail"]

    # 递归子查询 t.* 同样被识别
    assert sql_expander.detect_select_star(
        "SELECT * FROM (SELECT t.* FROM dws_prod_val_daily t) x", "postgres"
    ) is True
    # COUNT(*) 不应被误判为 SELECT *
    assert sql_expander.detect_select_star(
        "SELECT prod_code, COUNT(*) AS cnt FROM dws_prod_val_daily GROUP BY prod_code",
        "postgres",
    ) is False


# ---------------------------------------------------------------------------
# DoD 2：PG / MySQL / CK 的 SELECT * 展开并带 /*注释*/
# ---------------------------------------------------------------------------


def test_inspect_and_expand_three_dialects(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")

    pg_resp = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": "ds_default_pg",
            "sql_definition": "SELECT * FROM dws_prod_val_daily",
        },
        headers=headers,
    )
    assert pg_resp.status_code == 200, pg_resp.text
    pg_data = pg_resp.json()
    assert pg_data["has_star"] is True
    assert "prod_code /*产品代码*/" in pg_data["expanded_sql"]
    assert "trade_date /*交易日期*/" in pg_data["expanded_sql"]
    assert "holding_share /*持仓份额*/" in pg_data["expanded_sql"]
    pg_cols = _col_map(pg_data)
    assert pg_cols["prod_code"]["comment"] == "产品代码"
    assert pg_cols["prod_code"]["inferred_type"] == "STRING"
    assert pg_cols["prod_code"]["suggested_role"] == "DIMENSION"
    assert pg_cols["holding_share"]["comment"] == "持仓份额"
    assert pg_cols["holding_share"]["inferred_type"] == "NUMERIC"
    assert pg_cols["holding_share"]["suggested_role"] == "METRIC"
    assert {"prod_code", "trade_date", "holding_share", "nav", "aum", "manager_id"} <= set(
        pg_cols
    )

    mysql_resp = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": MYSQL_DS_ID,
            "sql_definition": "SELECT * FROM dwd_issuer_info",
        },
        headers=headers,
    )
    assert mysql_resp.status_code == 200, mysql_resp.text
    mysql_data = mysql_resp.json()
    assert mysql_data["has_star"] is True
    assert "issuer_id /*发行人编号*/" in mysql_data["expanded_sql"]
    assert "issuer_name /*发行人名称*/" in mysql_data["expanded_sql"]
    assert "contact_phone /*联系人手机号*/" in mysql_data["expanded_sql"]
    mysql_cols = _col_map(mysql_data)
    assert mysql_cols["issuer_id"]["comment"] == "发行人编号"
    assert mysql_cols["ext_rating"]["comment"] == "外部评级"
    assert mysql_cols["issuer_id"]["suggested_role"] == "DIMENSION"

    ck_resp = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": CK_DS_ID,
            "sql_definition": "SELECT * FROM dwd_trade_execution",
        },
        headers=headers,
    )
    assert ck_resp.status_code == 200, ck_resp.text
    ck_data = ck_resp.json()
    assert ck_data["has_star"] is True
    assert "exec_id /*成交编号*/" in ck_data["expanded_sql"]
    assert "trade_amount /*成交金额*/" in ck_data["expanded_sql"]
    assert "trader_phone /*交易员手机号*/" in ck_data["expanded_sql"]
    ck_cols = _col_map(ck_data)
    assert ck_cols["prod_code"]["comment"] == "产品代码"
    assert ck_cols["trade_amount"]["comment"] == "成交金额"
    assert ck_cols["trade_amount"]["inferred_type"] == "NUMERIC"
    assert ck_cols["trade_amount"]["suggested_role"] == "METRIC"
    assert {"exec_id", "prod_code", "trade_amount", "trader_phone"} <= set(ck_cols)

    # 显式 SQL：提取自带块注释/行注释并返回 has_star=False
    explicit = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": "ds_default_pg",
            "sql_definition": (
                "SELECT prod_code /*自定义产品代码*/, holding_share -- 人工持仓份额\n"
                "FROM dws_prod_val_daily"
            ),
        },
        headers=headers,
    )
    assert explicit.status_code == 200, explicit.text
    explicit_data = explicit.json()
    assert explicit_data["has_star"] is False
    explicit_cols = _col_map(explicit_data)
    assert explicit_cols["prod_code"]["comment"] == "自定义产品代码"
    assert explicit_cols["holding_share"]["comment"] == "人工持仓份额"
    assert explicit_cols["holding_share"]["inferred_type"] == "NUMERIC"

    # 仅 ADMIN 可调用
    forbidden = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": "ds_default_pg",
            "sql_definition": "SELECT * FROM dws_prod_val_daily",
        },
        headers=auth_headers("mgr_a"),
    )
    assert forbidden.status_code == 403


# ---------------------------------------------------------------------------
# DoD 3：保存展开后显式 SQL -> 一键导入 LOCAL_FIELD 语义字段与主映射
# ---------------------------------------------------------------------------


def test_save_expanded_sql_and_import_semantic_fields(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    headers = auth_headers("admin")
    expanded_resp = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": "ds_default_pg",
            "sql_definition": "SELECT * FROM dws_prod_val_daily",
        },
        headers=headers,
    )
    assert expanded_resp.status_code == 200, expanded_resp.text
    expanded_sql = expanded_resp.json()["expanded_sql"]

    created_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": "obj_p6a_semantic_val",
            "obj_name": "语义字段导入对象",
            "table_name": "dws_prod_val_daily",
            "sql_template": expanded_sql,
            "grain": "PRODUCT_DATE",
            "domain_id": "dom_product",
        },
        headers=headers,
    )
    assert created_obj.status_code == 200, created_obj.text

    imported = client.post(
        "/api/v1/meta/objects/obj_p6a_semantic_val/import-semantic-fields",
        headers=headers,
    )
    assert imported.status_code == 200, imported.text
    import_data = imported.json()
    assert import_data["imported_count"] == 6
    assert import_data["created_pools"] == 6
    assert import_data["created_mappings"] == 6
    assert len(import_data["columns"]) == 6

    pools_resp = client.get("/api/v1/meta/pools", headers=headers)
    assert pools_resp.status_code == 200
    local_pools = [
        item
        for item in pools_resp.json()
        if item.get("owner_object_id") == "obj_p6a_semantic_val"
    ]
    assert len(local_pools) == 6
    by_comment = {
        item["column_comment"]: item
        for item in local_pools
    }
    assert "产品代码" in by_comment
    assert "持仓份额" in by_comment
    assert "交易日期" in by_comment
    assert all(item["scope_type"] == "LOCAL_FIELD" for item in local_pools)
    code_pool = by_comment["产品代码"]
    assert code_pool["data_type"] == "STRING"
    share_pool = by_comment["持仓份额"]
    assert share_pool["data_type"] == "NUMBER"
    date_pool = by_comment["交易日期"]
    assert date_pool["data_type"] == "DATE"
    assert date_pool["is_time_axis"] is True

    mappings_resp = client.get("/api/v1/meta/mappings", headers=headers)
    assert mappings_resp.status_code == 200
    obj_mappings = [
        item
        for item in mappings_resp.json()
        if item["obj_id"] == "obj_p6a_semantic_val"
    ]
    assert len(obj_mappings) == 6
    assert {item["field_name"] for item in obj_mappings} == {
        "prod_code",
        "trade_date",
        "holding_share",
        "nav",
        "aum",
        "manager_id",
    }
    assert all(item["is_primary"] is True for item in obj_mappings)

    # 增量同步：不覆盖人工编辑的同义词
    edited = client.put(
        f"/api/v1/meta/pools/{code_pool['pool_id']}",
        json={"synonyms": ["人工维护的产品编码别名"]},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    sync_again = client.post(
        "/api/v1/meta/objects/obj_p6a_semantic_val/import-semantic-fields",
        headers=headers,
    )
    assert sync_again.status_code == 200, sync_again.text
    sync_data = sync_again.json()
    assert sync_data["created_pools"] == 0
    assert sync_data["synced_mappings"] == 6
    refreshed_pool = client.get(
        f"/api/v1/meta/pools/{code_pool['pool_id']}", headers=headers
    )
    # 字段池单条 GET 未注册时回查列表
    if refreshed_pool.status_code != 200:
        all_pools = client.get("/api/v1/meta/pools", headers=headers).json()
        refreshed_pool_data = next(
            item for item in all_pools if item["pool_id"] == code_pool["pool_id"]
        )
    else:
        refreshed_pool_data = refreshed_pool.json()
    assert refreshed_pool_data["synonyms"] == ["人工维护的产品编码别名"]

    # LOCAL_FIELD 升级/关联为 SHARED_POOL
    upgraded = client.put(
        f"/api/v1/meta/pools/{code_pool['pool_id']}",
        json={"scope_type": "SHARED_POOL"},
        headers=headers,
    )
    assert upgraded.status_code == 200, upgraded.text
    upgraded_data = upgraded.json()
    assert upgraded_data["scope_type"] == "SHARED_POOL"
    assert upgraded_data["owner_object_id"] is None

    # 非 ADMIN 不可调用一键导入
    forbidden = client.post(
        "/api/v1/meta/objects/obj_p6a_semantic_val/import-semantic-fields",
        headers=auth_headers("mgr_a"),
    )
    assert forbidden.status_code == 403

    # 服务层同样可验证 MySQL / CK 注释展开结果可落为语义字段
    mysql_expanded = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": MYSQL_DS_ID,
            "sql_definition": "SELECT * FROM dws_credit_exposure_daily",
        },
        headers=headers,
    )
    assert mysql_expanded.status_code == 200, mysql_expanded.text
    ck_expanded = client.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        json={
            "datasource_id": CK_DS_ID,
            "sql_definition": "SELECT * FROM dws_trade_flow_daily",
        },
        headers=headers,
    )
    assert ck_expanded.status_code == 200, ck_expanded.text
    assert "credit_exposure /*信用敞口*/" in mysql_expanded.json()["expanded_sql"]
    assert "inflow_amount /*资金流入*/" in ck_expanded.json()["expanded_sql"]
    assert "net_flow /*净流入*/" in ck_expanded.json()["expanded_sql"]
