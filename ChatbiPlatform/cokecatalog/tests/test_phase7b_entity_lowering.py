"""Phase 7B Task 2 验收测试：逻辑实体图校验、严格单库守卫与 1:N 锚点确定性下降。"""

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

from app.db.database import get_meta_conn
from app.db.init_seed import init_all
from app.models.dsl import QueryDSL
from app.services.sql_router import (
    CrossDatasourceNotSupportedError,
    DegradedMetricError,
    RoutePlan,
    UnrelatedEntitiesError,
    route_query,
)

P7B_CK_DS = "ds_p7b_ck"


def _make_dsl(**kwargs: Any) -> QueryDSL:
    return QueryDSL(**kwargs)


def _insert_test_metadata(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::JSONB, FALSE, 'ACTIVE') "
            "ON CONFLICT (ds_id) DO NOTHING",
            (
                P7B_CK_DS,
                "Phase7B Task2 ClickHouse",
                "clickhouse",
                "127.0.0.1",
                8123,
                "default",
                "default",
                "",
                "{}",
            ),
        )

        entities = [
            (
                "ent_p7b_product",
                "资管产品",
                "MASTER",
                "产品代码",
                "STRING",
                "产品名称",
                "dom_product",
                "Phase7B 测试资管产品实体",
                True,
            ),
            (
                "ent_p7b_flow",
                "申赎流水",
                "EVENT",
                "流水编号",
                "STRING",
                "申赎金额",
                "dom_product",
                "Phase7B 测试申赎流水事件实体",
                True,
            ),
            (
                "ent_p7b_manager",
                "基金经理",
                "MASTER",
                "基金经理编码",
                "STRING",
                "基金经理",
                "dom_product",
                "Phase7B 测试基金经理实体",
                True,
            ),
            (
                "ent_p7b_issuer",
                "债券发行主体",
                "MASTER",
                "发行人编码",
                "STRING",
                "发行人名称",
                None,
                "Phase7B 测试债券发行主体实体",
                True,
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_entity "
            "(entity_id, entity_name, entity_type, business_key_name, business_key_type, "
            " display_field_name, domain_id, description, is_active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            entities,
        )

        objects = [
            (
                "obj_p7b_prod_info",
                "产品主数据",
                "产品主属性（锚点表）",
                "dwd_prod_info",
                "SELECT prod_code, prod_name FROM dwd_prod_info",
                "PRODUCT",
                10,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                "obj_p7b_val_daily",
                "产品每日估值",
                "产品每日估值快照（持仓份额）",
                "dws_prod_val_daily",
                "SELECT prod_code, trade_date, holding_share FROM dws_prod_val_daily",
                "PRODUCT_DATE",
                11,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                "obj_p7b_perf_daily",
                "产品每日业绩",
                "产品每日业绩快照（最大回撤）",
                "dws_prod_perf_daily",
                "SELECT prod_code, trade_date, max_drawdown FROM dws_prod_perf_daily",
                "PRODUCT_DATE",
                12,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                "obj_p7b_flow",
                "产品申赎流水",
                "产品每日申赎流水事件",
                "dws_prod_flow_daily",
                "SELECT flow_id, prod_code, amount FROM dws_prod_flow_daily",
                "PRODUCT_DATE_FLOW",
                13,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                "obj_p7b_manager",
                "基金经理主数据",
                "基金经理主属性",
                "dim_manager",
                "SELECT manager_id, manager_name FROM dim_manager",
                "MANAGER",
                14,
                None,
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                "obj_p7b_issuer",
                "债券发行人主数据",
                "债券发行主体主属性",
                "dim_issuer",
                "SELECT issuer_code, issuer_name FROM dim_issuer",
                "ISSUER",
                15,
                None,
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                "obj_p7b_product_ck",
                "产品主数据（CK）",
                "ClickHouse 侧产品宽表",
                "dwd_prod_info_ck",
                "SELECT prod_code, prod_name, ck_metric FROM dwd_prod_info_ck",
                "PRODUCT",
                10,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                P7B_CK_DS,
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            objects,
        )

        bindings = [
            (
                "ent_p7b_product",
                "obj_p7b_prod_info",
                "ds_default_pg",
                "ANCHOR",
                "prod_code",
                Jsonb([]),
            ),
            (
                "ent_p7b_product",
                "obj_p7b_val_daily",
                "ds_default_pg",
                "SNAPSHOT",
                "prod_code",
                Jsonb(["trade_date"]),
            ),
            (
                "ent_p7b_product",
                "obj_p7b_perf_daily",
                "ds_default_pg",
                "SNAPSHOT",
                "prod_code",
                Jsonb(["trade_date"]),
            ),
            (
                "ent_p7b_product",
                "obj_p7b_product_ck",
                P7B_CK_DS,
                "ANCHOR",
                "prod_code",
                Jsonb([]),
            ),
            (
                "ent_p7b_flow",
                "obj_p7b_flow",
                "ds_default_pg",
                "ANCHOR",
                "flow_id",
                Jsonb(["prod_code"]),
            ),
            (
                "ent_p7b_manager",
                "obj_p7b_manager",
                "ds_default_pg",
                "ANCHOR",
                "manager_id",
                Jsonb([]),
            ),
            (
                "ent_p7b_issuer",
                "obj_p7b_issuer",
                "ds_default_pg",
                "ANCHOR",
                "issuer_code",
                Jsonb([]),
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_entity_object_binding "
            "(entity_id, object_id, datasource_id, binding_role, business_key_col, grain_cols_json) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            bindings,
        )

        # (pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis,
        #  domain_id, additivity, entity_id)
        pools = [
            (
                "pool_p7b_prod_name",
                "产品名称",
                "产品中文全称",
                "STRING",
                None,
                "SOFT",
                False,
                "dom_product",
                "ADDITIVE",
                "ent_p7b_product",
            ),
            (
                "pool_p7b_holding_share",
                "持仓份额",
                "产品每日持仓份额",
                "NUMBER",
                "份",
                "SOFT",
                False,
                "dom_product",
                "SEMI_ADDITIVE_LAST",
                "ent_p7b_product",
            ),
            (
                "pool_p7b_max_drawdown",
                "最大回撤",
                "产品区间最大回撤（%）",
                "NUMBER",
                "%",
                "SOFT",
                False,
                "dom_product",
                "NON_ADDITIVE",
                "ent_p7b_product",
            ),
            (
                "pool_p7b_trade_date",
                "交易日期",
                "估值与业绩交易日",
                "DATE",
                None,
                "SOFT",
                True,
                "dom_product",
                "ADDITIVE",
                "ent_p7b_product",
            ),
            (
                "pool_p7b_flow_amount",
                "申赎金额",
                "产品申赎流水金额（元）",
                "NUMBER",
                "元",
                "SOFT",
                False,
                "dom_product",
                "ADDITIVE",
                "ent_p7b_flow",
            ),
            (
                "pool_p7b_ck_metric",
                "CK 专属指标",
                "仅存在于 ClickHouse 的指标",
                "NUMBER",
                "元",
                "SOFT",
                False,
                "dom_product",
                "ADDITIVE",
                "ent_p7b_product",
            ),
            (
                "pool_p7b_mgr_name",
                "基金经理姓名",
                "基金经理姓名",
                "STRING",
                None,
                "SOFT",
                False,
                "dom_product",
                "ADDITIVE",
                "ent_p7b_manager",
            ),
            (
                "pool_p7b_issuer_name",
                "发行人名称",
                "债券发行主体名称",
                "STRING",
                None,
                "SOFT",
                False,
                "dom_product",
                "ADDITIVE",
                "ent_p7b_issuer",
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, enum_values, status, domain_id, pool_kind, formula_expr, "
            " formula_deps, additivity, entity_index_key, entity_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, 'ACTIVE', %s, 'BASE', NULL, %s, %s, NULL, %s)",
            [
                (
                    pid,
                    pname,
                    pdesc,
                    dtype,
                    unit,
                    lock,
                    is_time,
                    [],
                    domain_id,
                    [],
                    additivity,
                    entity_id,
                )
                for (
                    pid,
                    pname,
                    pdesc,
                    dtype,
                    unit,
                    lock,
                    is_time,
                    domain_id,
                    additivity,
                    entity_id,
                ) in pools
            ],
        )

        mappings = [
            ("pool_p7b_prod_name", "obj_p7b_prod_info", "prod_name", True),
            ("pool_p7b_holding_share", "obj_p7b_val_daily", "holding_share", True),
            ("pool_p7b_max_drawdown", "obj_p7b_perf_daily", "max_drawdown", True),
            ("pool_p7b_trade_date", "obj_p7b_val_daily", "trade_date", True),
            ("pool_p7b_trade_date", "obj_p7b_perf_daily", "trade_date", False),
            ("pool_p7b_flow_amount", "obj_p7b_flow", "amount", True),
            ("pool_p7b_ck_metric", "obj_p7b_product_ck", "ck_metric", True),
            ("pool_p7b_mgr_name", "obj_p7b_manager", "manager_name", True),
            ("pool_p7b_issuer_name", "obj_p7b_issuer", "issuer_name", True),
            # 非主映射仅用于关系逻辑键 prod_code 在流水对象上的物理列解析
            ("pool_prod_code", "obj_p7b_flow", "prod_code", False),
        ]
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            mappings,
        )

        relations = [
            (
                "rel_p7b_prod_flow",
                "ent_p7b_product",
                "ent_p7b_flow",
                "1:N",
                "LEFT",
                "发生申赎流水",
                ["申赎", "申赎流水"],
                Jsonb([{"source_key": "prod_code", "target_key": "prod_code"}]),
                "NONE",
                True,
            )
        ]
        cur.executemany(
            "INSERT INTO meta_entity_relation "
            "(relation_id, source_entity_id, target_entity_id, cardinality, join_type, "
            " relation_label, trigger_keywords, join_keys_json, time_align_mode, is_active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            relations,
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def phase7b_entity_metadata() -> Any:
    """模块级：重建基线并注入 Task 2 实体本体测试元数据，结束后恢复基线。"""
    init_all()
    conn = get_meta_conn()
    try:
        _insert_test_metadata(conn)
    finally:
        conn.close()
    yield
    init_all()


# ---------------------------------------------------------------------------
# DoD 1：同实体多快照查询 → 星型 + 公共水位线对齐，零 N:M 膨胀
# ---------------------------------------------------------------------------


def test_01_same_entity_star_and_watermark_lowering() -> None:
    dsl = _make_dsl(
        select=[
            {"pool_id": "pool_p7b_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_p7b_holding_share", "agg": "SUM", "alias": "持仓份额合计"},
            {"pool_id": "pool_p7b_max_drawdown", "agg": "MAX", "alias": "最大回撤"},
        ],
        time_range={"time_pool_id": "pool_p7b_trade_date", "type": "LATEST"},
        limit=100,
    )
    plan = route_query(dsl)
    assert isinstance(plan, RoutePlan)
    assert plan.datasource_id == "ds_default_pg"
    assert plan.dialect == "postgres"
    assert plan.objects == [
        "obj_p7b_prod_info",
        "obj_p7b_val_daily",
        "obj_p7b_perf_daily",
    ]
    assert plan.entity_paths == []
    assert not plan.is_downgraded
    assert len(plan.joins) == 2
    assert all(step.cardinality != "N:M" for step in plan.joins)

    star_step = plan.joins[0]
    assert star_step.left_obj_id == "obj_p7b_prod_info"
    assert star_step.right_obj_id == "obj_p7b_val_daily"
    assert star_step.cardinality == "1:N"
    assert star_step.join_keys == [{"left_field": "prod_code", "right_field": "prod_code"}]

    watermark_step = plan.joins[1]
    assert watermark_step.left_obj_id == "obj_p7b_val_daily"
    assert watermark_step.right_obj_id == "obj_p7b_perf_daily"
    assert watermark_step.cardinality == "1:1"
    assert watermark_step.time_align_mode == "COMMON_WATERMARK"
    assert watermark_step.join_keys == [
        {"left_field": "prod_code", "right_field": "prod_code"},
        {"left_field": "trade_date", "right_field": "trade_date"},
    ]

    assert plan.effective_mappings["pool_p7b_prod_name"]["obj_id"] == "obj_p7b_prod_info"
    assert plan.effective_mappings["pool_p7b_holding_share"]["obj_id"] == "obj_p7b_val_daily"
    assert plan.effective_mappings["pool_p7b_max_drawdown"]["obj_id"] == "obj_p7b_perf_daily"


# ---------------------------------------------------------------------------
# DoD 2：跨实体同库查询精准命中实体关系白名单并输出 entity_paths
# ---------------------------------------------------------------------------


def test_02_cross_entity_whitelist_relation_and_entity_paths() -> None:
    dsl = _make_dsl(
        select=[
            {"pool_id": "pool_p7b_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_p7b_flow_amount", "agg": "SUM", "alias": "申赎金额合计"},
        ],
        limit=100,
    )
    plan = route_query(dsl)
    assert plan.datasource_id == "ds_default_pg"
    assert plan.objects == ["obj_p7b_prod_info", "obj_p7b_flow"]
    assert len(plan.joins) == 1
    step = plan.joins[0]
    assert step.left_obj_id == "obj_p7b_prod_info"
    assert step.right_obj_id == "obj_p7b_flow"
    assert step.cardinality == "1:N"
    assert step.join_keys == [{"left_field": "prod_code", "right_field": "prod_code"}]
    assert step.relation_label == "发生申赎流水"
    assert plan.entity_paths == [
        {
            "source_entity": "资管产品",
            "relation_label": "发生申赎流水",
            "target_entity": "申赎流水",
            "cardinality": "1:N",
        }
    ]


# ---------------------------------------------------------------------------
# DoD 3：合并查询无关系的两个实体精确抛出 UnrelatedEntitiesError
# ---------------------------------------------------------------------------


def test_03_unrelated_entities_are_blocked_before_join() -> None:
    dsl = _make_dsl(
        select=[
            {"pool_id": "pool_p7b_mgr_name", "agg": "NONE", "alias": "基金经理姓名"},
            {"pool_id": "pool_p7b_issuer_name", "agg": "NONE", "alias": "发行人名称"},
        ],
        limit=100,
    )
    with pytest.raises(UnrelatedEntitiesError) as exc_info:
        route_query(dsl)
    exc = exc_info.value
    assert set(exc.entities) >= {"ent_p7b_manager", "ent_p7b_issuer"}
    assert "基金经理" in exc.message
    assert "债券发行主体" in exc.message
    assert "未配置业务关联" in exc.message
    assert "无法合并查询" in exc.message


# ---------------------------------------------------------------------------
# DoD 4：合并查询仅存于 PG 的字段与仅存于 CK 的字段 → CrossDatasourceNotSupportedError
# ---------------------------------------------------------------------------


def test_04_cross_datasource_query_is_blocked() -> None:
    dsl = _make_dsl(
        select=[
            {"pool_id": "pool_p7b_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_p7b_ck_metric", "agg": "SUM", "alias": "CK专属指标"},
        ],
        limit=100,
    )
    with pytest.raises(CrossDatasourceNotSupportedError) as exc_info:
        route_query(dsl)
    exc = exc_info.value
    assert set(exc.datasources) == {"ds_default_pg", P7B_CK_DS}
    assert "多个物理数据源" in exc.message
    assert "同库查询" in exc.message


# ---------------------------------------------------------------------------
# 补充：旧字段池未绑定 entity_id 时平滑回退原有对象路由（向后零退化）
# ---------------------------------------------------------------------------


def test_05_legacy_pools_without_entity_id_fall_back_to_legacy_router() -> None:
    dsl = _make_dsl(
        select=[
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_holding_share", "agg": "SUM", "alias": "持仓份额"},
        ],
        limit=100,
    )
    plan = route_query(dsl)
    assert plan.entity_paths == []
    assert "obj_prod_master" in plan.objects or "obj_prod_name" in plan.objects
    assert plan.datasource_id == "ds_default_pg"


def test_06_broken_object_is_filtered_out() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE meta_data_object SET health_status = 'BROKEN', "
            "health_message = 'Task2 熔断测试' WHERE obj_id = 'obj_p7b_perf_daily'"
        )
        conn.commit()
    finally:
        conn.close()
    try:
        dsl = _make_dsl(
            select=[
                {"pool_id": "pool_p7b_prod_name", "agg": "NONE", "alias": "产品名称"},
                {"pool_id": "pool_p7b_max_drawdown", "agg": "MAX", "alias": "最大回撤"},
            ],
            limit=100,
        )
        with pytest.raises(DegradedMetricError):
            route_query(dsl)
    finally:
        conn = get_meta_conn()
        try:
            conn.execute(
                "UPDATE meta_data_object SET health_status = 'HEALTHY', "
                "health_message = NULL WHERE obj_id = 'obj_p7b_perf_daily'"
            )
            conn.commit()
        finally:
            conn.close()
