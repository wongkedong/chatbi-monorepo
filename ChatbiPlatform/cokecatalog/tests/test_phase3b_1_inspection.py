"""Phase 3B-1 Task 2 验收测试：三方言只读巡检、防风暴告警、指标与告警通道。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db import redis_client as redis_core
from app.db.database import close_pools, get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.security.crypto import decrypt_secret, encrypt_secret
from app.services import (
    im_adapter,
    inspection_service,
    lineage_service,
    subscription_service,
)

MYSQL_DS_ID = "ds_mysql_risk"
CK_DS_ID = "ds_ck_trade"


def _headers(user_id: str) -> dict[str, str]:
    return build_auth_headers(user_id)


def _insert_multidialect_metadata(conn: Any) -> None:
    """注册 MySQL/ClickHouse 真实只读数据源与健康数据对象（供全量巡检覆盖三方言）。"""
    settings = get_settings()
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM meta_data_object WHERE obj_id IN "
            "('obj_mysql_issuer', 'obj_mysql_exposure', 'obj_ck_execution', 'obj_ck_flow')"
        )
        cur.execute(
            "DELETE FROM meta_field_pool WHERE pool_id LIKE 'pool_inspect_mysql_%' "
            "OR pool_id LIKE 'pool_inspect_ck_%'"
        )
        cur.execute(
            "DELETE FROM meta_datasource WHERE ds_id IN (%s, %s)",
            (MYSQL_DS_ID, CK_DS_ID),
        )
        cur.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'mysql', %s, %s, %s, %s, %s, %s, FALSE, 'ACTIVE'), "
            "       (%s, %s, 'clickhouse', %s, %s, %s, %s, %s, %s, FALSE, 'ACTIVE')",
            (
                MYSQL_DS_ID,
                "MySQL 信用风险模拟库",
                settings.MYSQL_RISK_HOST,
                settings.MYSQL_RISK_PORT,
                settings.MYSQL_RISK_DB,
                settings.MYSQL_RISK_RO_USER,
                encrypt_secret(settings.MYSQL_RISK_RO_PASSWORD),
                Jsonb({}),
                CK_DS_ID,
                "ClickHouse 高频交易流水模拟库",
                settings.CLICKHOUSE_TRADE_HOST,
                settings.CLICKHOUSE_TRADE_HTTP_PORT,
                settings.CLICKHOUSE_TRADE_DB,
                settings.CLICKHOUSE_TRADE_RO_USER,
                encrypt_secret(settings.CLICKHOUSE_TRADE_RO_PASSWORD),
                Jsonb({}),
            ),
        )
        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, "
            " layer_weight, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, 'ACTIVE', 'dom_product', %s)",
            [
                (
                    "obj_mysql_issuer",
                    "MySQL 发行人信息",
                    "发行人基础信息与外部评级",
                    "dwd_issuer_info",
                    "SELECT * FROM dwd_issuer_info",
                    "ISSUER",
                    10,
                    MYSQL_DS_ID,
                ),
                (
                    "obj_mysql_exposure",
                    "MySQL 信用风险敞口日表",
                    "发行人每日信用风险敞口与 VaR",
                    "dws_credit_exposure_daily",
                    "SELECT * FROM dws_credit_exposure_daily",
                    "ISSUER_DATE",
                    20,
                    MYSQL_DS_ID,
                ),
                (
                    "obj_ck_execution",
                    "CK 逐笔成交明细",
                    "高频交易逐笔成交明细",
                    "dwd_trade_execution",
                    "SELECT * FROM dwd_trade_execution",
                    "EXEC",
                    10,
                    CK_DS_ID,
                ),
                (
                    "obj_ck_flow",
                    "CK 每日资金流汇总",
                    "交易台桌每日资金流入流出汇总",
                    "dws_trade_flow_daily",
                    "SELECT * FROM dws_trade_flow_daily",
                    "DESK_PROD_DATE",
                    20,
                    CK_DS_ID,
                ),
            ],
        )
        pools = [
            ("pool_inspect_mysql_issuer_name", "发行人名称", "STRING", "BASE", None, []),
            ("pool_inspect_mysql_ext_rating", "外部评级", "STRING", "BASE", None, []),
            ("pool_inspect_mysql_credit_exposure", "信用敞口", "NUMBER", "BASE", None, []),
            ("pool_inspect_mysql_var95", "风险价值", "NUMBER", "BASE", None, []),
            ("pool_inspect_mysql_trade_date", "风险交易日", "DATE", "BASE", None, []),
            (
                "pool_inspect_mysql_exposure_ratio",
                "敞口保障倍数",
                "NUMBER",
                "FORMULA",
                "ROUND(SUM(${pool_inspect_mysql_credit_exposure}) / "
                "NULLIF(SUM(${pool_inspect_mysql_var95}), 0), 4)",
                ["pool_inspect_mysql_credit_exposure", "pool_inspect_mysql_var95"],
            ),
            ("pool_inspect_ck_prod_code", "产品代码", "STRING", "BASE", None, []),
            ("pool_inspect_ck_trade_date", "成交日期", "DATE", "BASE", None, []),
            ("pool_inspect_ck_trade_amount", "成交金额", "NUMBER", "BASE", None, []),
            ("pool_inspect_ck_inflow", "资金流入", "NUMBER", "BASE", None, []),
            ("pool_inspect_ck_outflow", "资金流出", "NUMBER", "BASE", None, []),
            ("pool_inspect_ck_net_flow", "期末净头寸", "NUMBER", "BASE", None, []),
            (
                "pool_inspect_ck_flow_ratio",
                "流入覆盖倍数",
                "NUMBER",
                "FORMULA",
                "ROUND(SUM(${pool_inspect_ck_net_flow}) / "
                "NULLIF(SUM(${pool_inspect_ck_inflow}), 0), 4)",
                ["pool_inspect_ck_net_flow", "pool_inspect_ck_inflow"],
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, status, domain_id, pool_kind, formula_expr, formula_deps, additivity) "
            "VALUES (%s, %s, '', %s, NULL, 'SOFT', FALSE, '{}'::TEXT[], 'ACTIVE', "
            "        'dom_product', %s, %s, %s, 'ADDITIVE')",
            [
                (pool_id, pool_name, data_type, pool_kind, formula_expr, deps)
                for pool_id, pool_name, data_type, pool_kind, formula_expr, deps in pools
            ],
        )
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            [
                ("pool_inspect_mysql_issuer_name", "obj_mysql_issuer", "issuer_name", True),
                ("pool_inspect_mysql_ext_rating", "obj_mysql_issuer", "ext_rating", True),
                (
                    "pool_inspect_mysql_credit_exposure",
                    "obj_mysql_exposure",
                    "credit_exposure",
                    True,
                ),
                ("pool_inspect_mysql_var95", "obj_mysql_exposure", "var_95", True),
                ("pool_inspect_mysql_trade_date", "obj_mysql_exposure", "trade_date", True),
                ("pool_inspect_ck_prod_code", "obj_ck_execution", "prod_code", True),
                ("pool_inspect_ck_trade_date", "obj_ck_execution", "trade_date", True),
                ("pool_inspect_ck_trade_amount", "obj_ck_execution", "trade_amount", True),
                ("pool_inspect_ck_inflow", "obj_ck_flow", "inflow_amount", True),
                ("pool_inspect_ck_outflow", "obj_ck_flow", "outflow_amount", True),
                ("pool_inspect_ck_net_flow", "obj_ck_flow", "net_flow", True),
                ("pool_inspect_ck_trade_date", "obj_ck_flow", "trade_date", False),
                ("pool_inspect_ck_prod_code", "obj_ck_flow", "prod_code", False),
            ],
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def seeded_multidialect_databases() -> Iterator[None]:
    init_all()
    ds_manager.close_all_pools()
    conn = get_meta_conn()
    try:
        _insert_multidialect_metadata(conn)
    finally:
        conn.close()
    lineage_service.rebuild_lineage()
    im_adapter.clear_mock_sink_messages()
    yield
    im_adapter.clear_mock_sink_messages()
    ds_manager.close_all_pools()
    init_all()


def _create_temp_metadata(
    obj_id: str,
    sql_template: str,
    pool_id: str,
    field_name: str,
    pool_type: str = "STRING",
    obj_name: str | None = None,
) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM meta_pool_mapping WHERE obj_id = %s OR pool_id = %s",
            (obj_id, pool_id),
        )
        conn.execute("DELETE FROM meta_data_object WHERE obj_id = %s", (obj_id,))
        conn.execute("DELETE FROM meta_field_pool WHERE pool_id = %s", (pool_id,))
        conn.execute(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, lock_level, synonyms, status, "
            " domain_id, pool_kind, formula_deps, additivity) "
            "VALUES (%s, %s, '', %s, 'SOFT', '{}'::TEXT[], 'ACTIVE', 'dom_product', "
            "        'BASE', '{}'::TEXT[], 'ADDITIVE')",
            (pool_id, f"{obj_name or obj_id} 字段池", pool_type),
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, '', 'dws_prod_val_daily', %s, 'UNKNOWN', 10, NULL, "
            "        'ACTIVE', 'dom_product', 'ds_default_pg')",
            (obj_id, obj_name or obj_id, sql_template),
        )
        conn.execute(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, TRUE)",
            (pool_id, obj_id, field_name),
        )
        conn.commit()
    finally:
        conn.close()
    lineage_service.rebuild_lineage()


def _update_temp_object_sql(obj_id: str, sql_template: str) -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE meta_data_object SET sql_template = %s WHERE obj_id = %s",
            (sql_template, obj_id),
        )
        conn.commit()
    finally:
        conn.close()


def _cleanup_temp_metadata(obj_id: str, pool_id: str) -> None:
    conn = get_meta_conn()
    try:
        conn.execute("DELETE FROM meta_pool_mapping WHERE obj_id = %s", (obj_id,))
        conn.execute("DELETE FROM meta_data_object WHERE obj_id = %s", (obj_id,))
        conn.execute("DELETE FROM meta_field_pool WHERE pool_id = %s", (pool_id,))
        conn.commit()
    finally:
        conn.close()
    lineage_service.rebuild_lineage()


def _run_single(obj_id: str) -> dict[str, Any]:
    return asyncio.run(
        inspection_service.run_inspection(
            object_id=obj_id, trigger_type="MANUAL", triggered_by="admin"
        )
    )


# ---------------------------------------------------------------------------
# 1. 三方言统一只读 schema 探针与统一错误码
# ---------------------------------------------------------------------------


def test_inspect_object_schema_three_dialects_and_error_codes() -> None:
    pg = ds_manager.inspect_object_schema(
        "ds_default_pg", "SELECT * FROM dws_prod_val_daily"
    )
    assert pg["success"] is True and pg["error_code"] == "OK"
    assert pg["dialect"] == "postgres"
    assert {"prod_code", "trade_date", "holding_share", "nav", "aum"} <= set(
        pg["column_names"]
    )
    assert pg["column_types"]["holding_share"] == "NUMERIC"
    assert pg["column_types"]["trade_date"] == "DATE"
    assert pg["column_types"]["prod_code"] == "STRING"

    mysql = ds_manager.inspect_object_schema(
        MYSQL_DS_ID, "SELECT * FROM dws_credit_exposure_daily"
    )
    assert mysql["success"] is True and mysql["error_code"] == "OK"
    assert mysql["dialect"] == "mysql"
    assert {"issuer_id", "trade_date", "credit_exposure", "var_95"} <= set(
        mysql["column_names"]
    )
    assert mysql["column_types"]["credit_exposure"] == "NUMERIC"
    assert mysql["column_types"]["trade_date"] == "DATE"
    assert mysql["column_types"]["issuer_id"] == "STRING"

    ck = ds_manager.inspect_object_schema(
        CK_DS_ID, "SELECT * FROM dws_trade_flow_daily"
    )
    assert ck["success"] is True and ck["error_code"] == "OK"
    assert ck["dialect"] == "clickhouse"
    assert {"prod_code", "trade_date", "inflow_amount", "net_flow"} <= set(
        ck["column_names"]
    )
    assert ck["column_types"]["inflow_amount"] == "NUMERIC"
    assert ck["column_types"]["trade_date"] == "DATE"
    assert ck["column_types"]["prod_code"] == "STRING"

    # 错误码统一归类
    missing_col = ds_manager.inspect_object_schema(
        "ds_default_pg", "SELECT no_such_col FROM dws_prod_val_daily"
    )
    assert missing_col["success"] is False
    assert missing_col["error_code"] == "TABLE_OR_COL_NOT_FOUND"

    syntax = ds_manager.inspect_object_schema(
        "ds_default_pg", "SELECT FROM WHERE"
    )
    assert syntax["success"] is False
    assert syntax["error_code"] == "SQL_SYNTAX_ERROR"

    missing_mysql = ds_manager.inspect_object_schema(
        MYSQL_DS_ID, "SELECT no_such_col FROM dws_credit_exposure_daily"
    )
    assert missing_mysql["success"] is False
    assert missing_mysql["error_code"] == "TABLE_OR_COL_NOT_FOUND"

    missing_ck = ds_manager.inspect_object_schema(
        CK_DS_ID, "SELECT no_such_col FROM dws_trade_flow_daily"
    )
    assert missing_ck["success"] is False
    assert missing_ck["error_code"] == "TABLE_OR_COL_NOT_FOUND"

    unreachable = ds_manager.inspect_object_schema(
        "ds_not_exists", "SELECT 1"
    )
    assert unreachable["success"] is False
    assert unreachable["error_code"] == "DS_UNREACHABLE"


# ---------------------------------------------------------------------------
# 2. 三方言基线全量巡检：所有健康对象返回 HEALTHY 且提取列类型准确
# ---------------------------------------------------------------------------


def test_full_inspection_all_three_dialects_healthy() -> None:
    im_adapter.clear_mock_sink_messages()
    run = asyncio.run(
        inspection_service.run_inspection(
            trigger_type="MANUAL", triggered_by="admin"
        )
    )
    assert run["trigger_type"] == "MANUAL"
    assert run["triggered_by"] == "admin"
    assert run["total_objects"] == 7
    assert run["broken_count"] == 0
    assert run["warning_count"] == 0
    assert run["healthy_count"] == 7
    assert run["items"]

    dialiects = {item["dialect"] for item in run["items"]}
    assert dialiects == {"postgres", "mysql", "clickhouse"}
    for item in run["items"]:
        assert item["curr_status"] == "HEALTHY", item
        assert item["error_code"] == "OK"
        assert item["missing_columns_json"] == []
        assert item["type_diffs_json"] == []
        assert item["affected_pools_json"] == []
        assert item["affected_subscriptions_json"] == []

    by_obj = {item["object_id"]: item for item in run["items"]}
    ck_flow = by_obj["obj_ck_flow"]
    snapshot = ck_flow["schema_snapshot_json"]["columns"]
    assert snapshot["net_flow"]["type"] == "NUMERIC"
    assert snapshot["trade_date"]["type"] == "DATE"
    assert snapshot["prod_code"]["type"] == "STRING"
    mysql_exposure = by_obj["obj_mysql_exposure"]
    mysql_snapshot = mysql_exposure["schema_snapshot_json"]["columns"]
    assert mysql_snapshot["credit_exposure"]["type"] == "NUMERIC"
    assert mysql_snapshot["trade_date"]["type"] == "DATE"

    # 健康对象巡检不触发 IM 告警
    assert im_adapter.get_mock_sink_messages() == []

    # 数据库元数据已更新
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT obj_id, health_status, last_inspected_at FROM meta_data_object "
            "WHERE obj_id = ANY(%s) ORDER BY obj_id",
            (["obj_prod_valuation", "obj_mysql_exposure", "obj_ck_flow"],),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 3
    assert all(row["health_status"] == "HEALTHY" for row in rows)
    assert all(row["last_inspected_at"] is not None for row in rows)

    # 按方言统计概览
    summary = inspection_service.get_inspection_summary()
    assert summary["total_objects"] == 7
    assert summary["healthy_count"] == 7
    assert summary["warning_count"] == 0
    assert summary["broken_count"] == 0
    assert set(summary["dialects"]) >= {"postgres", "mysql", "clickhouse"}
    assert summary["dialects"]["postgres"]["total_objects"] == 3
    assert summary["dialects"]["mysql"]["total_objects"] == 2
    assert summary["dialects"]["clickhouse"]["total_objects"] == 2
    assert summary["last_run"] is not None
    assert len(summary["objects"]) == 7


# ---------------------------------------------------------------------------
# 3. 列缺失熔断 -> 防风暴 1 条告警 -> 重复不刷屏 -> 修复恢复通知
# ---------------------------------------------------------------------------


def test_missing_column_circuit_breaker_alert_anti_storm_and_recovery() -> None:
    obj_id = "obj_tmp_missing_col"
    pool_id = "pool_tmp_missing_col"
    _create_temp_metadata(
        obj_id,
        "SELECT prod_code, ghost_not_exist_col FROM dws_prod_val_daily",
        pool_id,
        "prod_code",
        "STRING",
        obj_name="临时缺失列对象",
    )
    try:
        im_adapter.clear_mock_sink_messages()
        first = _run_single(obj_id)
        item = first["items"][0]
        assert item["curr_status"] == "BROKEN"
        assert item["prev_status"] == "HEALTHY"
        assert item["error_code"] == "MAPPED_COLUMN_MISSING", item
        assert first["broken_count"] == 1
        assert first["healthy_count"] == 0

        # 首次 HEALTHY -> BROKEN 跃迁：恰好推送 1 条熔断告警
        messages = im_adapter.get_mock_sink_messages()
        assert len(messages) == 1, messages
        assert "紧急熔断告警卡" in str(messages[0].get("title") or "")
        payload_text = str(messages[0].get("payload"))
        assert obj_id in payload_text
        assert "MAPPED_COLUMN_MISSING" in payload_text

        # 重复巡检（BROKEN -> BROKEN）不重复刷屏
        second = _run_single(obj_id)
        item2 = second["items"][0]
        assert item2["prev_status"] == "BROKEN"
        assert item2["curr_status"] == "BROKEN"
        assert item2["error_code"] == "MAPPED_COLUMN_MISSING"
        assert len(im_adapter.get_mock_sink_messages()) == 1

        # 修复 SQL 后复检：BROKEN -> HEALTHY 推送 1 条恢复通知
        _update_temp_object_sql(obj_id, "SELECT prod_code FROM dws_prod_val_daily")
        restored = _run_single(obj_id)
        item3 = restored["items"][0]
        assert item3["prev_status"] == "BROKEN"
        assert item3["curr_status"] == "HEALTHY"
        assert item3["error_code"] == "OK"
        assert restored["healthy_count"] == 1
        messages = im_adapter.get_mock_sink_messages()
        assert len(messages) == 2
        assert "恢复自愈通知卡" in str(messages[-1].get("title") or "")

        # 恢复正常后重复巡检不再发送恢复通知
        again = _run_single(obj_id)
        assert again["items"][0]["curr_status"] == "HEALTHY"
        assert len(im_adapter.get_mock_sink_messages()) == 2
    finally:
        _cleanup_temp_metadata(obj_id, pool_id)


def test_missing_mapped_column_with_successful_sql_is_broken() -> None:
    obj_id = "obj_tmp_mapped_col"
    pool_id = "pool_tmp_mapped_col"
    # SQL 成功返回 prod_code，但映射期望 nav 列；nav 缺失 -> MAPPED_COLUMN_MISSING
    _create_temp_metadata(
        obj_id,
        "SELECT prod_code FROM dws_prod_val_daily",
        pool_id,
        "nav",
        "NUMBER",
        obj_name="临时映射列缺失对象",
    )
    try:
        im_adapter.clear_mock_sink_messages()
        run = _run_single(obj_id)
        item = run["items"][0]
        assert item["curr_status"] == "BROKEN"
        assert item["error_code"] == "MAPPED_COLUMN_MISSING"
        assert item["missing_columns"] == ["nav"]
        assert item["missing_columns_json"] == ["nav"]
        assert "nav" in str(item["error_detail"])

        # 修复 SQL 增加 nav 列后恢复健康
        _update_temp_object_sql(
            obj_id, "SELECT prod_code, nav FROM dws_prod_val_daily"
        )
        restored = _run_single(obj_id)
        assert restored["items"][0]["curr_status"] == "HEALTHY"
        assert len(im_adapter.get_mock_sink_messages()) == 2
    finally:
        _cleanup_temp_metadata(obj_id, pool_id)


# ---------------------------------------------------------------------------
# 4. 数值池映射文本列 -> TYPE_MISMATCH；数值精度漂移 -> WARNING
# ---------------------------------------------------------------------------


def test_type_mismatch_numeric_pool_on_text_column_is_broken() -> None:
    obj_id = "obj_tmp_type_mismatch"
    pool_id = "pool_tmp_type_mismatch"
    _create_temp_metadata(
        obj_id,
        "SELECT prod_name AS metric_value FROM dwd_prod_info",
        pool_id,
        "metric_value",
        "NUMBER",
        obj_name="临时数值池文本列对象",
    )
    try:
        im_adapter.clear_mock_sink_messages()
        run = _run_single(obj_id)
        item = run["items"][0]
        assert item["curr_status"] == "BROKEN"
        assert item["error_code"] == "TYPE_MISMATCH"
        assert item["type_diffs"]
        diff = item["type_diffs"][0]
        assert diff["column"] == "metric_value"
        assert diff["expected_pool_type"] == "NUMBER"
        assert diff["actual_normalized_type"] == "STRING"
        assert diff["severity"] == "BROKEN"
        assert run["broken_count"] == 1
        messages = im_adapter.get_mock_sink_messages()
        assert len(messages) == 1
        assert "紧急熔断告警卡" in str(messages[0].get("title") or "")
    finally:
        _cleanup_temp_metadata(obj_id, pool_id)


def test_numeric_precision_drift_is_warning() -> None:
    obj_id = "obj_tmp_precision"
    pool_id = "pool_tmp_precision"
    _create_temp_metadata(
        obj_id,
        "SELECT holding_share AS metric_value FROM dws_prod_val_daily",
        pool_id,
        "metric_value",
        "NUMBER",
        obj_name="临时精度漂移对象",
    )
    try:
        im_adapter.clear_mock_sink_messages()
        baseline = _run_single(obj_id)
        base_item = baseline["items"][0]
        assert base_item["curr_status"] == "HEALTHY"
        assert base_item["type_diffs"] == []
        # 保留基线 schema 快照后，改为浮点类型（归一化仍为 NUMERIC）
        _update_temp_object_sql(
            obj_id,
            "SELECT CAST(holding_share AS DOUBLE PRECISION) AS metric_value "
            "FROM dws_prod_val_daily",
        )
        drifted = _run_single(obj_id)
        item = drifted["items"][0]
        assert item["prev_status"] == "HEALTHY"
        assert item["curr_status"] == "WARNING"
        assert item["error_code"] == "TYPE_MISMATCH"
        assert item["type_diffs"]
        diff = item["type_diffs"][0]
        assert diff["severity"] == "WARNING"
        assert diff["expected_raw_type"] == "int8"
        assert diff["actual_raw_type"] == "float8"
        assert drifted["warning_count"] == 1
        assert drifted["broken_count"] == 0
        # HEALTHY -> WARNING 不触发熔断/恢复告警
        assert im_adapter.get_mock_sink_messages() == []
    finally:
        _cleanup_temp_metadata(obj_id, pool_id)


# ---------------------------------------------------------------------------
# 5. 治理路由 RBAC、巡检接口、告警通道 CRUD/掩码/测试、指标与调度锁
# ---------------------------------------------------------------------------


def test_governance_inspection_and_alert_channel_routes() -> None:
    with TestClient(app) as client:
        admin_headers = _headers("admin")
        mgr_headers = _headers("mgr_a")

        # RBAC：mgr_a 一律 403
        for method, path, body in (
            ("post", "/api/v1/governance/inspection/run", {}),
            ("get", "/api/v1/governance/inspection/summary", None),
            ("get", "/api/v1/governance/inspection/runs", None),
            ("get", "/api/v1/governance/alert-channels", None),
            (
                "post",
                "/api/v1/governance/alert-channels",
                {"channel_name": "x", "channel_type": "mock_webhook"},
            ),
        ):
            response = (
                client.get(path, headers=mgr_headers)
                if method == "get"
                else client.post(path, json=body, headers=mgr_headers)
            )
            assert response.status_code == 403, (path, response.text)

        # 手动单对象巡检
        single = client.post(
            "/api/v1/governance/inspection/run",
            json={"object_id": "obj_prod_valuation"},
            headers=admin_headers,
        )
        assert single.status_code == 200, single.text
        single_data = single.json()
        assert single_data["trigger_type"] == "MANUAL"
        assert single_data["triggered_by"] == "admin"
        assert single_data["total_objects"] == 1
        assert single_data["healthy_count"] == 1
        assert single_data["items"][0]["object_id"] == "obj_prod_valuation"
        run_id = single_data["run_id"]

        # 全量巡检
        full = client.post(
            "/api/v1/governance/inspection/run",
            json={},
            headers=admin_headers,
        )
        assert full.status_code == 200, full.text
        full_data = full.json()
        assert full_data["total_objects"] == 7
        assert full_data["healthy_count"] == 7
        assert full_data["broken_count"] == 0
        assert {item["dialect"] for item in full_data["items"]} == {
            "postgres",
            "mysql",
            "clickhouse",
        }

        missing_obj = client.post(
            "/api/v1/governance/inspection/run",
            json={"object_id": "obj_not_exists"},
            headers=admin_headers,
        )
        assert missing_obj.status_code == 404, missing_obj.text

        # 巡检概览
        summary_resp = client.get(
            "/api/v1/governance/inspection/summary", headers=admin_headers
        )
        assert summary_resp.status_code == 200, summary_resp.text
        summary = summary_resp.json()
        assert summary["total_objects"] == 7
        assert summary["healthy_count"] == 7
        assert summary["dialects"]["postgres"]["total_objects"] == 3
        assert summary["dialects"]["mysql"]["total_objects"] == 2
        assert summary["dialects"]["clickhouse"]["total_objects"] == 2
        assert summary["by_dialect"]["clickhouse"]["healthy_count"] == 2
        assert any(
            obj["obj_id"] == "obj_ck_flow" and obj["health_status"] == "HEALTHY"
            for obj in summary["objects"]
        )
        assert summary["last_run"] is not None

        # 历史批次分页与明细
        runs_resp = client.get(
            "/api/v1/governance/inspection/runs",
            params={"page": 1, "page_size": 2},
            headers=admin_headers,
        )
        assert runs_resp.status_code == 200, runs_resp.text
        runs_data = runs_resp.json()
        assert runs_data["total"] >= 2
        assert runs_data["page"] == 1
        assert runs_data["page_size"] == 2
        assert len(runs_data["runs"]) == 2
        assert all(run["items"] for run in runs_data["runs"])

        run_detail = client.get(
            f"/api/v1/governance/inspection/runs/{run_id}",
            headers=admin_headers,
        )
        assert run_detail.status_code == 200, run_detail.text
        assert run_detail.json()["run_id"] == run_id
        assert run_detail.json()["items"][0]["object_id"] == "obj_prod_valuation"

        # 告警通道：默认 Mock Sink 通道存在且 URL/密钥恒掩码
        list_resp = client.get(
            "/api/v1/governance/alert-channels", headers=admin_headers
        )
        assert list_resp.status_code == 200, list_resp.text
        assert "http://127.0.0.1:8000/api/v1/im/mock-sink" not in list_resp.text
        assert "webhook_url_encrypted" not in list_resp.text
        assert "sign_secret_encrypted" not in list_resp.text
        assert any(
            item["channel_type"] == "mock_webhook"
            and item["webhook_url"] == "******"
            and item["is_enabled"] is True
            for item in list_resp.json()
        )

        # 新增告警通道：明文 URL/密钥不落响应，数据库为 Fernet 密文
        plaintext_url = "https://example.com/hooks/governance?token=GOV-PLAIN-URL"
        plaintext_secret = "GOV-PLAIN-SIGN-SECRET"
        created = client.post(
            "/api/v1/governance/alert-channels",
            json={
                "channel_name": "测试治理告警通道",
                "channel_type": "mock_webhook",
                "webhook_url": plaintext_url,
                "sign_secret": plaintext_secret,
                "notify_on_broken": True,
                "notify_on_recovery": False,
                "is_enabled": True,
            },
            headers=admin_headers,
        )
        assert created.status_code == 200, created.text
        assert plaintext_url not in created.text
        assert plaintext_secret not in created.text
        channel = created.json()
        channel_id = channel["channel_id"]
        assert channel["webhook_url"] == "******"
        assert channel["sign_secret"] == "******"
        assert channel["has_webhook_url"] is True
        assert channel["has_sign_secret"] is True
        assert channel["notify_on_broken"] is True
        assert channel["notify_on_recovery"] is False

        conn = get_meta_conn()
        try:
            row = conn.execute(
                "SELECT * FROM meta_governance_alert_channel WHERE channel_id = %s",
                (channel_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["webhook_url_encrypted"] != plaintext_url
        assert decrypt_secret(row["webhook_url_encrypted"]) == plaintext_url
        assert row["sign_secret_encrypted"] != plaintext_secret
        assert decrypt_secret(row["sign_secret_encrypted"]) == plaintext_secret

        # 更新：传回掩码不会覆盖密文；其他字段正常更新
        updated = client.put(
            f"/api/v1/governance/alert-channels/{channel_id}",
            json={
                "channel_name": "更新后的治理告警通道",
                "webhook_url": "******",
                "sign_secret": "******",
                "is_enabled": False,
            },
            headers=admin_headers,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["channel_name"] == "更新后的治理告警通道"
        assert updated.json()["is_enabled"] is False
        conn = get_meta_conn()
        try:
            row_after = conn.execute(
                "SELECT * FROM meta_governance_alert_channel WHERE channel_id = %s",
                (channel_id,),
            ).fetchone()
        finally:
            conn.close()
        assert decrypt_secret(row_after["webhook_url_encrypted"]) == plaintext_url
        assert decrypt_secret(row_after["sign_secret_encrypted"]) == plaintext_secret

        # 测试告警推送：mock_webhook 投递本地 Mock Sink
        im_adapter.clear_mock_sink_messages()
        test_resp = client.post(
            f"/api/v1/governance/alert-channels/{channel_id}/test",
            headers=admin_headers,
        )
        assert test_resp.status_code == 200, test_resp.text
        test_data = test_resp.json()
        assert test_data["success"] is True
        assert test_data["status"] == "SUCCESS"
        sink_messages = im_adapter.get_mock_sink_messages()
        assert len(sink_messages) == 1
        assert "治理告警通道测试" in str(sink_messages[0].get("title") or "")

        # 非法通道类型 400
        bad_channel = client.post(
            "/api/v1/governance/alert-channels",
            json={"channel_name": "非法通道", "channel_type": "unknown_im"},
            headers=admin_headers,
        )
        assert bad_channel.status_code == 400, bad_channel.text

        # 删除告警通道并验证 404
        removed = client.delete(
            f"/api/v1/governance/alert-channels/{channel_id}",
            headers=admin_headers,
        )
        assert removed.status_code == 200, removed.text
        assert (
            client.get(
                f"/api/v1/governance/alert-channels/{channel_id}",
                headers=admin_headers,
            ).status_code
            == 404
        )

        # Prometheus 指标端点包含治理指标族
        metrics_resp = client.get("/metrics")
        assert metrics_resp.status_code == 200
        metrics_text = metrics_resp.text
        assert "chatbi_object_health_status" in metrics_text
        assert "chatbi_broken_objects_count" in metrics_text
        assert "chatbi_inspection_runs_total" in metrics_text
        assert 'dialect="postgres"' in metrics_text
        assert "ds_id=" in metrics_text
        assert "object_id=" in metrics_text

        # 调度器与每日巡检分布式锁
        assert subscription_service.scheduler_running() is True
        assert inspection_service.scheduler_running() is True
        minute = "202612200700"
        lock_key = inspection_service.inspection_lock_key(minute)
        assert lock_key == f"chatbi:lock:inspection:{minute}"
        redis_core.get_redis().delete(lock_key)
        try:
            assert inspection_service.acquire_inspection_lock(minute) is True
            assert inspection_service.acquire_inspection_lock(minute) is False
        finally:
            redis_core.get_redis().delete(lock_key)
        assert inspection_service._resolve_inspection_cron() == "0 7 * * *"
