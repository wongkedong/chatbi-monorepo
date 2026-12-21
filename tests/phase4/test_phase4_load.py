"""Phase 4 Task 2 验收测试：高速灌库行数一致性与只读账号安全隔离。

前置条件：已执行 `python scripts/phase4_datagen/load_pg_ck.py --reset`。
覆盖：
1. PostgreSQL（8 表）与 ClickHouse（4 表）实时行数与 manifest.json 零偏差；
2. wh_readonly 可正常 SELECT COUNT(*)，但 INSERT / DELETE / DROP 均被权限拒绝；
3. ck_ro 可正常 SELECT count()，但 INSERT / DELETE / DROP 均被 readonly/ACL 拒绝；
4. DDL 索引与 MergeTree 按月分区结构正确；灌库总耗时 < 10 秒（timings 存在时）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import clickhouse_connect
import psycopg
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "datasets" / "phase4_offline"
MANIFEST_PATH = DATA_DIR / "manifest.json"
TIMINGS_PATH = DATA_DIR / "load_timings.json"

PG_EXPECTED_TABLES = [
    "dim_trade_calendar",
    "dwd_org_hierarchy",
    "dwd_prod_info",
    "dws_prod_val_daily",
    "dws_prod_perf_daily",
    "dwd_prod_flow_detail",
    "dwd_limit_rule",
    "dws_limit_usage_daily",
]
CK_EXPECTED_TABLES = [
    "dim_security_info",
    "dim_trader_broker",
    "dwd_trade_execution",
    "dws_trade_flow_daily",
]


def _load_dotenv() -> None:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def _manifest() -> dict[str, Any]:
    assert MANIFEST_PATH.is_file(), f"manifest.json 不存在：{MANIFEST_PATH}"
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _pg_ro_conn():
    return psycopg.connect(
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("WH_DB_NAME", "chatbi_warehouse"),
        user=os.getenv("WH_RO_USER", "wh_readonly"),
        password=os.getenv("WH_RO_PASSWORD", "wh_readonly_pwd"),
        connect_timeout=10,
    )


def _ck_ro_client():
    port = int(
        os.getenv("CLICKHOUSE_TRADE_HTTP_PORT")
        or os.getenv("CLICKHOUSE_TRADE_PORT")
        or "8123"
    )
    return clickhouse_connect.get_client(
        host=os.getenv("CLICKHOUSE_TRADE_HOST", "127.0.0.1"),
        port=port,
        username=os.getenv("CLICKHOUSE_TRADE_RO_USER", "ck_ro"),
        password=os.getenv("CLICKHOUSE_TRADE_RO_PASSWORD", "ck_ro_pass"),
        database=os.getenv("CLICKHOUSE_TRADE_DB", "trade_ck"),
        connect_timeout=10,
        query_limit=0,
    )


def _is_ck_write_rejected(excinfo: pytest.ExceptionInfo[Any]) -> bool:
    message = str(excinfo.value).lower()
    return (
        "readonly" in message
        or "access_denied" in message
        or "not enough privileges" in message
        or " 164" in message
    )


def _is_pg_privilege_error(excinfo: pytest.ExceptionInfo[Any]) -> bool:
    message = str(excinfo.value).lower()
    return (
        "permission denied" in message
        or "must be owner" in message
        or "insufficient privilege" in message
        or isinstance(excinfo.value, psycopg.errors.InsufficientPrivilege)
    )


# ---------------------------------------------------------------------------
# 1. 行数与 manifest 零偏差
# ---------------------------------------------------------------------------
def test_pg_row_counts_match_manifest() -> None:
    manifest = _manifest()
    conn = _pg_ro_conn()
    try:
        with conn.cursor() as cur:
            for table_name in PG_EXPECTED_TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table_name}")
                (actual,) = cur.fetchone()
                expected = manifest["tables"][table_name]["row_count"]
                assert actual == expected, (
                    f"PG {table_name} 行数与 manifest 不一致：live={actual} manifest={expected}"
                )
                assert actual > 0
        conn.rollback()
    finally:
        conn.close()


def test_ck_row_counts_match_manifest() -> None:
    manifest = _manifest()
    client = _ck_ro_client()
    try:
        for table_name in CK_EXPECTED_TABLES:
            (actual,) = client.query(
                f"SELECT count() FROM trade_ck.{table_name}"
            ).result_rows[0]
            expected = manifest["tables"][table_name]["row_count"]
            assert actual == expected, (
                f"CK {table_name} 行数与 manifest 不一致：live={actual} manifest={expected}"
            )
            assert actual > 0
        (total_rows,) = client.query(
            "SELECT count() FROM system.tables WHERE database = 'trade_ck'"
        ).result_rows[0]
        assert total_rows >= len(CK_EXPECTED_TABLES)
    finally:
        client.close()


def test_manifest_total_row_counts_zero_deviation() -> None:
    """PG 与 CK 全部业务表（含日历共 12 张，覆盖要求的 11 张）整体零偏差。"""
    manifest = _manifest()
    pg_total = sum(manifest["tables"][t]["row_count"] for t in PG_EXPECTED_TABLES)
    ck_total = sum(manifest["tables"][t]["row_count"] for t in CK_EXPECTED_TABLES)
    assert len(PG_EXPECTED_TABLES) + len(CK_EXPECTED_TABLES) == 12
    assert pg_total + ck_total == manifest["total_rows"] == 112_276

    conn = _pg_ro_conn()
    client = _ck_ro_client()
    try:
        with conn.cursor() as cur:
            live_pg = 0
            for table_name in PG_EXPECTED_TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table_name}")
                live_pg += int(cur.fetchone()[0])
        conn.rollback()
        live_ck = 0
        for table_name in CK_EXPECTED_TABLES:
            (count,) = client.query(f"SELECT count() FROM trade_ck.{table_name}").result_rows[0]
            live_ck += int(count)
        assert live_pg == pg_total
        assert live_ck == ck_total
        assert live_pg + live_ck == manifest["total_rows"]
    finally:
        conn.close()
        client.close()


# ---------------------------------------------------------------------------
# 2. PostgreSQL 只读隔离
# ---------------------------------------------------------------------------
def test_pg_wh_readonly_select_allowed() -> None:
    conn = _pg_ro_conn()
    try:
        with conn.cursor() as cur:
            for table_name in PG_EXPECTED_TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table_name}")
                (count,) = cur.fetchone()
                assert count > 0, f"{table_name} 无数据"
        conn.rollback()
    finally:
        conn.close()


def test_pg_wh_readonly_insert_delete_drop_denied() -> None:
    conn = _pg_ro_conn()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.Error) as excinfo:
                cur.execute(
                    "INSERT INTO dwd_prod_info "
                    "(prod_code, prod_name, prod_type, risk_level, manager_id, manager_name, "
                    " setup_date, prod_status, dept_code, desk_id, invest_style, benchmark, "
                    " currency, management_fee_rate, custodian_fee_rate, min_purchase_amount, "
                    " nav_frequency, fund_size_limit, contact_name, contact_phone) "
                    "VALUES ('HACK001', '越权产品', '01', 'R3', 'MGR_A', '张明', "
                    " '2026-01-01', 'ACTIVE', 'DEPT_CREDIT', 'DESK_A', '权益投资', 'benchmark', "
                    " 'CNY', 0.01, 0.001, 100.0, 'DAILY', 1000000000.0, '测试', '13800000000')"
                )
            assert _is_pg_privilege_error(excinfo)

            with pytest.raises(psycopg.Error) as excinfo:
                cur.execute("DELETE FROM dws_prod_val_daily")
            assert _is_pg_privilege_error(excinfo)

            with pytest.raises(psycopg.Error) as excinfo:
                cur.execute("DROP TABLE dim_trade_calendar")
            assert _is_pg_privilege_error(excinfo)

            with pytest.raises(psycopg.Error) as excinfo:
                cur.execute("CREATE TABLE hack_table (id INT)")
            assert _is_pg_privilege_error(excinfo)

            # 越权写入未生效，数据与表完好
            cur.execute("SELECT COUNT(*) FROM dwd_prod_info WHERE prod_code = 'HACK001'")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM dwd_prod_info")
            (count_after,) = cur.fetchone()
            assert count_after == 120
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. ClickHouse 只读隔离
# ---------------------------------------------------------------------------
def test_ck_ro_select_allowed() -> None:
    client = _ck_ro_client()
    try:
        for table_name in CK_EXPECTED_TABLES:
            (count,) = client.query(
                f"SELECT count() FROM trade_ck.{table_name}"
            ).result_rows[0]
            assert count > 0, f"CK {table_name} 无数据"
    finally:
        client.close()


def test_ck_ro_insert_delete_drop_denied() -> None:
    client = _ck_ro_client()
    try:
        (count_before,) = client.query(
            "SELECT count() FROM trade_ck.dwd_trade_execution"
        ).result_rows[0]

        with pytest.raises((DatabaseError, OperationalError)) as excinfo:
            client.command(
                "INSERT INTO trade_ck.dim_trader_broker "
                "(trader_id, trader_name, trader_phone, trader_email, desk_id, dept_code, "
                " broker_code, broker_name, role, license_no, status, hire_date) "
                "VALUES ('HACK001', '越权', '13800000000', 'hack@test.cn', 'DESK_A', "
                " 'DEPT_CREDIT', 'BRK01', '中信证券', '交易员', 'S000000', 'ACTIVE', '2026-12-18')"
            )
        assert _is_ck_write_rejected(excinfo)

        with pytest.raises((DatabaseError, OperationalError)) as excinfo:
            client.command(
                "DELETE FROM trade_ck.dwd_trade_execution WHERE exec_id = 'EX000001'"
            )
        assert _is_ck_write_rejected(excinfo)

        with pytest.raises((DatabaseError, OperationalError)) as excinfo:
            client.command("DROP TABLE trade_ck.dwd_trade_execution")
        assert _is_ck_write_rejected(excinfo)

        with pytest.raises((DatabaseError, OperationalError)) as excinfo:
            client.command(
                "CREATE TABLE trade_ck.hack_table (id UInt8) ENGINE = MergeTree ORDER BY id"
            )
        assert _is_ck_write_rejected(excinfo)

        (count_after,) = client.query(
            "SELECT count() FROM trade_ck.dwd_trade_execution"
        ).result_rows[0]
        assert count_after == count_before
        (hack_rows,) = client.query(
            "SELECT count() FROM trade_ck.dim_trader_broker WHERE trader_id = 'HACK001'"
        ).result_rows[0]
        assert hack_rows == 0
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 4. DDL 结构、分区与灌库耗时
# ---------------------------------------------------------------------------
def test_pg_composite_indexes_exist() -> None:
    conn = _pg_ro_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            )
            indexes = {row[0] for row in cur.fetchall()}
        conn.rollback()
    finally:
        conn.close()
    required_indexes = {
        "idx_p4_val_desk_date",
        "idx_p4_val_manager_date",
        "idx_p4_perf_desk_date",
        "idx_p4_flow_prod_date",
        "idx_p4_flow_desk_date",
        "idx_p4_usage_desk_date",
        "idx_p4_prod_manager",
        "idx_p4_org_dept_desk",
    }
    missing = required_indexes - indexes
    assert not missing, f"缺少 Phase 4 复合索引：{sorted(missing)}"


def test_ck_merge_tree_partitions() -> None:
    client = _ck_ro_client()
    try:
        rows = client.query(
            "SELECT name, engine, engine_full, partition_key "
            "FROM system.tables WHERE database = 'trade_ck'"
        ).result_rows
        table_meta = {
            row[0]: (row[1], row[2], row[3]) for row in rows
        }
        for table_name in CK_EXPECTED_TABLES:
            assert table_name in table_meta, f"缺少 CK 表 {table_name}"
            engine, engine_full, _ = table_meta[table_name]
            assert engine == "MergeTree", f"{table_name} 引擎异常：{engine}"
        for fact_table in ("dwd_trade_execution", "dws_trade_flow_daily"):
            _, engine_full, partition_key = table_meta[fact_table]
            assert "PARTITION BY TOYYYYMM(TRADE_DATE)" in engine_full.upper(), (
                f"{fact_table} 未按月分区：{engine_full}"
            )
            assert "TOYYYYMM" in str(partition_key).upper(), (
                f"{fact_table} 分区键异常：{partition_key}"
            )
    finally:
        client.close()


def test_load_timing_within_budget() -> None:
    if not TIMINGS_PATH.is_file():
        pytest.skip("尚未执行 --reset，跳过灌库耗时校验")
    timings = json.loads(TIMINGS_PATH.read_text(encoding="utf-8"))
    assert timings.get("mode") == "reset"
    assert float(timings["load_total_seconds"]) < 10.0, (
        f"灌库总耗时超过 10 秒：{timings['load_total_seconds']}s"
    )
    assert float(timings["wall_total_seconds"]) < 10.0, (
        f"灌库墙钟耗时超过 10 秒：{timings['wall_total_seconds']}s"
    )
    assert set(timings["tables"].keys()) == set(PG_EXPECTED_TABLES + CK_EXPECTED_TABLES)
