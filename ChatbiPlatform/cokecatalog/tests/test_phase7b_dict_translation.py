"""Phase 7B Task 3 验收测试：编译期字典物理值落译、结果集反向回译与编排白盒透出。"""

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
from app.models.dsl import (
    DictMatch,
    QueryDSL,
    RoleClarifyOption,
    ValueGroundingResult,
)
from app.security.auth import resolve_auth_user
from app.services import dictionary_service, dict_translator, masking_service, query_orchestrator
from app.services.query_orchestrator import _execute_ready_query, ask, stream_ask_events
from app.services.sql_compiler import compile_sql
from app.services.sql_router import (
    CrossDatasourceNotSupportedError,
    RoutePlan,
    UnrelatedEntitiesError,
)

PG_DS = "ds_default_pg"
CK_DS = "ds_p7b_ck"
MYSQL_DS = "ds_p7b_mysql"


def _insert_metadata(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        for ds_id, ds_name, dialect, port, db in (
            (CK_DS, "Phase7B CK", "clickhouse", 8123, "default"),
            (MYSQL_DS, "Phase7B MySQL", "mysql", 3306, "chatbi_risk"),
        ):
            cur.execute(
                "INSERT INTO meta_datasource "
                "(ds_id, ds_name, dialect, host, port, database_name, username, "
                " encrypted_password, extra_params_json, is_default, status) "
                "VALUES (%s, %s, %s, '127.0.0.1', %s, %s, 'ro', '', %s::JSONB, FALSE, 'ACTIVE') "
                "ON CONFLICT (ds_id) DO NOTHING",
                (ds_id, ds_name, dialect, port, db, "{}"),
            )

        objects = [
            (
                "obj_p7b_pg_side",
                "PG 交易方向宽表",
                "Phase7B 字典测试对象",
                "dwd_prod_info",
                "SELECT prod_code, side, phone FROM dwd_prod_info",
                "PRODUCT",
                10,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                PG_DS,
            ),
            (
                "obj_p7b_ck_side",
                "CK 逐笔成交",
                "Phase7B CK 字典测试对象",
                "dwd_trade_execution",
                "SELECT prod_code, side FROM dwd_trade_execution",
                "EXECUTION",
                10,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                CK_DS,
            ),
            (
                "obj_p7b_mysql_side",
                "MySQL 信用风险",
                "Phase7B MySQL 字典测试对象",
                "risk_issuer",
                "SELECT issuer_code, side FROM risk_issuer",
                "ISSUER",
                10,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                MYSQL_DS,
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            objects,
        )

        pools = [
            (
                "pool_p7b_trade_side",
                "交易方向",
                "标准字典绑定枚举：买入/卖出",
                "STRING",
                "SOFT",
                "dom_product",
                "dict_trade_side",
                "NONE",
            ),
            (
                "pool_p7b_contact_phone",
                "联系电话",
                "敏感手机号（脱敏前置测试）",
                "STRING",
                "SOFT",
                "dom_product",
                None,
                "PHONE",
            ),
        ]
        cur.executemany(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, enum_values, status, domain_id, pool_kind, formula_expr, "
            " formula_deps, additivity, entity_index_key, dict_id, masking_rule, unmask_roles) "
            "VALUES (%s, %s, %s, %s, NULL, %s, FALSE, %s, NULL, 'ACTIVE', %s, 'BASE', NULL, "
            " %s, 'ADDITIVE', NULL, %s, %s, %s)",
            [
                (
                    pid,
                    pname,
                    pdesc,
                    dtype,
                    lock,
                    [],
                    domain_id,
                    [],
                    dict_id,
                    masking_rule,
                    [],
                )
                for (
                    pid,
                    pname,
                    pdesc,
                    dtype,
                    lock,
                    domain_id,
                    dict_id,
                    masking_rule,
                ) in pools
            ],
        )

        mappings = [
            ("pool_p7b_trade_side", "obj_p7b_pg_side", "side", True),
            ("pool_p7b_contact_phone", "obj_p7b_pg_side", "phone", True),
        ]
        cur.executemany(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s)",
            mappings,
        )
    conn.commit()


@pytest.fixture(scope="module", autouse=True)
def phase7b_dict_metadata() -> Any:
    """模块级：重建基线并注入 Task 3 字典测试元数据与 MySQL 物理值覆盖，结束后恢复基线。"""
    init_all()
    conn = get_meta_conn()
    try:
        _insert_metadata(conn)
    finally:
        conn.close()
    buy_item = next(
        item
        for item in dictionary_service.list_items("dict_trade_side")
        if item["logical_code"] == "BUY"
    )
    dictionary_service.create_override(
        int(buy_item["item_id"]),
        {"datasource_id": MYSQL_DS, "physical_value": "1"},
    )
    yield
    init_all()


def _side_plan(obj_id: str, datasource_id: str, dialect: str) -> RoutePlan:
    return RoutePlan(
        required_pools=["pool_p7b_trade_side"],
        objects=[obj_id],
        joins=[],
        datasource_id=datasource_id,
        dialect=dialect,
        effective_mappings={
            "pool_p7b_trade_side": {
                "obj_id": obj_id,
                "field_name": "side",
                "mapping_id": 1,
            }
        },
        entity_paths=[],
    )


# ---------------------------------------------------------------------------
# DoD 1：同一 DSL 过滤 pool_trade_side='BUY' 按目标库落译不同物理值
# ---------------------------------------------------------------------------


def test_dod1_filter_physical_value_translation_for_ck_and_mysql() -> None:
    dsl = QueryDSL(
        select=[{"pool_id": "pool_p7b_trade_side", "agg": "NONE", "alias": "交易方向"}],
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_p7b_trade_side",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": ["BUY"],
                }
            ],
        },
        limit=10,
    )
    compiled_ck = compile_sql(
        dsl, _side_plan("obj_p7b_ck_side", CK_DS, "clickhouse"), "admin"
    )
    assert "'BUY'" in compiled_ck.sql
    assert "'1'" not in compiled_ck.sql
    ck_filter = compiled_ck.caliber_card["applied_filters"][0]
    assert ck_filter["original_values"] == ["BUY"]
    assert ck_filter["translated_values"] == ["BUY"]

    compiled_mysql = compile_sql(
        dsl, _side_plan("obj_p7b_mysql_side", MYSQL_DS, "mysql"), "admin"
    )
    assert "'1'" in compiled_mysql.sql
    assert "'BUY'" not in compiled_mysql.sql
    mysql_filter = compiled_mysql.caliber_card["applied_filters"][0]
    assert mysql_filter["original_values"] == ["BUY"]
    assert mysql_filter["translated_values"] == ["1"]

    # IN / NOT_IN 列表逐项翻译
    in_dsl = QueryDSL(
        select=[{"pool_id": "pool_p7b_trade_side", "agg": "NONE", "alias": "交易方向"}],
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_p7b_trade_side",
                    "agg": "NONE",
                    "op": "IN",
                    "value": ["BUY", "SELL"],
                }
            ],
        },
        limit=10,
    )
    compiled_in = compile_sql(
        in_dsl, _side_plan("obj_p7b_mysql_side", MYSQL_DS, "mysql"), "admin"
    )
    assert "'1'" in compiled_in.sql and "'SELL'" in compiled_in.sql
    assert compiled_in.caliber_card["applied_filters"][0]["translated_values"] == [
        "1",
        "SELL",
    ]

    not_in_dsl = QueryDSL(
        select=[{"pool_id": "pool_p7b_trade_side", "agg": "NONE", "alias": "交易方向"}],
        filters={
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_p7b_trade_side",
                    "agg": "NONE",
                    "op": "NEQ",
                    "value": ["BUY"],
                }
            ],
        },
        limit=10,
    )
    compiled_neq = compile_sql(
        not_in_dsl, _side_plan("obj_p7b_mysql_side", MYSQL_DS, "mysql"), "admin"
    )
    assert "'1'" in compiled_neq.sql
    assert compiled_neq.caliber_card["applied_filters"][0]["translated_values"] == ["1"]


# ---------------------------------------------------------------------------
# DoD 2：dict_translator 物理码反向回译 + 脱敏前置顺序
# ---------------------------------------------------------------------------


def test_dod2_dict_translator_reverse_maps_ck_and_mysql_codes() -> None:
    columns_meta = [
        {"column": "方向", "dict_id": "dict_trade_side", "pool_id": "pool_p7b_trade_side"},
        {"column": "联系电话", "dict_id": None},
    ]
    rows = [
        {"方向": "BUY", "联系电话": "13800138000"},
        {"方向": "1", "联系电话": "13800138000"},
        {"方向": "SELL", "联系电话": None},
        {"方向": None, "联系电话": "13900139000"},
        {"方向": "UNKNOWN", "联系电话": "13700137000"},
    ]
    ck_rows = dict_translator.translate_result_rows(rows, columns_meta, CK_DS)
    assert [row["方向"] for row in ck_rows] == [
        "买入",
        "买入",
        "卖出",
        None,
        "UNKNOWN",
    ]
    assert ck_rows[3]["方向"] is None

    mysql_rows = dict_translator.translate_result_rows(rows, columns_meta, MYSQL_DS)
    assert [row["方向"] for row in mysql_rows] == [
        "买入",
        "买入",
        "卖出",
        None,
        "UNKNOWN",
    ]
    # 未绑定字典的列与原始行对象不被破坏
    assert mysql_rows[0]["联系电话"] == "13800138000"
    assert rows[0]["方向"] == "BUY"


def test_dod2_orchestrator_masks_before_dict_translation_and_exposes_whitebox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsl = QueryDSL(
        select=[
            {"pool_id": "pool_p7b_trade_side", "agg": "NONE", "alias": "交易方向"},
            {"pool_id": "pool_p7b_contact_phone", "agg": "NONE", "alias": "联系电话"},
        ],
        limit=10,
        value_grounding=ValueGroundingResult(
            dict_matches=[
                DictMatch(
                    matched_text="做多",
                    dict_id="dict_trade_side",
                    pool_id="pool_p7b_trade_side",
                    logical_code="BUY",
                    display_label="买入",
                )
            ]
        ),
    )

    captured: list[list[dict[str, Any]]] = []
    original_translate = dict_translator.translate_result_rows

    def _spy_translate(
        rows: list[dict[str, Any]],
        columns_meta: Any,
        datasource_id: str | None = None,
    ) -> list[dict[str, Any]]:
        captured.append([dict(row) for row in rows])
        return original_translate(rows, columns_meta, datasource_id)

    def _fake_execute(sql: str, datasource_id: str = "ds_default_pg") -> tuple[list[str], list[dict[str, Any]]]:
        return (
            ["交易方向", "联系电话"],
            [{"交易方向": "BUY", "联系电话": "13800138000"}],
        )

    real_route = query_orchestrator.route_query

    def _route_with_paths(query_dsl: QueryDSL) -> RoutePlan:
        plan = real_route(query_dsl)
        plan.entity_paths = [
            {
                "source_entity": "机构主体",
                "relation_label": "托管于",
                "target_entity": "资管产品",
                "cardinality": "1:N",
            }
        ]
        return plan

    monkeypatch.setattr(query_orchestrator, "execute_compiled_sql", _fake_execute)
    monkeypatch.setattr(
        dict_translator, "translate_result_rows", _spy_translate
    )
    monkeypatch.setattr(query_orchestrator, "route_query", _route_with_paths)
    monkeypatch.setattr(query_orchestrator.redis_client, "get_cached_result", lambda key: None)
    monkeypatch.setattr(
        query_orchestrator.redis_client, "set_cached_result", lambda key, payload: None
    )

    result = _execute_ready_query(dsl, resolve_auth_user("mgr_a"))
    assert result["rows"] == [
        {"交易方向": "买入", "联系电话": "138****8000"}
    ]
    assert result["masked_columns"] == ["联系电话"]
    # 回译器入参中的手机号已由 masking_service 完成脱敏（脱敏严格先于回译）
    assert captured and captured[0][0]["联系电话"] == "138****8000"
    assert captured[0][0]["交易方向"] == "BUY"

    card = result["caliber_card"]
    assert card["value_grounding"]["dict_matches"][0]["logical_code"] == "BUY"
    assert card["entity_paths"] == [
        {
            "source_entity": "机构主体",
            "relation_label": "托管于",
            "target_entity": "资管产品",
            "cardinality": "1:N",
        }
    ]


# ---------------------------------------------------------------------------
# DoD 3：编排层友好拦截与角色消歧 SSE 事件
# ---------------------------------------------------------------------------


def _ready_dsl() -> QueryDSL:
    return QueryDSL(
        select=[{"pool_id": "pool_p7b_trade_side", "agg": "NONE", "alias": "交易方向"}],
        limit=10,
    )


def _patch_parse_ready(
    monkeypatch: pytest.MonkeyPatch, dsl: QueryDSL
) -> None:
    async def _fake_parse(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
        return (
            [],
            dsl.model_dump(mode="json"),
            dsl,
            "NEW_QUERY",
            [],
            {},
            None,
            [],
        )

    async def _fake_ground(query_dsl: QueryDSL) -> dict[str, Any]:
        return {
            "dsl": query_dsl,
            "notes": [],
            "ambiguous_filters": [],
            "grounding_misses": [],
        }

    monkeypatch.setattr(query_orchestrator, "_parse_with_ai", _fake_parse)
    monkeypatch.setattr(query_orchestrator, "_ground_dsl_entities", _fake_ground)
    monkeypatch.setattr(
        query_orchestrator, "_resolve_turn_session", lambda user, sid: (None, {})
    )
    monkeypatch.setattr(
        query_orchestrator,
        "_append_session_turn",
        lambda *args, **kwargs: {"turn_index": 1},
    )
    monkeypatch.setattr(query_orchestrator, "_write_audit_log", lambda **kwargs: None)
    monkeypatch.setattr(query_orchestrator, "observe_query", lambda *a, **k: None)


@pytest.mark.parametrize(
    "exc, expected_text",
    [
        (
            UnrelatedEntitiesError(
                ["ent_manager", "ent_issuer"],
                "【基金经理】与【债券发行主体】之间未配置业务关联，无法合并查询",
            ),
            "未配置业务关联",
        ),
        (
            CrossDatasourceNotSupportedError(
                ["ds_default_pg", CK_DS],
                "所选指标分属多个物理数据源，当前仅支持同库查询，如需合并分析请在数据映射层补充同源维度映射",
            ),
            "当前仅支持同库查询",
        ),
    ],
)
def test_dod3_orchestrator_returns_friendly_business_block(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected_text: str,
) -> None:
    import asyncio

    _patch_parse_ready(monkeypatch, _ready_dsl())

    def _raise_route(dsl: QueryDSL) -> RoutePlan:
        raise exc

    monkeypatch.setattr(query_orchestrator, "route_query", _raise_route)

    async def _collect() -> list[tuple[str, dict[str, Any]]]:
        return [event async for event in stream_ask_events("查一下组合数据", "admin")]

    events = asyncio.run(_collect())
    error_events = [payload for name, payload in events if name == "error"]
    assert error_events
    assert expected_text in str(error_events[-1].get("message") or "")

    response = asyncio.run(ask("查一下组合数据", "admin"))
    assert response.status == "ERROR"
    assert expected_text in str(response.error or "")
    assert expected_text in str(response.summary or "")


def test_dod3_role_clarification_sse_event_and_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    clarification_dsl = QueryDSL(
        status="NEED_ROLE_CLARIFICATION",
        clarification_msg="识别到机构主体「招商银行股份有限公司」，请确认您想查询的角色：",
        entity_value="招商银行股份有限公司",
        role_options=[
            RoleClarifyOption(
                pool_id="pool_custodian_bank", label="作为托管行（产品托管银行名称）"
            ),
            RoleClarifyOption(
                pool_id="pool_issuer_name", label="作为发行主体（证券发行主体名称）"
            ),
        ],
        value_grounding=ValueGroundingResult(
            master_matches=[
                {
                    "matched_text": "招行",
                    "entity_id": "ent_org",
                    "canonical_value": "招商银行股份有限公司",
                    "ambiguous_roles": [
                        {"pool_id": "pool_custodian_bank", "label": "作为托管行"},
                        {"pool_id": "pool_issuer_name", "label": "作为发行主体"},
                    ],
                }
            ]
        ),
    )
    _patch_parse_ready(monkeypatch, clarification_dsl)

    async def _collect() -> list[tuple[str, dict[str, Any]]]:
        return [
            event
            async for event in stream_ask_events("查一下招行相关数据", "admin")
        ]

    events = asyncio.run(_collect())
    names = [name for name, _payload in events]
    assert "role_clarification" in names
    assert "done" in names
    assert names.index("role_clarification") < names.index("done")
    assert "clarify" not in names

    role_payload = next(payload for name, payload in events if name == "role_clarification")
    assert role_payload["status"] == "NEED_ROLE_CLARIFICATION"
    assert role_payload["entity_value"] == "招商银行股份有限公司"
    assert "招商银行股份有限公司" in role_payload["message"]
    assert len(role_payload["role_options"]) == 2
    assert {option["pool_id"] for option in role_payload["role_options"]} == {
        "pool_custodian_bank",
        "pool_issuer_name",
    }

    response = asyncio.run(ask("查一下招行相关数据", "admin"))
    assert response.status == "NEED_ROLE_CLARIFICATION"
    assert response.entity_value == "招商银行股份有限公司"
    assert len(response.role_options) == 2
