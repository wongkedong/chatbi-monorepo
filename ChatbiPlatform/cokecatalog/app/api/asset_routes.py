"""Phase 7A 数据资产管理 API：业务实体、1:N 挂载绑定与实体关系白名单。

所有 ``/api/v1/assets/*`` 接口强制仅 ``ADMIN`` 角色可访问。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.models.assets import (
    BusinessRuleCreate,
    BusinessRuleOut,
    BusinessRuleUpdate,
    DictPhysicalOverrideOut,
    DictionaryItemOut,
    DictionaryOut,
    DictionaryTranslationPreview,
    EntityBindingCreate,
    EntityBindingOut,
    EntityBindingUpdate,
    EntityCreate,
    EntityOut,
    EntityRelationCreate,
    EntityRelationOut,
    EntityRelationUpdate,
    EntityUpdate,
    FieldGroupCreate,
    FieldGroupOut,
    FieldGroupUpdate,
    MasterAliasOut,
    MasterValueSourceOut,
)
from app.models.meta import DeleteResponse
from app.security.auth import require_roles
from app.services import (
    business_rule_service,
    dictionary_service,
    entity_service,
    master_value_service,
    meta_service,
)
from app.services.master_value_service import MasterValueSyncError

router = APIRouter(
    prefix="/api/v1/assets",
    tags=["assets"],
    dependencies=[Depends(require_roles(["ADMIN"]))],
)


def _call(service_func: Any, *args: Any, **kwargs: Any) -> Any:
    """统一将服务层异常转换为 HTTP 400 / 404 / 502。"""
    try:
        return service_func(*args, **kwargs)
    except HTTPException as exc:
        raise exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MasterValueSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _sync_ai_index() -> None:
    """资产本体变更后通知 cokeai 刷新全量快照索引（失败不阻断写入）。"""
    await meta_service.notify_ai_index_changed()


# ---------------------------------------------------------------------------
# 业务实体 CRUD 与按数据源分桶视图
# ---------------------------------------------------------------------------


@router.get("/entities", response_model=list[EntityOut])
def list_entities(include_inactive: bool = Query(default=False)) -> list[dict[str, Any]]:
    return _call(entity_service.list_entities, include_inactive)


@router.post("/entities", response_model=EntityOut)
async def create_entity(payload: EntityCreate) -> dict[str, Any]:
    result = _call(entity_service.create_entity, payload)
    await _sync_ai_index()
    return result


@router.get("/entities/{entity_id}", response_model=EntityOut)
def get_entity(entity_id: str) -> dict[str, Any]:
    return _call(entity_service.get_entity, entity_id)


@router.put("/entities/{entity_id}", response_model=EntityOut)
async def update_entity(entity_id: str, payload: EntityUpdate) -> dict[str, Any]:
    result = _call(entity_service.update_entity, entity_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/entities/{entity_id}", response_model=DeleteResponse)
async def delete_entity(entity_id: str) -> DeleteResponse:
    _call(entity_service.delete_entity, entity_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"业务实体 {entity_id} 已删除")


# ---------------------------------------------------------------------------
# 实体下字段分组 CRUD（GET/POST/PUT/DELETE）
# ---------------------------------------------------------------------------


@router.get("/entities/{entity_id}/groups", response_model=list[FieldGroupOut])
def list_field_groups(entity_id: str) -> list[dict[str, Any]]:
    return _call(entity_service.list_field_groups, entity_id)


@router.post("/entities/{entity_id}/groups", response_model=FieldGroupOut)
async def create_field_group(
    entity_id: str, payload: FieldGroupCreate
) -> dict[str, Any]:
    result = _call(entity_service.create_field_group, entity_id, payload)
    await _sync_ai_index()
    return result


@router.put("/entities/{entity_id}/groups/{group_id}", response_model=FieldGroupOut)
async def update_field_group(
    entity_id: str, group_id: str, payload: FieldGroupUpdate
) -> dict[str, Any]:
    result = _call(entity_service.update_field_group, entity_id, group_id, payload)
    await _sync_ai_index()
    return result


@router.put("/entities/{entity_id}/groups", response_model=FieldGroupOut)
async def update_field_group_by_payload(
    entity_id: str,
    payload: dict[str, Any],
    group_id: str | None = Query(default=None),
) -> dict[str, Any]:
    target_group_id = group_id or payload.get("group_id")
    if not target_group_id:
        raise HTTPException(status_code=400, detail="group_id 不能为空")
    result = _call(
        entity_service.update_field_group, entity_id, str(target_group_id), payload
    )
    await _sync_ai_index()
    return result


@router.delete(
    "/entities/{entity_id}/groups/{group_id}", response_model=DeleteResponse
)
async def delete_field_group(entity_id: str, group_id: str) -> DeleteResponse:
    _call(entity_service.delete_field_group, entity_id, group_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"字段分组 {group_id} 已删除")


@router.delete("/entities/{entity_id}/groups", response_model=DeleteResponse)
async def delete_field_group_by_query(
    entity_id: str, group_id: str = Query(..., min_length=1)
) -> DeleteResponse:
    _call(entity_service.delete_field_group, entity_id, group_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"字段分组 {group_id} 已删除")


# ---------------------------------------------------------------------------
# 1:N 实体-物理对象挂载绑定
# ---------------------------------------------------------------------------


@router.get("/entities/{entity_id}/bindings", response_model=list[EntityBindingOut])
def list_entity_bindings(entity_id: str) -> list[dict[str, Any]]:
    _call(entity_service.get_entity, entity_id)
    return _call(entity_service.list_bindings, entity_id)


@router.post("/entities/{entity_id}/bindings", response_model=EntityBindingOut)
async def create_entity_binding(
    entity_id: str, payload: EntityBindingCreate
) -> dict[str, Any]:
    result = _call(entity_service.create_binding, entity_id, payload)
    await _sync_ai_index()
    return result


@router.put(
    "/entities/{entity_id}/bindings/{binding_id}", response_model=EntityBindingOut
)
async def update_entity_binding(
    entity_id: str, binding_id: int, payload: EntityBindingUpdate
) -> dict[str, Any]:
    result = _call(entity_service.update_binding, entity_id, binding_id, payload)
    await _sync_ai_index()
    return result


@router.delete(
    "/entities/{entity_id}/bindings/{binding_id}", response_model=DeleteResponse
)
async def delete_entity_binding(entity_id: str, binding_id: int) -> DeleteResponse:
    _call(entity_service.delete_binding, entity_id, binding_id)
    await _sync_ai_index()
    return DeleteResponse(
        success=True, message=f"绑定记录 {binding_id} 已解绑（实体 {entity_id}）"
    )


@router.delete("/entities/{entity_id}/bindings", response_model=DeleteResponse)
async def delete_entity_binding_by_query(
    entity_id: str, binding_id: int = Query(..., ge=1)
) -> DeleteResponse:
    _call(entity_service.delete_binding, entity_id, binding_id)
    await _sync_ai_index()
    return DeleteResponse(
        success=True, message=f"绑定记录 {binding_id} 已解绑（实体 {entity_id}）"
    )


# ---------------------------------------------------------------------------
# 业务实体关系白名单 CRUD
# ---------------------------------------------------------------------------


@router.get("/entity-relations", response_model=list[EntityRelationOut])
def list_entity_relations(
    source_entity_id: str | None = Query(default=None),
    target_entity_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call(
        entity_service.list_relations,
        source_entity_id=source_entity_id,
        target_entity_id=target_entity_id,
    )


@router.post("/entity-relations", response_model=EntityRelationOut)
async def create_entity_relation(payload: EntityRelationCreate) -> dict[str, Any]:
    result = _call(entity_service.create_relation, payload)
    await _sync_ai_index()
    return result


@router.get("/entity-relations/{relation_id}", response_model=EntityRelationOut)
def get_entity_relation(relation_id: str) -> dict[str, Any]:
    return _call(entity_service.get_relation, relation_id)


@router.put("/entity-relations/{relation_id}", response_model=EntityRelationOut)
@router.patch("/entity-relations/{relation_id}", response_model=EntityRelationOut)
async def update_entity_relation(
    relation_id: str, payload: EntityRelationUpdate
) -> dict[str, Any]:
    result = _call(entity_service.update_relation, relation_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/entity-relations/{relation_id}", response_model=DeleteResponse)
async def delete_entity_relation(relation_id: str) -> DeleteResponse:
    _call(entity_service.delete_relation, relation_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"业务实体关系 {relation_id} 已删除")


# ---------------------------------------------------------------------------
# 业务口径与规则 CRUD（第 7 个资产模块）
# ---------------------------------------------------------------------------


@router.get("/business-rules", response_model=list[BusinessRuleOut])
def list_business_rules(
    rule_type: str | None = Query(default=None),
    domain_id: str | None = Query(default=None),
    entity_id: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call(
        business_rule_service.list_business_rules,
        rule_type=rule_type,
        domain_id=domain_id,
        entity_id=entity_id,
        is_active=is_active,
    )


@router.post("/business-rules", response_model=BusinessRuleOut)
async def create_business_rule(payload: BusinessRuleCreate) -> dict[str, Any]:
    result = _call(business_rule_service.create_business_rule, payload)
    await _sync_ai_index()
    return result


@router.get("/business-rules/{rule_id}", response_model=BusinessRuleOut)
def get_business_rule(rule_id: str) -> dict[str, Any]:
    return _call(business_rule_service.get_business_rule, rule_id)


@router.put("/business-rules/{rule_id}", response_model=BusinessRuleOut)
@router.patch("/business-rules/{rule_id}", response_model=BusinessRuleOut)
async def update_business_rule(
    rule_id: str, payload: BusinessRuleUpdate
) -> dict[str, Any]:
    result = _call(business_rule_service.update_business_rule, rule_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/business-rules/{rule_id}", response_model=DeleteResponse)
async def delete_business_rule(rule_id: str) -> DeleteResponse:
    _call(business_rule_service.delete_business_rule, rule_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"业务口径规则 {rule_id} 已删除")


# ---------------------------------------------------------------------------
# 标准字典（含同义词、分源/分对象物理值覆盖与正反向翻译预览）
# ---------------------------------------------------------------------------


@router.get("/dictionaries", response_model=list[DictionaryOut])
def list_dictionaries() -> list[dict[str, Any]]:
    return _call(dictionary_service.list_dictionaries)


@router.post("/dictionaries", response_model=DictionaryOut)
async def create_dictionary(payload: dict[str, Any]) -> dict[str, Any]:
    result = _call(dictionary_service.create_dictionary, payload)
    await _sync_ai_index()
    return result


@router.get("/dictionaries/{dict_id}", response_model=DictionaryOut)
def get_dictionary(dict_id: str) -> dict[str, Any]:
    return _call(dictionary_service.get_dictionary, dict_id)


@router.put("/dictionaries/{dict_id}", response_model=DictionaryOut)
async def update_dictionary(dict_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    result = _call(dictionary_service.update_dictionary, dict_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/dictionaries/{dict_id}", response_model=DeleteResponse)
async def delete_dictionary(dict_id: str) -> DeleteResponse:
    _call(dictionary_service.delete_dictionary, dict_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"标准字典 {dict_id} 已删除")


@router.post(
    "/dictionaries/{dict_id}/preview", response_model=DictionaryTranslationPreview
)
def preview_dictionary_translation(
    dict_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    text_or_code = (
        payload.get("text_or_code")
        or payload.get("text")
        or payload.get("input")
        or payload.get("input_text")
        or ""
    )
    return _call(
        dictionary_service.preview_translation,
        dict_id,
        str(text_or_code),
        payload.get("datasource_id") or payload.get("ds_id"),
        payload.get("object_id"),
    )


@router.get(
    "/dictionaries/{dict_id}/items", response_model=list[DictionaryItemOut]
)
def list_dictionary_items(dict_id: str) -> list[dict[str, Any]]:
    return _call(dictionary_service.list_items, dict_id)


@router.post("/dictionaries/{dict_id}/items", response_model=DictionaryItemOut)
async def create_dictionary_item(
    dict_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(dictionary_service.create_item, dict_id, payload)
    await _sync_ai_index()
    return result


@router.put(
    "/dictionaries/{dict_id}/items/{item_id}", response_model=DictionaryItemOut
)
async def update_dictionary_item(
    dict_id: str, item_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(
        dictionary_service.update_item, item_id, payload, dict_id=dict_id
    )
    await _sync_ai_index()
    return result


@router.delete(
    "/dictionaries/{dict_id}/items/{item_id}", response_model=DeleteResponse
)
async def delete_dictionary_item(dict_id: str, item_id: int) -> DeleteResponse:
    _call(dictionary_service.delete_item, item_id, dict_id=dict_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"字典项 {item_id} 已删除")


@router.get(
    "/dictionaries/{dict_id}/items/{item_id}/overrides",
    response_model=list[DictPhysicalOverrideOut],
)
def list_dictionary_item_overrides(
    dict_id: str, item_id: int
) -> list[dict[str, Any]]:
    _call(dictionary_service.get_item, item_id, dict_id)
    return _call(dictionary_service.list_overrides, item_id)


@router.post(
    "/dictionaries/{dict_id}/items/{item_id}/overrides",
    response_model=DictPhysicalOverrideOut,
)
async def create_dictionary_item_override(
    dict_id: str, item_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(
        dictionary_service.create_override, item_id, payload, dict_id=dict_id
    )
    await _sync_ai_index()
    return result


@router.put(
    "/dictionaries/{dict_id}/items/{item_id}/overrides/{override_id}",
    response_model=DictPhysicalOverrideOut,
)
async def update_dictionary_item_override(
    dict_id: str, item_id: int, override_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(
        dictionary_service.update_override,
        override_id,
        payload,
        item_id=item_id,
        dict_id=dict_id,
    )
    await _sync_ai_index()
    return result


@router.delete(
    "/dictionaries/{dict_id}/items/{item_id}/overrides/{override_id}",
    response_model=DeleteResponse,
)
async def delete_dictionary_item_override(
    dict_id: str, item_id: int, override_id: int
) -> DeleteResponse:
    _call(
        dictionary_service.delete_override,
        override_id,
        item_id=item_id,
        dict_id=dict_id,
    )
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"物理值覆盖 {override_id} 已删除")


# ---------------------------------------------------------------------------
# 主数据值索引源与企业别名
# ---------------------------------------------------------------------------


@router.get("/master-values/aliases", response_model=list[MasterAliasOut])
def list_master_aliases(
    entity_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call(master_value_service.list_aliases, entity_id)


@router.post("/master-values/aliases", response_model=MasterAliasOut)
async def create_master_alias(payload: dict[str, Any]) -> dict[str, Any]:
    result = _call(master_value_service.create_alias, payload)
    await _sync_ai_index()
    return result


@router.post("/master-values/aliases/batch")
async def batch_import_master_aliases(payload: dict[str, Any]) -> dict[str, Any]:
    result = _call(master_value_service.batch_import_aliases, payload)
    await _sync_ai_index()
    return result


@router.put("/master-values/aliases/{alias_id}", response_model=MasterAliasOut)
async def update_master_alias(
    alias_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(master_value_service.update_alias, alias_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/master-values/aliases/{alias_id}", response_model=DeleteResponse)
async def delete_master_alias(alias_id: int) -> DeleteResponse:
    _call(master_value_service.delete_alias, alias_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"企业别名 {alias_id} 已删除")


@router.get("/master-values/sources", response_model=list[MasterValueSourceOut])
def list_master_sources(
    entity_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call(master_value_service.list_sources, entity_id)


@router.post("/master-values/sources", response_model=MasterValueSourceOut)
async def create_master_source(payload: dict[str, Any]) -> dict[str, Any]:
    result = _call(master_value_service.create_source, payload)
    await _sync_ai_index()
    return result


@router.post("/master-values/sources/{source_id}/sync")
async def sync_master_source(source_id: str) -> dict[str, Any]:
    result = _call(master_value_service.sync_master_source_to_es, source_id)
    await _sync_ai_index()
    return result


@router.get("/master-values/sources/{source_id}", response_model=MasterValueSourceOut)
def get_master_source(source_id: str) -> dict[str, Any]:
    return _call(master_value_service.get_source, source_id)


@router.put("/master-values/sources/{source_id}", response_model=MasterValueSourceOut)
async def update_master_source(
    source_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(master_value_service.update_source, source_id, payload)
    await _sync_ai_index()
    return result


@router.delete(
    "/master-values/sources/{source_id}", response_model=DeleteResponse
)
async def delete_master_source(source_id: str) -> DeleteResponse:
    _call(master_value_service.delete_source, source_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"主数据值源 {source_id} 已删除")


# 兼容总纲简述路径：/master-values/{source_id}/sync 与 /master-values/{source_id}
@router.post("/master-values/{source_id}/sync")
async def sync_master_source_short_path(source_id: str) -> dict[str, Any]:
    result = _call(master_value_service.sync_master_source_to_es, source_id)
    await _sync_ai_index()
    return result


@router.get("/master-values", response_model=list[MasterValueSourceOut])
def list_master_sources_short_path(
    entity_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call(master_value_service.list_sources, entity_id)


@router.post("/master-values", response_model=MasterValueSourceOut)
async def create_master_source_short_path(payload: dict[str, Any]) -> dict[str, Any]:
    result = _call(master_value_service.create_source, payload)
    await _sync_ai_index()
    return result


@router.get("/master-values/{source_id}", response_model=MasterValueSourceOut)
def get_master_source_short_path(source_id: str) -> dict[str, Any]:
    return _call(master_value_service.get_source, source_id)


@router.put("/master-values/{source_id}", response_model=MasterValueSourceOut)
async def update_master_source_short_path(
    source_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    result = _call(master_value_service.update_source, source_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/master-values/{source_id}", response_model=DeleteResponse)
async def delete_master_source_short_path(source_id: str) -> DeleteResponse:
    _call(master_value_service.delete_source, source_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"主数据值源 {source_id} 已删除")
