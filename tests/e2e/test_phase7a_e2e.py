"""Phase 7A Task 5：双层资产本体建模底座与五大分组全栈黑盒 E2E 验收。

场景：
1. RBAC 守卫：mgr_a 访问 /api/v1/assets/* 与 /api/v1/mapping/overview 均返回 403；
2~3. 1:N 挂载防呆：同实体同库双 ANCHOR 400、缺业务键/类型不兼容 400、同实体 PG/CK 分库各自 ANCHOR 成功；
4. 同一对实体间创建 托管于 / 发行于 两条带触发词的关系并验证读写；
5~6. 字典分源物理值覆盖与正反向预览、批量导入机构别名、主数据 ES 同步与内部快照；
7. 物理映射反查总览与 cokeai / cokesandbox 零数据库直连隔离回归。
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
CK_BUNDLE_PATH = REPO_ROOT / "configs" / "datasource_ck_trade_bundle.json"
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "chatbi-internal-token")

CK_DS_ID = "ds_ck_trade"
CK_OBJ_ID = "obj_ck_phase7a_e2e_exec"
PG_NO_KEY_OBJ_ID = "obj_pg_phase7a_e2e_no_key"
PG_BAD_TYPE_OBJ_ID = "obj_pg_phase7a_e2e_bad_type"
MASTER_SOURCE_ID = "mvs_phase7a_e2e_org"
E2E_ALIAS_TEXTS = ("E2E中信", "E2E国泰君安")

_AUTH_TOKENS: dict[str, str] = {}


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post("/api/v1/auth/sso/mock-login", json={"user_id": user_id})
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


@pytest.fixture(scope="module")
def client() -> Any:
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        admin = _headers(http_client, "admin")
        http_client.headers.update(admin)
        _cleanup_fixtures(http_client)
        _seed_base_fixtures(http_client)
        try:
            yield http_client
        finally:
            _cleanup_fixtures(http_client)


def _delete_quiet(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _cleanup_fixtures(client: httpx.Client) -> None:
    """清理本模块创建的业务本体夹具，保证 E2E 可重复执行。"""
    admin = _headers(client, "admin")
    # 1) 清理实体挂载绑定与临时对象
    for entity_id in ("ent_product", "ent_org", "ent_trade_exec"):
        resp = client.get(f"/api/v1/assets/entities/{entity_id}/bindings", headers=admin)
        if resp.status_code != 200:
            continue
        for binding in resp.json():
            if binding.get("object_id") in (
                CK_OBJ_ID,
                PG_NO_KEY_OBJ_ID,
                PG_BAD_TYPE_OBJ_ID,
            ):
                _delete_quiet(
                    client,
                    f"/api/v1/assets/entities/{entity_id}/bindings/{binding['binding_id']}",
                )
    for obj_id in (CK_OBJ_ID, PG_NO_KEY_OBJ_ID, PG_BAD_TYPE_OBJ_ID):
        _delete_quiet(client, f"/api/v1/meta/objects/{obj_id}")

    # 2) 清理实体关系
    rel_resp = client.get("/api/v1/assets/entity-relations", headers=admin)
    if rel_resp.status_code == 200:
        for relation in rel_resp.json():
            if relation.get("relation_label") in {"托管于", "发行于"}:
                _delete_quiet(
                    client,
                    f"/api/v1/assets/entity-relations/{relation['relation_id']}",
                )

    # 3) 清理字典物理值覆盖
    dict_resp = client.get("/api/v1/assets/dictionaries/dict_trade_side", headers=admin)
    if dict_resp.status_code == 200:
        for item in dict_resp.json().get("items") or []:
            if item.get("logical_code") != "BUY":
                continue
            for override in item.get("overrides") or []:
                if override.get("datasource_id") == "ds_mysql_risk":
                    _delete_quiet(
                        client,
                        f"/api/v1/assets/dictionaries/dict_trade_side/items/"
                        f"{item['item_id']}/overrides/{override['override_id']}",
                    )

    # 4) 清理主数据值源与测试别名
    _delete_quiet(client, f"/api/v1/assets/master-values/sources/{MASTER_SOURCE_ID}")
    alias_resp = client.get("/api/v1/assets/master-values/aliases", headers=admin)
    if alias_resp.status_code == 200:
        for alias in alias_resp.json():
            if alias.get("alias_text") in E2E_ALIAS_TEXTS:
                _delete_quiet(
                    client,
                    f"/api/v1/assets/master-values/aliases/{alias['alias_id']}",
                )


def _ensure_ck_datasource(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    existing = {
        item["ds_id"]
        for item in client.get("/api/v1/meta/datasources", headers=admin).json()
    }
    if CK_DS_ID in existing:
        return
    bundle = json.loads(CK_BUNDLE_PATH.read_text(encoding="utf-8"))
    response = client.post(
        "/api/v1/meta/datasources",
        json=bundle["datasource"],
        headers=admin,
    )
    assert response.status_code == 200, response.text


def _seed_base_fixtures(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    _ensure_ck_datasource(client)

    # 缺业务键列的 PG 对象（孤立物理对象，用于映射反查与 400 拦截验收）
    no_key = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": PG_NO_KEY_OBJ_ID,
            "obj_name": "E2E 缺业务键孤立对象",
            "obj_desc": "仅输出产品名称与风险等级，不包含 prod_code",
            "table_name": "dwd_prod_info",
            "sql_template": "SELECT prod_name, risk_level FROM dwd_prod_info",
            "grain": "PRODUCT",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
        headers=admin,
    )
    assert no_key.status_code == 200, no_key.text

    # 业务键列类型不兼容的 PG 对象（prod_code 实际为 DATE）
    bad_type = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": PG_BAD_TYPE_OBJ_ID,
            "obj_name": "E2E 业务键类型不兼容对象",
            "obj_desc": "prod_code 输出为 DATE 类型",
            "table_name": "dwd_prod_info",
            "sql_template": "SELECT prod_name, setup_date AS prod_code FROM dwd_prod_info",
            "grain": "PRODUCT",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": "ds_default_pg",
        },
        headers=admin,
    )
    assert bad_type.status_code == 200, bad_type.text

    # CK 分库对象（同一实体跨数据源各自挂载 ANCHOR）
    ck_obj = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": CK_OBJ_ID,
            "obj_name": "E2E CK 逐笔成交对象",
            "obj_desc": "ClickHouse 逐笔成交明细，含 prod_code 业务键列",
            "table_name": "dwd_trade_execution",
            "sql_template": (
                "SELECT exec_id, prod_code, trade_date, side, trade_amount, fee_amount, "
                "desk_id, trader_name, trader_phone FROM dwd_trade_execution"
            ),
            "grain": "EXEC",
            "layer_weight": 10,
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "datasource_id": CK_DS_ID,
        },
        headers=admin,
    )
    assert ck_obj.status_code == 200, ck_obj.text


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# 场景 1：RBAC 守卫
# ---------------------------------------------------------------------------


def test_01_rbac_guard_blocks_non_admin_assets_and_mapping(client: httpx.Client) -> None:
    mgr = _headers(client, "mgr_a")
    get_paths = [
        "/api/v1/assets/entities",
        "/api/v1/assets/entities/ent_product",
        "/api/v1/assets/entities/ent_product/bindings",
        "/api/v1/assets/entity-relations",
        "/api/v1/assets/dictionaries",
        "/api/v1/assets/dictionaries/dict_trade_side",
        "/api/v1/assets/master-values/sources",
        "/api/v1/assets/master-values/aliases",
        "/api/v1/mapping/overview",
    ]
    for path in get_paths:
        resp = client.get(path, headers=mgr)
        assert resp.status_code == 403, f"GET {path} 应 403，实际 {resp.status_code} {resp.text}"

    post_cases = [
        (
            "/api/v1/assets/entities",
            {
                "entity_id": "ent_forbidden",
                "entity_name": "越权实体",
                "entity_type": "MASTER",
                "business_key_name": "产品代码",
            },
        ),
        (
            "/api/v1/assets/entity-relations",
            {
                "source_entity_id": "ent_product",
                "target_entity_id": "ent_org",
                "relation_label": "越权",
                "join_keys": [{"source_key": "a", "target_key": "b"}],
            },
        ),
        (
            "/api/v1/assets/dictionaries/dict_trade_side/preview",
            {"text_or_code": "BUY"},
        ),
        (
            "/api/v1/assets/master-values/aliases/batch",
            {"entity_id": "ent_org", "items": [{"alias_text": "X", "canonical_value": "Y"}]},
        ),
    ]
    for path, body in post_cases:
        resp = client.post(path, json=body, headers=mgr)
        assert resp.status_code == 403, f"POST {path} 应 403，实际 {resp.status_code} {resp.text}"

    # 管理员身份可正常访问
    assert client.get("/api/v1/assets/entities", headers=_headers(client, "admin")).status_code == 200
    assert client.get("/api/v1/mapping/overview", headers=_headers(client, "admin")).status_code == 200


# ---------------------------------------------------------------------------
# 场景 2～3：1:N 防呆强校验与同实体分库 ANCHOR
# ---------------------------------------------------------------------------


def test_02_double_anchor_and_missing_key_rejected_with_400(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    # ent_product 在 ds_default_pg 已有 ANCHOR obj_prod_master
    double_anchor = client.post(
        "/api/v1/assets/entities/ent_product/bindings",
        json={
            "object_id": "obj_prod_valuation",
            "binding_role": "ANCHOR",
            "business_key_col": "prod_code",
        },
        headers=admin,
    )
    assert double_anchor.status_code == 400, double_anchor.text
    assert "ANCHOR" in double_anchor.json().get("detail", "")

    # 缺业务键列的物理对象挂载返回 400
    missing_key = client.post(
        "/api/v1/assets/entities/ent_product/bindings",
        json={
            "object_id": PG_NO_KEY_OBJ_ID,
            "binding_role": "SNAPSHOT",
            "business_key_col": "prod_code",
        },
        headers=admin,
    )
    assert missing_key.status_code == 400, missing_key.text
    assert "prod_code" in missing_key.json().get("detail", "")

    # 业务键列物理类型不兼容返回 400
    bad_type = client.post(
        "/api/v1/assets/entities/ent_product/bindings",
        json={
            "object_id": PG_BAD_TYPE_OBJ_ID,
            "binding_role": "SNAPSHOT",
            "business_key_col": "prod_code",
        },
        headers=admin,
    )
    assert bad_type.status_code == 400, bad_type.text
    assert "不兼容" in bad_type.json().get("detail", "")


def test_03_same_entity_anchor_allowed_across_pg_and_ck(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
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
    binding = ck_binding.json()
    assert binding["datasource_id"] == CK_DS_ID
    assert binding["binding_role"] == "ANCHOR"
    assert binding["business_key_col"] == "prod_code"
    assert binding["grain_cols"] == ["trade_date", "exec_id"]

    detail = client.get("/api/v1/assets/entities/ent_product", headers=admin)
    assert detail.status_code == 200, detail.text
    buckets = {item["datasource_id"]: item for item in detail.json()["datasource_buckets"]}
    assert buckets["ds_default_pg"]["anchor"][0]["object_id"] == "obj_prod_master"
    assert buckets[CK_DS_ID]["anchor"][0]["object_id"] == CK_OBJ_ID


# ---------------------------------------------------------------------------
# 场景 4：同对实体多角色关系与触发词
# ---------------------------------------------------------------------------


def test_04_multi_role_entity_relations(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    custody = client.post(
        "/api/v1/assets/entity-relations",
        json={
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
        headers=admin,
    )
    assert custody.status_code == 200, custody.text
    custody_data = custody.json()
    custody_id = custody_data["relation_id"]
    assert custody_data["relation_label"] == "托管于"
    assert custody_data["trigger_keywords"] == ["托管", "托管行"]

    issue = client.post(
        "/api/v1/assets/entity-relations",
        json={
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "N:1",
            "relation_label": "发行于",
            "trigger_keywords": ["发行", "发行人"],
            "join_keys": [{"source_key": "issuer_code", "target_key": "org_code"}],
        },
        headers=admin,
    )
    assert issue.status_code == 200, issue.text
    issue_data = issue.json()
    issue_id = issue_data["relation_id"]
    assert issue_id != custody_id
    assert issue_data["relation_label"] == "发行于"
    assert issue_data["trigger_keywords"] == ["发行", "发行人"]

    listed = client.get(
        "/api/v1/assets/entity-relations",
        params={"source_entity_id": "ent_product", "target_entity_id": "ent_org"},
        headers=admin,
    )
    assert listed.status_code == 200
    labels = {
        item["relation_label"]
        for item in listed.json()
        if item["relation_id"] in {custody_id, issue_id}
    }
    assert labels == {"托管于", "发行于"}

    detail = client.get(f"/api/v1/assets/entity-relations/{custody_id}", headers=admin)
    assert detail.status_code == 200
    assert detail.json()["trigger_keywords"] == ["托管", "托管行"]

    updated = client.put(
        f"/api/v1/assets/entity-relations/{custody_id}",
        json={"trigger_keywords": ["托管", "托管行", "托管人"], "time_align_mode": "COMMON_WATERMARK"},
        headers=admin,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["trigger_keywords"] == ["托管", "托管行", "托管人"]
    assert updated.json()["time_align_mode"] == "COMMON_WATERMARK"

    bad = client.post(
        "/api/v1/assets/entity-relations",
        json={
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "M:1",
            "relation_label": "非法基数",
            "join_keys": [{"source_key": "a", "target_key": "b"}],
        },
        headers=admin,
    )
    assert bad.status_code == 400


# ---------------------------------------------------------------------------
# 场景 5～6：标准字典分源覆盖、主数据别名与快照同步
# ---------------------------------------------------------------------------


def test_05_dictionary_override_and_bidirectional_preview(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    dict_resp = client.get("/api/v1/assets/dictionaries/dict_trade_side", headers=admin)
    assert dict_resp.status_code == 200, dict_resp.text
    items = {item["logical_code"]: item for item in dict_resp.json()["items"]}
    assert "BUY" in items
    buy = items["BUY"]
    assert buy["display_label"] == "买入"
    assert buy["default_physical_value"] == "BUY"
    assert "做多" in buy["synonyms"]
    assert "买进" in buy["synonyms"]

    override = client.post(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy['item_id']}/overrides",
        json={"datasource_id": "ds_mysql_risk", "physical_value": "1"},
        headers=admin,
    )
    assert override.status_code == 200, override.text
    assert override.json()["physical_value"] == "1"

    forward_ck = client.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "BUY", "datasource_id": CK_DS_ID},
        headers=admin,
    )
    assert forward_ck.status_code == 200, forward_ck.text
    assert forward_ck.json()["physical_value"] == "BUY"
    assert forward_ck.json()["matched"] is True

    forward_mysql = client.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "BUY", "datasource_id": "ds_mysql_risk"},
        headers=admin,
    )
    assert forward_mysql.status_code == 200, forward_mysql.text
    assert forward_mysql.json()["physical_value"] == "1"
    assert forward_mysql.json()["display_label"] == "买入"

    reverse_mysql = client.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "1", "datasource_id": "ds_mysql_risk"},
        headers=admin,
    )
    assert reverse_mysql.status_code == 200, reverse_mysql.text
    assert reverse_mysql.json()["matched"] is True
    assert reverse_mysql.json()["logical_code"] == "BUY"
    assert reverse_mysql.json()["display_label"] == "买入"

    reverse_buy = client.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "BUY"},
        headers=admin,
    )
    assert reverse_buy.status_code == 200
    assert reverse_buy.json()["display_label"] == "买入"


def test_06_master_alias_batch_es_sync_and_snapshot(client: httpx.Client) -> None:
    admin = _headers(client, "admin")

    batch = client.post(
        "/api/v1/assets/master-values/aliases/batch",
        json={
            "entity_id": "ent_org",
            "items": [
                {"alias_text": "招行", "canonical_value": "招商银行股份有限公司"},
                {"alias_text": "E2E中信", "canonical_value": "中信证券股份有限公司"},
                {"alias_text": "E2E国泰君安", "canonical_value": "国泰君安证券股份有限公司"},
            ],
        },
        headers=admin,
    )
    assert batch.status_code == 200, batch.text
    batch_data = batch.json()
    assert batch_data["success"] is True
    assert batch_data["imported_count"] == 3

    aliases_resp = client.get(
        "/api/v1/assets/master-values/aliases",
        params={"entity_id": "ent_org"},
        headers=admin,
    )
    assert aliases_resp.status_code == 200
    alias_map = {item["alias_text"]: item["canonical_value"] for item in aliases_resp.json()}
    assert alias_map["E2E中信"] == "中信证券股份有限公司"
    assert alias_map["E2E国泰君安"] == "国泰君安证券股份有限公司"
    assert "招商银行" in alias_map["招行"]

    source = client.post(
        "/api/v1/assets/master-values/sources",
        json={
            "source_id": MASTER_SOURCE_ID,
            "entity_id": "ent_org",
            "object_id": "obj_prod_master",
            "value_col": "manager_name",
            "role_pool_ids": ["pool_manager_name", "pool_custodian_bank"],
        },
        headers=admin,
    )
    assert source.status_code == 200, source.text
    assert source.json()["role_pool_ids"] == ["pool_manager_name", "pool_custodian_bank"]

    sync = client.post(
        f"/api/v1/assets/master-values/sources/{MASTER_SOURCE_ID}/sync",
        headers=admin,
    )
    assert sync.status_code == 200, sync.text
    sync_data = sync.json()
    assert sync_data["success"] is True
    assert sync_data["status"] == "SYNCED"
    assert sync_data["index_name"] == "chatbi_master_value_ent_org"
    assert sync_data["indexed_count"] >= 1
    assert sync_data["last_synced_at"] is not None

    refreshed = client.get(
        f"/api/v1/assets/master-values/sources/{MASTER_SOURCE_ID}",
        headers=admin,
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["last_synced_at"] is not None

    # 内部快照端点仅在容器内网暴露，经 cokecatalog 容器内自校验
    snapshot_script = '''
import json, os, urllib.request
req = urllib.request.Request(
    "http://127.0.0.1:8000/internal/v1/meta/snapshot",
    headers={"X-Internal-Token": os.environ.get("INTERNAL_TOKEN", "chatbi-internal-token")},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    print(resp.read().decode("utf-8"))
'''
    snapshot_proc = _docker_exec("cokecatalog", snapshot_script)
    assert snapshot_proc.returncode == 0, snapshot_proc.stderr
    snapshot = json.loads(snapshot_proc.stdout.strip().splitlines()[-1])
    for key in ("entities", "entity_relations", "dictionaries", "master_value_sources", "master_aliases"):
        assert key in snapshot, f"快照缺少字段 {key}"

    entity_ids = {
        item.get("entity_id") for item in snapshot["entities"] if item.get("entity_id")
    }
    assert {
        "ent_product",
        "ent_manager",
        "ent_limit",
        "ent_org",
        "ent_security",
        "ent_trade_exec",
    } <= entity_ids
    # 旧契约兼容：idx_product 仍保留 records
    old_entity = next(
        item for item in snapshot["entities"] if item.get("entity_index_key") == "idx_product"
    )
    assert len(old_entity["records"]) == 6

    relation_labels = {item["relation_label"] for item in snapshot["entity_relations"]}
    assert {"托管于", "发行于"} <= relation_labels
    custody = next(
        item for item in snapshot["entity_relations"] if item["relation_label"] == "托管于"
    )
    assert "托管" in custody["trigger_keywords"] and "托管行" in custody["trigger_keywords"]

    dict_map = {item["dict_id"]: item for item in snapshot["dictionaries"]}
    assert {"dict_trade_side", "dict_prod_type", "dict_risk_level"} <= set(dict_map)
    snapshot_buy = next(
        item for item in dict_map["dict_trade_side"]["items"] if item["logical_code"] == "BUY"
    )
    assert snapshot_buy["display_label"] == "买入"
    assert "做多" in snapshot_buy["synonyms"]
    assert snapshot_buy["default_physical_value"] == "BUY"
    assert any(
        override["datasource_id"] == "ds_mysql_risk" and override["physical_value"] == "1"
        for override in snapshot_buy["overrides"]
    )

    source_map = {item["source_id"]: item for item in snapshot["master_value_sources"]}
    assert MASTER_SOURCE_ID in source_map
    assert source_map[MASTER_SOURCE_ID]["entity_id"] == "ent_org"
    assert source_map[MASTER_SOURCE_ID]["value_col"] == "manager_name"
    assert source_map[MASTER_SOURCE_ID]["role_pool_ids"] == [
        "pool_manager_name",
        "pool_custodian_bank",
    ]

    snapshot_aliases = {
        item["alias_text"]: item["canonical_value"] for item in snapshot["master_aliases"]
    }
    assert snapshot_aliases["中金"] == "中国国际金融股份有限公司"
    assert snapshot_aliases["E2E中信"] == "中信证券股份有限公司"
    assert snapshot_aliases["招行"] == "招商银行股份有限公司"


# ---------------------------------------------------------------------------
# 场景 7：物理映射反查总览与零数据库直连隔离回归
# ---------------------------------------------------------------------------


def test_07_mapping_overview_and_isolation_regression(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    overview_resp = client.get("/api/v1/mapping/overview", headers=admin)
    assert overview_resp.status_code == 200, overview_resp.text
    overview = overview_resp.json()
    assert overview["total_objects"] >= 4
    assert overview["orphan_count"] >= 1

    groups = {group["datasource_id"]: group for group in overview["datasources"]}
    assert "ds_default_pg" in groups
    assert CK_DS_ID in groups

    pg_objects = {obj["obj_id"]: obj for obj in groups["ds_default_pg"]["objects"]}
    assert "obj_prod_master" in pg_objects
    master_obj = pg_objects["obj_prod_master"]
    assert master_obj["is_orphan"] is False
    assert any(
        binding["entity_id"] == "ent_product" and binding["binding_role"] == "ANCHOR"
        for binding in master_obj["bound_entities"]
    )
    assert master_obj["semantic_field_count"] >= 1

    valuation_obj = pg_objects["obj_prod_valuation"]
    assert valuation_obj["is_orphan"] is False
    assert any(
        binding["entity_id"] == "ent_product" and binding["binding_role"] == "SNAPSHOT"
        for binding in valuation_obj["bound_entities"]
    )

    orphan = pg_objects[PG_NO_KEY_OBJ_ID]
    assert orphan["is_orphan"] is True
    assert orphan["bound_entities"] == []
    assert groups["ds_default_pg"]["orphan_count"] >= 1

    ck_objects = {obj["obj_id"]: obj for obj in groups[CK_DS_ID]["objects"]}
    assert CK_OBJ_ID in ck_objects
    assert ck_objects[CK_OBJ_ID]["is_orphan"] is False
    assert any(
        binding["entity_id"] == "ent_product" and binding["binding_role"] == "ANCHOR"
        for binding in ck_objects[CK_OBJ_ID]["bound_entities"]
    )

    filtered = client.get(
        "/api/v1/mapping/overview",
        params={"datasource_id": "ds_default_pg"},
        headers=admin,
    )
    assert filtered.status_code == 200
    filtered_data = filtered.json()
    assert [group["datasource_id"] for group in filtered_data["datasources"]] == ["ds_default_pg"]
    assert all(
        obj["datasource_id"] == "ds_default_pg"
        for group in filtered_data["datasources"]
        for obj in group["objects"]
    )

    # 隔离回归：cokeai / cokesandbox 依然零数据库直连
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
    sandbox_net_name = next(iter(sandbox_networks))
    internal = subprocess.run(
        ["docker", "network", "inspect", sandbox_net_name, "--format", "{{.Internal}}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert internal.returncode == 0, internal.stderr
    assert internal.stdout.strip().lower() == "true"
