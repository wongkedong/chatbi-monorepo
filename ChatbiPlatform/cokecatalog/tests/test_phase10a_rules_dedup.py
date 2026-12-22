"""Phase 10A Task 2 验收测试：业务口径规则 CRUD、物理列导入防重名预检与快照扩展。

覆盖 DoD：
1. 三类业务口径规则（NAMED_FILTER / DEFAULT_SCOPE / TERM_CONVENTION）CRUD 与非法 pool_id 拦截；
2. 挂载在 ent_product 下的快照表执行 import-preview，prod_code 推荐 BIND_SECONDARY 而非新建重名字段；
   挂载在 ent_trade_exec 下的 prod_code 推荐 MARK_JOIN_ONLY；动作可一次性落库并切换 ai_visible/is_join_only；
3. /internal/v1/meta/snapshot 完整包含 field_groups、business_rules 及字段的
   group_id / ai_visible / is_join_only；
4. /api/v1/modelops/memories 与 /api/v1/meta/few-shots 兼容别名可顺畅调用。
"""

from __future__ import annotations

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
from app.services import meta_service

ADMIN_HEADERS = build_auth_headers("admin")
MGR_HEADERS = build_auth_headers("mgr_a")

OBJ_SNAPSHOT = "obj_p10a_dedup_snapshot"
OBJ_TRADE = "obj_p10a_dedup_trade"
TEMP_RULE_IDS = (
    "rule_p10a_named",
    "rule_p10a_scope",
    "rule_p10a_term",
    "rule_p10a_snap",
)
TEMP_SHOT_ID = "shot_p10a_tmp"


def _cleanup_temp_data() -> None:
    conn = get_meta_conn()
    try:
        conn.execute(
            "DELETE FROM meta_pool_mapping WHERE obj_id = ANY(%s)",
            ([OBJ_SNAPSHOT, OBJ_TRADE],),
        )
        conn.execute(
            "DELETE FROM meta_field_pool WHERE owner_object_id = ANY(%s)",
            ([OBJ_SNAPSHOT, OBJ_TRADE],),
        )
        conn.execute(
            "DELETE FROM meta_pool_mapping WHERE pool_id LIKE 'pool_obj_p10a_%%'"
        )
        conn.execute(
            "DELETE FROM meta_field_pool WHERE pool_id LIKE 'pool_obj_p10a_%%'"
        )
        conn.execute(
            "DELETE FROM meta_entity_object_binding WHERE object_id = ANY(%s)",
            ([OBJ_SNAPSHOT, OBJ_TRADE],),
        )
        conn.execute(
            "DELETE FROM meta_join_edge WHERE left_obj_id = ANY(%s) OR right_obj_id = ANY(%s)",
            ([OBJ_SNAPSHOT, OBJ_TRADE], [OBJ_SNAPSHOT, OBJ_TRADE]),
        )
        conn.execute(
            "DELETE FROM meta_data_object WHERE obj_id = ANY(%s)",
            ([OBJ_SNAPSHOT, OBJ_TRADE],),
        )
        conn.execute(
            "DELETE FROM meta_business_rule WHERE rule_id = ANY(%s)",
            (list(TEMP_RULE_IDS),),
        )
        conn.execute("DELETE FROM meta_few_shot WHERE shot_id = %s", (TEMP_SHOT_ID,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module", autouse=True)
def prepared_stack() -> Iterator[TestClient]:
    init_all()
    _cleanup_temp_data()
    monkeypatch = pytest.MonkeyPatch()
    sync_calls: list[str] = []

    async def _fake_notify() -> bool:
        sync_calls.append("reload")
        return True

    monkeypatch.setattr(meta_service, "notify_ai_index_changed", _fake_notify)
    with TestClient(app, headers=ADMIN_HEADERS) as client:
        client._p10a_sync_calls = sync_calls  # type: ignore[attr-defined]
        try:
            yield client
        finally:
            monkeypatch.undo()
            _cleanup_temp_data()
            init_all()
            close_pools()


# ---------------------------------------------------------------------------
# DoD 1：业务口径规则三类 CRUD 与校验
# ---------------------------------------------------------------------------


def test_business_rules_crud_and_validation(prepared_stack: TestClient) -> None:
    client = prepared_stack
    sync_calls: list[str] = client._p10a_sync_calls  # type: ignore[attr-defined]

    listed = client.get("/api/v1/assets/business-rules")
    assert listed.status_code == 200, listed.text
    seed_ids = {item["rule_id"] for item in listed.json()}
    assert {"rule_active_prod", "rule_latest_trade_date", "rule_ytd_convention"} <= seed_ids

    filtered = client.get(
        "/api/v1/assets/business-rules", params={"rule_type": "NAMED_FILTER"}
    )
    assert filtered.status_code == 200
    assert all(item["rule_type"] == "NAMED_FILTER" for item in filtered.json())
    assert any(item["rule_id"] == "rule_active_prod" for item in filtered.json())

    # NAMED_FILTER 创建成功
    before_syncs = len(sync_calls)
    named_resp = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_named",
            "rule_name": "测试权益产品筛选",
            "rule_type": "NAMED_FILTER",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["权益产品", "股票型产品", "权益产品"],
            "filter_expr_json": {
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_prod_type", "op": "EQ", "value": ["权益"]}
                ],
            },
            "rule_prompt_text": "仅筛选产品类型为权益类的产品。",
            "is_active": True,
        },
    )
    assert named_resp.status_code == 200, named_resp.text
    named = named_resp.json()
    assert named["rule_id"] == "rule_p10a_named"
    assert named["rule_type"] == "NAMED_FILTER"
    assert named["trigger_keywords"] == ["权益产品", "股票型产品"]
    assert named["filter_expr_json"]["conditions"][0]["pool_id"] == "pool_prod_type"
    assert len(sync_calls) > before_syncs, "规则创建后应触发 cokeai reload 通知"

    duplicate = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_named",
            "rule_name": "重复规则",
            "rule_type": "TERM_CONVENTION",
            "trigger_keywords": ["重复"],
            "rule_prompt_text": "重复规则",
        },
    )
    assert duplicate.status_code == 400

    # 非法配置校验
    missing_keywords = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_bad_kw",
            "rule_name": "缺触发词",
            "rule_type": "NAMED_FILTER",
            "trigger_keywords": [],
            "rule_prompt_text": "缺少触发词",
        },
    )
    assert missing_keywords.status_code == 400
    assert "trigger_keywords" in missing_keywords.json()["detail"]

    missing_prompt = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_bad_prompt",
            "rule_name": "缺口径说明",
            "rule_type": "NAMED_FILTER",
            "trigger_keywords": ["测试"],
            "rule_prompt_text": "  ",
        },
    )
    assert missing_prompt.status_code == 400
    assert "rule_prompt_text" in missing_prompt.json()["detail"]

    bad_pool = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_bad_pool",
            "rule_name": "非法字段引用",
            "rule_type": "NAMED_FILTER",
            "trigger_keywords": ["非法"],
            "filter_expr_json": {
                "logic": "AND",
                "conditions": [
                    {"pool_id": "pool_not_exist_p10a", "op": "EQ", "value": "X"}
                ],
            },
            "rule_prompt_text": "引用了不存在的语义字段",
        },
    )
    assert bad_pool.status_code == 400
    assert "pool_not_exist_p10a" in bad_pool.json()["detail"]

    # DEFAULT_SCOPE 必须绑定 entity_id
    scope_no_entity = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_scope",
            "rule_name": "默认范围缺实体",
            "rule_type": "DEFAULT_SCOPE",
            "trigger_keywords": ["默认范围"],
            "rule_prompt_text": "必须绑定实体",
        },
    )
    assert scope_no_entity.status_code == 400
    assert "entity_id" in scope_no_entity.json()["detail"]

    scope_resp = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_scope",
            "rule_name": "默认锁定最新估值日",
            "rule_type": "DEFAULT_SCOPE",
            "domain_id": "dom_product",
            "entity_id": "ent_product",
            "trigger_keywords": ["最新估值日", "默认估值日"],
            "filter_expr_json": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
            "rule_prompt_text": "未指定日期时默认锁定最新交易日。",
        },
    )
    assert scope_resp.status_code == 200, scope_resp.text
    assert scope_resp.json()["entity_id"] == "ent_product"

    # TERM_CONVENTION 正常创建且非法时间池被拦截
    term_resp = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_term",
            "rule_name": "近一季口径",
            "rule_type": "TERM_CONVENTION",
            "domain_id": "dom_product",
            "trigger_keywords": ["近一季", "一个季度"],
            "filter_expr_json": {"time_pool_id": "pool_trade_date", "type": "LAST_90D"},
            "rule_prompt_text": "近一季指截至最新交易日的 90 日窗口。",
        },
    )
    assert term_resp.status_code == 200, term_resp.text
    assert term_resp.json()["rule_type"] == "TERM_CONVENTION"

    term_bad_pool = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_term_bad",
            "rule_name": "非法时间池",
            "rule_type": "TERM_CONVENTION",
            "trigger_keywords": ["近一月"],
            "filter_expr_json": {"time_pool_id": "pool_missing_time_p10a"},
            "rule_prompt_text": "引用了不存在的时间字段",
        },
    )
    assert term_bad_pool.status_code == 400
    assert "pool_missing_time_p10a" in term_bad_pool.json()["detail"]

    # 查询过滤
    by_scope = client.get(
        "/api/v1/assets/business-rules",
        params={"rule_type": "DEFAULT_SCOPE", "entity_id": "ent_product"},
    )
    assert by_scope.status_code == 200
    assert {item["rule_id"] for item in by_scope.json()} >= {
        "rule_latest_trade_date",
        "rule_p10a_scope",
    }
    by_domain = client.get(
        "/api/v1/assets/business-rules", params={"domain_id": "dom_product"}
    )
    assert by_domain.status_code == 200
    assert all(item["domain_id"] == "dom_product" for item in by_domain.json())

    detail = client.get("/api/v1/assets/business-rules/rule_p10a_named")
    assert detail.status_code == 200
    assert detail.json()["rule_name"] == "测试权益产品筛选"

    before_update_syncs = len(sync_calls)
    updated = client.put(
        "/api/v1/assets/business-rules/rule_p10a_named",
        json={
            "rule_name": "测试权益产品筛选（已更新）",
            "trigger_keywords": ["权益类产品"],
            "rule_prompt_text": "仅筛选权益类产品。",
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["rule_name"] == "测试权益产品筛选（已更新）"
    assert updated.json()["trigger_keywords"] == ["权益类产品"]
    assert len(sync_calls) > before_update_syncs

    bad_update = client.put(
        "/api/v1/assets/business-rules/rule_p10a_named",
        json={
            "filter_expr_json": {
                "conditions": [{"pool_id": "pool_bad_update_p10a"}]
            }
        },
    )
    assert bad_update.status_code == 400
    assert "pool_bad_update_p10a" in bad_update.json()["detail"]

    # 非管理员写操作 403
    forbidden = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_forbidden",
            "rule_name": "越权创建",
            "rule_type": "TERM_CONVENTION",
            "trigger_keywords": ["越权"],
            "rule_prompt_text": "越权创建测试",
        },
        headers=MGR_HEADERS,
    )
    assert forbidden.status_code == 403

    # 删除临时规则
    for rule_id in ("rule_p10a_named", "rule_p10a_scope", "rule_p10a_term"):
        deleted = client.delete(f"/api/v1/assets/business-rules/{rule_id}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["success"] is True
        assert (
            client.get(f"/api/v1/assets/business-rules/{rule_id}").status_code == 404
        )
    assert (
        client.delete("/api/v1/assets/business-rules/rule_p10a_named").status_code == 404
    )


# ---------------------------------------------------------------------------
# DoD 2：物理列导入防重名智能预检与动作落库
# ---------------------------------------------------------------------------


def _create_test_object(client: TestClient, obj_id: str, sql_template: str) -> None:
    resp = client.post(
        "/api/v1/meta/objects",
        json={
            "obj_id": obj_id,
            "obj_name": f"Phase10A 测试对象 {obj_id}",
            "table_name": "dws_prod_val_daily",
            "sql_template": sql_template,
            "grain": "PRODUCT_DATE",
            "domain_id": "dom_product",
        },
    )
    assert resp.status_code == 200, resp.text


def test_import_preview_dedup_and_action_execution(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack

    # 挂载在 ent_product 下的快照表：prod_code 应复用为已有语义字段副映射，而非新建重名字段
    _create_test_object(
        client,
        OBJ_SNAPSHOT,
        "SELECT prod_code /*产品代码*/, holding_share /*持仓份额*/, "
        "holding_share AS id /*技术主键*/, holding_share AS biz_new_metric /*全新指标*/ "
        "FROM dws_prod_val_daily",
    )
    binding_resp = client.post(
        "/api/v1/assets/entities/ent_product/bindings",
        json={
            "object_id": OBJ_SNAPSHOT,
            "binding_role": "SNAPSHOT",
            "business_key_col": "prod_code",
            "grain_cols": ["trade_date"],
        },
    )
    assert binding_resp.status_code == 200, binding_resp.text

    preview_resp = client.post(
        f"/api/v1/meta/objects/{OBJ_SNAPSHOT}/import-preview"
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert preview["object_id"] == OBJ_SNAPSHOT
    assert preview["entity_id"] == "ent_product"
    columns = {item["physical_col"]: item for item in preview["columns"]}

    assert columns["prod_code"]["action"] == "BIND_SECONDARY"
    assert columns["prod_code"]["recommended_action"] == "BIND_SECONDARY"
    assert columns["prod_code"]["pool_id"] == "pool_prod_code"
    assert columns["prod_code"]["target_pool_id"] == "pool_prod_code"
    assert columns["holding_share"]["action"] == "BIND_SECONDARY"
    assert columns["holding_share"]["pool_id"] == "pool_holding_share"
    assert columns["id"]["action"] == "MARK_JOIN_ONLY"
    assert columns["id"]["ai_visible"] is False
    assert columns["id"]["is_join_only"] is True
    assert columns["biz_new_metric"]["action"] == "CREATE_NEW"
    assert columns["biz_new_metric"]["ai_visible"] is True
    assert columns["biz_new_metric"]["is_join_only"] is False
    assert preview["summary"]["BIND_SECONDARY"] == 2
    assert preview["summary"]["MARK_JOIN_ONLY"] == 1
    assert preview["summary"]["CREATE_NEW"] == 1

    # 种子快照表 obj_prod_valuation 上的 prod_code 同样推荐 BIND_SECONDARY
    seed_preview = client.post(
        "/api/v1/meta/objects/obj_prod_valuation/import-preview"
    )
    assert seed_preview.status_code == 200, seed_preview.text
    seed_columns = {
        item["physical_col"]: item for item in seed_preview.json()["columns"]
    }
    assert seed_columns["prod_code"]["action"] == "BIND_SECONDARY"
    assert seed_columns["prod_code"]["pool_id"] == "pool_prod_code"

    # 一键落地前端确认的动作（支持直接回传 preview.columns）
    before_pool_count = len(client.get("/api/v1/meta/pools").json())
    imported = client.post(
        f"/api/v1/meta/objects/{OBJ_SNAPSHOT}/import-semantic-fields",
        json={"items": preview["columns"]},
    )
    assert imported.status_code == 200, imported.text
    imported_data = imported.json()
    assert imported_data["imported_count"] == 4
    assert imported_data["created_pools"] == 2
    assert imported_data["bound_secondary_count"] == 2
    assert imported_data["join_only_count"] == 1
    assert imported_data["created_mappings"] == 4
    assert len(client.get("/api/v1/meta/pools").json()) == before_pool_count + 2
    result_columns = {
        item["physical_col"]: item for item in imported_data["columns"]
    }
    assert result_columns["prod_code"]["pool_id"] == "pool_prod_code"
    assert result_columns["prod_code"]["action"] == "BIND_SECONDARY"
    assert result_columns["prod_code"]["is_join_only"] is False
    assert result_columns["id"]["action"] == "MARK_JOIN_ONLY"
    assert result_columns["id"]["ai_visible"] is False
    assert result_columns["id"]["is_join_only"] is True
    assert result_columns["biz_new_metric"]["action"] == "CREATE_NEW"

    # 校验落库结果：prod_code 复用 pool_prod_code 且为副映射，未新建同名新字段
    conn = get_meta_conn()
    try:
        prod_mapping = conn.execute(
            "SELECT m.pool_id, m.is_primary FROM meta_pool_mapping m "
            "WHERE m.obj_id = %s AND m.field_name = 'prod_code' "
            "ORDER BY m.mapping_id LIMIT 1",
            (OBJ_SNAPSHOT,),
        ).fetchone()
        assert prod_mapping is not None
        assert prod_mapping["pool_id"] == "pool_prod_code"
        assert bool(prod_mapping["is_primary"]) is False

        share_mapping = conn.execute(
            "SELECT m.pool_id, m.is_primary FROM meta_pool_mapping m "
            "WHERE m.obj_id = %s AND m.field_name = 'holding_share' "
            "ORDER BY m.mapping_id LIMIT 1",
            (OBJ_SNAPSHOT,),
        ).fetchone()
        assert share_mapping is not None
        assert share_mapping["pool_id"] == "pool_holding_share"
        assert bool(share_mapping["is_primary"]) is False

        local_pools = {
            row["pool_id"]: row
            for row in conn.execute(
                "SELECT * FROM meta_field_pool WHERE owner_object_id = %s "
                "ORDER BY pool_id",
                (OBJ_SNAPSHOT,),
            ).fetchall()
        }
        assert len(local_pools) == 2
        join_only_pool = next(
            (row for row in local_pools.values() if bool(row["is_join_only"])),
            None,
        )
        assert join_only_pool is not None
        assert bool(join_only_pool["ai_visible"]) is False
        assert join_only_pool["scope_type"] == "LOCAL_FIELD"
        assert join_only_pool["column_comment"] == "技术主键"

        new_pool = next(
            (row for row in local_pools.values() if not bool(row["is_join_only"])),
            None,
        )
        assert new_pool is not None
        assert bool(new_pool["ai_visible"]) is True
        assert new_pool["pool_id"] == result_columns["biz_new_metric"]["pool_id"]
    finally:
        conn.close()

    # 支持在语义字段上切换 ai_visible / is_join_only / group_id
    new_pool_id = result_columns["biz_new_metric"]["pool_id"]
    toggle_off = client.put(
        f"/api/v1/meta/pools/{new_pool_id}",
        json={"ai_visible": False, "group_id": "grp_prod_val"},
    )
    assert toggle_off.status_code == 200, toggle_off.text
    assert toggle_off.json()["ai_visible"] is False
    assert toggle_off.json()["group_id"] == "grp_prod_val"

    toggle_join = client.put(
        f"/api/v1/meta/pools/{new_pool_id}",
        json={"is_join_only": True},
    )
    assert toggle_join.status_code == 200, toggle_join.text
    assert toggle_join.json()["is_join_only"] is True
    assert toggle_join.json()["ai_visible"] is False

    toggle_on = client.put(
        f"/api/v1/meta/pools/{new_pool_id}",
        json={"ai_visible": True, "is_join_only": False},
    )
    assert toggle_on.status_code == 200, toggle_on.text
    assert toggle_on.json()["ai_visible"] is True
    assert toggle_on.json()["is_join_only"] is False

    # 重复执行同动作幂等：不再新建字段，副映射同步
    repeat = client.post(
        f"/api/v1/meta/objects/{OBJ_SNAPSHOT}/import-semantic-fields",
        json={"items": preview["columns"]},
    )
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["created_pools"] == 0

    # 挂载在 ent_trade_exec 下的逐笔成交对象：prod_code 推荐 MARK_JOIN_ONLY
    _create_test_object(
        client,
        OBJ_TRADE,
        "SELECT prod_code /*产品代码*/, prod_code AS exec_id /*成交编号*/, "
        "holding_share /*成交金额*/ FROM dws_prod_val_daily",
    )
    trade_bind = client.post(
        "/api/v1/assets/entities/ent_trade_exec/bindings",
        json={
            "object_id": OBJ_TRADE,
            "binding_role": "ANCHOR",
            "business_key_col": "exec_id",
            "grain_cols": ["exec_id"],
        },
    )
    assert trade_bind.status_code == 200, trade_bind.text

    trade_preview_resp = client.post(
        f"/api/v1/meta/objects/{OBJ_TRADE}/import-preview"
    )
    assert trade_preview_resp.status_code == 200, trade_preview_resp.text
    trade_columns = {
        item["physical_col"]: item
        for item in trade_preview_resp.json()["columns"]
    }
    assert trade_columns["prod_code"]["action"] == "MARK_JOIN_ONLY"
    assert trade_columns["prod_code"]["ai_visible"] is False
    assert trade_columns["prod_code"]["is_join_only"] is True
    assert "外键" in trade_columns["prod_code"]["reason"] or "业务键" in trade_columns["prod_code"]["reason"]
    assert trade_columns["exec_id"]["action"] == "CREATE_NEW"
    assert trade_columns["holding_share"]["action"] == "CREATE_NEW"

    trade_execute = client.post(
        f"/api/v1/meta/objects/{OBJ_TRADE}/import-semantic-fields",
        json={
            "items": [
                {"physical_col": "prod_code", "action": "MARK_JOIN_ONLY"},
            ]
        },
    )
    assert trade_execute.status_code == 200, trade_execute.text
    assert trade_execute.json()["join_only_count"] == 1
    trade_col = trade_execute.json()["columns"][0]
    assert trade_col["action"] == "MARK_JOIN_ONLY"
    assert trade_col["is_join_only"] is True
    assert trade_col["ai_visible"] is False

    # 非管理员不可调用预检/导入
    denied_preview = client.post(
        f"/api/v1/meta/objects/{OBJ_SNAPSHOT}/import-preview", headers=MGR_HEADERS
    )
    assert denied_preview.status_code == 403
    denied_import = client.post(
        f"/api/v1/meta/objects/{OBJ_SNAPSHOT}/import-semantic-fields",
        json={"items": []},
        headers=MGR_HEADERS,
    )
    assert denied_import.status_code == 403


# ---------------------------------------------------------------------------
# DoD 3：内部快照包含字段分组、业务规则与字段可见性标记
# ---------------------------------------------------------------------------


def test_internal_snapshot_contains_groups_rules_and_field_flags(
    prepared_stack: TestClient,
) -> None:
    client = prepared_stack
    internal_headers = {
        "X-Internal-Token": get_settings().INTERNAL_TOKEN,
    }

    created_rule = client.post(
        "/api/v1/assets/business-rules",
        json={
            "rule_id": "rule_p10a_snap",
            "rule_name": "快照验证口径",
            "rule_type": "TERM_CONVENTION",
            "domain_id": "dom_product",
            "trigger_keywords": ["快照口径"],
            "filter_expr_json": {"term": "SNAP_TEST"},
            "rule_prompt_text": "用于验证业务规则进入全量快照。",
        },
    )
    assert created_rule.status_code == 200, created_rule.text

    snapshot_resp = client.get("/internal/v1/meta/snapshot", headers=internal_headers)
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    snapshot = snapshot_resp.json()

    assert "field_groups" in snapshot
    assert "business_rules" in snapshot
    groups = {item["group_id"]: item for item in snapshot["field_groups"]}
    assert {"grp_prod_basic", "grp_prod_val", "grp_prod_risk"} <= set(groups)
    assert groups["grp_prod_val"]["entity_id"] == "ent_product"
    assert groups["grp_prod_val"]["trigger_keywords"] == ["估值", "净值", "持仓"]

    rules = {item["rule_id"]: item for item in snapshot["business_rules"]}
    assert {
        "rule_active_prod",
        "rule_latest_trade_date",
        "rule_ytd_convention",
        "rule_p10a_snap",
    } <= set(rules)
    assert rules["rule_active_prod"]["rule_type"] == "NAMED_FILTER"
    assert rules["rule_p10a_snap"]["rule_prompt_text"] == "用于验证业务规则进入全量快照。"

    fields = snapshot.get("fields") or snapshot["pools"]
    assert snapshot["fields"] == snapshot["pools"]
    field_map = {item["pool_id"]: item for item in fields}
    for pool_id in ("pool_prod_code", "pool_aum", "pool_max_drawdown"):
        field = field_map[pool_id]
        assert "group_id" in field
        assert "ai_visible" in field
        assert "is_join_only" in field
        assert isinstance(field["ai_visible"], bool)
        assert isinstance(field["is_join_only"], bool)
    assert field_map["pool_prod_code"]["group_id"] == "grp_prod_basic"
    assert field_map["pool_aum"]["group_id"] == "grp_prod_val"
    assert field_map["pool_max_drawdown"]["group_id"] == "grp_prod_risk"
    assert field_map["pool_prod_code"]["ai_visible"] is True
    assert field_map["pool_prod_code"]["is_join_only"] is False


# ---------------------------------------------------------------------------
# 接口整合：/api/v1/modelops/memories 与 /api/v1/meta/few-shots 兼容别名
# ---------------------------------------------------------------------------


def test_memories_and_few_shot_alias_interfaces(prepared_stack: TestClient) -> None:
    client = prepared_stack

    memories = client.get("/api/v1/modelops/memories")
    assert memories.status_code == 200, memories.text
    assert isinstance(memories.json(), list)

    memories_denied = client.get("/api/v1/modelops/memories", headers=MGR_HEADERS)
    assert memories_denied.status_code == 403

    few_shots = client.get("/api/v1/meta/few-shots")
    assert few_shots.status_code == 200, few_shots.text
    assert any(item["shot_id"] == "shot_prod_single_table" for item in few_shots.json())

    created = client.post(
        "/api/v1/meta/few-shots",
        json={
            "shot_id": TEMP_SHOT_ID,
            "domain_id": "dom_product",
            "question": "Phase10A 兼容别名样例问题",
            "dsl_json": {"select": [], "limit": 10},
            "note": "Phase10A Task2",
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["shot_id"] == TEMP_SHOT_ID

    updated = client.put(
        f"/api/v1/meta/few-shots/{TEMP_SHOT_ID}",
        json={"note": "已更新备注"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["note"] == "已更新备注"

    modelops_alias = client.get("/api/v1/modelops/few-shots")
    assert modelops_alias.status_code == 200, modelops_alias.text
    assert any(item["shot_id"] == TEMP_SHOT_ID for item in modelops_alias.json())

    deleted = client.delete(f"/api/v1/meta/few-shots/{TEMP_SHOT_ID}")
    assert deleted.status_code == 200, deleted.text
    assert not any(
        item["shot_id"] == TEMP_SHOT_ID
        for item in client.get("/api/v1/meta/few-shots").json()
    )
