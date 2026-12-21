"""Phase 7A Task 3 验收测试：标准字典分源覆盖、正反向翻译与主数据别名 ES 同步。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.config import get_settings
from app.db.database import close_pools, get_meta_conn
from app.db.init_seed import init_all
from app.main import app
from app.security.auth import build_auth_headers
from app.services import ai_client, dictionary_service, master_value_service, meta_service

ADMIN_HEADERS = build_auth_headers("admin")
MGR_HEADERS = build_auth_headers("mgr_a")
INTERNAL_HEADERS = {"X-Internal-Token": get_settings().INTERNAL_TOKEN}

SOURCE_ID = "mvs_org_align_t3"
TEMP_DICT_ID = "dict_phase7a_tmp"
SOURCE_INDEX_NAME = master_value_service.master_value_index_name("ent_org")


def _es_client() -> Any:
    from elasticsearch import Elasticsearch

    settings = get_settings()
    return Elasticsearch(
        hosts=[(settings.ELASTICSEARCH_URL or "http://127.0.0.1:9200").strip()],
        request_timeout=10.0,
        max_retries=0,
    )


def _delete_es_index() -> None:
    try:
        client = _es_client()
        if client.indices.exists(index=SOURCE_INDEX_NAME):
            client.indices.delete(index=SOURCE_INDEX_NAME, ignore_unavailable=True)
        client.close()
    except Exception:  # noqa: BLE001
        pass


def _ensure_relation(client: TestClient) -> str:
    existing = client.get("/api/v1/assets/entity-relations").json()
    for item in existing or []:
        if item.get("relation_label") == "托管于":
            return str(item["relation_id"])
    resp = client.post(
        "/api/v1/assets/entity-relations",
        json={
            "source_entity_id": "ent_product",
            "target_entity_id": "ent_org",
            "cardinality": "N:1",
            "relation_label": "托管于",
            "trigger_keywords": ["托管", "托管行"],
            "join_keys": [{"source_key": "custodian_code", "target_key": "org_code"}],
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["relation_id"])


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
    init_all()
    _delete_es_index()
    with TestClient(app, headers=ADMIN_HEADERS) as client:
        try:
            yield client
        finally:
            try:
                relations = client.get("/api/v1/assets/entity-relations").json()
                for item in relations or []:
                    if item.get("relation_label") == "托管于":
                        client.delete(f"/api/v1/assets/entity-relations/{item['relation_id']}")
            except Exception:  # noqa: BLE001
                pass
            _delete_es_index()
            init_all()
            close_pools()
            try:
                asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))
            except Exception:  # noqa: BLE001
                pass


def _buy_item_and_id(client: TestClient) -> dict[str, Any]:
    resp = client.get("/api/v1/assets/dictionaries/dict_trade_side")
    assert resp.status_code == 200, resp.text
    items = {item["logical_code"]: item for item in resp.json()["items"]}
    assert "BUY" in items
    return items["BUY"]


# ---------------------------------------------------------------------------
# DoD 1：分源物理值覆盖与正反向翻译
# ---------------------------------------------------------------------------


def test_trade_side_override_translation_and_preview(prepared_stack: TestClient) -> None:
    buy = _buy_item_and_id(prepared_stack)

    # BUY 默认物理值为 BUY
    update_default = prepared_stack.put(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy['item_id']}",
        json={"default_physical_value": "BUY"},
    )
    assert update_default.status_code == 200, update_default.text
    assert update_default.json()["default_physical_value"] == "BUY"

    # 为 ds_mysql_risk 配置覆盖值 '1'
    override_resp = prepared_stack.post(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy['item_id']}/overrides",
        json={"datasource_id": "ds_mysql_risk", "physical_value": "1"},
    )
    assert override_resp.status_code == 200, override_resp.text
    override = override_resp.json()
    assert override["datasource_id"] == "ds_mysql_risk"
    assert override["physical_value"] == "1"
    assert override["object_id"] is None

    # 服务层正向翻译：CK 返回 BUY，MySQL 返回 1
    assert (
        dictionary_service.to_physical_value(
            "dict_trade_side", "BUY", datasource_id="ds_ck_trade"
        )
        == "BUY"
    )
    assert (
        dictionary_service.to_physical_value(
            "dict_trade_side", "BUY", datasource_id="ds_mysql_risk"
        )
        == "1"
    )
    assert dictionary_service.to_physical_value("dict_trade_side", "BUY") == "BUY"

    # 反向翻译：'BUY' 与 '1' 均回译为 买入
    assert (
        dictionary_service.to_display_label(
            "dict_trade_side", "BUY", datasource_id="ds_ck_trade"
        )
        == "买入"
    )
    assert (
        dictionary_service.to_display_label(
            "dict_trade_side", "1", datasource_id="ds_mysql_risk"
        )
        == "买入"
    )
    assert dictionary_service.to_display_label("dict_trade_side", "BUY") == "买入"
    # 未命中安全原样返回
    assert dictionary_service.to_display_label("dict_trade_side", "UNKNOWN_CODE") == "UNKNOWN_CODE"

    # object_id 覆盖值优先于 datasource_id 覆盖值
    obj_override = prepared_stack.post(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy['item_id']}/overrides",
        json={
            "datasource_id": "ds_mysql_risk",
            "object_id": "obj_prod_master",
            "physical_value": "2",
        },
    )
    assert obj_override.status_code == 200, obj_override.text
    obj_override_id = obj_override.json()["override_id"]
    assert (
        dictionary_service.to_physical_value(
            "dict_trade_side",
            "BUY",
            datasource_id="ds_mysql_risk",
            object_id="obj_prod_master",
        )
        == "2"
    )
    # 其他对象仍命中数据源覆盖值
    assert (
        dictionary_service.to_physical_value(
            "dict_trade_side",
            "BUY",
            datasource_id="ds_mysql_risk",
            object_id="obj_prod_valuation",
        )
        == "1"
    )
    assert (
        dictionary_service.to_display_label(
            "dict_trade_side",
            "2",
            datasource_id="ds_mysql_risk",
            object_id="obj_prod_master",
        )
        == "买入"
    )
    del_obj = prepared_stack.delete(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy['item_id']}"
        f"/overrides/{obj_override_id}"
    )
    assert del_obj.status_code == 200

    # 翻译预览：正向 / 反向 / CK 默认
    forward = prepared_stack.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "BUY", "datasource_id": "ds_mysql_risk"},
    )
    assert forward.status_code == 200, forward.text
    forward_data = forward.json()
    assert forward_data["matched"] is True
    assert forward_data["direction"] == "LOGICAL_TO_PHYSICAL"
    assert forward_data["logical_code"] == "BUY"
    assert forward_data["display_label"] == "买入"
    assert forward_data["physical_value"] == "1"

    backward = prepared_stack.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "1", "datasource_id": "ds_mysql_risk"},
    )
    assert backward.status_code == 200, backward.text
    backward_data = backward.json()
    assert backward_data["matched"] is True
    assert backward_data["direction"] == "PHYSICAL_TO_LOGICAL"
    assert backward_data["logical_code"] == "BUY"
    assert backward_data["display_label"] == "买入"

    ck_preview = prepared_stack.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "BUY", "datasource_id": "ds_ck_trade"},
    )
    assert ck_preview.status_code == 200
    assert ck_preview.json()["physical_value"] == "BUY"

    synonym_preview = prepared_stack.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "做多", "datasource_id": "ds_mysql_risk"},
    )
    assert synonym_preview.status_code == 200
    assert synonym_preview.json()["logical_code"] == "BUY"
    assert synonym_preview.json()["physical_value"] == "1"

    unknown_preview = prepared_stack.post(
        "/api/v1/assets/dictionaries/dict_trade_side/preview",
        json={"text_or_code": "不存在的值"},
    )
    assert unknown_preview.status_code == 200
    assert unknown_preview.json()["matched"] is False


def test_dictionary_item_crud_and_permissions(prepared_stack: TestClient) -> None:
    # 非管理员访问新增字典与主数据接口均返回 403
    for method, url in (
        ("get", "/api/v1/assets/dictionaries"),
        ("post", "/api/v1/assets/dictionaries"),
        ("get", "/api/v1/assets/dictionaries/dict_trade_side"),
        ("post", "/api/v1/assets/dictionaries/dict_trade_side/preview"),
        ("get", "/api/v1/assets/master-values/sources"),
        ("post", "/api/v1/assets/master-values/aliases/batch"),
    ):
        response = prepared_stack.request(
            method.upper(), url, json={}, headers=MGR_HEADERS
        )
        assert response.status_code == 403, f"{method} {url} 应返回 403"

    listed = prepared_stack.get("/api/v1/assets/dictionaries")
    assert listed.status_code == 200
    dict_ids = {item["dict_id"] for item in listed.json()}
    assert {"dict_trade_side", "dict_prod_type", "dict_risk_level"} <= dict_ids

    # 创建临时字典与字典项
    created = prepared_stack.post(
        "/api/v1/assets/dictionaries",
        json={"dict_id": TEMP_DICT_ID, "dict_name": "临时测试字典", "description": "Task3 CRUD"},
    )
    assert created.status_code == 200, created.text
    item_resp = prepared_stack.post(
        f"/api/v1/assets/dictionaries/{TEMP_DICT_ID}/items",
        json={
            "logical_code": "A",
            "display_label": "甲类",
            "synonyms": ["甲", "第一类"],
            "default_physical_value": "01",
        },
    )
    assert item_resp.status_code == 200, item_resp.text
    item = item_resp.json()
    assert item["logical_code"] == "A"
    assert item["synonyms"] == ["甲", "第一类"]

    # 重复逻辑码返回 400
    duplicate = prepared_stack.post(
        f"/api/v1/assets/dictionaries/{TEMP_DICT_ID}/items",
        json={
            "logical_code": "A",
            "display_label": "重复",
            "default_physical_value": "99",
        },
    )
    assert duplicate.status_code == 400

    updated = prepared_stack.put(
        f"/api/v1/assets/dictionaries/{TEMP_DICT_ID}/items/{item['item_id']}",
        json={"display_label": "甲类（更新）", "synonyms": ["甲", "第一类", "甲等"]},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["display_label"] == "甲类（更新）"
    assert "甲等" in updated.json()["synonyms"]

    # 删除字典后查询 404
    deleted = prepared_stack.delete(f"/api/v1/assets/dictionaries/{TEMP_DICT_ID}")
    assert deleted.status_code == 200
    assert prepared_stack.get(f"/api/v1/assets/dictionaries/{TEMP_DICT_ID}").status_code == 404


# ---------------------------------------------------------------------------
# DoD 2：批量导入机构别名 + 主数据 ES 同步 + 内部快照完整下发
# ---------------------------------------------------------------------------


def test_batch_aliases_master_sync_and_snapshot(
    prepared_stack: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_calls: list[str] = []

    async def _fake_notify() -> bool:
        sync_calls.append("reload")
        return True

    monkeypatch.setattr(meta_service, "notify_ai_index_changed", _fake_notify)

    # 确保字典覆盖配置存在（供快照验证）
    buy = _buy_item_and_id(prepared_stack)
    override_resp = prepared_stack.post(
        f"/api/v1/assets/dictionaries/dict_trade_side/items/{buy['item_id']}/overrides",
        json={"datasource_id": "ds_mysql_risk", "physical_value": "1"},
    )
    assert override_resp.status_code == 200

    # 批量导入机构别名（含已存在的招行幂等更新与新增别名）
    batch = prepared_stack.post(
        "/api/v1/assets/master-values/aliases/batch",
        json={
            "entity_id": "ent_org",
            "items": [
                {"alias_text": "招行", "canonical_value": "招商银行股份有限公司"},
                {"alias_text": "中信证券", "canonical_value": "中信证券股份有限公司"},
                {"alias_text": "国泰君安", "canonical_value": "国泰君安证券股份有限公司"},
            ],
        },
    )
    assert batch.status_code == 200, batch.text
    batch_data = batch.json()
    assert batch_data["success"] is True
    assert batch_data["imported_count"] == 3
    assert batch_data["total"] >= 6

    aliases_resp = prepared_stack.get(
        "/api/v1/assets/master-values/aliases", params={"entity_id": "ent_org"}
    )
    assert aliases_resp.status_code == 200
    alias_map = {item["alias_text"]: item["canonical_value"] for item in aliases_resp.json()}
    assert alias_map["中信证券"] == "中信证券股份有限公司"
    assert alias_map["国泰君安"] == "国泰君安证券股份有限公司"
    assert "招商银行" in alias_map["招行"]

    # 创建主数据值索引源
    source_resp = prepared_stack.post(
        "/api/v1/assets/master-values/sources",
        json={
            "source_id": SOURCE_ID,
            "entity_id": "ent_org",
            "object_id": "obj_prod_master",
            "value_col": "manager_name",
            "role_pool_ids": ["pool_manager_name", "pool_custodian_bank"],
        },
    )
    assert source_resp.status_code == 200, source_resp.text
    source = source_resp.json()
    assert source["source_id"] == SOURCE_ID
    assert source["role_pool_ids"] == ["pool_manager_name", "pool_custodian_bank"]

    # 非法值列被 400 拦截
    bad_col = prepared_stack.post(
        "/api/v1/assets/master-values/sources",
        json={
            "source_id": "mvs_bad_col_t3",
            "entity_id": "ent_org",
            "object_id": "obj_prod_master",
            "value_col": "not_exist_col",
        },
    )
    assert bad_col.status_code == 400

    # 触发 ES 同步
    sync_resp = prepared_stack.post(
        f"/api/v1/assets/master-values/sources/{SOURCE_ID}/sync"
    )
    assert sync_resp.status_code == 200, sync_resp.text
    sync_data = sync_resp.json()
    assert sync_data["success"] is True
    assert sync_data["status"] == "SYNCED"
    assert sync_data["index_name"] == SOURCE_INDEX_NAME
    assert sync_data["indexed_count"] >= 1
    assert sync_data["last_synced_at"] is not None

    # 验证 ES 实体值索引真实写入且合并了企业别名
    es_client = _es_client()
    try:
        assert bool(es_client.indices.exists(index=SOURCE_INDEX_NAME)) is True
        es_client.indices.refresh(index=SOURCE_INDEX_NAME)
        hit = es_client.search(
            index=SOURCE_INDEX_NAME,
            query={"term": {"aliases": "招行"}},
        )
        body = getattr(hit, "body", hit)
        hits = body.get("hits", {}).get("hits", [])
        assert len(hits) == 1
        source_doc = hits[0]["_source"]
        assert source_doc["canonical_value"] == "招商银行股份有限公司"
        assert "招行" in source_doc["aliases"]
        assert source_doc["entity_id"] == "ent_org"
    finally:
        es_client.close()

    # 同步后回写 last_synced_at
    refreshed = prepared_stack.get(
        f"/api/v1/assets/master-values/sources/{SOURCE_ID}"
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["last_synced_at"] is not None

    # 变更已触发 cokeai 快照热同步
    assert len(sync_calls) >= 3

    # 准备一条实体关系用于快照验证
    relation_id = _ensure_relation(prepared_stack)

    # 内部快照接口完整包含实体 / 关系 / 字典 / 主数据源与别名
    snapshot_resp = prepared_stack.get(
        "/internal/v1/meta/snapshot", headers=INTERNAL_HEADERS
    )
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    snapshot = snapshot_resp.json()
    for key in (
        "entities",
        "entity_relations",
        "dictionaries",
        "master_value_sources",
        "master_aliases",
    ):
        assert key in snapshot, f"快照缺少字段 {key}"

    entity_map = {
        item.get("entity_id"): item
        for item in snapshot["entities"]
        if item.get("entity_id")
    }
    assert {"ent_product", "ent_manager", "ent_limit", "ent_org", "ent_security", "ent_trade_exec"} <= set(entity_map)
    assert entity_map["ent_product"]["business_key_name"] == "产品代码"
    assert entity_map["ent_trade_exec"]["entity_type"] == "EVENT"
    # 旧契约兼容：idx_product 仍保留 records
    old_entity = next(
        item for item in snapshot["entities"] if item.get("entity_index_key") == "idx_product"
    )
    assert len(old_entity["records"]) == 6

    relation_map = {item["relation_id"]: item for item in snapshot["entity_relations"]}
    assert relation_id in relation_map
    relation_item = relation_map[relation_id]
    assert relation_item["relation_label"] == "托管于"
    assert relation_item["trigger_keywords"] == ["托管", "托管行"]
    assert relation_item["join_keys_json"] == [
        {"source_key": "custodian_code", "target_key": "org_code"}
    ]

    dict_map = {item["dict_id"]: item for item in snapshot["dictionaries"]}
    assert {"dict_trade_side", "dict_prod_type", "dict_risk_level"} <= set(dict_map)
    snapshot_buy = next(
        item for item in dict_map["dict_trade_side"]["items"] if item["logical_code"] == "BUY"
    )
    assert snapshot_buy["display_label"] == "买入"
    assert "做多" in snapshot_buy["synonyms"]
    assert "买进" in snapshot_buy["synonyms"]
    assert snapshot_buy["default_physical_value"] == "BUY"
    assert any(
        override["datasource_id"] == "ds_mysql_risk"
        and override["physical_value"] == "1"
        for override in snapshot_buy["overrides"]
    )

    source_map = {item["source_id"]: item for item in snapshot["master_value_sources"]}
    assert SOURCE_ID in source_map
    assert source_map[SOURCE_ID]["entity_id"] == "ent_org"
    assert source_map[SOURCE_ID]["value_col"] == "manager_name"
    assert source_map[SOURCE_ID]["role_pool_ids"] == [
        "pool_manager_name",
        "pool_custodian_bank",
    ]
    snapshot_aliases = {item["alias_text"]: item["canonical_value"] for item in snapshot["master_aliases"]}
    assert snapshot_aliases["中金"] == "中国国际金融股份有限公司"
    assert snapshot_aliases["中信证券"] == "中信证券股份有限公司"
    assert snapshot_aliases["招行"] == "招商银行股份有限公司"

    # 短路径别名同步同样可用，并保持幂等
    short_sync = prepared_stack.post(f"/api/v1/assets/master-values/{SOURCE_ID}/sync")
    assert short_sync.status_code == 200, short_sync.text
    assert short_sync.json()["success"] is True
