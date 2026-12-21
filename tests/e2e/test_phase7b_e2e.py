"""Phase 7B Task 5：值级锚定、双向字典翻译与单库实体下降编译全栈黑盒 E2E 验收。

覆盖 10 个场景（针对 http://localhost:8080）：
1. 交易方向黑话精准命中 + 物理值落译 + 中文回译；
2. 分数据源差异化物理值覆盖（MySQL '1' vs CK 'BUY'）与统一中文回译；
3~4. 同值多角色精准分流（托管行 / 发行主体）；
5. 无语境裸问触发 SSE event: role_clarification；
6. 同实体多快照星型 + 公共水位线下降编译与数值准确性；
7. 无关系实体逻辑拦截；
8. 严格单物理库拦截；
9. RLS 隔离与脱敏前置 + 字典回译零退化；
10. cokeai / cokesandbox 隔离边界复核。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]

MYSQL_DS_ID = "ds_mysql_risk"
MYSQL_DS_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_mysql_risk_bundle.json"
CK_DS_ID = "ds_ck_trade"
CK_DS_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"
MYSQL_OBJ_ID = "obj_p7b_e2e_mysql_side"
CK_OBJ_ID = "obj_p7b_e2e_ck_trade"
SEC_OBJ_ID = "obj_p7b_e2e_security"
PII_OBJ_ID = "obj_p7b_e2e_pii"
MASTER_SOURCE_ID = "mvs_p7b_e2e_org"
E2E_RAG_VERSION = "p7b_e2e"

CREATED_POOL_IDS = {
    "pool_trade_side",
    "pool_p7b_ck_trade_amount",
    "pool_custodian_bank",
    "pool_issuer_name",
    "pool_p7b_mysql_side",
    "pool_p7b_sec_name",
    "pool_p7b_pii_type",
    "pool_p7b_pii_contact_name",
    "pool_p7b_pii_contact_phone",
}

POOL_UPDATE_RESTORES: dict[str, dict[str, Any]] = {
    "pool_prod_name": {"entity_id": None},
    "pool_prod_code": {"entity_id": None},
    "pool_holding_share": {"entity_id": None},
    "pool_max_drawdown": {"entity_id": None},
    "pool_trade_date": {"entity_id": None},
    "pool_prod_type": {"dict_id": None},
}

_AUTH_TOKENS: dict[str, str] = {}


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post("/api/v1/auth/sso/mock-login", json={"user_id": user_id})
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


def _delete_quiet(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _put_quiet(client: httpx.Client, path: str, payload: dict[str, Any]) -> None:
    try:
        client.put(path, json=payload, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _clear_result_cache() -> None:
    try:
        subprocess.run(
            [
                "docker",
                "exec",
                "chatbi-redis",
                "sh",
                "-c",
                "redis-cli --scan --pattern 'chatbi:cache:result:*' | xargs -r redis-cli del",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except Exception:  # noqa: BLE001
        pass


def _sync_ai(client: httpx.Client) -> None:
    response = client.post(
        "/api/v1/meta/sync-ai", json={}, headers=_headers(client, "admin")
    )
    assert response.status_code == 200, response.text


def _cleanup_fixtures(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    # 1) 清理本模块创建/修改的实体关系（与外层 Phase7A E2E 同一组标签，保持幂等）
    try:
        relations = client.get("/api/v1/assets/entity-relations", headers=admin).json()
        for relation in relations or []:
            if relation.get("relation_label") in {"托管于", "发行于"}:
                _delete_quiet(
                    client,
                    f"/api/v1/assets/entity-relations/{relation['relation_id']}",
                )
    except Exception:  # noqa: BLE001
        pass

    # 2) 清理主数据值源
    _delete_quiet(client, f"/api/v1/assets/master-values/sources/{MASTER_SOURCE_ID}")

    # 3) 清理本模块新增的实体绑定
    for entity_id, object_id in (
        ("ent_security", SEC_OBJ_ID),
        ("ent_product", CK_OBJ_ID),
    ):
        try:
            resp = client.get(
                f"/api/v1/assets/entities/{entity_id}/bindings", headers=admin
            )
            if resp.status_code != 200:
                continue
            for binding in resp.json():
                if binding.get("object_id") == object_id:
                    _delete_quiet(
                        client,
                        f"/api/v1/assets/entities/{entity_id}/bindings/{binding['binding_id']}",
                    )
        except Exception:  # noqa: BLE001
            pass

    # 4) 先删测试字段池映射，再删字段池与测试对象
    try:
        mappings = client.get("/api/v1/meta/mappings", headers=admin).json()
        for mapping in mappings or []:
            if (
                mapping.get("pool_id") in CREATED_POOL_IDS
                or mapping.get("obj_id")
                in {MYSQL_OBJ_ID, CK_OBJ_ID, SEC_OBJ_ID, PII_OBJ_ID}
            ):
                _delete_quiet(
                    client, f"/api/v1/meta/mappings/{mapping['mapping_id']}"
                )
    except Exception:  # noqa: BLE001
        pass
    for pool_id in CREATED_POOL_IDS:
        _delete_quiet(client, f"/api/v1/meta/pools/{pool_id}")
    for obj_id in (MYSQL_OBJ_ID, CK_OBJ_ID, SEC_OBJ_ID, PII_OBJ_ID):
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}")

    # 5) 清理字典分源覆盖
    try:
        dict_resp = client.get(
            "/api/v1/assets/dictionaries/dict_trade_side", headers=admin
        )
        if dict_resp.status_code == 200:
            for item in dict_resp.json().get("items") or []:
                if item.get("logical_code") != "BUY":
                    continue
                for override in item.get("overrides") or []:
                    if override.get("datasource_id") == MYSQL_DS_ID:
                        _delete_quiet(
                            client,
                            "/api/v1/assets/dictionaries/dict_trade_side/items/"
                            f"{item['item_id']}/overrides/{override['override_id']}",
                        )
    except Exception:  # noqa: BLE001
        pass

    # 6) 恢复 Phase4 原始字段池归属/字典绑定
    for pool_id, payload in POOL_UPDATE_RESTORES.items():
        _put_quiet(client, f"/api/v1/meta/pools/{pool_id}", payload)

    # 7) 恢复语义索引版本（若本模块构建过 E2E 轻量索引）并清理临时数据源
    built_rag = _STATE.get("built_rag_version")
    if built_rag:
        prev_active = _STATE.get("prev_rag_version")
        try:
            versions = client.get("/api/v1/rag/versions", headers=admin).json()
            target_restore = prev_active or next(
                (
                    item["version_id"]
                    for item in versions
                    if item.get("version_id") != built_rag
                    and item.get("status") == "READY"
                ),
                None,
            )
            if target_restore:
                client.post(
                    f"/api/v1/rag/versions/{target_restore}/activate", headers=admin
                )
            if target_restore and target_restore != built_rag:
                _delete_quiet(client, f"/api/v1/rag/versions/{built_rag}")
            if target_restore:
                _STATE["built_rag_version"] = None
        except Exception:  # noqa: BLE001
            pass
    for key, ds_id in (
        ("created_mysql_ds", MYSQL_DS_ID),
        ("created_ck_ds", CK_DS_ID),
    ):
        if _STATE.get(key):
            _delete_quiet(client, f"/api/v1/meta/datasources/{ds_id}")
            _STATE[key] = False

    # 8) 同步 cokeai 快照并清空结果缓存，保证后续 Phase4/Phase7A 回归不受影响
    try:
        _sync_ai(client)
    except Exception:  # noqa: BLE001
        pass
    _clear_result_cache()


_STATE: dict[str, Any] = {}


def _ensure_datasource(
    client: httpx.Client,
    ds_id: str,
    bundle_path: Path,
    state_key: str,
) -> None:
    admin = _headers(client, "admin")
    existing = {
        item["ds_id"]
        for item in client.get("/api/v1/meta/datasources", headers=admin).json()
    }
    if ds_id in existing:
        return
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    payload = dict(bundle["datasource"])
    payload.setdefault("password", payload.get("password", ""))
    response = client.post("/api/v1/meta/datasources", json=payload, headers=admin)
    assert response.status_code == 200, response.text
    _STATE[state_key] = True


def _create_pool(client: httpx.Client, payload: dict[str, Any]) -> None:
    response = client.post(
        "/api/v1/meta/pools", json=payload, headers=_headers(client, "admin")
    )
    assert response.status_code == 200, response.text


def _create_mapping(
    client: httpx.Client,
    pool_id: str,
    obj_id: str,
    field_name: str,
    is_primary: bool = True,
) -> None:
    response = client.post(
        "/api/v1/meta/mappings",
        json={
            "pool_id": pool_id,
            "obj_id": obj_id,
            "field_name": field_name,
            "is_primary": is_primary,
        },
        headers=_headers(client, "admin"),
    )
    assert response.status_code == 200, response.text


def _update_pool(client: httpx.Client, pool_id: str, payload: dict[str, Any]) -> None:
    response = client.put(
        f"/api/v1/meta/pools/{pool_id}", json=payload, headers=_headers(client, "admin")
    )
    assert response.status_code == 200, response.text


def _seed_base_fixtures(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    _ensure_datasource(client, MYSQL_DS_ID, MYSQL_DS_BUNDLE_PATH, "created_mysql_ds")
    _ensure_datasource(client, CK_DS_ID, CK_DS_BUNDLE_PATH, "created_ck_ds")

    # 记录当前语义索引版本，随后构建仅包含本 E2E 轻量元数据字段池的临时版本
    try:
        versions = client.get("/api/v1/rag/versions", headers=admin).json()
        active = next((item for item in versions if item.get("is_active")), None)
        _STATE["prev_rag_version"] = active.get("version_id") if active else None
        _delete_quiet(client, f"/api/v1/rag/versions/{E2E_RAG_VERSION}")
    except Exception:  # noqa: BLE001
        _STATE["prev_rag_version"] = None

    # MySQL 交易方向测试对象（物理值为字面量 '1'，与 ds_mysql_risk 字典覆盖值一致）
    mysql_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": MYSQL_OBJ_ID,
            "obj_name": "Phase7B MySQL 交易方向测试对象",
            "obj_desc": "MySQL 侧交易方向物理值为 '1' 的测试对象",
            "table_name": "dwd_issuer_info",
            "sql_template": "SELECT issuer_id, '1' AS side FROM dwd_issuer_info",
            "grain": "ISSUER",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": MYSQL_DS_ID,
        },
        headers=admin,
    )
    assert mysql_obj.status_code == 200, mysql_obj.text

    # CK 逐笔成交测试对象（真实轻量 CK 表，side 为 BUY/SELL）
    ck_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": CK_OBJ_ID,
            "obj_name": "Phase7B CK 逐笔成交对象",
            "obj_desc": "ClickHouse 逐笔成交明细（含 side / trade_amount / prod_code）",
            "table_name": "dwd_trade_execution",
            "sql_template": (
                "SELECT exec_id, prod_code, trade_date, side, trade_amount, fee_amount, "
                "desk_id, trader_name, trader_phone FROM dwd_trade_execution"
            ),
            "grain": "EXEC",
            "layer_weight": 10,
            "latest_biz_date": "2026-12-18",
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": CK_DS_ID,
        },
        headers=admin,
    )
    assert ck_obj.status_code == 200, ck_obj.text

    # 证券实体测试对象（复用轻量 PG 产品表提供业务键 sec_code 与名称列）
    sec_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": SEC_OBJ_ID,
            "obj_name": "Phase7B 证券标的测试对象",
            "obj_desc": "用于无关系实体逻辑拦截测试的证券标的物理对象",
            "table_name": "dwd_prod_info",
            "sql_template": "SELECT prod_name FROM dwd_prod_info",
            "grain": "SECURITY",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
        headers=admin,
    )
    assert sec_obj.status_code == 200, sec_obj.text

    # 安全场景测试对象：单表同时承载 RLS 权限列、PII 脱敏列与字典枚举列
    pii_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": PII_OBJ_ID,
            "obj_name": "Phase7B 安全与字典联合测试对象",
            "obj_desc": "RLS 权限隔离 + PII 脱敏前置 + 枚举字典回译联合测试",
            "table_name": "dwd_prod_info",
            "sql_template": (
                "SELECT prod_code, prod_type, manager_id, "
                "'张三' AS contact_name, '13800138000' AS contact_phone "
                "FROM dwd_prod_info"
            ),
            "grain": "PRODUCT",
            "layer_weight": 10,
            "latest_biz_date": None,
            "rls_policy_key": "rls_fund_manager",
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
        headers=admin,
    )
    assert pii_obj.status_code == 200, pii_obj.text

    # ---- 新增 Phase7B 字段池 ----
    _create_pool(
        client,
        {
            "pool_id": "pool_trade_side",
            "pool_name": "交易方向",
            "pool_desc": "成交方向标准字典绑定字段：买入/卖出",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["交易方向", "方向", "买卖方向", "做多方向", "做空方向"],
            "enum_values": {"买入": "BUY", "卖出": "SELL"},
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "dict_id": "dict_trade_side",
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_p7b_ck_trade_amount",
            "pool_name": "成交金额",
            "pool_desc": "ClickHouse 逐笔成交金额合计（元）",
            "data_type": "NUMBER",
            "unit": "元",
            "lock_level": "HARD",
            "is_time_axis": False,
            "synonyms": ["成交额", "成交金额合计", "总成交金额"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "entity_id": "ent_product",
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_p7b_mysql_side",
            "pool_name": "信用方向",
            "pool_desc": "MySQL 侧交易方向测试字段（物理值 '1'）",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["信用方向"],
            "enum_values": {"买入": "1", "卖出": "0"},
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "dict_id": None,
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_custodian_bank",
            "pool_name": "托管行",
            "pool_desc": "产品托管银行名称",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["托管人", "托管银行"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_issuer_name",
            "pool_name": "发行主体",
            "pool_desc": "证券发行主体名称",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["发行人", "发行机构"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_p7b_sec_name",
            "pool_name": "证券简称",
            "pool_desc": "Phase7B 证券标的测试名称字段",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["证券简称", "证券名称"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "entity_id": "ent_security",
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )

    _create_pool(
        client,
        {
            "pool_id": "pool_p7b_pii_type",
            "pool_name": "产品类型",
            "pool_desc": "安全联合测试产品类型（绑定标准字典 dict_prod_type）",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["产品类型"],
            "enum_values": {"权益类": "01", "固收类": "02", "混合类": "03"},
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "dict_id": "dict_prod_type",
            "masking_rule": "NONE",
            "unmask_roles": [],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_p7b_pii_contact_name",
            "pool_name": "联系人姓名",
            "pool_desc": "敏感联系人姓名（脱敏前置测试）",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["联系人姓名"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "masking_rule": "NAME",
            "unmask_roles": ["ADMIN", "COMPLIANCE_OFFICER"],
        },
    )
    _create_pool(
        client,
        {
            "pool_id": "pool_p7b_pii_contact_phone",
            "pool_name": "联系人手机号",
            "pool_desc": "敏感手机号（脱敏前置测试）",
            "data_type": "STRING",
            "unit": None,
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["联系人手机号"],
            "enum_values": None,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "masking_rule": "PHONE",
            "unmask_roles": ["ADMIN", "COMPLIANCE_OFFICER"],
        },
    )

    # ---- 字段池映射 ----
    _create_mapping(client, "pool_trade_side", CK_OBJ_ID, "side")
    _create_mapping(
        client, "pool_p7b_ck_trade_amount", CK_OBJ_ID, "trade_amount"
    )
    _create_mapping(
        client, "pool_trade_date", CK_OBJ_ID, "trade_date", is_primary=False
    )
    _create_mapping(client, "pool_p7b_mysql_side", MYSQL_OBJ_ID, "side")
    _create_mapping(client, "pool_custodian_bank", "obj_prod_master", "manager_name")
    _create_mapping(client, "pool_issuer_name", "obj_prod_master", "prod_name")
    _create_mapping(client, "pool_p7b_sec_name", SEC_OBJ_ID, "prod_name")
    _create_mapping(
        client, "pool_prod_code", PII_OBJ_ID, "prod_code", is_primary=False
    )
    _create_mapping(client, "pool_p7b_pii_type", PII_OBJ_ID, "prod_type")
    _create_mapping(client, "pool_p7b_pii_contact_name", PII_OBJ_ID, "contact_name")
    _create_mapping(client, "pool_p7b_pii_contact_phone", PII_OBJ_ID, "contact_phone")

    # ---- 实体关系（角色触发词） ----
    for relation in (
        {
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "N:1",
            "join_type": "LEFT",
            "relation_label": "托管于",
            "trigger_keywords": ["托管", "托管行"],
            "join_keys": [{"source_key": "custodian_code", "target_key": "org_code"}],
            "join_keys_json": [{"source_key": "custodian_code", "target_key": "org_code"}],
            "time_align_mode": "NONE",
        },
        {
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "N:1",
            "join_type": "LEFT",
            "relation_label": "发行于",
            "trigger_keywords": ["发行", "发行人"],
            "join_keys": [{"source_key": "issuer_code", "target_key": "org_code"}],
            "join_keys_json": [{"source_key": "issuer_code", "target_key": "org_code"}],
            "time_align_mode": "NONE",
        },
    ):
        resp = client.post(
            "/api/v1/assets/entity-relations", json=relation, headers=admin
        )
        assert resp.status_code == 200, resp.text

    # ---- 主数据多角色值源 ----
    source_resp = client.post(
        "/api/v1/assets/master-values/sources",
        json={
            "source_id": MASTER_SOURCE_ID,
            "entity_id": "ent_org",
            "object_id": "obj_prod_master",
            "value_col": "manager_name",
            "role_pool_ids": ["pool_custodian_bank", "pool_issuer_name"],
        },
        headers=admin,
    )
    assert source_resp.status_code == 200, source_resp.text

    # ---- 为实体下降编译场景新增绑定 ----
    sec_binding = client.post(
        "/api/v1/assets/entities/ent_security/bindings",
        json={
            "object_id": SEC_OBJ_ID,
            "binding_role": "ANCHOR",
            "business_key_col": "prod_name",
        },
        headers=admin,
    )
    assert sec_binding.status_code == 200, sec_binding.text

    ck_binding = client.post(
        "/api/v1/assets/entities/ent_product/bindings",
        json={
            "object_id": CK_OBJ_ID,
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
            "grain_cols": ["trade_date", "exec_id"],
        },
        headers=admin,
    )
    assert ck_binding.status_code == 200, ck_binding.text

    # ---- 为轻量基线核心字段池临时开启实体归属 ----
    for pool_id, payload in (
        ("pool_prod_name", {"entity_id": "ent_product"}),
        ("pool_prod_code", {"entity_id": "ent_product"}),
        ("pool_holding_share", {"entity_id": "ent_product"}),
        ("pool_max_drawdown", {"entity_id": "ent_product"}),
        ("pool_trade_date", {"entity_id": "ent_product"}),
    ):
        _update_pool(client, pool_id, payload)

    # ---- 字典分源物理值覆盖：MySQL BUY -> '1' ----
    dict_resp = client.get(
        "/api/v1/assets/dictionaries/dict_trade_side", headers=admin
    )
    assert dict_resp.status_code == 200, dict_resp.text
    buy_item = next(
        item
        for item in dict_resp.json().get("items") or []
        if item.get("logical_code") == "BUY"
    )
    override_resp = client.post(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy_item['item_id']}/overrides",
        json={"datasource_id": MYSQL_DS_ID, "physical_value": "1"},
        headers=admin,
    )
    assert override_resp.status_code == 200, override_resp.text

    _sync_ai(client)

    # 构建仅覆盖当前轻量元数据字段池的临时语义索引版本并激活，避免其他数据集残留索引干扰
    build_resp = client.post(
        "/api/v1/rag/versions/build",
        json={
            "version_id": E2E_RAG_VERSION,
            "embedding_model": "/models/bge-small-finance-v2",
            "embedding_dim": 512,
            "notes": "Phase7B E2E lightweight pools",
        },
        headers=admin,
    )
    assert build_resp.status_code == 200, build_resp.text
    activate_resp = client.post(
        f"/api/v1/rag/versions/{E2E_RAG_VERSION}/activate", headers=admin
    )
    assert activate_resp.status_code == 200, activate_resp.text
    _STATE["built_rag_version"] = E2E_RAG_VERSION
    _sync_ai(client)
    _clear_result_cache()


@pytest.fixture(scope="module")
def client() -> Any:
    timeout = httpx.Timeout(180.0, connect=10.0)
    _STATE.clear()
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        admin = _headers(http_client, "admin")
        http_client.headers.update(admin)
        _cleanup_fixtures(http_client)
        _seed_base_fixtures(http_client)
        try:
            yield http_client
        finally:
            _cleanup_fixtures(http_client)


# ---------------------------------------------------------------------------
# SSE 解析与请求辅助
# ---------------------------------------------------------------------------


def _parse_sse(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not event_name:
            continue
        raw_data = "\n".join(data_lines)
        payload: Any = None
        if raw_data == "[DONE]":
            payload = "[DONE]"
        elif raw_data:
            try:
                payload = json.loads(raw_data)
            except json.JSONDecodeError:
                payload = raw_data
        events.append((event_name, payload))
    return events


def _ask_stream(
    client: httpx.Client, question: str, user_id: str = "admin"
) -> list[tuple[str, Any]]:
    response = client.post(
        "/api/v1/query/ask/stream",
        json={"question": question},
        headers=_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return _parse_sse(response.text)


def _rerun_dsl(
    client: httpx.Client, dsl: dict[str, Any], user_id: str = "admin"
) -> list[tuple[str, Any]]:
    response = client.post(
        "/api/v1/query/rerun-dsl",
        json={"dsl": dsl, "reason": "CAPSULE_EDIT"},
        headers=_headers(client, user_id),
    )
    assert response.status_code == 200, response.text
    return _parse_sse(response.text)


def _result_of(events: list[tuple[str, Any]]) -> dict[str, Any]:
    result = next(
        (data for name, data in events if name == "result" and isinstance(data, dict)),
        None,
    )
    assert result is not None, f"缺少 result 事件：{[name for name, _ in events]}"
    return result


def _error_of(events: list[tuple[str, Any]]) -> dict[str, Any]:
    error = next(
        (data for name, data in events if name == "error" and isinstance(data, dict)),
        None,
    )
    assert error is not None, f"缺少 error 事件：{[name for name, _ in events]}"
    return error


def _find_column(row: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in row:
            return name
    return None


# ---------------------------------------------------------------------------
# 场景 1：交易方向黑话精准命中 + 物理值落译 + 中文回译
# ---------------------------------------------------------------------------


def test_01_trade_side_slang_grounding_and_reverse_translation(
    client: httpx.Client,
) -> None:
    events = _ask_stream(client, "查一下做多方向的成交金额")
    names = [name for name, _ in events]
    assert "error" not in names, events
    assert "role_clarification" not in names
    result = _result_of(events)
    card = result["caliber_card"]
    value_grounding = card.get("value_grounding") or {}
    dict_matches = value_grounding.get("dict_matches") or []
    assert any(
        item.get("dict_id") == "dict_trade_side"
        and item.get("logical_code") == "BUY"
        and item.get("display_label") == "买入"
        and item.get("matched_text") == "做多"
        for item in dict_matches
    ), dict_matches
    assert "'BUY'" in result["debug_sql"]
    assert result["rows"], "做多方向应返回成交记录"
    columns = result["columns"]
    direction_col = _find_column(result["rows"][0], ("交易方向", "买卖方向"))
    assert direction_col is not None and direction_col in columns
    assert {row.get(direction_col) for row in result["rows"]} == {"买入"}


# ---------------------------------------------------------------------------
# 场景 2：分数据源差异化物理值覆盖（MySQL '1' vs CK 'BUY'）
# ---------------------------------------------------------------------------


def test_02_datasource_specific_physical_override_and_translation(
    client: httpx.Client,
) -> None:
    _update_pool(client, "pool_p7b_mysql_side", {"dict_id": "dict_trade_side"})
    try:
        mysql_dsl = {
            "status": "READY",
            "select": [
                {"pool_id": "pool_p7b_mysql_side", "agg": "NONE", "alias": "交易方向"}
            ],
            "filters": {
                "logic": "AND",
                "conditions": [
                    {
                        "pool_id": "pool_p7b_mysql_side",
                        "agg": "NONE",
                        "op": "EQ",
                        "value": ["BUY"],
                    }
                ],
            },
            "limit": 10,
        }
        mysql_events = _rerun_dsl(client, mysql_dsl)
        mysql_result = _result_of(mysql_events)
        assert "'1'" in mysql_result["debug_sql"]
        assert "'BUY'" not in mysql_result["debug_sql"]
        assert mysql_result["rows"], "MySQL 交易方向测试对象应返回数据行"
        assert {row.get("交易方向") for row in mysql_result["rows"]} == {"买入"}
    finally:
        _update_pool(client, "pool_p7b_mysql_side", {"dict_id": None})

    ck_dsl = {
        "status": "READY",
        "select": [{"pool_id": "pool_trade_side", "agg": "NONE", "alias": "交易方向"}],
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_trade_side",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": ["BUY"],
                }
            ],
        },
        "limit": 10,
    }
    ck_events = _rerun_dsl(client, ck_dsl)
    ck_result = _result_of(ck_events)
    assert "'BUY'" in ck_result["debug_sql"]
    assert "'1'" not in ck_result["debug_sql"]
    assert ck_result["rows"], "ClickHouse 逐笔成交应返回数据行"
    assert {row.get("交易方向") for row in ck_result["rows"]} == {"买入"}


# ---------------------------------------------------------------------------
# 场景 3～4：同值多角色精准分流
# ---------------------------------------------------------------------------


def test_03_role_disambiguation_custodian_bank(client: httpx.Client) -> None:
    events = _ask_stream(client, "查托管在招行的产品")
    names = [name for name, _ in events]
    assert "role_clarification" not in names
    assert "error" not in names, events
    result = _result_of(events)
    card = result["caliber_card"]
    master_matches = (card.get("value_grounding") or {}).get("master_matches") or []
    assert master_matches, card.get("value_grounding")
    match = master_matches[0]
    assert match.get("matched_text") == "招行"
    assert match.get("entity_id") == "ent_org"
    assert match.get("canonical_value") == "招商银行股份有限公司"
    assert match.get("resolved_pool_id") == "pool_custodian_bank"
    assert match.get("trigger_keyword") == "托管"
    applied_pool_ids = [
        item.get("pool_id") for item in (card.get("applied_filters") or [])
    ]
    assert "pool_custodian_bank" in applied_pool_ids


def test_04_role_disambiguation_issuer(client: httpx.Client) -> None:
    events = _ask_stream(client, "查招行发行的证券")
    names = [name for name, _ in events]
    assert "role_clarification" not in names
    assert "error" not in names, events
    result = _result_of(events)
    card = result["caliber_card"]
    master_matches = (card.get("value_grounding") or {}).get("master_matches") or []
    assert master_matches, card.get("value_grounding")
    match = master_matches[0]
    assert match.get("matched_text") == "招行"
    assert match.get("canonical_value") == "招商银行股份有限公司"
    assert match.get("resolved_pool_id") == "pool_issuer_name"
    assert match.get("trigger_keyword") == "发行"
    applied_pool_ids = [
        item.get("pool_id") for item in (card.get("applied_filters") or [])
    ]
    assert "pool_issuer_name" in applied_pool_ids


# ---------------------------------------------------------------------------
# 场景 5：无语境裸问触发角色消歧 SSE 事件
# ---------------------------------------------------------------------------


def test_05_bare_master_question_triggers_role_clarification_sse(
    client: httpx.Client,
) -> None:
    events = _ask_stream(client, "查一下招行相关数据")
    names = [name for name, _ in events]
    assert "role_clarification" in names
    assert "done" in names
    assert "result" not in names
    assert "error" not in names
    payload = next(data for name, data in events if name == "role_clarification")
    assert payload["status"] == "NEED_ROLE_CLARIFICATION"
    assert payload["entity_value"] == "招商银行股份有限公司"
    assert "招商银行股份有限公司" in payload["message"]
    role_options = payload["role_options"]
    assert {option["pool_id"] for option in role_options} == {
        "pool_custodian_bank",
        "pool_issuer_name",
    }
    assert all(option.get("label") for option in role_options)


# ---------------------------------------------------------------------------
# 场景 6：1:N 同实体多快照星型对齐 + 公共水位线（无 N:M 膨胀）
# ---------------------------------------------------------------------------


def test_06_same_entity_star_and_watermark_lowering(client: httpx.Client) -> None:
    events = _ask_stream(
        client, "查2026-12-17产品代码Y001的产品名称、持仓份额和最大回撤"
    )
    names = [name for name, _ in events]
    assert "error" not in names, events
    result = _result_of(events)
    assert result["row_count"] == 1
    row = result["rows"][0]
    assert row.get("产品名称") == "Y产品(稳健权益)"
    assert float(row.get("持仓份额")) == pytest.approx(122_000_000.0, abs=1e-4)
    assert float(row.get("最大回撤")) == pytest.approx(-3.1, abs=1e-4)

    card = result["caliber_card"]
    joins = card.get("join_explanations") or []
    assert len(joins) == 2, joins
    assert all(step.get("cardinality") != "N:M" for step in joins)
    watermark = next(
        (step for step in joins if step.get("cardinality") == "1:1"), None
    )
    assert watermark is not None, joins
    assert watermark.get("time_align_mode") == "COMMON_WATERMARK"
    assert "同实体" in str(watermark.get("relation_label") or "")
    assert card.get("entity_paths") == []
    assert "fanout_protected" in card


# ---------------------------------------------------------------------------
# 场景 7：无关系实体逻辑拦截
# ---------------------------------------------------------------------------


def test_07_unrelated_entities_blocked_with_friendly_message(
    client: httpx.Client,
) -> None:
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_p7b_sec_name", "agg": "NONE", "alias": "证券简称"},
        ],
        "limit": 20,
    }
    events = _rerun_dsl(client, dsl)
    names = [name for name, _ in events]
    assert "result" not in names
    error = _error_of(events)
    message = str(error.get("message") or "")
    assert "未配置业务关联" in message
    assert "无法合并查询" in message
    assert "资管产品" in message and "证券标的" in message


# ---------------------------------------------------------------------------
# 场景 8：严格单物理库拦截（PG + CK 不可跨库合并）
# ---------------------------------------------------------------------------


def test_08_cross_datasource_blocked_without_cross_db_sql(
    client: httpx.Client,
) -> None:
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_name", "agg": "NONE", "alias": "产品名称"},
            {"pool_id": "pool_p7b_ck_trade_amount", "agg": "SUM", "alias": "成交金额"},
        ],
        "limit": 20,
    }
    events = _rerun_dsl(client, dsl)
    names = [name for name, _ in events]
    assert "result" not in names
    error = _error_of(events)
    message = str(error.get("message") or "")
    assert "多个物理数据源" in message or "跨物理数据源" in message
    assert "同库查询" in message or "同一物理数据源" in message
    # 绝不拼装跨库 SQL：错误响应中不得返回 result/debug_sql
    result_events = [data for name, data in events if name == "result"]
    assert result_events == []


# ---------------------------------------------------------------------------
# 场景 9：RLS 隔离 + PII 脱敏前置 + 字典中文回译零退化
# ---------------------------------------------------------------------------


def test_09_rls_masking_before_reverse_translation_zero_regression(
    client: httpx.Client,
) -> None:
    dsl = {
        "status": "READY",
        "select": [
            {"pool_id": "pool_prod_code", "agg": "NONE", "alias": "产品代码"},
            {"pool_id": "pool_p7b_pii_type", "agg": "NONE", "alias": "产品类型"},
            {"pool_id": "pool_p7b_pii_contact_name", "agg": "NONE", "alias": "联系人姓名"},
            {"pool_id": "pool_p7b_pii_contact_phone", "agg": "NONE", "alias": "联系人手机号"},
        ],
        "order_by": [{"pool_id": "pool_prod_code", "agg": "NONE", "direction": "ASC"}],
        "limit": 200,
    }
    admin_result = _result_of(_rerun_dsl(client, dsl, "admin"))
    mgr_a_result = _result_of(_rerun_dsl(client, dsl, "mgr_a"))
    mgr_b_result = _result_of(_rerun_dsl(client, dsl, "mgr_b"))

    assert admin_result["row_count"] == 6
    assert mgr_a_result["row_count"] == 4
    assert mgr_b_result["row_count"] == 2

    admin_codes = {str(row["产品代码"]) for row in admin_result["rows"]}
    mgr_a_codes = {str(row["产品代码"]) for row in mgr_a_result["rows"]}
    mgr_b_codes = {str(row["产品代码"]) for row in mgr_b_result["rows"]}
    assert mgr_a_codes < admin_codes
    assert mgr_b_codes < admin_codes
    assert mgr_a_codes.isdisjoint(mgr_b_codes)

    # 字典反向中文回译：产品类型不再出现物理码 01/02/03/04
    for result in (admin_result, mgr_a_result):
        type_values = {str(row["产品类型"]) for row in result["rows"]}
        assert type_values
        assert type_values <= {"权益", "固收", "混合", "货币"}, type_values
        assert type_values.isdisjoint({"01", "02", "03", "04"})

    # 脱敏前置：mgr_a 姓名/手机号均为掩码；admin 按 unmask_roles 明文可见
    assert "联系人手机号" in (mgr_a_result.get("masked_columns") or [])
    assert "联系人姓名" in (mgr_a_result.get("masked_columns") or [])
    assert "联系人手机号" not in (admin_result.get("masked_columns") or [])
    assert all(str(row["联系人手机号"]) == "138****8000" for row in mgr_a_result["rows"])
    assert all(str(row["联系人姓名"]) == "张*" for row in mgr_a_result["rows"])
    assert all(str(row["联系人手机号"]) == "13800138000" for row in admin_result["rows"])
    assert all(str(row["联系人姓名"]) == "张三" for row in admin_result["rows"])
    # 字典回译只改枚举列，不会破坏已脱敏的 PII 列
    assert all("*" in str(row["联系人手机号"]) for row in mgr_a_result["rows"])


# ---------------------------------------------------------------------------
# 场景 10：cokeai / cokesandbox 零业务库/Redis 直连隔离边界复核
# ---------------------------------------------------------------------------


def _docker_exec(
    container: str, script: str, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def test_10_cokeai_and_cokesandbox_isolation_boundary() -> None:
    cokeai_net = subprocess.run(
        ["docker", "inspect", "cokeai", "--format", "{{json .NetworkSettings.Networks}}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cokeai_net.returncode == 0, cokeai_net.stderr
    networks = json.loads(cokeai_net.stdout.strip())
    assert len(networks) == 1, networks
    assert next(iter(networks)).endswith("internal_ai_net")

    prohibited_script = """
import json, os, socket
keys = [
    key for key in os.environ
    if key.startswith(('POSTGRES_', 'META_DB_', 'WH_', 'REDIS_URL', 'MYSQL_', 'CLICKHOUSE_'))
]
result = {'env_keys': keys}
for host, port in [('postgres', 5432), ('redis', 6379), ('mysql-risk', 3306), ('clickhouse-trade', 8123)]:
    try:
        conn = socket.create_connection((host, port), timeout=1)
        conn.close()
        result[host] = 'connected'
    except Exception:
        result[host] = 'blocked'
print(json.dumps(result))
"""
    for container in ("cokeai", "cokesandbox"):
        proc = _docker_exec(container, prohibited_script)
        assert proc.returncode == 0, proc.stderr
        outcome = json.loads(proc.stdout.strip().splitlines()[-1])
        assert outcome.get("env_keys") == [], (container, outcome)
        for host in ("postgres", "redis", "mysql-risk", "clickhouse-trade"):
            assert outcome.get(host) == "blocked", (container, outcome)

    sandbox_net = subprocess.run(
        [
            "docker",
            "inspect",
            "cokesandbox",
            "--format",
            "{{json .NetworkSettings.Networks}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert sandbox_net.returncode == 0, sandbox_net.stderr
    sandbox_networks = json.loads(sandbox_net.stdout.strip())
    assert len(sandbox_networks) == 1
    net_name = next(iter(sandbox_networks))
    internal = subprocess.run(
        ["docker", "network", "inspect", net_name, "--format", "{{.Internal}}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert internal.returncode == 0, internal.stderr
    assert internal.stdout.strip().lower() == "true"
