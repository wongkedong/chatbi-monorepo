"""Phase 2A Task 1 验收测试：元数据扩展 DDL、限额/申赎数仓底表、只读权限与角色属性。"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.db.init_seed import PHASE2A_MIGRATION_SQL, init_all
from app.models.meta import UserInfo
from app.security.auth import get_demo_user
from app.services.query_orchestrator import list_users

NEW_WAREHOUSE_TABLES = (
    "dwd_limit_rule",
    "dws_limit_usage_daily",
    "dws_prod_flow_daily",
)


@pytest.fixture(scope="module", autouse=True)
def seeded_databases() -> None:
    """测试前幂等初始化双库（含 phase2a.sql 迁移）。"""
    init_all()


def _columns(conn: psycopg.Connection, tables: tuple[str, ...]) -> dict[tuple[str, str], Any]:
    rows = conn.execute(
        "SELECT table_name, column_name, data_type, udt_name "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = ANY(%s)",
        (list(tables),),
    ).fetchall()
    return {(row["table_name"], row["column_name"]): row for row in rows}


def _count(conn: psycopg.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()["cnt"]


# ---------------------------------------------------------------------------
# 1. 元数据扩展表与列结构
# ---------------------------------------------------------------------------


def test_phase2a_metadata_tables_and_columns() -> None:
    conn = get_meta_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        expected_tables = {
            "meta_domain",
            "meta_few_shot",
            "meta_entity_config",
            "meta_field_pool",
            "meta_data_object",
            "meta_join_edge",
        }
        assert expected_tables <= tables, f"缺少元数据表：{expected_tables - tables}"

        columns = _columns(
            conn,
            (
                "meta_domain",
                "meta_few_shot",
                "meta_entity_config",
                "meta_field_pool",
                "meta_data_object",
            ),
        )

        # meta_domain
        for column in (
            "domain_id",
            "domain_name",
            "entity_name",
            "description",
            "prompt_hints",
            "status",
        ):
            assert ("meta_domain", column) in columns, f"meta_domain 缺少列 {column}"
        assert columns[("meta_domain", "domain_id")]["udt_name"] == "varchar"

        # meta_few_shot
        for column in ("shot_id", "domain_id", "question", "dsl_json", "note", "status"):
            assert ("meta_few_shot", column) in columns, f"meta_few_shot 缺少列 {column}"
        assert columns[("meta_few_shot", "dsl_json")]["data_type"] == "jsonb"

        # meta_entity_config
        for column in (
            "entity_index_key",
            "domain_id",
            "display_name",
            "source_object_id",
            "code_col",
            "name_col",
            "alias_cols",
            "target_code_pool_id",
        ):
            assert ("meta_entity_config", column) in columns, (
                f"meta_entity_config 缺少列 {column}"
            )
        assert columns[("meta_entity_config", "alias_cols")]["udt_name"] == "_text"

        # meta_field_pool 扩展列
        for column in (
            "domain_id",
            "pool_kind",
            "formula_expr",
            "formula_deps",
            "additivity",
            "entity_index_key",
        ):
            assert ("meta_field_pool", column) in columns, (
                f"meta_field_pool 缺少扩展列 {column}"
            )
        assert columns[("meta_field_pool", "formula_deps")]["udt_name"] == "_text"
        assert columns[("meta_field_pool", "pool_kind")]["udt_name"] == "varchar"
        assert columns[("meta_field_pool", "additivity")]["udt_name"] == "varchar"

        # meta_data_object 扩展列
        assert ("meta_data_object", "domain_id") in columns

        # meta_field_pool 列默认值
        defaults = {
            row["column_name"]: row["column_default"]
            for row in conn.execute(
                "SELECT column_name, column_default FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'meta_field_pool' "
                "AND column_name IN ('domain_id', 'pool_kind', 'formula_deps', 'additivity')"
            ).fetchall()
        }
        assert "dom_product" in (defaults.get("domain_id") or "")
        assert "BASE" in (defaults.get("pool_kind") or "")
        assert "ADDITIVE" in (defaults.get("additivity") or "")
        assert (defaults.get("formula_deps") or "").startswith("'{}'")

        # meta_join_edge.cardinality 约束正式支持 N:M
        constraint_def = conn.execute(
            """
            SELECT pg_get_constraintdef(c.oid) AS def
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            WHERE t.relname = 'meta_join_edge' AND c.contype = 'c'
              AND pg_get_constraintdef(c.oid) LIKE '%cardinality%'
            """
        ).fetchone()
        assert constraint_def is not None
        assert "'N:M'" in constraint_def["def"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. 默认业务域、半可加标记、实体绑定、衍生公式池与 Few-Shot
# ---------------------------------------------------------------------------


def test_default_product_domain_seed_and_flags() -> None:
    conn = get_meta_conn()
    try:
        domain = conn.execute(
            "SELECT * FROM meta_domain WHERE domain_id = 'dom_product'"
        ).fetchone()
        assert domain is not None
        assert domain["domain_name"] == "产品域"
        assert domain["entity_name"] == "产品"
        assert domain["prompt_hints"]
        assert domain["status"] == "ACTIVE"

        # 老产品域数据全部归入 dom_product
        objects = conn.execute("SELECT * FROM meta_data_object").fetchall()
        assert len(objects) == 3
        assert {row["domain_id"] for row in objects} == {"dom_product"}

        pools = {
            row["pool_id"]: row
            for row in conn.execute("SELECT * FROM meta_field_pool").fetchall()
        }
        assert len(pools) == 13
        base_pools = {
            pool_id: row for pool_id, row in pools.items() if row["pool_kind"] == "BASE"
        }
        assert len(base_pools) == 12
        assert {row["domain_id"] for row in pools.values()} == {"dom_product"}

        # 半可加时点属性
        assert pools["pool_holding_share"]["additivity"] == "SEMI_ADDITIVE_LAST"
        assert pools["pool_aum"]["additivity"] == "SEMI_ADDITIVE_LAST"
        assert pools["pool_nav"]["additivity"] == "ADDITIVE"
        assert pools["pool_prod_code"]["additivity"] == "ADDITIVE"

        # 高基数实体索引绑定
        assert pools["pool_prod_name"]["entity_index_key"] == "idx_product"
        assert pools["pool_prod_code"]["entity_index_key"] is None

        # 产品域默认衍生公式池
        formula_pool = pools["pool_calc_nav"]
        assert formula_pool["pool_kind"] == "FORMULA"
        assert formula_pool["status"] == "ACTIVE"
        assert formula_pool["domain_id"] == "dom_product"
        assert formula_pool["additivity"] == "NON_ADDITIVE"
        assert formula_pool["formula_expr"] == (
            "ROUND(SUM(${pool_aum}) / NULLIF(SUM(${pool_holding_share}), 0), 4)"
        )
        assert list(formula_pool["formula_deps"]) == ["pool_aum", "pool_holding_share"]
        # 衍生公式池是逻辑池，不要求物理映射
        mapping_count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_pool_mapping WHERE pool_id = 'pool_calc_nav'"
        ).fetchone()["cnt"]
        assert mapping_count == 0

        # 实体索引配置
        entity_cfg = conn.execute(
            "SELECT * FROM meta_entity_config WHERE entity_index_key = 'idx_product'"
        ).fetchone()
        assert entity_cfg is not None
        assert entity_cfg["domain_id"] == "dom_product"
        assert entity_cfg["display_name"] == "产品"
        assert entity_cfg["source_object_id"] == "obj_prod_master"
        assert entity_cfg["code_col"] == "prod_code"
        assert entity_cfg["name_col"] == "prod_name"
        assert list(entity_cfg["alias_cols"]) == []
        assert entity_cfg["target_code_pool_id"] == "pool_prod_code"
        assert entity_cfg["status"] == "ACTIVE"

        # 3 条产品域动态 Few-Shot，DSL 均为合法 JSON 对象
        shots = conn.execute("SELECT * FROM meta_few_shot").fetchall()
        assert len(shots) == 3
        assert {row["domain_id"] for row in shots} == {"dom_product"}
        assert {row["status"] for row in shots} == {"ACTIVE"}
        for shot in shots:
            assert shot["question"]
            dsl = shot["dsl_json"]
            if isinstance(dsl, str):
                dsl = json.loads(dsl)
            assert isinstance(dsl, dict)
            assert dsl.get("status") == "READY"
            assert dsl.get("select")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. 严禁预置限额域元数据（留待 Task 6 零代码接入）
# ---------------------------------------------------------------------------


def test_no_limit_metadata_pre_seeded() -> None:
    conn = get_meta_conn()
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_domain WHERE domain_id = 'dom_limit'"
            ).fetchone()["cnt"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_domain WHERE domain_name LIKE %s",
                ("%限额%",),
            ).fetchone()["cnt"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_field_pool "
                "WHERE domain_id = 'dom_limit' OR pool_id LIKE %s OR pool_name LIKE %s",
                ("%limit%", "%限额%"),
            ).fetchone()["cnt"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_data_object "
                "WHERE domain_id = 'dom_limit' OR obj_id LIKE %s OR table_name LIKE %s",
                ("%limit%", "%limit%"),
            ).fetchone()["cnt"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_few_shot WHERE domain_id = 'dom_limit'"
            ).fetchone()["cnt"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_entity_config "
                "WHERE entity_index_key = 'idx_limit_rule' OR domain_id = 'dom_limit'"
            ).fetchone()["cnt"]
            == 0
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. 数仓合规限额与申赎流水底表数据
# ---------------------------------------------------------------------------


def test_warehouse_limit_and_flow_tables_seeded() -> None:
    conn = get_warehouse_ro_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert set(NEW_WAREHOUSE_TABLES) <= tables, (
            f"数仓缺少 Phase 2A 表：{set(NEW_WAREHOUSE_TABLES) - tables}"
        )

        # 限额规则：至少 5 条，分属 DESK_A 与 DESK_B
        rules = conn.execute("SELECT * FROM dwd_limit_rule").fetchall()
        assert len(rules) >= 5
        desk_counts = {
            row["desk_id"]: row["cnt"]
            for row in conn.execute(
                "SELECT desk_id, COUNT(*) AS cnt FROM dwd_limit_rule GROUP BY desk_id"
            ).fetchall()
        }
        assert set(desk_counts) == {"DESK_A", "DESK_B"}
        assert all(cnt >= 1 for cnt in desk_counts.values())
        for rule in rules:
            assert rule["limit_cap"] > 0
            assert 0 < rule["warn_ratio"] <= 1
            assert rule["limit_name"]
            assert rule["limit_type"]

        # 每日占用敞口：覆盖 2026-12-07 ~ 2026-12-18，正常/预警/超限三态齐全
        usage_stat = conn.execute(
            "SELECT COUNT(*) AS total, COUNT(DISTINCT limit_id) AS limits, "
            "COUNT(DISTINCT trade_date) AS days, MIN(trade_date) AS min_dt, "
            "MAX(trade_date) AS max_dt FROM dws_limit_usage_daily"
        ).fetchone()
        assert usage_stat["limits"] == len(rules)
        assert usage_stat["days"] == 10
        assert usage_stat["min_dt"] == date(2026, 12, 7)
        assert usage_stat["max_dt"] == date(2026, 12, 18)
        assert usage_stat["total"] == len(rules) * 10

        latest_status = conn.execute(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE u.used_exposure < r.limit_cap * r.warn_ratio
                ) AS normal_cnt,
                COUNT(*) FILTER (
                    WHERE u.used_exposure >= r.limit_cap * r.warn_ratio
                      AND u.used_exposure < r.limit_cap
                ) AS warn_cnt,
                COUNT(*) FILTER (
                    WHERE u.used_exposure >= r.limit_cap
                ) AS over_cnt
            FROM dws_limit_usage_daily u
            JOIN dwd_limit_rule r ON r.limit_id = u.limit_id
            WHERE u.trade_date = DATE '2026-12-18'
            """
        ).fetchone()
        assert latest_status["normal_cnt"] >= 1
        assert latest_status["warn_cnt"] >= 1
        assert latest_status["over_cnt"] >= 1
        assert (
            latest_status["normal_cnt"]
            + latest_status["warn_cnt"]
            + latest_status["over_cnt"]
            == len(rules)
        )

        # 占用敞口 desk_id 与规则归属一致（为跨实体 RLS 隔离提供正确数据）
        mismatch = conn.execute(
            "SELECT COUNT(*) AS cnt FROM dws_limit_usage_daily u "
            "JOIN dwd_limit_rule r ON r.limit_id = u.limit_id "
            "WHERE u.desk_id <> r.desk_id"
        ).fetchone()["cnt"]
        assert mismatch == 0

        # 申赎流水：一天同一产品有多条记录，构成典型 N:M 场景
        flow_stat = conn.execute(
            "SELECT COUNT(*) AS total, COUNT(DISTINCT prod_code) AS prods, "
            "COUNT(DISTINCT trade_date) AS days, MIN(trade_date) AS min_dt, "
            "MAX(trade_date) AS max_dt FROM dws_prod_flow_daily"
        ).fetchone()
        assert flow_stat["prods"] == 6
        assert flow_stat["days"] == 10
        assert flow_stat["min_dt"] == date(2026, 12, 7)
        assert flow_stat["max_dt"] == date(2026, 12, 18)
        assert flow_stat["total"] == 6 * 10 * 3

        multi_flow_groups = conn.execute(
            "SELECT COUNT(*) AS cnt FROM ("
            "  SELECT prod_code, trade_date FROM dws_prod_flow_daily "
            "  GROUP BY prod_code, trade_date HAVING COUNT(*) > 1"
            ") AS g"
        ).fetchone()["cnt"]
        assert multi_flow_groups == 60, "每天同一产品应存在多条申赎流水"

        flow_types = {
            row["flow_type"]
            for row in conn.execute(
                "SELECT DISTINCT flow_type FROM dws_prod_flow_daily"
            ).fetchall()
        }
        assert flow_types == {"SUBSCRIBE", "REDEEM"}
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM dws_prod_flow_daily WHERE amount <= 0"
            ).fetchone()["cnt"]
            == 0
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. wh_readonly 仅表级 SELECT，新增表同样禁止写入
# ---------------------------------------------------------------------------


def test_wh_readonly_has_select_on_new_tables() -> None:
    conn = get_warehouse_ro_conn()
    try:
        for table in NEW_WAREHOUSE_TABLES:
            privileges = conn.execute(
                "SELECT "
                "has_table_privilege(current_user, %s, 'SELECT') AS p_select, "
                "has_table_privilege(current_user, %s, 'INSERT') AS p_insert, "
                "has_table_privilege(current_user, %s, 'UPDATE') AS p_update, "
                "has_table_privilege(current_user, %s, 'DELETE') AS p_delete, "
                "has_table_privilege(current_user, %s, 'TRUNCATE') AS p_truncate",
                (table, table, table, table, table),
            ).fetchone()
            assert privileges["p_select"] is True, f"wh_readonly 缺少 {table} 的 SELECT"
            assert privileges["p_insert"] is False
            assert privileges["p_update"] is False
            assert privileges["p_delete"] is False
            assert privileges["p_truncate"] is False
            assert _count(conn, table) > 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO dwd_limit_rule VALUES "
        "('LIM_X', '越权规则', 'Y999', 'DESK_A', '测试', 1.0, 0.8)",
        "UPDATE dwd_limit_rule SET limit_cap = 0 WHERE limit_id = 'LIM_A001'",
        "DELETE FROM dwd_limit_rule",
        "TRUNCATE dwd_limit_rule",
        "INSERT INTO dws_limit_usage_daily VALUES "
        "('LIM_A001', DATE '2026-12-19', 1.0, 'DESK_A')",
        "UPDATE dws_limit_usage_daily SET used_exposure = 0",
        "DELETE FROM dws_limit_usage_daily",
        "INSERT INTO dws_prod_flow_daily VALUES "
        "('FLX', 'Y001', DATE '2026-12-19', 'SUBSCRIBE', 1.0, 'MGR_A')",
        "UPDATE dws_prod_flow_daily SET amount = 0",
        "DELETE FROM dws_prod_flow_daily",
        "DROP TABLE dwd_limit_rule",
        "CREATE TABLE tmp_phase2a_should_fail (id INTEGER)",
    ],
)
def test_wh_readonly_rejects_writes_on_new_tables(sql: str) -> None:
    conn = get_warehouse_ro_conn()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
        conn.rollback()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. 角色属性扩展：allowed_desk_ids
# ---------------------------------------------------------------------------


def test_role_allowed_desk_ids_extended() -> None:
    users = {user["user_id"]: user for user in list_users()}
    assert users["admin"]["allowed_desk_ids"] is None
    assert users["mgr_a"]["allowed_desk_ids"] == ["DESK_A"]
    assert users["mgr_b"]["allowed_desk_ids"] == ["DESK_B"]
    # 保留原有 manager 维度属性
    assert users["admin"]["allowed_managers"] is None
    assert users["mgr_a"]["allowed_managers"] == ["MGR_A"]
    assert users["mgr_b"]["allowed_managers"] == ["MGR_B"]

    # Phase 2B：RLS 权限属性统一由 JWT attributes 承载（不再硬编码角色常量）
    mgr_a_user = get_demo_user("mgr_a")
    mgr_b_user = get_demo_user("mgr_b")
    admin_user = get_demo_user("admin")
    assert mgr_a_user is not None and mgr_b_user is not None and admin_user is not None
    assert mgr_a_user.attributes["allowed_desk_ids"] == ["DESK_A"]
    assert mgr_a_user.attributes["allowed_manager_ids"] == ["MGR_A"]
    assert mgr_b_user.attributes["allowed_desk_ids"] == ["DESK_B"]
    assert mgr_b_user.attributes["allowed_manager_ids"] == ["MGR_B"]
    assert "ADMIN" in admin_user.roles

    # 接口响应模型包含 allowed_desk_ids 且不丢失字段
    for user in users.values():
        model = UserInfo(**user)
        assert model.allowed_desk_ids == user["allowed_desk_ids"]


# ---------------------------------------------------------------------------
# 7. 幂等性：重复初始化与重复执行迁移脚本不产生重复数据
# ---------------------------------------------------------------------------


def test_phase2a_migration_is_idempotent() -> None:
    init_all()
    init_all()

    # 直接重复执行 phase2a.sql 也应幂等
    meta_conn = get_meta_conn()
    try:
        meta_conn.execute(PHASE2A_MIGRATION_SQL.read_text(encoding="utf-8"))
        meta_conn.commit()
        assert _count(meta_conn, "meta_domain") == 1
        assert _count(meta_conn, "meta_few_shot") == 3
        assert _count(meta_conn, "meta_entity_config") == 1
        assert _count(meta_conn, "meta_field_pool") == 13
        assert _count(meta_conn, "meta_data_object") == 3
        assert _count(meta_conn, "meta_pool_mapping") == 15
        assert _count(meta_conn, "meta_join_edge") == 3
    finally:
        meta_conn.close()

    wh_conn = get_warehouse_ro_conn()
    try:
        assert _count(wh_conn, "dwd_limit_rule") == 6
        assert _count(wh_conn, "dws_limit_usage_daily") == 60
        assert _count(wh_conn, "dws_prod_flow_daily") == 180
        assert _count(wh_conn, "dwd_prod_info") == 6
        assert _count(wh_conn, "dws_prod_val_daily") == 72
        assert _count(wh_conn, "dws_prod_perf_daily") == 60
        assert _count(wh_conn, "dim_trade_calendar") == 730
    finally:
        wh_conn.close()
