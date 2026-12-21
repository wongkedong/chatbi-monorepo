"""Phase 8 Task 3 验收测试：内层本体 CTE 安全翻译器与脱敏 PENDING 记忆回流。"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.security.crypto import encrypt_secret
from app.services import (
    ai_client,
    memory_feedback_service,
    meta_service,
    s2sql_translator,
)
from app.services.query_orchestrator import execute_compiled_sql
from app.services.sql_router import (
    CrossDatasourceNotSupportedError,
    UnrelatedEntitiesError,
)

CK_DS = "ds_p8t_ck"
CK_OBJ = "obj_p8t_ck_exec"
PG_ENT_A_OBJ = "obj_p8t_ent_a_master"
PG_ENT_B_OBJ = "obj_p8t_ent_b_val"
PHONE_QUESTION = "查一下目前各产品的产品代码和持仓份额，联系人手机号13800138000"
RAW_PHONE = "13800138000"


def _admin_headers() -> dict[str, str]:
    return build_auth_headers("admin")


def _executemany(conn: Any, sql: str, params: list[tuple[Any, ...]]) -> None:
    with conn.cursor() as cur:
        cur.executemany(sql, params)


def _mgr_a_headers() -> dict[str, str]:
    return build_auth_headers("mgr_a")


def _mgr_b_headers() -> dict[str, str]:
    return build_auth_headers("mgr_b")


def _cleanup_test_metadata() -> None:
    conn = get_meta_conn()
    try:
        conn.execute("DELETE FROM ai_memory_candidate WHERE question LIKE %s", ("%各产品的产品代码和持仓份额%",))
        conn.execute("DELETE FROM ai_memory_candidate WHERE question LIKE %s", ("%红名单验证%",))
        conn.execute("DELETE FROM meta_few_shot WHERE shot_id LIKE 'shot_mem_%'")
        conn.execute(
            "DELETE FROM meta_pool_mapping WHERE pool_id LIKE 'pool_p8t_%%'"
        )
        conn.execute(
            "DELETE FROM meta_field_pool WHERE pool_id LIKE 'pool_p8t_%%'"
        )
        conn.execute(
            "DELETE FROM meta_entity_object_binding WHERE object_id IN (%s, %s, %s)",
            (CK_OBJ, PG_ENT_A_OBJ, PG_ENT_B_OBJ),
        )
        conn.execute(
            "DELETE FROM meta_data_object WHERE obj_id IN (%s, %s, %s)",
            (CK_OBJ, PG_ENT_A_OBJ, PG_ENT_B_OBJ),
        )
        conn.execute(
            "DELETE FROM meta_entity WHERE entity_id IN ('ent_p8t_a', 'ent_p8t_b')"
        )
        conn.execute("DELETE FROM meta_datasource WHERE ds_id = %s", (CK_DS,))
        conn.commit()
    finally:
        conn.close()


def _insert_test_metadata() -> None:
    settings = get_settings()
    encrypted_password = encrypt_secret(settings.CLICKHOUSE_TRADE_RO_PASSWORD)
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, 'clickhouse', %s, %s, %s, %s, %s, %s::JSONB, FALSE, 'ACTIVE')",
            (
                CK_DS,
                "Phase8T ClickHouse",
                settings.CLICKHOUSE_TRADE_HOST,
                settings.CLICKHOUSE_TRADE_HTTP_PORT,
                settings.CLICKHOUSE_TRADE_DB,
                settings.CLICKHOUSE_TRADE_RO_USER,
                encrypted_password,
                Jsonb({}),
            ),
        )
        conn.execute(
            "INSERT INTO meta_entity "
            "(entity_id, entity_name, entity_type, business_key_name, business_key_type, "
            " display_field_name, domain_id, description, is_active) VALUES "
            "('ent_p8t_a', 'P8T 实体A', 'MASTER', '产品代码', 'STRING', '产品名称', "
            " 'dom_product', '测试无关联实体A', TRUE), "
            "('ent_p8t_b', 'P8T 实体B', 'MASTER', '产品代码', 'STRING', '产品名称', "
            " 'dom_product', '测试无关联实体B', TRUE) "
            "ON CONFLICT (entity_id) DO NOTHING"
        )
        objects = [
            (
                CK_OBJ,
                "P8T CK 成交明细",
                "ClickHouse 逐笔成交测试对象",
                "dwd_trade_execution",
                "SELECT * FROM trade_ck.dwd_trade_execution",
                "EXEC",
                10,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                CK_DS,
            ),
            (
                PG_ENT_A_OBJ,
                "P8T 实体A主数据",
                "无关联实体A主数据对象",
                "dwd_prod_info",
                "SELECT * FROM dwd_prod_info",
                "PRODUCT",
                10,
                None,
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
            (
                PG_ENT_B_OBJ,
                "P8T 实体B估值",
                "无关联实体B估值对象",
                "dws_prod_val_daily",
                "SELECT * FROM dws_prod_val_daily",
                "PRODUCT_DATE",
                11,
                date(2026, 12, 18),
                None,
                "ACTIVE",
                "dom_product",
                "ds_default_pg",
            ),
        ]
        _executemany(
            conn,
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            objects,
        )
        _executemany(
            conn,
            "INSERT INTO meta_entity_object_binding "
            "(entity_id, object_id, datasource_id, binding_role, business_key_col, grain_cols_json) "
            "VALUES (%s, %s, %s, 'ANCHOR', %s, %s::JSONB)",
            [
                ("ent_p8t_a", PG_ENT_A_OBJ, "ds_default_pg", "prod_code", "[]"),
                ("ent_p8t_b", PG_ENT_B_OBJ, "ds_default_pg", "prod_code", "[]"),
            ],
        )
        pools = [
            (
                "pool_p8t_ck_side",
                "买卖方向",
                "ClickHouse 成交方向",
                "STRING",
                None,
                False,
                None,
                ["方向", "交易方向"],
                "dict_trade_side",
                None,
            ),
            (
                "pool_p8t_ck_amount",
                "成交金额",
                "ClickHouse 逐笔成交金额",
                "NUMBER",
                "元",
                False,
                None,
                ["成交额"],
                None,
                None,
            ),
            (
                "pool_p8t_ck_date",
                "交易日期",
                "ClickHouse 成交交易日",
                "DATE",
                None,
                True,
                None,
                ["日期"],
                None,
                None,
            ),
            (
                "pool_p8t_ent_a_name",
                "产品名称",
                "实体A产品名称",
                "STRING",
                None,
                False,
                "ent_p8t_a",
                ["产品名"],
                None,
                None,
            ),
            (
                "pool_p8t_ent_b_share",
                "持仓份额",
                "实体B持仓份额",
                "NUMBER",
                "份",
                False,
                "ent_p8t_b",
                ["份额"],
                None,
                None,
            ),
        ]
        for (
            pool_id,
            pool_name,
            pool_desc,
            data_type,
            unit,
            is_time,
            entity_id,
            synonyms,
            dict_id,
            _unused,
        ) in pools:
            conn.execute(
                "INSERT INTO meta_field_pool "
                "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
                " synonyms, enum_values, status, domain_id, pool_kind, formula_deps, "
                " additivity, masking_rule, unmask_roles, scope_type, column_comment, "
                " entity_id, dict_id) "
                "VALUES (%s, %s, %s, %s, %s, 'SOFT', %s, %s, NULL, 'ACTIVE', 'dom_product', "
                " 'BASE', '{}'::TEXT[], 'ADDITIVE', 'NONE', '{}'::TEXT[], 'SHARED_POOL', '', %s, %s)",
                (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    unit,
                    is_time,
                    synonyms,
                    entity_id,
                    dict_id,
                ),
            )
        mappings = [
            ("pool_p8t_ck_side", CK_OBJ, "side"),
            ("pool_p8t_ck_amount", CK_OBJ, "trade_amount"),
            ("pool_p8t_ck_date", CK_OBJ, "trade_date"),
            ("pool_p8t_ent_a_name", PG_ENT_A_OBJ, "prod_name"),
            ("pool_p8t_ent_b_share", PG_ENT_B_OBJ, "holding_share"),
        ]
        _executemany(
            conn,
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, TRUE)",
            mappings,
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module", autouse=True)
def phase8_translator_db() -> Iterator[None]:
    init_all()
    _cleanup_test_metadata()
    _insert_test_metadata()
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    yield
    _cleanup_test_metadata()
    init_all()
    try:
        asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# DoD 1：HAVING / CASE WHEN 复合 S2SQL 翻译为 PG / ClickHouse 并准确执行
# ---------------------------------------------------------------------------


def test_dod1_postgres_having_case_when_translates_and_executes() -> None:
    s2sql = (
        "SELECT pool_prod_type, "
        "CASE WHEN SUM(pool_holding_share) > 30000000 THEN 'HIGH' ELSE 'LOW' END AS tier, "
        "COUNT(CASE WHEN pool_nav > 1 THEN 1 END) AS cnt "
        "FROM ontology GROUP BY pool_prod_type "
        "HAVING SUM(pool_holding_share) > 100000"
    )
    result = s2sql_translator.translate_s2sql(s2sql, "admin")
    assert result.dialect == "postgres"
    assert result.datasource_id == "ds_default_pg"
    assert s2sql_translator.ONTOLOGY_CTE_NAME in result.sql
    assert "CASE WHEN SUM(pool_holding_share)" in result.sql
    assert "HAVING SUM(pool_holding_share) > 100000" in result.sql
    assert "LIMIT 1000" in result.sql
    assert "JOIN" in result.sql.upper()  # 内层本体 CTE 确定性 JOIN

    columns, rows = execute_compiled_sql(str(result), result.datasource_id)
    assert columns
    conn = get_warehouse_ro_conn()
    try:
        expected = [
            dict(row)
            for row in conn.execute(
                "SELECT m.prod_type AS pool_prod_type, "
                " CASE WHEN SUM(v.holding_share) > 30000000 THEN 'HIGH' ELSE 'LOW' END AS tier, "
                " COUNT(CASE WHEN v.nav > 1 THEN 1 END) AS cnt "
                "FROM dwd_prod_info m "
                "JOIN dws_prod_val_daily v ON v.prod_code = m.prod_code "
                "WHERE v.trade_date = DATE '2026-12-18' "
                "GROUP BY m.prod_type HAVING SUM(v.holding_share) > 100000 "
                "ORDER BY m.prod_type"
            ).fetchall()
        ]
    finally:
        conn.close()
    actual = sorted(
        [
            {
                "pool_prod_type": row["pool_prod_type"],
                "tier": row["tier"],
                "cnt": int(row["cnt"]),
            }
            for row in rows
        ],
        key=lambda item: item["pool_prod_type"],
    )
    expected_norm = [
        {
            "pool_prod_type": row["pool_prod_type"],
            "tier": row["tier"],
            "cnt": int(row["cnt"]),
        }
        for row in expected
    ]
    assert expected_norm
    assert actual == expected_norm


def test_dod1_clickhouse_having_case_when_translates_and_executes() -> None:
    s2sql = (
        "SELECT pool_p8t_ck_side, "
        "CASE WHEN SUM(pool_p8t_ck_amount) > 1000000000 THEN 'HIGH' ELSE 'LOW' END AS tier, "
        "COUNT(CASE WHEN pool_p8t_ck_amount > 100000 THEN 1 END) AS cnt "
        "FROM ontology WHERE pool_p8t_ck_side = '买入' "
        "GROUP BY pool_p8t_ck_side HAVING SUM(pool_p8t_ck_amount) > 0"
    )
    result = s2sql_translator.translate_s2sql(s2sql, "admin")
    assert result.dialect == "clickhouse"
    assert result.datasource_id == CK_DS
    assert "JOIN_USE_NULLS" in result.sql.upper()
    assert "join_use_nulls" in result.sql
    # 字典物理码落译：业务名 买入 -> ClickHouse 物理值 BUY
    assert "'BUY'" in result.sql
    assert "'买入'" not in result.sql

    columns, rows = execute_compiled_sql(str(result), result.datasource_id)
    assert columns
    _, expected_rows = execute_compiled_sql(
        "SELECT side AS pool_p8t_ck_side, "
        " CASE WHEN SUM(trade_amount) > 1000000000 THEN 'HIGH' ELSE 'LOW' END AS tier, "
        " COUNT(CASE WHEN trade_amount > 100000 THEN 1 END) AS cnt "
        "FROM trade_ck.dwd_trade_execution "
        "WHERE trade_date = '2026-12-18' AND side = 'BUY' "
        "GROUP BY side HAVING SUM(trade_amount) > 0",
        CK_DS,
    )
    assert rows == expected_rows


# ---------------------------------------------------------------------------
# DoD 2：mgr_a 内层 CTE 强制 RLS，无法越权查全量产品
# ---------------------------------------------------------------------------


def test_dod2_mgr_a_s2sql_translation_enforces_rls_in_inner_cte() -> None:
    s2sql = (
        "SELECT pool_prod_code, pool_prod_type, SUM(pool_holding_share) AS share "
        "FROM ontology GROUP BY pool_prod_code, pool_prod_type ORDER BY pool_prod_code"
    )
    result = s2sql_translator.translate_s2sql(s2sql, "mgr_a")
    inner_part = result.sql.split("__coke_ontology_base AS (")[0]
    assert "manager_id IN ('MGR_A')" in inner_part
    assert inner_part.count("manager_id IN ('MGR_A')") >= 2
    assert "MGR_B" not in result.sql
    assert result.rls_scope == "manager_id IN ('MGR_A')"

    _, rows = execute_compiled_sql(str(result), result.datasource_id)
    codes = {row["pool_prod_code"] for row in rows}
    assert codes == {"Y001", "Y002", "Y003", "Y004"}
    assert "Y005" not in codes and "Y006" not in codes


# ---------------------------------------------------------------------------
# DoD 3：无关系实体 / 跨物理库守卫；AST 白名单
# ---------------------------------------------------------------------------


def test_dod3_unrelated_entities_and_cross_datasource_guards() -> None:
    with pytest.raises(UnrelatedEntitiesError):
        s2sql_translator.translate_s2sql(
            "SELECT pool_p8t_ent_a_name, pool_p8t_ent_b_share FROM ontology",
            "admin",
        )
    with pytest.raises(CrossDatasourceNotSupportedError):
        s2sql_translator.translate_s2sql(
            "SELECT pool_holding_share, pool_p8t_ck_amount FROM ontology",
            "admin",
        )
    with pytest.raises(s2sql_translator.S2SQLValidationError):
        s2sql_translator.translate_s2sql("DROP TABLE dwd_prod_info", "admin")
    with pytest.raises(s2sql_translator.S2SQLValidationError):
        s2sql_translator.translate_s2sql(
            "SELECT pg_sleep(1) AS x, pool_prod_code FROM ontology", "admin"
        )
    with pytest.raises(s2sql_translator.UnknownSemanticIdentifierError):
        s2sql_translator.translate_s2sql(
            "SELECT pool_not_exists FROM ontology", "admin"
        )


def test_translator_with_cte_expression_and_dictionary_translation() -> None:
    s2sql = (
        "WITH base AS (SELECT pool_prod_type, pool_holding_share FROM ontology) "
        "SELECT pool_prod_type, SUM(pool_holding_share) AS share "
        "FROM base GROUP BY pool_prod_type HAVING SUM(pool_holding_share) > 0"
    )
    result = s2sql_translator.translate_s2sql(s2sql, "admin", limit=50)
    assert result.dialect == "postgres"
    assert "LIMIT 50" in result.sql
    columns, rows = execute_compiled_sql(str(result), result.datasource_id)
    assert columns and rows

    ck_side = s2sql_translator.translate_s2sql(
        "SELECT pool_p8t_ck_side FROM ontology WHERE pool_p8t_ck_side = 'BUY'",
        "admin",
    )
    assert "'BUY'" in ck_side.sql
    translations = ck_side.translated_values
    assert translations and translations[0]["pool_id"] == "pool_p8t_ck_side"
    assert translations[0]["dict_id"] == "dict_trade_side"


def test_s2sql_two_stage_parse_execute_uses_safe_inner_cte() -> None:
    with TestClient(app) as client:
        parsed = client.post(
            "/api/v1/query/parse",
            headers=_mgr_a_headers(),
            json={
                "question": "查一下目前各产品的产品代码和持仓份额",
                "force_engine_mode": "S2SQL",
                "force_sc_votes": 3,
            },
        )
        assert parsed.status_code == 200, parsed.text
        data = parsed.json()
        assert data["engine_mode"] == "S2SQL"
        assert data["physical_sql"]
        assert s2sql_translator.ONTOLOGY_CTE_NAME in data["physical_sql"]
        assert "manager_id IN ('MGR_A')" in data["physical_sql"]
        assert data["parsed_s2sql"] and data["corrected_s2sql"]
        assert data["caliber_card"]["rls_scope"] == "manager_id IN ('MGR_A')"

        executed = client.post(
            "/api/v1/query/execute",
            headers=_mgr_a_headers(),
            json={
                "query_id": data["query_id"],
                "parse_id": data["parse_id"],
            },
        )
        assert executed.status_code == 200, executed.text
        result = executed.json()
        assert result["status"] == "SUCCESS"
        assert result["row_count"] > 0
        codes = {row.get("pool_prod_code") for row in result["rows"]}
        assert codes <= {"Y001", "Y002", "Y003", "Y004"}
        assert "Y005" not in codes and "Y006" not in codes

        conn = get_meta_conn()
        try:
            audit = conn.execute(
                "SELECT * FROM query_audit_log WHERE trace_id = %s",
                (result["trace_id"],),
            ).fetchone()
        finally:
            conn.close()
        assert audit is not None
        assert audit["engine_mode"] == "S2SQL"
        assert audit["corrected_s2sql"] == data["corrected_s2sql"]


# ---------------------------------------------------------------------------
# DoD 4：脱敏 PENDING 记忆回流与管理员审核转正
# ---------------------------------------------------------------------------


def test_dod4_memory_redaction_dedupe_and_admin_approval() -> None:
    # 直接验证各字段 PII 清洗（问句 / DSL / S2SQL / 摘要）
    direct = asyncio.run(
        memory_feedback_service.record_memory_candidate(
            "红名单验证 手机号13800138000",
            "S2SQL",
            {"filters": {"conditions": [{"pool_id": "pool_x", "value": [RAW_PHONE]}]}},
            f"SELECT pool_x FROM ontology WHERE pool_x = '{RAW_PHONE}'",
            schema_summary=f"摘要含手机号 {RAW_PHONE}",
        )
    )
    assert direct["created"] is True
    serialized = json.dumps(direct, ensure_ascii=False)
    assert RAW_PHONE not in serialized
    assert annotation_phone_token() in serialized

    duplicate = asyncio.run(
        memory_feedback_service.record_memory_candidate(
            "红名单验证 手机号13800138000",
            "S2SQL",
            {"filters": {"conditions": []}},
            None,
        )
    )
    assert duplicate["created"] is False
    assert duplicate["memory_id"] == direct["memory_id"]

    with TestClient(app) as client:
        asked = client.post(
            "/api/v1/query/ask",
            headers=_admin_headers(),
            json={"question": PHONE_QUESTION},
        )
        assert asked.status_code == 200, asked.text
        data = asked.json()
        assert data["status"] == "SUCCESS", data
        assert data["row_count"] > 0

        conn = get_meta_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM ai_memory_candidate WHERE question LIKE %s "
                "ORDER BY created_at DESC",
                ("%各产品的产品代码和持仓份额%",),
            ).fetchall()
        finally:
            conn.close()
        assert rows, "成功问数后应自动写入 PENDING 候选记忆"
        candidates = [dict(row) for row in rows]
        all_text = json.dumps(candidates, ensure_ascii=False, default=str)
        assert RAW_PHONE not in all_text
        candidate = candidates[0]
        assert candidate["status"] == "PENDING"
        assert "[PHONE_REDACTED]" in candidate["question"]
        memory_id = str(candidate["memory_id"])

        # 再次查询同问句不重复落库
        again = client.post(
            "/api/v1/query/ask",
            headers=_admin_headers(),
            json={"question": PHONE_QUESTION},
        )
        assert again.status_code == 200, again.text
        conn = get_meta_conn()
        try:
            count = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM ai_memory_candidate WHERE question = %s",
                    (candidate["question"],),
                ).fetchone()["cnt"]
            )
        finally:
            conn.close()
        assert count == 1

        # 非管理员不可访问记忆收件箱
        forbidden = client.get(
            "/api/v1/modelops/memories", headers=_mgr_a_headers()
        )
        assert forbidden.status_code == 403

        listed = client.get(
            "/api/v1/modelops/memories",
            headers=_admin_headers(),
            params={"status": "PENDING"},
        )
        assert listed.status_code == 200, listed.text
        items = listed.json()
        assert any(item["memory_id"] == memory_id for item in items)

        approved = client.post(
            f"/api/v1/modelops/memories/{memory_id}/approve",
            headers=_admin_headers(),
        )
        assert approved.status_code == 200, approved.text
        approved_data = approved.json()
        assert approved_data["status"] == "APPROVED"
        shot_id = approved_data["shot_id"]
        assert shot_id

        conn = get_meta_conn()
        try:
            shot = conn.execute(
                "SELECT * FROM meta_few_shot WHERE shot_id = %s", (shot_id,)
            ).fetchone()
            updated_candidate = conn.execute(
                "SELECT * FROM ai_memory_candidate WHERE memory_id = %s",
                (memory_id,),
            ).fetchone()
        finally:
            conn.close()
        assert shot is not None
        assert shot["status"] == "ACTIVE"
        assert RAW_PHONE not in json.dumps(dict(shot), ensure_ascii=False, default=str)
        assert updated_candidate is not None
        assert updated_candidate["status"] == "APPROVED"
        assert updated_candidate["reviewed_by"] == "admin"

        # 再走一次审核接口验证收件箱状态过滤（幂等/可再次转正）
        approved_again = client.post(
            f"/api/v1/modelops/memories/{memory_id}/approve",
            headers=_admin_headers(),
        )
        assert approved_again.status_code == 200, approved_again.text


def test_dod4_reject_memory_does_not_promote() -> None:
    direct = asyncio.run(
        memory_feedback_service.record_memory_candidate(
            "红名单验证 待拒绝问句",
            "DSL",
            {"status": "READY", "select": [{"pool_id": "pool_prod_code", "agg": "NONE"}]},
            None,
        )
    )
    with TestClient(app) as client:
        rejected = client.post(
            f"/api/v1/modelops/memories/{direct['memory_id']}/reject",
            headers=_admin_headers(),
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM ai_memory_candidate WHERE memory_id = %s",
            (direct["memory_id"],),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row["status"] == "REJECTED"


def annotation_phone_token() -> str:
    from app.services.annotation_service import PHONE_TOKEN

    return PHONE_TOKEN
