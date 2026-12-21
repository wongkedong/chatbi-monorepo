"""Phase 2B Task 2 验收测试：多数据源连接池、跨方言编译与跨库路由守卫。

覆盖：
1. 动态注册 mysql-risk 数据源并调用 test_connection 连通性探活成功；
2. 对 MySQL 数据对象编译含 CTE、聚合、NULLIF、中文别名、日期过滤与 LIMIT 的 SQL，
   经 sqlglot 转译后在 mysql-risk 上真实执行并返回精确数据；
3. 跨 PostgreSQL 与 MySQL 对象的联合查询被 CrossDatasourceJoinError 精准拦截。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db import ds_manager
from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.models.dsl import QueryDSL
from app.security.crypto import decrypt_secret, encrypt_secret
from app.services import meta_service
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_compiler import compile_sql
from app.services.sql_router import (
    CrossDatasourceJoinError,
    JoinStep,
    RoutePlan,
    route_query,
)

MYSQL_DS_ID = "ds_mysql_risk"
MYSQL_DS_NAME = "MySQL 信用风险模拟库"


def _insert_mysql_risk_metadata(conn: psycopg.Connection) -> None:
    settings = get_settings()
    encrypted_password = encrypt_secret(settings.MYSQL_RISK_RO_PASSWORD)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'mysql', %s, %s, %s, %s, %s, %s, FALSE, 'ACTIVE')",
            (
                MYSQL_DS_ID,
                MYSQL_DS_NAME,
                settings.MYSQL_RISK_HOST,
                settings.MYSQL_RISK_PORT,
                settings.MYSQL_RISK_DB,
                settings.MYSQL_RISK_RO_USER,
                encrypted_password,
                Jsonb({}),
            ),
        )

        cur.execute(
            "INSERT INTO meta_domain "
            "(domain_id, domain_name, entity_name, description, prompt_hints, status) "
            "VALUES ('dom_credit_risk', '信用风险域', '发行人', "
            "'MySQL 信用风险模拟库：发行人信息与信用风险敞口', "
            "'发行人名称、外部评级、信用敞口与风险价值', 'ACTIVE')"
        )

        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    "obj_mysql_issuer",
                    "MySQL 发行人信息",
                    "发行人基础信息与外部评级，粒度：发行人",
                    "dwd_issuer_info",
                    "SELECT * FROM dwd_issuer_info",
                    "ISSUER",
                    10,
                    None,
                    None,
                    "ACTIVE",
                    "dom_credit_risk",
                    MYSQL_DS_ID,
                ),
                (
                    "obj_mysql_exposure",
                    "MySQL 信用风险敞口日表",
                    "发行人每日信用风险敞口与 VaR，粒度：发行人×交易日",
                    "dws_credit_exposure_daily",
                    "SELECT * FROM dws_credit_exposure_daily",
                    "ISSUER_DATE",
                    20,
                    date(2026, 12, 18),
                    None,
                    "ACTIVE",
                    "dom_credit_risk",
                    MYSQL_DS_ID,
                ),
            ],
        )

        pools: list[tuple[Any, ...]] = [
            (
                "pool_mysql_issuer_name",
                "发行人名称",
                "发行人中文全称",
                "STRING",
                None,
                "HARD",
                False,
                ["发行人", "企业名称"],
                "dom_credit_risk",
                "BASE",
                None,
                [],
                "ADDITIVE",
            ),
            (
                "pool_mysql_ext_rating",
                "外部评级",
                "发行人外部信用评级",
                "STRING",
                None,
                "HARD",
                False,
                ["评级", "信用评级"],
                "dom_credit_risk",
                "BASE",
                None,
                [],
                "ADDITIVE",
            ),
            (
                "pool_mysql_credit_exposure",
                "信用敞口",
                "发行人信用风险敞口（元）",
                "NUMBER",
                "元",
                "HARD",
                False,
                ["敞口", "信用风险敞口"],
                "dom_credit_risk",
                "BASE",
                None,
                [],
                "ADDITIVE",
            ),
            (
                "pool_mysql_var95",
                "风险价值",
                "95% 置信度风险价值 VaR（元）",
                "NUMBER",
                "元",
                "SOFT",
                False,
                ["VaR", "var_95"],
                "dom_credit_risk",
                "BASE",
                None,
                [],
                "ADDITIVE",
            ),
            (
                "pool_mysql_trade_date",
                "风险交易日",
                "信用风险敞口统计交易日",
                "DATE",
                None,
                "SOFT",
                True,
                ["交易日", "日期"],
                "dom_credit_risk",
                "BASE",
                None,
                [],
                "ADDITIVE",
            ),
            (
                "pool_mysql_exposure_ratio",
                "敞口保障倍数",
                "信用敞口 / 风险价值（含 NULLIF 防除零）",
                "NUMBER",
                "倍",
                "SOFT",
                False,
                ["保障倍数", "敞口倍数"],
                "dom_credit_risk",
                "FORMULA",
                "ROUND(SUM(${pool_mysql_credit_exposure}) / "
                "NULLIF(SUM(${pool_mysql_var95}), 0), 4)",
                ["pool_mysql_credit_exposure", "pool_mysql_var95"],
                "NON_ADDITIVE",
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, status, domain_id, pool_kind, formula_expr, formula_deps, additivity) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s, %s, %s)",
            [
                (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    lock_level,
                    is_time_axis,
                    synonyms,
                    domain_id,
                    pool_kind,
                    formula_expr,
                    formula_deps,
                    additivity,
                )
                for (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    lock_level,
                    is_time_axis,
                    synonyms,
                    domain_id,
                    pool_kind,
                    formula_expr,
                    formula_deps,
                    additivity,
                ) in pools
            ],
        )

        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            [
                ("pool_mysql_issuer_name", "obj_mysql_issuer", "issuer_name", True),
                ("pool_mysql_ext_rating", "obj_mysql_issuer", "ext_rating", True),
                ("pool_mysql_credit_exposure", "obj_mysql_exposure", "credit_exposure", True),
                ("pool_mysql_var95", "obj_mysql_exposure", "var_95", True),
                ("pool_mysql_trade_date", "obj_mysql_exposure", "trade_date", True),
            ],
        )
        cur.execute(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                "obj_mysql_issuer",
                "obj_mysql_exposure",
                "1:N",
                Jsonb([{"left_field": "issuer_id", "right_field": "issuer_id"}]),
                "发行人与信用风险敞口日表按发行人编号关联（1:N）",
            ),
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def mysql_risk_metadata() -> Any:
    """模块级：重置基线并动态注册 MySQL 信用风险模拟数据源/元数据，测试后恢复基线。"""
    init_all()
    conn = get_meta_conn()
    try:
        _insert_mysql_risk_metadata(conn)
    finally:
        conn.close()
    yield
    ds_manager.close_all_pools()
    init_all()


# ---------------------------------------------------------------------------
# 1. 动态注册 mysql-risk 数据源 + test_connection 探活
# ---------------------------------------------------------------------------


def test_dynamic_mysql_datasource_registration_and_test_connection() -> None:
    settings = get_settings()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_datasource WHERE ds_id = %s", (MYSQL_DS_ID,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["dialect"] == "mysql"
    assert row["host"] == settings.MYSQL_RISK_HOST
    assert int(row["port"]) == int(settings.MYSQL_RISK_PORT) == 3306
    assert row["database_name"] == "risk_db"
    assert row["username"] == "risk_ro"
    assert row["encrypted_password"] != settings.MYSQL_RISK_RO_PASSWORD
    assert decrypt_secret(row["encrypted_password"]) == settings.MYSQL_RISK_RO_PASSWORD

    cfg = ds_manager.load_datasource_config(MYSQL_DS_ID)
    assert cfg.dialect == "mysql"
    assert cfg.password == settings.MYSQL_RISK_RO_PASSWORD

    result = ds_manager.test_connection(cfg)
    assert result["success"] is True
    assert result.success is True
    assert result["ok"] is True
    assert result["error"] is None
    assert result["dialect"] == "mysql"
    assert result["latency_ms"] >= 0
    assert bool(result) is True

    # 直接传入明文配置字典同样支持探活
    plain_result = ds_manager.test_connection(
        {
            "ds_id": MYSQL_DS_ID,
            "ds_name": MYSQL_DS_NAME,
            "dialect": "mysql",
            "host": settings.MYSQL_RISK_HOST,
            "port": settings.MYSQL_RISK_PORT,
            "database_name": settings.MYSQL_RISK_DB,
            "username": settings.MYSQL_RISK_RO_USER,
            "password": settings.MYSQL_RISK_RO_PASSWORD,
        }
    )
    assert plain_result["success"] is True

    # 错误凭证返回失败而非抛出异常
    bad_result = ds_manager.test_connection(
        {
            "ds_id": MYSQL_DS_ID,
            "dialect": "mysql",
            "host": settings.MYSQL_RISK_HOST,
            "port": settings.MYSQL_RISK_PORT,
            "database_name": settings.MYSQL_RISK_DB,
            "username": settings.MYSQL_RISK_RO_USER,
            "password": "definitely-wrong-password",
        }
    )
    assert bad_result["success"] is False
    assert bool(bad_result) is False
    assert bad_result["error"]

    # 默认 PG 数据源与只读查询能力
    pg_result = ds_manager.test_connection(ds_manager.load_datasource_config("ds_default_pg"))
    assert pg_result["success"] is True
    columns, rows = ds_manager.execute_readonly_query("ds_default_pg", "SELECT 1 AS ok")
    assert columns == ["ok"]
    assert rows == [{"ok": 1}]


def test_ds_manager_readonly_query_and_pool_invalidation() -> None:
    columns, rows = ds_manager.execute_readonly_query(
        MYSQL_DS_ID, "SELECT 1 AS one_plus_one_check"
    )
    assert columns == ["one_plus_one_check"]
    assert rows == [{"one_plus_one_check": 1}]
    assert MYSQL_DS_ID in ds_manager.get_cached_ds_ids()

    # 更新配置指纹后连接池自动失效并重建，查询仍成功
    conn = get_meta_conn()
    try:
        original = conn.execute(
            "SELECT extra_params_json FROM meta_datasource WHERE ds_id = %s",
            (MYSQL_DS_ID,),
        ).fetchone()["extra_params_json"]
        conn.execute(
            "UPDATE meta_datasource SET extra_params_json = %s WHERE ds_id = %s",
            (Jsonb({"charset": "utf8mb4", "pool_probe": 2}), MYSQL_DS_ID),
        )
        conn.commit()
    finally:
        conn.close()
    try:
        columns, rows = ds_manager.execute_readonly_query(
            MYSQL_DS_ID, "SELECT 2 AS probe"
        )
        assert columns == ["probe"]
        assert rows == [{"probe": 2}]
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "UPDATE meta_datasource SET extra_params_json = %s WHERE ds_id = %s",
                (Jsonb(original or {}), MYSQL_DS_ID),
            )
            conn.commit()
        finally:
            conn.close()

    # 只读事务：写入语句必须被拒绝
    with pytest.raises(Exception):
        ds_manager.execute_readonly_query(
            MYSQL_DS_ID, "DELETE FROM dwd_issuer_info WHERE issuer_id = 'ISS001'"
        )

    ds_manager.invalidate_ds_pool(MYSQL_DS_ID)
    assert MYSQL_DS_ID not in ds_manager.get_cached_ds_ids()


# ---------------------------------------------------------------------------
# 2. MySQL 跨方言编译 -> sqlglot 转译 -> 真实执行
# ---------------------------------------------------------------------------


def _mysql_query_dsl() -> QueryDSL:
    return QueryDSL(
        select=[
            {"pool_id": "pool_mysql_issuer_name", "agg": "NONE", "alias": "发行人名称"},
            {"pool_id": "pool_mysql_ext_rating", "agg": "NONE", "alias": "外部评级"},
            {"pool_id": "pool_mysql_credit_exposure", "agg": "SUM", "alias": "信用敞口"},
            {"pool_id": "pool_mysql_exposure_ratio", "agg": "NONE", "alias": "敞口保障倍数"},
        ],
        time_range={
            "time_pool_id": "pool_mysql_trade_date",
            "type": "ABSOLUTE",
            "start_date": "2026-12-14",
            "end_date": "2026-12-18",
        },
        filters={"logic": "AND", "conditions": []},
        order_by=[
            {"pool_id": "pool_mysql_credit_exposure", "agg": "SUM", "direction": "DESC"}
        ],
        limit=3,
    )


def test_mysql_compiled_sql_transpile_and_real_execution() -> None:
    dsl = _mysql_query_dsl()
    plan = route_query(dsl)
    assert plan.datasource_id == MYSQL_DS_ID
    assert plan.dialect == "mysql"
    assert plan.datasource_name == MYSQL_DS_NAME
    assert set(plan.objects) == {"obj_mysql_issuer", "obj_mysql_exposure"}
    assert len(plan.joins) == 1

    compiled = compile_sql(dsl, plan, "admin")
    assert compiled.dialect == "mysql"
    assert compiled.datasource_id == MYSQL_DS_ID
    assert compiled.caliber_card["dialect"] == "mysql"
    assert compiled.caliber_card["datasource_id"] == MYSQL_DS_ID
    assert compiled.caliber_card["datasource_name"] == MYSQL_DS_NAME
    assert compiled.caliber_card["effective_date"] == "2026-12-14 ~ 2026-12-18"

    sql = compiled.sql
    # CTE / 聚合 / NULLIF / 中文别名 / 日期过滤 / LIMIT 均存在于 MySQL SQL
    assert "WITH" in sql.upper()
    assert "cte_obj_mysql_issuer" in sql
    assert "cte_obj_mysql_exposure" in sql
    assert "SUM(" in sql.upper()
    assert "NULLIF(" in sql.upper()
    assert "`发行人名称`" in sql
    assert "`外部评级`" in sql
    assert "`信用敞口`" in sql
    assert "'2026-12-14'" in sql and "'2026-12-18'" in sql
    assert sql.upper().rstrip().endswith("LIMIT 3")
    assert "dim_trade_calendar" not in sql
    assert '"' not in sql  # PostgreSQL 双引号标识符已转译为 MySQL 反引号

    columns, rows = ds_manager.execute_readonly_query(MYSQL_DS_ID, sql)
    assert columns == ["发行人名称", "外部评级", "信用敞口", "敞口保障倍数"]
    assert len(rows) == 3

    # 2026-12-14 ~ 2026-12-18 信用敞口合计 Top3：ISS001 / ISS002 / ISS003
    assert rows[0]["发行人名称"] == "华信实业集团有限公司"
    assert rows[0]["外部评级"] == "AAA"
    assert rows[0]["信用敞口"] == 6175000000
    assert float(rows[0]["敞口保障倍数"]) == 31.25

    assert rows[1]["发行人名称"] == "鼎盛能源股份有限公司"
    assert rows[1]["外部评级"] == "AA+"
    assert rows[1]["信用敞口"] == 4841200000

    assert rows[2]["发行人名称"] == "蓝海科技集团有限公司"
    assert rows[2]["外部评级"] == "AA"
    assert rows[2]["信用敞口"] == 4248400000

    # 通过编排层统一执行入口同样支持按数据源路由执行
    columns2, rows2 = execute_compiled_sql(compiled.sql, compiled.datasource_id)
    assert columns2 == columns
    assert rows2 == rows

    # 元数据 Dry-Run 对 MySQL 数据源生效
    dry = meta_service.dry_run_sql("SELECT * FROM dwd_issuer_info", MYSQL_DS_ID)
    assert dry["valid"] is True, dry["error"]
    assert "contact_phone" in dry["columns"]


def test_cross_datasource_join_is_blocked() -> None:
    conn = get_meta_conn()
    try:
        edge = conn.execute(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description) "
            "VALUES ('obj_prod_master', 'obj_mysql_exposure', '1:1', %s, %s) "
            "RETURNING edge_id",
            (
                Jsonb([{"left_field": "prod_code", "right_field": "issuer_id"}]),
                "跨 PG/MySQL 测试边",
            ),
        ).fetchone()
        conn.commit()
        edge_id = edge["edge_id"]
    finally:
        conn.close()

    cross_dsl = QueryDSL(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE"},
            {"pool_id": "pool_mysql_credit_exposure", "agg": "SUM"},
        ],
        limit=10,
    )
    try:
        with pytest.raises(CrossDatasourceJoinError) as excinfo:
            route_query(cross_dsl)
        message = str(excinfo.value)
        assert "跨物理数据源" in message
        assert "ds_default_pg" in message
        assert MYSQL_DS_ID in message

        # 即使绕过路由器直接构造跨库 RoutePlan，编译器同样拦截
        manual_plan = RoutePlan(
            required_pools=["pool_prod_name", "pool_mysql_credit_exposure"],
            objects=["obj_prod_master", "obj_mysql_exposure"],
            joins=[
                JoinStep(
                    left_obj_id="obj_prod_master",
                    right_obj_id="obj_mysql_exposure",
                    cardinality="1:1",
                    join_keys=[{"left_field": "prod_code", "right_field": "issuer_id"}],
                )
            ],
            datasource_id="ds_default_pg",
            dialect="postgres",
        )
        with pytest.raises(CrossDatasourceJoinError):
            compile_sql(cross_dsl, manual_plan, "admin")
    finally:
        conn = get_meta_conn()
        try:
            conn.execute("DELETE FROM meta_join_edge WHERE edge_id = %s", (edge_id,))
            conn.commit()
        finally:
            conn.close()
