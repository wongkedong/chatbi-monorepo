"""元数据管理 API 路由：语义字段、数据对象、映射、关联边与 Phase 2A 配置 CRUD。"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from app.models.meta import (
    BatchCreatePoolsRequest,
    BatchCreatePoolsResponse,
    DataObjectCreate,
    DatasourceCreate,
    DatasourceOut,
    DatasourceTestResponse,
    DatasourceUpdate,
    DataObjectOut,
    DataObjectUpdate,
    DeleteResponse,
    DomainCreate,
    DomainOut,
    DomainUpdate,
    DryRunRequest,
    DryRunResponse,
    EdgeCreate,
    EdgeOut,
    EdgeUpdate,
    EntityConfigCreate,
    EntityConfigOut,
    EntityConfigUpdate,
    FewShotCreate,
    FewShotOut,
    FewShotUpdate,
    FieldPoolCreate,
    FieldPoolOut,
    FieldPoolUpdate,
    InspectAndExpandSqlRequest,
    InspectAndExpandSqlResponse,
    MappingCreate,
    MappingOut,
    RlsRuleCreate,
    RlsRuleOut,
    RlsRuleUpdate,
    SemanticFieldImportPreviewResponse,
    SemanticFieldImportResponse,
    SyncAIResponse,
)
from app.db import redis_client
from app.security.auth import AuthUser, get_current_user, require_roles
from app.services import meta_service
from app.services.meta_service import MetaNotFoundError, MetaValidationError


def _guard_meta_access(
    request: Request,
    current_user: AuthUser = Depends(get_current_user),
) -> AuthUser:
    """元数据接口统一鉴权：读接口任意登录用户可访问，写接口强制 ADMIN。"""
    if request.method.upper() not in {"GET", "HEAD", "OPTIONS"} and not current_user.has_role("ADMIN"):
        raise HTTPException(
            status_code=403,
            detail=f"权限不足：仅 ADMIN 角色可执行元数据写操作（当前角色 {current_user.role_scope() or 'NONE'}）",
        )
    return current_user


router = APIRouter(
    prefix="/api/v1/meta",
    tags=["meta"],
    dependencies=[Depends(_guard_meta_access)],
)


def _call(service_func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """统一将服务层异常转换为 HTTP 404 / 400。"""
    try:
        return service_func(*args, **kwargs)
    except MetaNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MetaValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _sync_ai_index() -> None:
    """元数据变更后异步通知 cokeai 刷新全量快照索引。"""
    await meta_service.notify_ai_index_changed()


# ----------------------------- 语义字段 -----------------------------


@router.get("/pools", response_model=list[FieldPoolOut])
def list_pools() -> list[dict]:
    return _call(meta_service.list_pools)


@router.post("/pools", response_model=FieldPoolOut)
async def create_pool(payload: FieldPoolCreate) -> dict:
    result = _call(meta_service.create_pool, payload)
    await _sync_ai_index()
    return result


@router.put("/pools/{pool_id}", response_model=FieldPoolOut)
async def update_pool(pool_id: str, payload: FieldPoolUpdate) -> dict:
    result = _call(meta_service.update_pool, pool_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/pools/{pool_id}", response_model=DeleteResponse)
async def delete_pool(pool_id: str) -> DeleteResponse:
    _call(meta_service.delete_pool, pool_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"语义字段 {pool_id} 已删除")


# ----------------------------- 数据对象 -----------------------------


@router.get("/objects", response_model=list[DataObjectOut])
def list_objects() -> list[dict]:
    return _call(meta_service.list_objects)


@router.post("/objects/dry-run", response_model=DryRunResponse)
def dry_run_object(payload: DryRunRequest) -> DryRunResponse:
    result = meta_service.dry_run_sql(payload.resolved_sql, payload.datasource_id)
    return DryRunResponse(**result)


@router.post(
    "/objects/batch-create-pools",
    response_model=BatchCreatePoolsResponse,
    dependencies=[Depends(require_roles(["ADMIN"]))],
)
async def batch_create_pools(payload: BatchCreatePoolsRequest) -> dict:
    """Dry-Run 物理列一键批量建池并建立映射（仅 ADMIN）。"""
    result = _call(meta_service.batch_create_pools, payload)
    await _sync_ai_index()
    return result


@router.post(
    "/objects/inspect-and-expand-sql",
    response_model=InspectAndExpandSqlResponse,
    dependencies=[Depends(require_roles(["ADMIN"]))],
)
def inspect_and_expand_sql(payload: InspectAndExpandSqlRequest) -> dict:
    """三方言 SELECT * 拦截检查与带列注释的显式投影展开（仅 ADMIN）。"""
    return _call(
        meta_service.inspect_and_expand_sql,
        payload.datasource_id,
        payload.sql_definition,
    )


@router.post(
    "/objects/{object_id}/import-preview",
    response_model=SemanticFieldImportPreviewResponse,
    dependencies=[Depends(require_roles(["ADMIN"]))],
)
def preview_semantic_import(object_id: str) -> dict:
    """扫描物理对象全部列并返回智能推荐动作（BIND_SECONDARY / MARK_JOIN_ONLY / CREATE_NEW）。"""
    return _call(meta_service.preview_semantic_import, object_id)


@router.post(
    "/objects/{object_id}/import-semantic-fields",
    response_model=SemanticFieldImportResponse,
    dependencies=[Depends(require_roles(["ADMIN"]))],
)
async def import_semantic_fields(
    object_id: str, payload: Any = Body(default=None)
) -> dict:
    """将数据对象显式 SQL 的输出列一键导入/同步为 LOCAL_FIELD 语义字段与映射。

    支持可选请求体按前端确认动作（BIND_SECONDARY / MARK_JOIN_ONLY / CREATE_NEW）一次性落地，
    并可在语义字段上切换 ai_visible 与 is_join_only；不传请求体时保持旧版全量创建行为。
    """
    result = _call(meta_service.import_semantic_fields, object_id, payload)
    await _sync_ai_index()
    return result


@router.post("/objects", response_model=DataObjectOut)
async def create_object(payload: DataObjectCreate) -> dict:
    result = _call(meta_service.create_object, payload)
    await _sync_ai_index()
    return result


@router.put("/objects/{obj_id}", response_model=DataObjectOut)
async def update_object(obj_id: str, payload: DataObjectUpdate) -> dict:
    result = _call(meta_service.update_object, obj_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/objects/{obj_id}", response_model=DeleteResponse)
async def delete_object(obj_id: str) -> DeleteResponse:
    _call(meta_service.delete_object, obj_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"数据对象 {obj_id} 已删除")


# ----------------------------- 映射 -----------------------------


@router.get("/mappings", response_model=list[MappingOut])
def list_mappings() -> list[dict]:
    return _call(meta_service.list_mappings)


@router.post("/mappings", response_model=MappingOut)
async def create_mapping(payload: MappingCreate) -> dict:
    result = _call(meta_service.create_mapping, payload)
    await _sync_ai_index()
    return result


@router.delete("/mappings/{mapping_id}", response_model=DeleteResponse)
async def delete_mapping(mapping_id: int) -> DeleteResponse:
    _call(meta_service.delete_mapping, mapping_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"映射 {mapping_id} 已删除")


# ----------------------------- 关联拓扑边 -----------------------------


@router.get("/edges", response_model=list[EdgeOut])
def list_edges() -> list[dict]:
    return _call(meta_service.list_edges)


@router.post("/edges", response_model=EdgeOut)
async def create_edge(payload: EdgeCreate) -> dict:
    result = _call(meta_service.create_edge, payload)
    await _sync_ai_index()
    return result


@router.put("/edges/{edge_id}", response_model=EdgeOut)
async def update_edge(edge_id: int, payload: EdgeUpdate) -> dict:
    result = _call(meta_service.update_edge, edge_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/edges/{edge_id}", response_model=DeleteResponse)
async def delete_edge(edge_id: int) -> DeleteResponse:
    _call(meta_service.delete_edge, edge_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"关联边 {edge_id} 已删除")


# ----------------------------- 数据对象关系兼容别名（Phase 5B 契约） -----------------------------


@router.get("/relations", response_model=list[EdgeOut])
def list_relations() -> list[dict]:
    return _call(meta_service.list_edges)


@router.post("/relations", response_model=EdgeOut)
async def create_relation(payload: EdgeCreate) -> dict:
    result = _call(meta_service.create_edge, payload)
    await _sync_ai_index()
    return result


@router.put("/relations/{edge_id}", response_model=EdgeOut)
async def update_relation(edge_id: int, payload: EdgeUpdate) -> dict:
    result = _call(meta_service.update_edge, edge_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/relations/{edge_id}", response_model=DeleteResponse)
async def delete_relation(edge_id: int) -> DeleteResponse:
    _call(meta_service.delete_edge, edge_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"关联关系 {edge_id} 已删除")


# ----------------------------- 手动触发 AI 全量索引同步 -----------------------------


@router.post("/sync-ai", response_model=SyncAIResponse)
async def sync_ai_index() -> SyncAIResponse:
    """手动触发 cokeai 全量快照与 ES 实体索引同步。"""
    ok = await meta_service.notify_ai_index_changed()
    return SyncAIResponse(
        success=ok,
        message="AI 索引全量同步已触发" if ok else "AI 索引同步失败，请检查 cokeai/ES 服务状态",
    )


# ----------------------------- 业务域 -----------------------------


@router.get("/domains", response_model=list[DomainOut])
def list_domains() -> list[dict]:
    return _call(meta_service.list_domains)


@router.post("/domains", response_model=DomainOut)
async def create_domain(payload: DomainCreate) -> dict:
    result = _call(meta_service.create_domain, payload)
    await _sync_ai_index()
    return result


@router.put("/domains/{domain_id}", response_model=DomainOut)
async def update_domain(domain_id: str, payload: DomainUpdate) -> dict:
    result = _call(meta_service.update_domain, domain_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/domains/{domain_id}", response_model=DeleteResponse)
async def delete_domain(domain_id: str) -> DeleteResponse:
    _call(meta_service.delete_domain, domain_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"业务域 {domain_id} 已删除")


# ----------------------------- 动态 Few-Shot -----------------------------


@router.get("/few-shots", response_model=list[FewShotOut])
def list_few_shots(
    domain_id: str | None = Query(default=None),
) -> list[dict]:
    return _call(meta_service.list_few_shots, domain_id)


@router.post("/few-shots", response_model=FewShotOut)
async def create_few_shot(payload: FewShotCreate) -> dict:
    result = _call(meta_service.create_few_shot, payload)
    await _sync_ai_index()
    return result


@router.put("/few-shots/{shot_id}", response_model=FewShotOut)
async def update_few_shot(shot_id: str, payload: FewShotUpdate) -> dict:
    result = _call(meta_service.update_few_shot, shot_id, payload)
    await _sync_ai_index()
    return result


@router.delete("/few-shots/{shot_id}", response_model=DeleteResponse)
async def delete_few_shot(shot_id: str) -> DeleteResponse:
    _call(meta_service.delete_few_shot, shot_id)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"Few-Shot 样例 {shot_id} 已删除")


# ----------------------------- 实体索引配置 -----------------------------


@router.get("/entities", response_model=list[EntityConfigOut])
def list_entity_configs() -> list[dict]:
    return _call(meta_service.list_entity_configs)


@router.post("/entities", response_model=EntityConfigOut)
async def create_entity_config(payload: EntityConfigCreate) -> dict:
    result = _call(meta_service.create_entity_config, payload)
    await _sync_ai_index()
    return result


@router.put("/entities/{entity_index_key}", response_model=EntityConfigOut)
async def update_entity_config(
    entity_index_key: str, payload: EntityConfigUpdate
) -> dict:
    result = _call(meta_service.update_entity_config, entity_index_key, payload)
    await _sync_ai_index()
    return result


@router.delete("/entities/{entity_index_key}", response_model=DeleteResponse)
async def delete_entity_config(entity_index_key: str) -> DeleteResponse:
    _call(meta_service.delete_entity_config, entity_index_key)
    await _sync_ai_index()
    return DeleteResponse(success=True, message=f"实体索引配置 {entity_index_key} 已删除")


# ----------------------------- 多数据源管理（Phase 2B） -----------------------------


@router.get("/datasources", response_model=list[DatasourceOut])
def list_datasources() -> list[dict]:
    return _call(meta_service.list_datasources)


@router.post("/datasources", response_model=DatasourceOut)
def create_datasource(payload: DatasourceCreate) -> dict:
    return _call(meta_service.create_datasource, payload)


@router.post("/datasources/{ds_id}/test", response_model=DatasourceTestResponse)
def test_datasource_connection(ds_id: str) -> dict:
    return _call(meta_service.test_datasource_connection, ds_id)


@router.get("/datasources/{ds_id}", response_model=DatasourceOut)
def get_datasource(ds_id: str) -> dict:
    return _call(meta_service.get_datasource, ds_id)


@router.put("/datasources/{ds_id}", response_model=DatasourceOut)
def update_datasource(ds_id: str, payload: DatasourceUpdate) -> dict:
    return _call(meta_service.update_datasource, ds_id, payload)


@router.delete("/datasources/{ds_id}", response_model=DeleteResponse)
def delete_datasource(ds_id: str) -> DeleteResponse:
    _call(meta_service.delete_datasource, ds_id)
    return DeleteResponse(success=True, message=f"数据源 {ds_id} 已删除")


# ----------------------------- 通用 RLS 规则（Phase 2B） -----------------------------


@router.get("/rls-rules", response_model=list[RlsRuleOut])
def list_rls_rules() -> list[dict]:
    return _call(meta_service.list_rls_rules)


@router.post("/rls-rules", response_model=RlsRuleOut)
def create_rls_rule(payload: RlsRuleCreate) -> dict:
    return _call(meta_service.create_rls_rule, payload)


@router.get("/rls-rules/{rule_key}", response_model=RlsRuleOut)
def get_rls_rule(rule_key: str) -> dict:
    return _call(meta_service.get_rls_rule, rule_key)


@router.put("/rls-rules/{rule_key}", response_model=RlsRuleOut)
def update_rls_rule(rule_key: str, payload: RlsRuleUpdate) -> dict:
    return _call(meta_service.update_rls_rule, rule_key, payload)


@router.delete("/rls-rules/{rule_key}", response_model=DeleteResponse)
def delete_rls_rule(rule_key: str) -> DeleteResponse:
    _call(meta_service.delete_rls_rule, rule_key)
    return DeleteResponse(success=True, message=f"RLS 规则 {rule_key} 已删除")
