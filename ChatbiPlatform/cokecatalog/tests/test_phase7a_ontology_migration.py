"""Phase 7A Task 1 验收测试：资产本体迁移、存量种子与 1:N 挂载防呆校验。

覆盖 DoD：
1. phase7a.sql 重复执行幂等无报错，6 个默认实体、3 套标准字典与常用别名完整入库；
2. 同一实体在同一数据源下挂载第 2 个 ANCHOR 返回 400 拦截（服务层 + 部分唯一索引）；
3. 挂载不包含业务键列或业务键类型不兼容的物理对象返回 400 拦截；
4. 同一实体在 PG 与 CK 不同数据源各自挂载 1 个 ANCHOR 允许通过并按 datasource_id 分桶。
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.db.init_seed import PHASE7A_MIGRATION_SQL, init_all
from app.security.crypto import encrypt_secret
from app.services import entity_service
from app.services.entity_service import EntityValidationError, validate_entity_binding

NEW_TABLES = (
    "meta_entity",
    "meta_entity_object_binding",
    "meta_entity_relation",
    "meta_dictionary",
    "meta_dictionary_item",
    "meta_dict_physical_override",
    "meta_master_value_source",
    "meta_master_alias",
)

CK_DS_ID = "ds_ck_phase7a_test"
CK_DS_NAME = "Phase7A CK 分桶测试数据源"
CK_OBJ_EXEC = "obj_ck_phase7a_exec"
CK_OBJ_FLOW = "obj_ck_phase7a_flow"
PG_OBJ_NO_KEY = "obj_pg_phase7a_no_key"
PG_OBJ_BAD_TYPE = "obj_pg_phase7a_bad_type"


def _count(conn: psycopg.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()["cnt"])


def _cleanup_fixtures() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM meta_entity_object_binding WHERE object_id IN (%s, %s, %s, %s)",
            (CK_OBJ_EXEC, CK_OBJ_FLOW, PG_OBJ_NO_KEY, PG_OBJ_BAD_TYPE),
        )
        conn.execute(
            "DELETE FROM meta_data_object WHERE obj_id IN (%s, %s)",
            (PG_OBJ_NO_KEY, PG_OBJ_BAD_TYPE),
        )
        conn.execute(
            "DELETE FROM meta_data_object WHERE obj_id IN (%s, %s)",
            (CK_OBJ_EXEC, CK_OBJ_FLOW),
        )
        conn.execute("DELETE FROM meta_datasource WHERE ds_id = %s", (CK_DS_ID,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module", autouse=True)
def ontology_databases() -> None:
    """测试前幂等初始化双库（含 phase7a.sql 迁移），结束后清理测试夹具数据。"""
    init_all()
    _cleanup_fixtures()
    yield
    _cleanup_fixtures()


def _insert_ck_dataset(conn: psycopg.Connection) -> None:
    settings = get_settings()
    encrypted_password = encrypt_secret(settings.CLICKHOUSE_TRADE_RO_PASSWORD)
    conn.execute(
        "INSERT INTO meta_datasource "
        "(ds_id, ds_name, dialect, host, port, database_name, username, "
        " encrypted_password, extra_params_json, is_default, status) "
        "VALUES (%s, %s, 'clickhouse', %s, %s, %s, %s, %s, %s, FALSE, 'ACTIVE')",
        (
            CK_DS_ID,
            CK_DS_NAME,
            settings.CLICKHOUSE_TRADE_HOST,
            settings.CLICKHOUSE_TRADE_HTTP_PORT,
            settings.CLICKHOUSE_TRADE_DB,
            settings.CLICKHOUSE_TRADE_RO_USER,
            encrypted_password,
            Jsonb({}),
        ),
    )
    conn.execute(
        "INSERT INTO meta_data_object "
        "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
        " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, 10, NULL, NULL, 'ACTIVE', 'dom_product', %s)",
        (
            CK_OBJ_EXEC,
            "CK 逐笔成交测试对象",
            "Phase 7A CK 分桶测试：逐笔成交明细含 prod_code",
            "dwd_trade_execution",
            "SELECT * FROM dwd_trade_execution",
            "EXEC",
            CK_DS_ID,
        ),
    )
    conn.execute(
        "INSERT INTO meta_data_object "
        "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
        " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, 20, NULL, NULL, 'ACTIVE', 'dom_product', %s)",
        (
            CK_OBJ_FLOW,
            "CK 每日资金流测试对象",
            "Phase 7A CK 分桶测试：资金流日表含 prod_code",
            "dws_trade_flow_daily",
            "SELECT * FROM dws_trade_flow_daily",
            "DESK_PROD_DATE",
            CK_DS_ID,
        ),
    )
    conn.commit()


def _insert_pg_temp_object(conn: psycopg.Connection, obj_id: str, sql_template: str) -> None:
    conn.execute(
        "INSERT INTO meta_data_object "
        "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
        " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
        "VALUES (%s, %s, '', 'dwd_prod_info', %s, 'PRODUCT', 10, NULL, NULL, "
        " 'ACTIVE', 'dom_product', 'ds_default_pg')",
        (obj_id, f"Phase7A 临时对象 {obj_id}", sql_template),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 1. 迁移表结构、存量种子与幂等性
# ---------------------------------------------------------------------------


def test_phase7a_tables_columns_and_partial_unique_index() -> None:
    conn = get_meta_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        for table in NEW_TABLES:
            assert table in tables, f"缺少 Phase 7A 表：{table}"

        columns = {
            (row["table_name"], row["column_name"]): row
            for row in conn.execute(
                "SELECT table_name, column_name, data_type, udt_name "
                "FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = ANY(%s)",
                (list(NEW_TABLES) + ["meta_field_pool"],),
            ).fetchall()
        }

        entity_columns = (
            "entity_id",
            "entity_name",
            "entity_type",
            "business_key_name",
            "business_key_type",
            "display_field_name",
            "domain_id",
            "description",
            "is_active",
            "updated_at",
        )
        for column in entity_columns:
            assert ("meta_entity", column) in columns, f"meta_entity 缺少列 {column}"

        for column in (
            "binding_id",
            "entity_id",
            "object_id",
            "datasource_id",
            "binding_role",
            "business_key_col",
            "grain_cols_json",
        ):
            assert ("meta_entity_object_binding", column) in columns, (
                f"meta_entity_object_binding 缺少列 {column}"
            )
        assert columns[("meta_entity_object_binding", "grain_cols_json")]["data_type"] == "jsonb"

        for column in (
            "relation_id",
            "source_entity_id",
            "target_entity_id",
            "cardinality",
            "join_type",
            "relation_label",
            "trigger_keywords",
            "join_keys_json",
            "time_align_mode",
            "is_active",
        ):
            assert ("meta_entity_relation", column) in columns, (
                f"meta_entity_relation 缺少列 {column}"
            )
        assert columns[("meta_entity_relation", "trigger_keywords")]["udt_name"] == "_text"
        assert columns[("meta_entity_relation", "join_keys_json")]["data_type"] == "jsonb"

        for column in ("dict_id", "dict_name", "description"):
            assert ("meta_dictionary", column) in columns
        for column in (
            "item_id",
            "dict_id",
            "logical_code",
            "display_label",
            "synonyms",
            "default_physical_value",
        ):
            assert ("meta_dictionary_item", column) in columns
        assert columns[("meta_dictionary_item", "synonyms")]["udt_name"] == "_text"
        for column in ("override_id", "item_id", "datasource_id", "object_id", "physical_value"):
            assert ("meta_dict_physical_override", column) in columns
        for column in ("source_id", "entity_id", "object_id", "value_col", "role_pool_ids", "last_synced_at"):
            assert ("meta_master_value_source", column) in columns
        assert columns[("meta_master_value_source", "role_pool_ids")]["udt_name"] == "_text"
        for column in ("alias_id", "entity_id", "alias_text", "canonical_value"):
            assert ("meta_master_alias", column) in columns

        # 扩展 meta_field_pool
        assert ("meta_field_pool", "entity_id") in columns
        assert ("meta_field_pool", "dict_id") in columns

        # 部分唯一索引：同一 (entity_id, datasource_id) 下仅允许一个 ANCHOR
        index_rows = conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename = 'meta_entity_object_binding'"
        ).fetchall()
        target = next(
            (row for row in index_rows if row["indexname"] == "uq_entity_ds_anchor"), None
        )
        assert target is not None, "缺少部分唯一索引 uq_entity_ds_anchor"
        definition = target["indexdef"].upper()
        assert "UNIQUE" in definition
        assert "ENTITY_ID" in definition and "DATASOURCE_ID" in definition
        assert "WHERE" in definition and "'ANCHOR'" in definition
    finally:
        conn.close()


def test_phase7a_seed_entities_bindings_dicts_and_aliases() -> None:
    conn = get_meta_conn()
    try:
        entities = {
            row["entity_id"]: row
            for row in conn.execute("SELECT * FROM meta_entity").fetchall()
        }
        assert set(entities) == {
            "ent_product",
            "ent_manager",
            "ent_limit",
            "ent_org",
            "ent_security",
            "ent_trade_exec",
        }
        assert entities["ent_product"]["entity_name"] == "资管产品"
        assert entities["ent_product"]["business_key_name"] == "产品代码"
        assert entities["ent_product"]["entity_type"] == "MASTER"
        assert entities["ent_trade_exec"]["entity_type"] == "EVENT"
        assert entities["ent_trade_exec"]["entity_name"] == "逐笔成交"
        assert all(bool(row["is_active"]) for row in entities.values())

        bindings = {
            (row["entity_id"], row["object_id"]): row
            for row in conn.execute("SELECT * FROM meta_entity_object_binding").fetchall()
        }
        assert ("ent_product", "obj_prod_master") in bindings
        master_binding = bindings[("ent_product", "obj_prod_master")]
        assert master_binding["binding_role"] == "ANCHOR"
        assert master_binding["datasource_id"] == "ds_default_pg"
        assert master_binding["business_key_col"] == "prod_code"
        for obj_id in ("obj_prod_valuation", "obj_prod_perf"):
            binding = bindings[("ent_product", obj_id)]
            assert binding["binding_role"] == "SNAPSHOT"
            assert binding["datasource_id"] == "ds_default_pg"
            assert binding["business_key_col"] == "prod_code"
            grain = binding["grain_cols_json"]
            assert "trade_date" in grain

        dicts = {
            row["dict_id"]: row
            for row in conn.execute("SELECT * FROM meta_dictionary").fetchall()
        }
        assert {"dict_trade_side", "dict_prod_type", "dict_risk_level"} <= set(dicts)

        items = conn.execute("SELECT * FROM meta_dictionary_item").fetchall()
        by_dict: dict[str, list[dict]] = {}
        for row in items:
            by_dict.setdefault(row["dict_id"], []).append(row)

        trade_items = {row["logical_code"]: row for row in by_dict["dict_trade_side"]}
        assert set(trade_items) == {"BUY", "SELL"}
        assert trade_items["BUY"]["display_label"] == "买入"
        assert trade_items["SELL"]["display_label"] == "卖出"
        buy_synonyms = set(trade_items["BUY"]["synonyms"])
        sell_synonyms = set(trade_items["SELL"]["synonyms"])
        all_synonyms = buy_synonyms | sell_synonyms
        for word in ("做多", "买进", "做空", "抛出"):
            assert word in all_synonyms
        assert {"做多", "买进"} <= buy_synonyms
        assert {"做空", "抛出"} <= sell_synonyms

        prod_type_labels = {row["display_label"] for row in by_dict["dict_prod_type"]}
        assert prod_type_labels == {"权益", "固收", "混合", "货币"}
        risk_codes = {row["logical_code"] for row in by_dict["dict_risk_level"]}
        assert risk_codes == {"R1", "R2", "R3", "R4", "R5"}

        aliases = {
            row["alias_text"]: row["canonical_value"]
            for row in conn.execute(
                "SELECT * FROM meta_master_alias WHERE entity_id = 'ent_org'"
            ).fetchall()
        }
        assert "招行" in aliases and "招商银行" in aliases["招行"]
        assert aliases["中金"] == "中国国际金融股份有限公司"
    finally:
        conn.close()


def test_phase7a_migration_is_idempotent() -> None:
    conn = get_meta_conn()
    try:
        before = {
            table: _count(conn, table)
            for table in (
                "meta_entity",
                "meta_entity_object_binding",
                "meta_dictionary",
                "meta_dictionary_item",
                "meta_master_alias",
            )
        }
    finally:
        conn.close()

    # 直接重复执行 phase7a.sql 两次均应无报错且不产生重复数据
    for _ in range(2):
        conn = get_meta_conn()
        try:
            conn.execute(PHASE7A_MIGRATION_SQL.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

    # 通过 init_seed 再初始化一次仍应幂等
    init_all()

    conn = get_meta_conn()
    try:
        after = {
            table: _count(conn, table)
            for table in before.keys()
        }
        assert after == before
        assert after["meta_entity"] == 6
        assert after["meta_entity_object_binding"] == 3
        assert after["meta_dictionary"] == 3
        assert after["meta_dictionary_item"] == 11
        assert after["meta_master_alias"] >= 2
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_entity_object_binding "
                "WHERE entity_id = 'ent_product' AND datasource_id = 'ds_default_pg' "
                "AND binding_role = 'ANCHOR'"
            ).fetchone()["cnt"]
            == 1
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. 同实体同数据源双 ANCHOR 拦截（服务层 + 数据库部分唯一索引）
# ---------------------------------------------------------------------------


def test_second_anchor_in_same_datasource_rejected_with_400() -> None:
    # ent_product 在 ds_default_pg 已有 ANCHOR（obj_prod_master）
    with pytest.raises(EntityValidationError) as exc_info:
        validate_entity_binding(
            "ent_product", "obj_prod_valuation", "ANCHOR", "prod_code"
        )
    error = exc_info.value
    assert error.status_code == 400
    assert isinstance(error, ValueError)
    assert "ANCHOR" in str(error)
    assert "ds_default_pg" in str(error)

    # 数据库层部分唯一索引同样拦截直接写入第二个 ANCHOR
    conn = get_meta_conn()
    try:
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO meta_entity_object_binding "
                "(entity_id, object_id, datasource_id, binding_role, business_key_col, "
                " grain_cols_json) VALUES "
                "('ent_product', 'obj_prod_valuation', 'ds_default_pg', 'ANCHOR', "
                " 'prod_code', %s)",
                (Jsonb([]),),
            )
        conn.rollback()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. 缺业务键列 / 业务键类型不兼容拦截
# ---------------------------------------------------------------------------


def test_missing_business_key_column_rejected_with_400() -> None:
    conn = get_meta_conn()
    try:
        _insert_pg_temp_object(
            conn,
            PG_OBJ_NO_KEY,
            "SELECT prod_name, risk_level FROM dwd_prod_info",
        )
    finally:
        conn.close()

    try:
        with pytest.raises(EntityValidationError) as exc_info:
            entity_service.create_binding(
                "ent_product",
                {
                    "object_id": PG_OBJ_NO_KEY,
                    "binding_role": "SNAPSHOT",
                    "business_key_col": "prod_code",
                },
            )
        assert exc_info.value.status_code == 400
        assert "不包含业务键列" in str(exc_info.value)
        assert "prod_code" in str(exc_info.value)

        # 该对象确实不应产生任何绑定记录
        conn = get_meta_conn()
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM meta_entity_object_binding WHERE object_id = %s",
                (PG_OBJ_NO_KEY,),
            ).fetchone()["cnt"]
            assert cnt == 0
        finally:
            conn.close()
    finally:
        conn = get_meta_conn()
        try:
            conn.execute("DELETE FROM meta_data_object WHERE obj_id = %s", (PG_OBJ_NO_KEY,))
            conn.commit()
        finally:
            conn.close()


def test_incompatible_business_key_type_rejected_with_400() -> None:
    conn = get_meta_conn()
    try:
        # prod_code 输出列实际为 DATE 类型，与实体 STRING 业务键类型不兼容
        _insert_pg_temp_object(
            conn,
            PG_OBJ_BAD_TYPE,
            "SELECT prod_name, setup_date AS prod_code FROM dwd_prod_info",
        )
    finally:
        conn.close()

    try:
        with pytest.raises(EntityValidationError) as exc_info:
            validate_entity_binding(
                "ent_product", PG_OBJ_BAD_TYPE, "SNAPSHOT", "prod_code"
            )
        error = exc_info.value
        assert error.status_code == 400
        assert "不兼容" in str(error)

        # 合法的业务键列在前 5 步之外的正常对象可通过校验
        ok = validate_entity_binding(
            "ent_product", "obj_prod_master", "SNAPSHOT", "prod_code"
        )
        assert ok["physical_type"] == "STRING"
        assert ok["binding_role"] == "SNAPSHOT"
    finally:
        conn = get_meta_conn()
        try:
            conn.execute("DELETE FROM meta_data_object WHERE obj_id = %s", (PG_OBJ_BAD_TYPE,))
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 4. 同实体跨数据源（PG 与 CK）各自挂载 ANCHOR：允许并按 datasource_id 分桶
# ---------------------------------------------------------------------------


def test_same_entity_anchor_allowed_across_pg_and_ck_datasources() -> None:
    conn = get_meta_conn()
    try:
        _insert_ck_dataset(conn)
    finally:
        conn.close()

    # 1) PG（ds_default_pg）已由种子挂载 ent_product ANCHOR = obj_prod_master
    pg_bindings = [
        item
        for item in entity_service.list_bindings("ent_product")
        if item["datasource_id"] == "ds_default_pg"
    ]
    pg_anchors = [item for item in pg_bindings if item["binding_role"] == "ANCHOR"]
    assert len(pg_anchors) == 1
    assert pg_anchors[0]["object_id"] == "obj_prod_master"

    # 2) CK（不同 datasource_id）：允许同一实体再挂 1 个 ANCHOR，独立分桶
    ck_binding = entity_service.create_binding(
        "ent_product",
        {
            "object_id": CK_OBJ_EXEC,
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
            "grain_cols": ["trade_date", "exec_id"],
        },
    )
    assert ck_binding["datasource_id"] == CK_DS_ID
    assert ck_binding["binding_role"] == "ANCHOR"
    assert ck_binding["business_key_col"] == "prod_code"
    assert ck_binding["grain_cols"] == ["trade_date", "exec_id"]

    # 3) 同一 CK 数据源下再挂第 2 个 ANCHOR 被 400 拦截
    with pytest.raises(EntityValidationError) as exc_info:
        validate_entity_binding("ent_product", CK_OBJ_FLOW, "ANCHOR", "prod_code")
    assert exc_info.value.status_code == 400
    assert CK_DS_ID in str(exc_info.value)

    # 4) 按 datasource_id 严格分桶：PG 与 CK 各自独立持有唯一 ANCHOR
    bindings = entity_service.list_bindings("ent_product")
    buckets: dict[str, list[dict]] = {}
    for item in bindings:
        buckets.setdefault(item["datasource_id"], []).append(item)
    assert set(buckets) >= {"ds_default_pg", CK_DS_ID}

    pg_anchor_objs = [
        item["object_id"] for item in buckets["ds_default_pg"] if item["binding_role"] == "ANCHOR"
    ]
    ck_anchor_objs = [
        item["object_id"] for item in buckets[CK_DS_ID] if item["binding_role"] == "ANCHOR"
    ]
    assert pg_anchor_objs == ["obj_prod_master"]
    assert ck_anchor_objs == [CK_OBJ_EXEC]

    # 清理 CK 测试绑定与夹具对象
    _cleanup_fixtures()
