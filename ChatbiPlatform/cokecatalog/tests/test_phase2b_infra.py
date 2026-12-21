"""Phase 2B Task 1 验收测试：基础设施扩展、凭证加密与元数据迁移。

覆盖：
1. meta_datasource 默认数据源密文落库且可用 MASTER_ENCRYPTION_KEY 解密；
2. Phase 2B 元数据表/列扩展与幂等迁移，且未预先写入 MySQL 风险域元数据；
3. Redis 连通与读写正常；
4. MySQL risk_db 表结构/数据完整，risk_ro 可 SELECT、执行 DELETE 被权限拒绝。
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import psycopg
import pymysql
import pytest
import redis

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import get_meta_conn
from app.db.init_seed import apply_phase2b_migration
from app.security.crypto import CryptoError, decrypt_secret, encrypt_secret


def _meta_columns(conn: psycopg.Connection, tables: tuple[str, ...]) -> dict[tuple[str, str], Any]:
    rows = conn.execute(
        "SELECT table_name, column_name, data_type, udt_name, column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = ANY(%s)",
        (list(tables),),
    ).fetchall()
    return {(row["table_name"], row["column_name"]): row for row in rows}


def _mysql_connect() -> pymysql.connections.Connection:
    settings = get_settings()
    return pymysql.connect(
        host=settings.MYSQL_RISK_HOST,
        port=settings.MYSQL_RISK_PORT,
        user=settings.MYSQL_RISK_RO_USER,
        password=settings.MYSQL_RISK_RO_PASSWORD,
        database=settings.MYSQL_RISK_DB,
        charset="utf8mb4",
        connect_timeout=5,
        read_timeout=5,
    )


# ---------------------------------------------------------------------------
# 1. Fernet 凭证加解密工具
# ---------------------------------------------------------------------------


def test_crypto_encrypt_decrypt_roundtrip() -> None:
    plaintext = "wh_readonly_pwd-中文-!@#"
    token = encrypt_secret(plaintext)
    assert token != plaintext
    assert plaintext not in token
    assert decrypt_secret(token) == plaintext

    # 同一明文多次加密结果不同（Fernet 随机 IV + 时间戳），但均可正确解密
    token2 = encrypt_secret(plaintext)
    assert token2 != token
    assert decrypt_secret(token2) == plaintext

    with pytest.raises(CryptoError):
        decrypt_secret(token[:-4] + "AAAA")
    with pytest.raises(CryptoError):
        decrypt_secret("not-a-valid-token")
    with pytest.raises(CryptoError):
        decrypt_secret("")
    with pytest.raises(CryptoError):
        encrypt_secret(plaintext, key="invalid-key")
    with pytest.raises(CryptoError):
        decrypt_secret(token, key="invalid-key")


# ---------------------------------------------------------------------------
# 2. Phase 2B 元数据迁移与默认数据源密文落库
# ---------------------------------------------------------------------------


def test_meta_datasource_default_encrypted_and_decryptable() -> None:
    settings = get_settings()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT ds_id, ds_name, dialect, host, port, database_name, username, "
            "encrypted_password, extra_params_json, is_default, status "
            "FROM meta_datasource WHERE ds_id = 'ds_default_pg'"
        ).fetchone()
        assert row is not None, "缺少默认数据源 ds_default_pg"
        assert row["dialect"] == "postgres"
        assert row["host"] == settings.POSTGRES_HOST
        assert int(row["port"]) == int(settings.POSTGRES_PORT)
        assert row["database_name"] == settings.WH_DB_NAME == "chatbi_warehouse"
        assert row["username"] == settings.WH_RO_USER
        assert row["is_default"] is True
        assert row["status"] == "ACTIVE"
        assert isinstance(row["encrypted_password"], str)
        assert row["encrypted_password"], "默认数据源密码密文不能为空"
        assert row["encrypted_password"] != settings.WH_RO_PASSWORD
        assert settings.WH_RO_PASSWORD not in row["encrypted_password"]
        assert decrypt_secret(row["encrypted_password"]) == settings.WH_RO_PASSWORD
    finally:
        conn.close()


def test_phase2b_metadata_schema_extensions() -> None:
    conn = get_meta_conn()
    try:
        tables = {
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert "meta_datasource" in tables

        cols = _meta_columns(
            conn,
            (
                "meta_datasource",
                "meta_data_object",
                "meta_field_pool",
                "meta_rls_rule",
                "query_audit_log",
            ),
        )

        for column in (
            "ds_id",
            "ds_name",
            "dialect",
            "host",
            "port",
            "database_name",
            "username",
            "encrypted_password",
            "extra_params_json",
            "is_default",
            "status",
        ):
            assert ("meta_datasource", column) in cols, f"meta_datasource 缺少列 {column}"
        assert cols[("meta_datasource", "encrypted_password")]["data_type"] == "text"

        # meta_data_object 数据源绑定
        assert ("meta_data_object", "datasource_id") in cols
        assert cols[("meta_data_object", "datasource_id")]["udt_name"] == "varchar"
        assert "ds_default_pg" in (cols[("meta_data_object", "datasource_id")]["column_default"] or "")

        # meta_field_pool 脱敏配置
        assert ("meta_field_pool", "masking_rule") in cols
        assert ("meta_field_pool", "unmask_roles") in cols
        assert cols[("meta_field_pool", "masking_rule")]["udt_name"] == "varchar"
        assert "NONE" in (cols[("meta_field_pool", "masking_rule")]["column_default"] or "")
        assert cols[("meta_field_pool", "unmask_roles")]["udt_name"] == "_text"

        # meta_rls_rule 通用 RLS 扩展
        for column in ("rule_name", "description", "value_type", "allow_bypass_roles", "status"):
            assert ("meta_rls_rule", column) in cols, f"meta_rls_rule 缺少列 {column}"
        assert cols[("meta_rls_rule", "value_type")]["udt_name"] == "varchar"
        assert cols[("meta_rls_rule", "allow_bypass_roles")]["udt_name"] == "_text"
        assert "ADMIN" in (cols[("meta_rls_rule", "allow_bypass_roles")]["column_default"] or "")
        assert cols[("meta_rls_rule", "status")]["udt_name"] == "varchar"

        # query_audit_log 多轮会话与缓存字段
        for column in (
            "session_id",
            "turn_index",
            "intent_type",
            "datasource_id",
            "cache_hit",
        ):
            assert ("query_audit_log", column) in cols, f"query_audit_log 缺少列 {column}"
        assert cols[("query_audit_log", "turn_index")]["data_type"] == "integer"
        assert cols[("query_audit_log", "cache_hit")]["data_type"] == "boolean"
    finally:
        conn.close()


def test_phase2b_migration_backward_compatible_and_idempotent() -> None:
    settings = get_settings()
    conn = get_meta_conn()
    try:
        # 兼容存量数据：老数据对象/字段池/RLS 规则自动回填默认值
        objects = conn.execute(
            "SELECT obj_id, datasource_id FROM meta_data_object ORDER BY obj_id"
        ).fetchall()
        assert len(objects) >= 3
        assert all(row["datasource_id"] == "ds_default_pg" for row in objects)

        pools = conn.execute(
            "SELECT pool_id, masking_rule, unmask_roles FROM meta_field_pool"
        ).fetchall()
        assert pools
        assert all(row["masking_rule"] == "NONE" for row in pools)
        assert all(list(row["unmask_roles"]) == [] for row in pools)

        rules = conn.execute(
            "SELECT policy_key, rule_name, value_type, allow_bypass_roles, status "
            "FROM meta_rls_rule"
        ).fetchall()
        assert rules
        assert all(row["rule_name"] for row in rules)
        assert all(row["value_type"] == "STRING" for row in rules)
        assert all("ADMIN" in list(row["allow_bypass_roles"]) for row in rules)
        assert all(row["status"] == "ACTIVE" for row in rules)

        # 严禁预先写入 MySQL 风险域元数据，留待 Task 6 零代码接入
        ds_rows = conn.execute(
            "SELECT ds_id, dialect FROM meta_datasource ORDER BY ds_id"
        ).fetchall()
        assert [row["ds_id"] for row in ds_rows] == ["ds_default_pg"]
        assert ds_rows[0]["dialect"] == "postgres"
        risk_objects = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_data_object "
            "WHERE table_name IN ('dwd_issuer_info', 'dws_credit_exposure_daily')"
        ).fetchone()["cnt"]
        assert risk_objects == 0

        # 幂等重复执行迁移不报错，默认数据源密文仍可解密
        apply_phase2b_migration(conn)
        apply_phase2b_migration(conn)
        row = conn.execute(
            "SELECT encrypted_password FROM meta_datasource WHERE ds_id = 'ds_default_pg'"
        ).fetchone()
        assert decrypt_secret(row["encrypted_password"]) == settings.WH_RO_PASSWORD
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Redis 连通与读写
# ---------------------------------------------------------------------------


def test_redis_connectivity_and_read_write() -> None:
    settings = get_settings()
    client = redis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=3,
    )
    key = f"phase2b:infra:probe:{uuid.uuid4().hex}"
    counter_key = f"{key}:counter"
    try:
        assert client.ping() is True
        assert client.set(key, "ok", ex=30) is True
        assert client.get(key) == "ok"
        assert client.incr(counter_key) == 1
        assert client.incrby(counter_key, 4) == 5
        assert client.get(counter_key) == "5"
        assert client.ttl(key) > 0
    finally:
        client.delete(key, counter_key)
        client.close()


# ---------------------------------------------------------------------------
# 4. MySQL 信用风险模拟库与只读账号权限
# ---------------------------------------------------------------------------


def test_mysql_risk_schema_and_seed_data() -> None:
    conn = _mysql_connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE() AS db")
            assert cur.fetchone()[0] == "risk_db"

            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'risk_db'"
            )
            tables = {row[0] for row in cur.fetchall()}
            assert {"dwd_issuer_info", "dws_credit_exposure_daily"} <= tables

            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'risk_db' AND table_name = 'dwd_issuer_info'"
            )
            issuer_cols = {row[0] for row in cur.fetchall()}
            assert {
                "issuer_id",
                "issuer_name",
                "ext_rating",
                "dept_code",
                "contact_name",
                "contact_phone",
                "legal_id_card",
            } <= issuer_cols

            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'risk_db' AND table_name = 'dws_credit_exposure_daily'"
            )
            exposure_cols = {row[0] for row in cur.fetchall()}
            assert {
                "issuer_id",
                "trade_date",
                "credit_exposure",
                "var_95",
                "dept_code",
            } <= exposure_cols

            cur.execute("SELECT COUNT(*) FROM dwd_issuer_info")
            assert cur.fetchone()[0] >= 6

            cur.execute(
                "SELECT MIN(trade_date), MAX(trade_date), COUNT(*) "
                "FROM dws_credit_exposure_daily"
            )
            min_date, max_date, exposure_rows = cur.fetchone()
            assert str(min_date) == "2026-11-18"
            assert str(max_date) == "2026-12-18"
            assert exposure_rows >= 6 * 10

            cur.execute(
                "SELECT DISTINCT dept_code FROM dwd_issuer_info ORDER BY dept_code"
            )
            depts = {row[0] for row in cur.fetchall()}
            assert depts == {"DEPT_CREDIT", "DEPT_MARKET"}

            cur.execute(
                "SELECT contact_phone, legal_id_card FROM dwd_issuer_info "
                "WHERE issuer_id = 'ISS001'"
            )
            phone, id_card = cur.fetchone()
            assert len(phone) == 11 and phone.isdigit()
            assert len(id_card) == 18
    finally:
        conn.close()


def test_mysql_risk_ro_can_select_but_delete_denied() -> None:
    conn = _mysql_connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM dwd_issuer_info")
            before_count = cur.fetchone()[0]
            assert before_count >= 6

            cur.execute(
                "SELECT issuer_id, issuer_name, ext_rating, contact_phone "
                "FROM dwd_issuer_info ORDER BY issuer_id LIMIT 3"
            )
            rows = cur.fetchall()
            assert len(rows) == 3
            assert all(row[0] and row[1] for row in rows)

            cur.execute(
                "SELECT issuer_id, credit_exposure FROM dws_credit_exposure_daily "
                "WHERE trade_date = '2026-12-18' ORDER BY credit_exposure DESC LIMIT 3"
            )
            top3 = cur.fetchall()
            assert len(top3) == 3
            assert float(top3[0][1]) >= float(top3[1][1]) >= float(top3[2][1])

            # 只读账号仅拥有 SELECT 权限
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
            grants = " ".join(str(row[0]) for row in cur.fetchall())
            assert "SELECT ON `risk_db`.*" in grants
            for forbidden in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "ALL PRIVILEGES"):
                assert forbidden not in grants.upper()

        # DELETE 必须被权限系统拒绝（错误码 1142: command denied）
        with pytest.raises(pymysql.MySQLError) as excinfo:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM dwd_issuer_info WHERE issuer_id = 'ISS001'")
        assert excinfo.value.args and excinfo.value.args[0] == 1142
        conn.rollback()

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM dwd_issuer_info")
            assert cur.fetchone()[0] == before_count
    finally:
        conn.close()
