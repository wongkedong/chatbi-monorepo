"""Phase 1.5 Task 1 验收测试：PostgreSQL 双库种子数据、原生类型与账号物理隔离。"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import psycopg
import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.db.init_seed import init_all


@pytest.fixture(scope="module", autouse=True)
def seeded_databases() -> None:
    """测试前幂等初始化 chatbi_meta 与 chatbi_warehouse。"""
    init_all()


def _table_names(conn: psycopg.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT tablename AS name FROM pg_tables WHERE schemaname = 'public'"
    ).fetchall()
    return {row["name"] for row in rows}


def _count(conn: psycopg.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()["cnt"]


def test_chatbi_meta_pgvector_extension_enabled() -> None:
    """chatbi_meta 必须安装 pgvector 扩展。"""
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        ).fetchone()
        assert row is not None, "chatbi_meta 未启用 vector 扩展"
        assert row["extversion"], "vector 扩展版本为空"
    finally:
        conn.close()


def test_metadata_tables_and_seed_counts() -> None:
    """元数据库 6 张表存在，种子数据行数完整。"""
    conn = get_meta_conn()
    try:
        expected_counts = {
            "meta_field_pool": 13,
            "meta_data_object": 3,
            "meta_pool_mapping": 15,
            "meta_join_edge": 3,
            "meta_rls_rule": 2,
            "query_audit_log": 0,
        }
        tables = _table_names(conn)
        for table, expected in expected_counts.items():
            assert table in tables, f"缺少元数据表：{table}"
            assert _count(conn, table) == expected, f"{table} 行数应为 {expected}"

        # 数据对象与 latest_biz_date
        objects = {
            row["obj_id"]: row
            for row in conn.execute("SELECT * FROM meta_data_object").fetchall()
        }
        assert set(objects) == {"obj_prod_master", "obj_prod_valuation", "obj_prod_perf"}
        assert objects["obj_prod_valuation"]["latest_biz_date"] == date(2026, 12, 18)
        assert objects["obj_prod_perf"]["latest_biz_date"] == date(2026, 12, 17)

        # 字段池：原生 TEXT[] / JSONB / BOOLEAN 取值正确
        pools = {
            row["pool_id"]: row
            for row in conn.execute("SELECT * FROM meta_field_pool").fetchall()
        }
        assert len(pools) == 13
        assert pools["pool_prod_code"]["lock_level"] == "SOFT"
        assert pools["pool_prod_name"]["lock_level"] == "HARD"
        assert pools["pool_holding_share"]["lock_level"] == "HARD"
        assert pools["pool_trade_date"]["is_time_axis"] is True
        assert pools["pool_trade_date"]["lock_level"] == "SOFT"
        assert pools["pool_prod_type"]["is_time_axis"] is False

        assert isinstance(pools["pool_holding_share"]["synonyms"], list)
        for keyword in ("份额", "持有份额", "头寸"):
            assert keyword in pools["pool_holding_share"]["synonyms"]

        assert pools["pool_prod_type"]["enum_values"] == {
            "权益类": "01",
            "固收类": "02",
            "混合类": "03",
        }
        assert pools["pool_prod_code"]["enum_values"] is None

        # 产品代码主映射主数据，副映射估值与业绩
        prod_code_mappings = {
            row["obj_id"]: row["is_primary"]
            for row in conn.execute(
                "SELECT obj_id, is_primary FROM meta_pool_mapping "
                "WHERE pool_id = 'pool_prod_code'"
            ).fetchall()
        }
        assert prod_code_mappings == {
            "obj_prod_master": True,
            "obj_prod_valuation": False,
            "obj_prod_perf": False,
        }
        # 产品名称仅主映射主数据
        name_objs = {
            row["obj_id"]
            for row in conn.execute(
                "SELECT obj_id FROM meta_pool_mapping WHERE pool_id = 'pool_prod_name'"
            ).fetchall()
        }
        assert name_objs == {"obj_prod_master"}

        # 关联拓扑边 3 条，估值与业绩按 prod_code + trade_date 做 1:1 关联
        edges = conn.execute("SELECT * FROM meta_join_edge").fetchall()
        assert len(edges) == 3
        edge_vp = next(
            e
            for e in edges
            if {e["left_obj_id"], e["right_obj_id"]}
            == {"obj_prod_valuation", "obj_prod_perf"}
        )
        assert edge_vp["cardinality"] == "1:1"
        assert isinstance(edge_vp["join_keys"], list)
        assert [(k["left_field"], k["right_field"]) for k in edge_vp["join_keys"]] == [
            ("prod_code", "prod_code"),
            ("trade_date", "trade_date"),
        ]

        # RLS 规则：BOOLEAN 生效
        rls = conn.execute(
            "SELECT * FROM meta_rls_rule WHERE policy_key = 'rls_fund_manager'"
        ).fetchone()
        assert rls is not None
        assert rls["filter_expr"] == "manager_id IN (:allowed_values)"
        assert rls["is_active"] is True
    finally:
        conn.close()


def test_metadata_native_column_types() -> None:
    """6 张元数据表使用原生 JSONB / TEXT[] / BOOLEAN / VECTOR(1024)。"""
    conn = get_meta_conn()
    try:
        columns = {
            (row["table_name"], row["column_name"]): row
            for row in conn.execute(
                "SELECT table_name, column_name, data_type, udt_name "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' "
                "AND table_name IN ('meta_field_pool', 'meta_data_object', "
                "'meta_pool_mapping', 'meta_join_edge', 'meta_rls_rule', 'query_audit_log')"
            ).fetchall()
        }

        # TEXT[]
        assert columns[("meta_field_pool", "synonyms")]["data_type"] == "ARRAY"
        assert columns[("meta_field_pool", "synonyms")]["udt_name"] == "_text"

        # JSONB
        for key in (
            ("meta_field_pool", "enum_values"),
            ("meta_join_edge", "join_keys"),
            ("query_audit_log", "recalled_pools"),
            ("query_audit_log", "dsl"),
            ("query_audit_log", "caliber_card"),
        ):
            assert columns[key]["data_type"] == "jsonb", f"{key} 应为 JSONB"

        # BOOLEAN
        for key in (
            ("meta_field_pool", "is_time_axis"),
            ("meta_pool_mapping", "is_primary"),
            ("meta_rls_rule", "is_active"),
        ):
            assert columns[key]["data_type"] == "boolean", f"{key} 应为 BOOLEAN"

        # VECTOR(1024)
        vector_type = conn.execute(
            "SELECT format_type(a.atttypid, a.atttypmod) AS col_type "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "WHERE c.relname = 'meta_field_pool' AND a.attname = 'embedding'"
        ).fetchone()
        assert vector_type["col_type"] == "vector(1024)"
    finally:
        conn.close()


def test_warehouse_tables_and_row_counts() -> None:
    """数仓 4 张表存在，种子数据行数与关键业务分布符合预期。"""
    conn = get_warehouse_ro_conn()
    try:
        expected_counts = {
            "dwd_prod_info": 6,
            "dws_prod_val_daily": 72,
            "dws_prod_perf_daily": 60,
            "dim_trade_calendar": 730,
        }
        tables = _table_names(conn)
        for table, expected in expected_counts.items():
            assert table in tables, f"缺少数仓表：{table}"
            assert _count(conn, table) == expected, f"{table} 行数应为 {expected}"

        # 产品归属：MGR_A 4 只、MGR_B 2 只
        manager_counts = {
            row["manager_id"]: row["cnt"]
            for row in conn.execute(
                "SELECT manager_id, COUNT(*) AS cnt FROM dwd_prod_info GROUP BY manager_id"
            ).fetchall()
        }
        assert manager_counts == {"MGR_A": 4, "MGR_B": 2}

        products = {
            row["prod_code"]: row["prod_name"]
            for row in conn.execute("SELECT prod_code, prod_name FROM dwd_prod_info").fetchall()
        }
        assert products["Y001"] == "Y产品(稳健权益)"
        assert products["Y002"] == "蓝筹精选混合"

        # 估值表最新日期为 2026-12-18，含 10 个展示交易日 + 2 个历史同比/环比对照日
        val_stat = conn.execute(
            "SELECT MAX(trade_date) AS max_dt, MIN(trade_date) AS min_dt, "
            "COUNT(DISTINCT trade_date) AS days FROM dws_prod_val_daily"
        ).fetchone()
        assert val_stat["max_dt"] == date(2026, 12, 18)
        assert val_stat["min_dt"] == date(2025, 12, 18)
        assert val_stat["days"] == 12

        # 业绩表最新日期故意停留在 2026-12-17，覆盖 10 个交易日
        perf_stat = conn.execute(
            "SELECT MAX(trade_date) AS max_dt, MIN(trade_date) AS min_dt, "
            "COUNT(DISTINCT trade_date) AS days FROM dws_prod_perf_daily"
        ).fetchone()
        assert perf_stat["max_dt"] == date(2026, 12, 17)
        assert perf_stat["min_dt"] == date(2026, 12, 4)
        assert perf_stat["days"] == 10

        # 日历表覆盖 2025-2026 全年，周末为非交易日
        cal_stat = conn.execute(
            "SELECT COUNT(*) AS total, MIN(cal_date) AS min_dt, MAX(cal_date) AS max_dt, "
            "COUNT(*) FILTER (WHERE is_trading_day) AS trading_days "
            "FROM dim_trade_calendar"
        ).fetchone()
        assert cal_stat["total"] == 730
        assert cal_stat["min_dt"] == date(2025, 1, 1)
        assert cal_stat["max_dt"] == date(2026, 12, 31)
        weekend_trading = conn.execute(
            "SELECT COUNT(*) AS cnt FROM dim_trade_calendar "
            "WHERE is_trading_day AND EXTRACT(ISODOW FROM cal_date) IN (6, 7)"
        ).fetchone()["cnt"]
        assert weekend_trading == 0
    finally:
        conn.close()


def test_each_active_pool_has_exactly_one_primary_mapping() -> None:
    """每个活跃字段池有且仅有 1 条 is_primary=TRUE 的映射，且无孤立映射。"""
    conn = get_meta_conn()
    try:
        invalid_primary = conn.execute(
            """
            SELECT p.pool_id, COUNT(m.mapping_id) AS primary_cnt
            FROM meta_field_pool p
            LEFT JOIN meta_pool_mapping m
                   ON m.pool_id = p.pool_id AND m.is_primary
            WHERE p.status = 'ACTIVE' AND p.pool_kind = 'BASE'
            GROUP BY p.pool_id
            HAVING COUNT(m.mapping_id) <> 1
            """
        ).fetchall()
        assert invalid_primary == [], f"主映射数量异常：{invalid_primary}"

        orphan_mappings = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM meta_pool_mapping m
            LEFT JOIN meta_field_pool p ON p.pool_id = m.pool_id
            LEFT JOIN meta_data_object o ON o.obj_id = m.obj_id
            WHERE p.pool_id IS NULL OR o.obj_id IS NULL
            """
        ).fetchone()["cnt"]
        assert orphan_mappings == 0
    finally:
        conn.close()


def test_database_enforces_single_primary_mapping_constraint() -> None:
    """部分唯一索引必须拒绝同一字段池的第二条主映射。"""
    conn = get_meta_conn()
    try:
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
                "VALUES ('pool_prod_name', 'obj_prod_valuation', 'prod_code', TRUE)"
            )
        conn.rollback()
        primary_count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_pool_mapping "
            "WHERE pool_id = 'pool_prod_name' AND is_primary"
        ).fetchone()["cnt"]
        assert primary_count == 1
    finally:
        conn.close()


def test_wh_readonly_delete_raises_insufficient_privilege() -> None:
    """使用 wh_readonly 执行 DELETE 必须抛出 PostgreSQL InsufficientPrivilege。"""
    conn = get_warehouse_ro_conn()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM dwd_prod_info")
        conn.rollback()
    finally:
        conn.close()

    # 确认数据未被破坏
    check_conn = get_warehouse_ro_conn()
    try:
        assert _count(check_conn, "dwd_prod_info") == 6
    finally:
        check_conn.close()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO dwd_prod_info VALUES "
        "('Y999', '测试产品', '01', 'R2', 'MGR_A', '张明', DATE '2026-01-01')",
        "UPDATE dwd_prod_info SET prod_name = '被篡改' WHERE prod_code = 'Y001'",
        "DELETE FROM dwd_prod_info",
        "DROP TABLE dwd_prod_info",
        "CREATE TABLE tmp_should_fail (id INTEGER)",
        "TRUNCATE TABLE dwd_prod_info",
    ],
)
def test_wh_readonly_rejects_all_write_operations(sql: str) -> None:
    """只读账号在数据库引擎层被拦截一切写入与 DDL。"""
    conn = get_warehouse_ro_conn()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
        conn.rollback()
    finally:
        conn.close()


def test_init_all_is_idempotent() -> None:
    """重复执行初始化脚本后数据行数保持一致。"""
    init_all()
    meta_conn = get_meta_conn()
    wh_conn = get_warehouse_ro_conn()
    try:
        assert _count(meta_conn, "meta_field_pool") == 13
        assert _count(meta_conn, "meta_pool_mapping") == 15
        assert _count(wh_conn, "dws_prod_val_daily") == 72
        assert _count(wh_conn, "dws_prod_perf_daily") == 60
    finally:
        meta_conn.close()
        wh_conn.close()
