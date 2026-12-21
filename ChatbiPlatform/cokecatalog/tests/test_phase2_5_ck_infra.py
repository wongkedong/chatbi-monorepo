"""Phase 2.5 Task 1 验收测试：ClickHouse 模拟数仓与容器编排。

覆盖（DoD）：
1. trade_ck 库两张 MergeTree 分区表结构完整、数据符合预期
   （2026-12-07 ~ 2026-12-18、DESK_A/DESK_B 双台桌、同一产品同日多笔成交、
   手机号真实格式、dws 含 inflow_amount = 0 边界记录）；
2. 严格只读账号 ck_ro 可正常 SELECT 两张表且行数符合预期，且仅可见 trade_ck 库；
4. ck_ro 执行 INSERT / DROP TABLE / CREATE 等 DDL 均被拒绝
   （仅授 SELECT → Code 497 ACCESS_DENIED；readonly profile 兜底 Code 164 READONLY）。

前置条件：`docker compose up -d clickhouse-trade`（dev 编排映射 8123 端口）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import clickhouse_connect
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))


CK_HOST = os.getenv("CLICKHOUSE_TRADE_HOST", "localhost")
CK_HTTP_PORT = int(os.getenv("CLICKHOUSE_TRADE_HTTP_PORT", "8123"))
CK_RO_USER = os.getenv("CLICKHOUSE_TRADE_RO_USER", "ck_ro")
CK_RO_PASSWORD = os.getenv("CLICKHOUSE_TRADE_RO_PASSWORD", "ck_ro_pass")
CK_DB = "trade_ck"

TRADE_DATE_MIN = "2026-12-07"
TRADE_DATE_MAX = "2026-12-18"


def _ck_client():
    return clickhouse_connect.get_client(
        host=CK_HOST,
        port=CK_HTTP_PORT,
        username=CK_RO_USER,
        password=CK_RO_PASSWORD,
        database=CK_DB,
        connect_timeout=10,
        query_limit=0,
    )


def _is_write_rejected(excinfo: pytest.ExceptionInfo) -> bool:
    """写入/DDL 被拒判定。

    ck_ro 仅授予 SELECT（Code 497 ACCESS_DENIED，授权检查先于 profile 检查）
    或命中只读 profile（Code 164 READONLY），两者均为合法的只读防线。
    """
    message = str(excinfo.value).lower()
    return (
        "readonly" in message
        or "access_denied" in message
        or "not enough privileges" in message
        or " 164" in message
    )


# ---------------------------------------------------------------------------
# 1. 表结构与引擎/分区校验
# ---------------------------------------------------------------------------


def test_trade_ck_tables_engine_and_partition() -> None:
    client = _ck_client()
    try:
        rows = client.query(
            "SELECT name, engine, engine_full FROM system.tables WHERE database = 'trade_ck'"
        ).result_rows
        tables = {row[0]: (row[1], row[2]) for row in rows}
        assert {"dwd_trade_execution", "dws_trade_flow_daily"} <= set(tables)

        for table_name in ("dwd_trade_execution", "dws_trade_flow_daily"):
            engine, engine_full = tables[table_name]
            assert engine == "MergeTree"
            assert "PARTITION BY TOYYYYMM(TRADE_DATE)" in engine_full.upper()

        expected = {
            "dwd_trade_execution": {
                "exec_id": "String",
                "prod_code": "String",
                "trade_date": "Date",
                "side": "String",
                "trade_amount": "Float64",
                "fee_amount": "Float64",
                "desk_id": "String",
                "trader_name": "String",
                "trader_phone": "String",
            },
            "dws_trade_flow_daily": {
                "prod_code": "String",
                "trade_date": "Date",
                "inflow_amount": "Float64",
                "outflow_amount": "Float64",
                "net_flow": "Float64",
                "desk_id": "String",
            },
        }
        for table_name, columns in expected.items():
            col_rows = client.query(
                "SELECT name, type FROM system.columns "
                "WHERE database = 'trade_ck' AND table = {table:String}",
                parameters={"table": table_name},
            ).result_rows
            actual = dict(col_rows)
            for col_name, col_type in columns.items():
                assert actual.get(col_name) == col_type, (
                    f"{table_name}.{col_name} 类型异常: {actual.get(col_name)}"
                )
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 2. 模拟数据完整性校验
# ---------------------------------------------------------------------------


def test_dwd_trade_execution_seed_data() -> None:
    client = _ck_client()
    try:
        (count,) = client.query("SELECT count() FROM dwd_trade_execution").result_rows[0]
        assert count >= 30, f"逐笔成交明细行数不足: {count}"

        (min_date, max_date) = client.query(
            "SELECT min(trade_date), max(trade_date) FROM dwd_trade_execution"
        ).result_rows[0]
        assert str(min_date) == TRADE_DATE_MIN
        assert str(max_date) == TRADE_DATE_MAX

        desks = {
            row[0]
            for row in client.query(
                "SELECT DISTINCT desk_id FROM dwd_trade_execution"
            ).result_rows
        }
        assert desks == {"DESK_A", "DESK_B"}

        sides = {
            row[0]
            for row in client.query("SELECT DISTINCT side FROM dwd_trade_execution").result_rows
        }
        assert sides == {"BUY", "SELL"}

        # 手机号为 11 位纯数字的真实格式（供后续脱敏验证）
        (bad_phone_count,) = client.query(
            "SELECT count() FROM dwd_trade_execution "
            "WHERE length(trader_phone) != 11 OR NOT match(trader_phone, '^1[0-9]{10}$')"
        ).result_rows[0]
        assert bad_phone_count == 0

        # 同一产品同一天存在多笔成交明细（N:M 聚合防膨胀验证前提）
        (multi_pairs,) = client.query(
            "SELECT count() FROM ("
            "  SELECT prod_code, trade_date FROM dwd_trade_execution "
            "  GROUP BY prod_code, trade_date HAVING count() >= 2)"
        ).result_rows[0]
        assert multi_pairs >= 3

        # exec_id 全局唯一
        (distinct_exec,) = client.query(
            "SELECT uniqExact(exec_id) FROM dwd_trade_execution"
        ).result_rows[0]
        assert distinct_exec == count

        # 金额字段均为正数且 fee > 0
        (bad_amounts,) = client.query(
            "SELECT count() FROM dwd_trade_execution "
            "WHERE trade_amount <= 0 OR fee_amount <= 0"
        ).result_rows[0]
        assert bad_amounts == 0
    finally:
        client.close()


def test_dws_trade_flow_daily_seed_data() -> None:
    client = _ck_client()
    try:
        (count,) = client.query("SELECT count() FROM dws_trade_flow_daily").result_rows[0]
        assert count >= 30, f"每日资金流汇总行数不足: {count}"

        (min_date, max_date) = client.query(
            "SELECT min(trade_date), max(trade_date) FROM dws_trade_flow_daily"
        ).result_rows[0]
        assert str(min_date) == "2026-11-18"
        assert str(max_date) == TRADE_DATE_MAX

        desks = {
            row[0]
            for row in client.query(
                "SELECT DISTINCT desk_id FROM dws_trade_flow_daily"
            ).result_rows
        }
        assert desks == {"DESK_A", "DESK_B"}

        # 边界记录：存在 inflow_amount = 0 的记录（衍生公式防除零验证前提）
        boundary = client.query(
            "SELECT prod_code, trade_date, desk_id, inflow_amount, outflow_amount, net_flow "
            "FROM dws_trade_flow_daily WHERE inflow_amount = 0"
        ).result_rows
        assert len(boundary) == 1
        assert boundary[0][0] == "000001.SZ"
        assert boundary[0][4] > 0

        # net_flow = inflow - outflow 恒成立（浮点容差内）
        (bad_net_flow,) = client.query(
            "SELECT count() FROM dws_trade_flow_daily "
            "WHERE abs(net_flow - (inflow_amount - outflow_amount)) > 0.01"
        ).result_rows[0]
        assert bad_net_flow == 0
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 3. 只读账号权限校验（DoD 核心）
# ---------------------------------------------------------------------------


def test_ck_ro_can_select_both_tables() -> None:
    client = _ck_client()
    try:
        # 连接默认库即为 trade_ck
        (current_db,) = client.query("SELECT currentDatabase()").result_rows[0]
        assert current_db == CK_DB

        (dwd_count,) = client.query("SELECT count() FROM dwd_trade_execution").result_rows[0]
        (dws_count,) = client.query("SELECT count() FROM dws_trade_flow_daily").result_rows[0]
        assert dwd_count >= 30
        assert dws_count >= 30

        rows = client.query(
            "SELECT exec_id, prod_code, trade_date, side, trade_amount, desk_id, trader_name, "
            "trader_phone FROM dwd_trade_execution ORDER BY trade_date, exec_id LIMIT 5"
        ).result_rows
        assert len(rows) == 5
        assert all(row[1] and row[5] and row[6] for row in rows)

        # 聚合查询可用
        agg = client.query(
            "SELECT desk_id, count(), round(sum(trade_amount), 2) "
            "FROM dwd_trade_execution GROUP BY desk_id ORDER BY desk_id"
        ).result_rows
        assert {row[0] for row in agg} == {"DESK_A", "DESK_B"}
    finally:
        client.close()


def test_ck_ro_database_isolation_and_ddl_denied() -> None:
    client = _ck_client()
    try:
        # 库隔离：ck_ro 仅能看到授权的 trade_ck 库
        databases = {
            row[0] for row in client.query("SHOW DATABASES").result_rows
        }
        assert databases == {"trade_ck"}

        # 任何 DDL 均被拒绝（CREATE DATABASE / CREATE TABLE）
        with pytest.raises((DatabaseError, OperationalError)) as excinfo:
            client.command("CREATE DATABASE trade_ck_hack")
        assert _is_write_rejected(excinfo)

        with pytest.raises((DatabaseError, OperationalError)) as excinfo:
            client.command(
                "CREATE TABLE trade_ck.hack_table (id UInt8) ENGINE = MergeTree ORDER BY id"
            )
        assert _is_write_rejected(excinfo)
    finally:
        client.close()


def test_ck_ro_insert_denied_readonly() -> None:
    client = _ck_client()
    try:
        with pytest.raises(DatabaseError) as excinfo:
            client.command(
                "INSERT INTO trade_ck.dwd_trade_execution "
                "(exec_id, prod_code, trade_date, side, trade_amount, fee_amount, desk_id, "
                "trader_name, trader_phone) VALUES "
                "('EX_HACK', 'X', '2026-12-18', 'BUY', 1.0, 0.0, 'DESK_A', 'test', '13800000000')"
            )
        assert _is_write_rejected(excinfo)

        # 数据未被写入
        (count,) = client.query(
            "SELECT count() FROM dwd_trade_execution WHERE exec_id = 'EX_HACK'"
        ).result_rows[0]
        assert count == 0
    finally:
        client.close()


def test_ck_ro_drop_table_denied_readonly() -> None:
    client = _ck_client()
    try:
        (count_before,) = client.query("SELECT count() FROM dwd_trade_execution").result_rows[0]

        with pytest.raises(DatabaseError) as excinfo:
            client.command("DROP TABLE trade_ck.dwd_trade_execution")
        assert _is_write_rejected(excinfo)

        # 表仍然存在且数据完好
        (count_after,) = client.query("SELECT count() FROM dwd_trade_execution").result_rows[0]
        assert count_after == count_before
    finally:
        client.close()
