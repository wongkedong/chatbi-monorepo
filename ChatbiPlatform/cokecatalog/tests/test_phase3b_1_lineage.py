"""Phase 3B-1 Task 1 验收测试：治理元数据迁移与 sqlglot 三方言全链路血缘解析引擎。"""

from __future__ import annotations

import sys
from collections import deque
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import close_pools, get_meta_conn
from app.db.init_seed import (
    DEFAULT_ALERT_CHANNEL_ID,
    DEFAULT_MOCK_SINK_URL,
    PHASE3B_1_MIGRATION_SQL,
    apply_phase3b_1_migration,
    init_all,
)
from app.main import app
from app.security.auth import build_auth_headers
from app.security.crypto import decrypt_secret
from app.services import (
    favorite_service,
    lineage_service,
    meta_service,
    subscription_service,
)


@pytest.fixture(scope="module", autouse=True)
def seeded_databases() -> Iterator[None]:
    """模块级基线：重建双库并执行 Phase 3B-1 迁移。"""
    init_all()
    yield
    init_all()
    close_pools()


def _headers(user_id: str) -> dict[str, str]:
    return build_auth_headers(user_id)


def _columns(conn: Any, tables: tuple[str, ...]) -> dict[tuple[str, str], Any]:
    rows = conn.execute(
        "SELECT table_name, column_name, data_type, udt_name "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = ANY(%s)",
        (list(tables),),
    ).fetchall()
    return {(row["table_name"], row["column_name"]): row for row in rows}


def _find_path(
    edges: list[dict[str, Any]],
    start: tuple[str, str],
    end: tuple[str, str],
) -> list[tuple[str, str]] | None:
    adjacency: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for edge in edges:
        adjacency.setdefault(
            (edge["source_type"], edge["source_id"]), []
        ).append((edge["target_type"], edge["target_id"]))
    queue: deque[list[tuple[str, str]]] = deque([[start]])
    seen = {start}
    while queue:
        path = queue.popleft()
        if path[-1] == end:
            return path
        for next_node in adjacency.get(path[-1], []):
            if next_node in seen:
                continue
            seen.add(next_node)
            queue.append([*path, next_node])
    return None


def _create_formula_subscription(
    *, is_enabled: bool = True, sub_name: str = "推算净值定时推送"
) -> str:
    dsl = {
        "status": "READY",
        "select": [{"pool_id": "pool_calc_nav", "agg": "NONE", "alias": "推算单位净值"}],
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 100,
    }
    sub = subscription_service.create_subscription(
        "admin",
        {
            "sub_name": sub_name,
            "question": "查一下各产品的推算单位净值",
            "dsl_json": dsl,
            "cron_expr": "0 9 * * *",
            "channel_type": "mock_webhook",
            "is_enabled": is_enabled,
        },
    )
    return str(sub["sub_id"])


# ---------------------------------------------------------------------------
# 1. 幂等迁移：4 张新表、meta_data_object 健康状态列与默认 Mock 告警通道
# ---------------------------------------------------------------------------


def test_phase3b_1_migration_tables_columns_and_default_channel() -> None:
    conn = get_meta_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        expected_tables = {
            "meta_lineage_edge",
            "meta_inspection_run",
            "meta_inspection_item",
            "meta_governance_alert_channel",
        }
        assert expected_tables <= tables, f"缺少 Phase 3B-1 表：{expected_tables - tables}"

        columns = _columns(conn, tuple(expected_tables) + ("meta_data_object",))

        # meta_data_object 健康状态扩展列
        for column in ("health_status", "health_message", "last_inspected_at"):
            assert ("meta_data_object", column) in columns, (
                f"meta_data_object 缺少扩展列 {column}"
            )
        assert columns[("meta_data_object", "health_status")]["udt_name"] == "varchar"
        status_default = conn.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'meta_data_object' "
            "AND column_name = 'health_status'"
        ).fetchone()["column_default"]
        assert "HEALTHY" in (status_default or "")
        statuses = {
            row["health_status"]
            for row in conn.execute(
                "SELECT DISTINCT health_status FROM meta_data_object"
            ).fetchall()
        }
        assert statuses == {"HEALTHY"}

        # meta_lineage_edge
        for column in (
            "edge_id",
            "source_type",
            "source_id",
            "source_label",
            "target_type",
            "target_id",
            "target_label",
            "relation_type",
            "meta_json",
            "updated_at",
        ):
            assert ("meta_lineage_edge", column) in columns, (
                f"meta_lineage_edge 缺少列 {column}"
            )
        assert columns[("meta_lineage_edge", "meta_json")]["data_type"] == "jsonb"

        # meta_inspection_run
        for column in (
            "run_id",
            "trigger_type",
            "triggered_by",
            "total_objects",
            "healthy_count",
            "warning_count",
            "broken_count",
            "duration_ms",
            "started_at",
            "finished_at",
        ):
            assert ("meta_inspection_run", column) in columns, (
                f"meta_inspection_run 缺少列 {column}"
            )
        assert columns[("meta_inspection_run", "run_id")]["udt_name"] == "uuid"

        # meta_inspection_item
        for column in (
            "item_id",
            "run_id",
            "object_id",
            "datasource_id",
            "dialect",
            "prev_status",
            "curr_status",
            "error_code",
            "error_detail",
            "missing_columns_json",
            "type_diffs_json",
            "affected_pools_json",
            "affected_subscriptions_json",
            "latency_ms",
            "checked_at",
        ):
            assert ("meta_inspection_item", column) in columns, (
                f"meta_inspection_item 缺少列 {column}"
            )
        for json_column in (
            "missing_columns_json",
            "type_diffs_json",
            "affected_pools_json",
            "affected_subscriptions_json",
        ):
            assert columns[("meta_inspection_item", json_column)]["data_type"] == "jsonb"

        # meta_governance_alert_channel
        for column in (
            "channel_id",
            "channel_name",
            "channel_type",
            "webhook_url_encrypted",
            "sign_secret_encrypted",
            "notify_on_broken",
            "notify_on_recovery",
            "is_enabled",
            "updated_at",
        ):
            assert ("meta_governance_alert_channel", column) in columns, (
                f"meta_governance_alert_channel 缺少列 {column}"
            )

        # IM_MOCK_ENABLED=true 时默认 Mock Sink 告警通道幂等落库且密文可解密
        if get_settings().IM_MOCK_ENABLED:
            channel_rows = conn.execute(
                "SELECT * FROM meta_governance_alert_channel WHERE channel_id = %s",
                (DEFAULT_ALERT_CHANNEL_ID,),
            ).fetchall()
            assert len(channel_rows) == 1
            channel = channel_rows[0]
            assert channel["channel_type"] == "mock_webhook"
            assert channel["notify_on_broken"] is True
            assert channel["notify_on_recovery"] is True
            assert channel["is_enabled"] is True
            assert channel["webhook_url_encrypted"]
            assert DEFAULT_MOCK_SINK_URL not in channel["webhook_url_encrypted"]
            assert decrypt_secret(channel["webhook_url_encrypted"]) == DEFAULT_MOCK_SINK_URL
            assert channel["sign_secret_encrypted"] and decrypt_secret(
                channel["sign_secret_encrypted"]
            )

        # 重复执行迁移脚本与 Python 迁移入口保持幂等（不产生重复通道）
        conn.execute(PHASE3B_1_MIGRATION_SQL.read_text(encoding="utf-8"))
        conn.commit()
        apply_phase3b_1_migration(conn)
        channel_count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_governance_alert_channel"
        ).fetchone()["cnt"]
        assert channel_count == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. sqlglot 三方言 SQL 物理表与列血缘提取（CTE 临时别名不得误判为物理表）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dialect", "datasource_id", "sql", "cte_names", "expected_tables", "expected_columns"),
    [
        (
            "postgres",
            "ds_pg_lineage",
            """
            WITH base AS (
                SELECT prod_code, nav, aum
                FROM dws_prod_val_daily
                WHERE trade_date = DATE '2026-12-18'
            ), agg AS (
                SELECT prod_code, SUM(aum) AS total_aum, AVG(nav) AS avg_nav
                FROM base
                GROUP BY prod_code
            )
            SELECT a.prod_code AS prod_code,
                   p.prod_name AS prod_name,
                   a.total_aum AS total_aum,
                   a.avg_nav AS avg_nav
            FROM agg a
            JOIN dwd_prod_info p ON p.prod_code = a.prod_code
            """,
            {"base", "agg"},
            {
                "ds_pg_lineage::dws_prod_val_daily",
                "ds_pg_lineage::dwd_prod_info",
            },
            {
                "prod_code": {("dws_prod_val_daily", "prod_code")},
                "prod_name": {("dwd_prod_info", "prod_name")},
                "total_aum": {("dws_prod_val_daily", "aum")},
                "avg_nav": {("dws_prod_val_daily", "nav")},
            },
        ),
        (
            "mysql",
            "ds_mysql_lineage",
            """
            WITH ranked AS (
                SELECT cust_id, risk_score AS rs, update_time
                FROM risk_alert
                ORDER BY update_time DESC
            )
            SELECT r.cust_id AS customer_id,
                   r.rs AS risk_score,
                   c.cust_name AS cust_name
            FROM ranked r
            JOIN customer_info c ON c.cust_id = r.cust_id
            """,
            {"ranked"},
            {
                "ds_mysql_lineage::risk_alert",
                "ds_mysql_lineage::customer_info",
            },
            {
                "customer_id": {("risk_alert", "cust_id")},
                "risk_score": {("risk_alert", "risk_score")},
                "cust_name": {("customer_info", "cust_name")},
            },
        ),
        (
            "clickhouse",
            "ds_ck_lineage",
            """
            WITH t AS (
                SELECT trade_date, sum(amount) AS amt
                FROM trade_flow
                GROUP BY trade_date
            )
            SELECT trade_date, amt
            FROM t
            WHERE trade_date >= '2026-12-01'
            """,
            {"t"},
            {"ds_ck_lineage::trade_flow"},
            {
                "trade_date": {("trade_flow", "trade_date")},
                "amt": {("trade_flow", "amount")},
            },
        ),
    ],
)
def test_sqlglot_multidialect_physical_tables_exclude_cte(
    dialect: str,
    datasource_id: str,
    sql: str,
    cte_names: set[str],
    expected_tables: set[str],
    expected_columns: dict[str, set[tuple[str, str]]],
) -> None:
    result = lineage_service.parse_object_sql(sql, dialect, datasource_id)
    assert result["dialect"] == dialect
    assert set(result["tables"]) == expected_tables
    assert set(result["physical_tables"]) == {
        item.split("::", 1)[-1] for item in expected_tables
    }
    # CTE 临时表名不得出现在物理表节点集合中
    assert set(result["cte_names"]) == cte_names
    for cte in cte_names:
        assert all(not key.endswith(f"::{cte}") for key in result["tables"])
        assert all(name != cte for name in result["physical_tables"])
    for output_column, expected_sources in expected_columns.items():
        entry = result["columns"][output_column]
        actual_sources = {
            (source["physical_table_name"], source["physical_column"])
            for source in entry["sources"]
        }
        assert actual_sources == expected_sources, (
            f"列 {output_column} 物理来源不符：{actual_sources} != {expected_sources}"
        )


def test_sqlglot_star_alias_and_subquery_lineage() -> None:
    star = lineage_service.parse_object_sql(
        "SELECT * FROM dwd_prod_info", "postgres", "ds_default_pg"
    )
    assert star["tables"] == ["ds_default_pg::dwd_prod_info"]
    assert star["star_tables"] == ["ds_default_pg::dwd_prod_info"]

    cte_star = lineage_service.parse_object_sql(
        "WITH x AS (SELECT prod_code, nav AS unit_nav FROM dws_prod_val_daily) "
        "SELECT * FROM x",
        "postgres",
        "ds_default_pg",
    )
    assert cte_star["tables"] == ["ds_default_pg::dws_prod_val_daily"]
    assert cte_star["star_tables"] == []
    assert {
        (source["physical_table_name"], source["physical_column"])
        for source in cte_star["columns"]["unit_nav"]["sources"]
    } == {("dws_prod_val_daily", "nav")}

    subquery = lineage_service.parse_object_sql(
        "SELECT q.pc AS product_code, q.total_aum "
        "FROM (SELECT prod_code AS pc, SUM(aum) AS total_aum "
        "      FROM dws_prod_val_daily GROUP BY prod_code) q",
        "postgres",
        "ds_default_pg",
    )
    assert subquery["tables"] == ["ds_default_pg::dws_prod_val_daily"]
    assert {
        (source["physical_table_name"], source["physical_column"])
        for source in subquery["columns"]["product_code"]["sources"]
    } == {("dws_prod_val_daily", "prod_code")}
    assert {
        (source["physical_table_name"], source["physical_column"])
        for source in subquery["columns"]["total_aum"]["sources"]
    } == {("dws_prod_val_daily", "aum")}


# ---------------------------------------------------------------------------
# 3. 五级全链路血缘：物理表 -> 数据对象 -> 基础字段池 -> 衍生公式池 -> 定时订阅
# ---------------------------------------------------------------------------


def test_five_level_lineage_graph_and_filters() -> None:
    sub_id = _create_formula_subscription()
    try:
        # 未显式调用 rebuild：订阅写操作后的自动刷新钩子已重建血缘
        graph = lineage_service.get_lineage_graph()
        edges = graph["edges"]
        nodes = graph["nodes"]
        node_index = {(item["node_type"], item["node_id"]): item for item in nodes}

        assert (
            "PHYSICAL_TABLE",
            "ds_default_pg::dws_prod_val_daily",
        ) in node_index
        assert ("DATA_OBJECT", "obj_prod_valuation") in node_index
        assert ("FIELD_POOL", "pool_holding_share") in node_index
        assert ("FORMULA_POOL", "pool_calc_nav") in node_index
        assert ("SUBSCRIPTION", sub_id) in node_index
        assert node_index[("SUBSCRIPTION", sub_id)]["attributes"]["is_enabled"] is True

        def _has_edge(
            source_type: str,
            source_id: str,
            target_type: str,
            target_id: str,
            relation_type: str,
        ) -> dict[str, Any] | None:
            for edge in edges:
                if (
                    edge["source_type"] == source_type
                    and edge["source_id"] == source_id
                    and edge["target_type"] == target_type
                    and edge["target_id"] == target_id
                    and edge["relation_type"] == relation_type
                ):
                    return edge
            return None

        extracts = _has_edge(
            "PHYSICAL_TABLE",
            "ds_default_pg::dws_prod_val_daily",
            "DATA_OBJECT",
            "obj_prod_valuation",
            "EXTRACTS_FROM",
        )
        assert extracts is not None

        maps_to = _has_edge(
            "DATA_OBJECT",
            "obj_prod_valuation",
            "FIELD_POOL",
            "pool_holding_share",
            "MAPS_TO",
        )
        assert maps_to is not None
        assert maps_to["meta_json"]["physical_col"] == "holding_share"
        assert maps_to["meta_json"]["is_primary"] is True
        assert maps_to["meta_json"]["physical_table"] == "ds_default_pg::dws_prod_val_daily"
        assert maps_to["meta_json"]["physical_column"] == "holding_share"

        derives = _has_edge(
            "FIELD_POOL",
            "pool_aum",
            "FORMULA_POOL",
            "pool_calc_nav",
            "DERIVES_FROM",
        )
        assert derives is not None

        used_by = _has_edge(
            "FORMULA_POOL",
            "pool_calc_nav",
            "SUBSCRIPTION",
            sub_id,
            "USED_BY",
        )
        assert used_by is not None
        assert used_by["meta_json"]["is_enabled"] is True

        path = _find_path(
            edges,
            ("PHYSICAL_TABLE", "ds_default_pg::dws_prod_val_daily"),
            ("SUBSCRIPTION", sub_id),
        )
        assert path is not None
        node_types = [item[0] for item in path]
        assert "PHYSICAL_TABLE" in node_types
        assert "DATA_OBJECT" in node_types
        assert "FIELD_POOL" in node_types
        assert "FORMULA_POOL" in node_types
        assert node_types[-1] == "SUBSCRIPTION"
        # 验证五级顺序严格递增（物理表 -> 数据对象 -> 基础池 -> 公式池 -> 订阅）
        expected_order = {
            "PHYSICAL_TABLE": 0,
            "DATA_OBJECT": 1,
            "FIELD_POOL": 2,
            "FORMULA_POOL": 3,
            "SUBSCRIPTION": 4,
            "FAVORITE": 4,
        }
        orders = [expected_order[item[0]] for item in path]
        assert orders == sorted(orders)

        # 按业务域与数据源过滤
        domain_graph = lineage_service.get_lineage_graph(domain_id="dom_product")
        assert domain_graph["edge_count"] > 0
        assert all(
            edge["meta_json"].get("domain_id") == "dom_product"
            for edge in domain_graph["edges"]
        )
        ds_graph = lineage_service.get_lineage_graph(datasource_id="ds_default_pg")
        assert ds_graph["edge_count"] > 0
        assert all(
            edge["meta_json"].get("datasource_id") == "ds_default_pg"
            for edge in ds_graph["edges"]
        )
        empty_graph = lineage_service.get_lineage_graph(domain_id="dom_not_exists")
        assert empty_graph["edge_count"] == 0
    finally:
        subscription_service.delete_subscription(sub_id, "admin")
        graph_after = lineage_service.get_lineage_graph()
        assert all(
            not (
                node["node_type"] == "SUBSCRIPTION" and node["node_id"] == sub_id
            )
            for node in graph_after["nodes"]
        )


def test_multidialect_objects_in_lineage_graph() -> None:
    """MySQL / ClickHouse 数据对象接入图谱时仅保留真实物理表，CTE 不入图。"""
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES "
            "('ds_mysql_lineage_test', 'MySQL 血缘测试', 'mysql', '127.0.0.1', 3306, "
            " 'risk_db', 'risk_ro', '', '{}'::JSONB, FALSE, 'ACTIVE'), "
            "('ds_ck_lineage_test', 'CK 血缘测试', 'clickhouse', '127.0.0.1', 8123, "
            " 'trade_ck', 'ck_ro', '', '{}'::JSONB, FALSE, 'ACTIVE') "
            "ON CONFLICT (ds_id) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, "
            " layer_weight, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES "
            "('obj_mysql_lineage_test', 'MySQL 信用风险对象', '', 'risk_alert', %s, "
            " 'UNKNOWN', 10, NULL, 'ACTIVE', 'dom_product', 'ds_mysql_lineage_test'), "
            "('obj_ck_lineage_test', 'CK 资金流对象', '', 'trade_flow', %s, "
            " 'UNKNOWN', 10, NULL, 'ACTIVE', 'dom_product', 'ds_ck_lineage_test') "
            "ON CONFLICT (obj_id) DO NOTHING",
            (
                "WITH ranked AS (SELECT cust_id, risk_score FROM risk_alert) "
                "SELECT r.cust_id, r.risk_score FROM ranked r",
                "WITH t AS (SELECT trade_date, sum(amount) AS amt "
                "FROM trade_flow GROUP BY trade_date) "
                "SELECT trade_date, amt FROM t",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        lineage_service.rebuild_lineage()
        graph = lineage_service.get_lineage_graph()
        physical_ids = {
            node["node_id"]
            for node in graph["nodes"]
            if node["node_type"] == "PHYSICAL_TABLE"
        }
        assert "ds_mysql_lineage_test::risk_alert" in physical_ids
        assert "ds_ck_lineage_test::trade_flow" in physical_ids
        assert not any(item.endswith("::ranked") for item in physical_ids)
        assert not any(item.endswith("::t") for item in physical_ids)

        mysql_node = next(
            node
            for node in graph["nodes"]
            if node["node_id"] == "ds_mysql_lineage_test::risk_alert"
        )
        ck_node = next(
            node
            for node in graph["nodes"]
            if node["node_id"] == "ds_ck_lineage_test::trade_flow"
        )
        assert mysql_node["attributes"]["dialect"] == "mysql"
        assert ck_node["attributes"]["dialect"] == "clickhouse"
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "DELETE FROM meta_data_object WHERE obj_id IN "
                "('obj_mysql_lineage_test', 'obj_ck_lineage_test')"
            )
            conn.execute(
                "DELETE FROM meta_datasource WHERE ds_id IN "
                "('ds_mysql_lineage_test', 'ds_ck_lineage_test')"
            )
            conn.commit()
        finally:
            conn.close()
        lineage_service.rebuild_lineage()


# ---------------------------------------------------------------------------
# 4. 列级影响评估：精准命中与风险等级
# ---------------------------------------------------------------------------


def test_assess_impact_column_precision_and_risk_levels() -> None:
    sub_id = _create_formula_subscription(is_enabled=False, sub_name="停用订阅")
    try:
        # 无启用中定时订阅，但命中衍生公式池 -> MEDIUM
        disabled_sub_result = lineage_service.assess_impact(
            "PHYSICAL_TABLE", "dws_prod_val_daily", "holding_share"
        )
        assert disabled_sub_result["risk_level"] == "MEDIUM"
        assert "pool_calc_nav" in disabled_sub_result["affected_formula_pool_ids"]
        assert sub_id in disabled_sub_result["affected_subscription_ids"]
    finally:
        subscription_service.delete_subscription(sub_id, "admin")

    enabled_sub_id = _create_formula_subscription(is_enabled=True, sub_name="启用定时订阅")
    try:
        result = lineage_service.assess_impact(
            "PHYSICAL_TABLE", "dws_prod_val_daily", "holding_share"
        )
        assert result["risk_level"] == "HIGH"
        assert "pool_holding_share" in result["affected_field_pool_ids"]
        assert "pool_holding_share" in result["affected_pool_ids"]
        assert "pool_calc_nav" in result["affected_formula_pool_ids"]
        assert enabled_sub_id in result["affected_subscription_ids"]
        assert "obj_prod_valuation" in result["affected_object_ids"]
        assert result["affected_pools"]

        # 不误报同表无关字段池
        unrelated_pools = {
            "pool_aum",
            "pool_nav",
            "pool_prod_code",
            "pool_trade_date",
            "pool_return_1m",
            "pool_max_drawdown",
        }
        assert unrelated_pools.isdisjoint(set(result["affected_field_pool_ids"]))
        assert unrelated_pools.isdisjoint(set(result["affected_pool_ids"]))

        # 规范化物理表标识（带数据源前缀）等价命中
        normalized = lineage_service.assess_impact(
            "PHYSICAL_TABLE",
            "ds_default_pg::dws_prod_val_daily",
            "holding_share",
        )
        assert normalized["risk_level"] == "HIGH"
        assert normalized["affected_field_pool_ids"] == result["affected_field_pool_ids"]
        assert normalized["affected_subscription_ids"] == result["affected_subscription_ids"]

        # aum 列命中 pool_aum + 公式池，不误报 pool_holding_share
        aum_result = lineage_service.assess_impact(
            "PHYSICAL_TABLE", "ds_default_pg::dws_prod_val_daily", "aum"
        )
        assert aum_result["risk_level"] == "HIGH"
        assert "pool_aum" in aum_result["affected_field_pool_ids"]
        assert "pool_calc_nav" in aum_result["affected_formula_pool_ids"]
        assert "pool_holding_share" not in aum_result["affected_field_pool_ids"]
        assert enabled_sub_id in aum_result["affected_subscription_ids"]

        # nav 列仅命中 pool_nav：无公式池、无订阅 -> LOW
        nav_result = lineage_service.assess_impact(
            "PHYSICAL_TABLE", "ds_default_pg::dws_prod_val_daily", "nav"
        )
        assert nav_result["risk_level"] == "LOW"
        assert nav_result["affected_field_pool_ids"] == ["pool_nav"]
        assert nav_result["affected_formula_pool_ids"] == []
        assert nav_result["affected_subscription_ids"] == []

        # 数据对象起点：obj_prod_valuation -> 多字段池 + 公式 + 订阅 -> HIGH
        object_result = lineage_service.assess_impact("DATA_OBJECT", "obj_prod_valuation")
        assert object_result["risk_level"] == "HIGH"
        assert "pool_holding_share" in object_result["affected_field_pool_ids"]
        assert "pool_aum" in object_result["affected_field_pool_ids"]
        assert "pool_calc_nav" in object_result["affected_formula_pool_ids"]
        assert enabled_sub_id in object_result["affected_subscription_ids"]

        # 字段池起点：pool_holding_share -> 公式池 -> 订阅 -> HIGH
        pool_result = lineage_service.assess_impact("FIELD_POOL", "pool_holding_share")
        assert pool_result["risk_level"] == "HIGH"
        assert "pool_calc_nav" in pool_result["affected_formula_pool_ids"]
        assert enabled_sub_id in pool_result["affected_subscription_ids"]
        assert "pool_holding_share" not in pool_result["affected_field_pool_ids"]
    finally:
        subscription_service.delete_subscription(enabled_sub_id, "admin")

    # 清理订阅后：单字段池 + 公式池 -> MEDIUM；无公式 -> LOW
    medium_result = lineage_service.assess_impact(
        "PHYSICAL_TABLE", "dws_prod_val_daily", "holding_share"
    )
    assert medium_result["risk_level"] == "MEDIUM"
    assert medium_result["affected_formula_pool_ids"] == ["pool_calc_nav"]

    # 从数据对象起点无订阅时也命中多字段池 -> MEDIUM
    obj_medium = lineage_service.assess_impact("DATA_OBJECT", "obj_prod_valuation")
    assert obj_medium["risk_level"] == "MEDIUM"
    assert len(obj_medium["affected_field_pool_ids"]) > 1

    with pytest.raises(lineage_service.LineageNotFoundError):
        lineage_service.assess_impact("DATA_OBJECT", "obj_not_exists")
    with pytest.raises(lineage_service.LineageNotFoundError):
        lineage_service.assess_impact("FIELD_POOL", "pool_not_exists")
    with pytest.raises(lineage_service.LineageValidationError):
        lineage_service.assess_impact("UNKNOWN_TYPE", "x")


# ---------------------------------------------------------------------------
# 5. 元数据与收藏写操作后的自动刷新钩子
# ---------------------------------------------------------------------------


def test_meta_service_and_favorite_hooks_refresh_lineage() -> None:
    pool_id = "pool_lineage_hook_test"
    pool = meta_service.create_pool(
        {
            "pool_id": pool_id,
            "pool_name": "血缘钩子测试字段池",
            "pool_desc": "用于验证映射保存后自动刷新血缘",
            "data_type": "STRING",
            "lock_level": "SOFT",
        }
    )
    assert pool["pool_id"] == pool_id
    mapping_id: int | None = None
    try:
        mapping = meta_service.create_mapping(
            {
                "pool_id": pool_id,
                "obj_id": "obj_prod_master",
                "field_name": "prod_name",
                "is_primary": False,
            }
        )
        mapping_id = int(mapping["mapping_id"])
        graph = lineage_service.get_lineage_graph()
        assert any(
            edge["source_type"] == "DATA_OBJECT"
            and edge["source_id"] == "obj_prod_master"
            and edge["target_type"] == "FIELD_POOL"
            and edge["target_id"] == pool_id
            and edge["relation_type"] == "MAPS_TO"
            for edge in graph["edges"]
        ), "create_mapping 后自动刷新血缘应产出 DATA_OBJECT -> FIELD_POOL 边"
        edge = next(
            item
            for item in graph["edges"]
            if item["source_id"] == "obj_prod_master" and item["target_id"] == pool_id
        )
        assert edge["meta_json"]["physical_sources"]
        assert edge["meta_json"]["physical_sources"][0]["physical_column"] == "prod_name"

        meta_service.delete_mapping(mapping_id)
        mapping_id = None
        graph_after_delete = lineage_service.get_lineage_graph()
        assert all(
            not (
                edge["source_type"] == "DATA_OBJECT"
                and edge["source_id"] == "obj_prod_master"
                and edge["target_type"] == "FIELD_POOL"
                and edge["target_id"] == pool_id
            )
            for edge in graph_after_delete["edges"]
        )
    finally:
        if mapping_id is not None:
            try:
                meta_service.delete_mapping(mapping_id)
            except Exception:  # noqa: BLE001
                pass
        meta_service.delete_pool(pool_id)

    fav = favorite_service.create_favorite(
        "admin",
        fav_name="持仓份额收藏",
        question="查一下目前各产品的持仓份额",
        dsl_json={
            "status": "READY",
            "select": [{"pool_id": "pool_holding_share", "agg": "NONE"}],
        },
    )
    fav_id = str(fav["fav_id"])
    try:
        graph = lineage_service.get_lineage_graph()
        assert any(
            edge["source_type"] == "FIELD_POOL"
            and edge["source_id"] == "pool_holding_share"
            and edge["target_type"] == "FAVORITE"
            and edge["target_id"] == fav_id
            and edge["relation_type"] == "USED_BY"
            for edge in graph["edges"]
        ), "create_favorite 后应产出 FIELD_POOL -> FAVORITE 血缘边"
        fav_nodes = [
            node
            for node in graph["nodes"]
            if node["node_type"] == "FAVORITE" and node["node_id"] == fav_id
        ]
        assert len(fav_nodes) == 1
        assert fav_nodes[0]["label"] == "持仓份额收藏"
    finally:
        favorite_service.delete_favorite(fav_id, "admin")
        graph_after = lineage_service.get_lineage_graph()
        assert all(
            not (node["node_type"] == "FAVORITE" and node["node_id"] == fav_id)
            for node in graph_after["nodes"]
        )


# ---------------------------------------------------------------------------
# 6. 治理路由：强制 ADMIN 权限与血缘 API
# ---------------------------------------------------------------------------


def test_governance_lineage_routes_admin_only() -> None:
    with TestClient(app) as client:
        # mgr_a 访问治理接口一律 403
        forbidden_get = client.get(
            "/api/v1/governance/lineage/graph", headers=_headers("mgr_a")
        )
        assert forbidden_get.status_code == 403, forbidden_get.text
        forbidden_rebuild = client.post(
            "/api/v1/governance/lineage/rebuild", headers=_headers("mgr_a")
        )
        assert forbidden_rebuild.status_code == 403, forbidden_rebuild.text
        forbidden_impact = client.post(
            "/api/v1/governance/lineage/impact",
            json={"node_type": "DATA_OBJECT", "node_id": "obj_prod_valuation"},
            headers=_headers("mgr_a"),
        )
        assert forbidden_impact.status_code == 403, forbidden_impact.text

        admin_headers = _headers("admin")
        rebuild = client.post(
            "/api/v1/governance/lineage/rebuild", headers=admin_headers
        )
        assert rebuild.status_code == 200, rebuild.text
        rebuild_data = rebuild.json()
        assert rebuild_data["success"] is True
        assert rebuild_data["edge_count"] > 0
        assert rebuild_data["node_count"] > 0
        assert rebuild_data["object_count"] == 3

        graph_resp = client.get(
            "/api/v1/governance/lineage/graph", headers=admin_headers
        )
        assert graph_resp.status_code == 200, graph_resp.text
        graph_data = graph_resp.json()
        assert graph_data["node_count"] == len(graph_data["nodes"])
        assert graph_data["edge_count"] == len(graph_data["edges"])
        assert any(
            node["node_type"] == "PHYSICAL_TABLE"
            and node["node_id"] == "ds_default_pg::dws_prod_val_daily"
            for node in graph_data["nodes"]
        )
        assert any(
            edge["relation_type"] == "EXTRACTS_FROM"
            and edge["source_id"] == "ds_default_pg::dws_prod_val_daily"
            and edge["target_id"] == "obj_prod_valuation"
            for edge in graph_data["edges"]
        )

        filtered = client.get(
            "/api/v1/governance/lineage/graph",
            params={"domain_id": "dom_product", "datasource_id": "ds_default_pg"},
            headers=admin_headers,
        )
        assert filtered.status_code == 200, filtered.text
        filtered_data = filtered.json()
        assert filtered_data["edge_count"] > 0
        assert filtered_data["filters"] == {
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        }

        sub_id = _create_formula_subscription()
        try:
            impact_resp = client.post(
                "/api/v1/governance/lineage/impact",
                json={
                    "node_type": "PHYSICAL_TABLE",
                    "node_id": "dws_prod_val_daily",
                    "column_name": "holding_share",
                },
                headers=admin_headers,
            )
            assert impact_resp.status_code == 200, impact_resp.text
            impact_data = impact_resp.json()
            assert impact_data["risk_level"] == "HIGH"
            assert impact_data["column_name"] == "holding_share"
            assert "pool_holding_share" in impact_data["affected_field_pool_ids"]
            assert "pool_calc_nav" in impact_data["affected_formula_pool_ids"]
            assert sub_id in impact_data["affected_subscription_ids"]
            assert "pool_aum" not in impact_data["affected_field_pool_ids"]
        finally:
            subscription_service.delete_subscription(sub_id, "admin")

        bad_type = client.post(
            "/api/v1/governance/lineage/impact",
            json={"node_type": "INVALID", "node_id": "x"},
            headers=admin_headers,
        )
        assert bad_type.status_code == 400, bad_type.text

        missing = client.post(
            "/api/v1/governance/lineage/impact",
            json={"node_type": "DATA_OBJECT", "node_id": "obj_missing"},
            headers=admin_headers,
        )
        assert missing.status_code == 404, missing.text
