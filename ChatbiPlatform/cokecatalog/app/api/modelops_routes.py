"""Phase 3B-2 ModelOps API 路由（仅 ADMIN 角色可访问）。

覆盖：
- 审计日志 Bad Case 的 DSL 干跑校验与在线标注 / 一键沉淀；
- 黄金标注集 CRUD 与带 PII 清洗的微调 JSONL 导出。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.models.meta import (
    DeleteResponse,
    FewShotCreate,
    FewShotOut,
    FewShotUpdate,
)
from app.models.modelops import (
    AbMetricsResponse,
    AnnotateAuditRequest,
    AnnotateAuditResponse,
    DslDryRunResponse,
    EvalRunDetailOut,
    EvalRunListResponse,
    EvalRunRequest,
    GoldenCaseCreate,
    GoldenCaseOut,
    GoldenCaseUpdate,
    ModelRouteCreate,
    ModelRouteOut,
    ModelRouteUpdate,
    ValidateDslRequest,
)
from app.security.auth import AuthUser, get_current_user, require_roles
from app.services import (
    annotation_service,
    evaluation_service,
    memory_feedback_service,
    meta_service,
    model_routing_service,
)
from app.services.annotation_service import (
    AnnotationNotFoundError,
    AnnotationValidationError,
)
from app.services.evaluation_service import (
    EvaluationNotFoundError,
    EvaluationValidationError,
)
from app.services.memory_feedback_service import (
    MemoryNotFoundError,
    MemoryValidationError,
)
from app.services.model_routing_service import (
    ModelRouteNotFoundError,
    ModelRouteValidationError,
)
from app.services.meta_service import MetaNotFoundError, MetaValidationError

router = APIRouter(
    prefix="/api/v1/modelops",
    tags=["modelops"],
    dependencies=[Depends(require_roles(["ADMIN"]))],
)


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(
        exc,
        (
            AnnotationNotFoundError,
            ModelRouteNotFoundError,
            EvaluationNotFoundError,
            MemoryNotFoundError,
            MetaNotFoundError,
        ),
    ):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(
        exc,
        (
            AnnotationValidationError,
            ModelRouteValidationError,
            EvaluationValidationError,
            MemoryValidationError,
            MetaValidationError,
        ),
    ):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# 审计日志 Bad Case 在线校正
# ---------------------------------------------------------------------------


@router.post("/audit/{audit_id}/validate-dsl", response_model=DslDryRunResponse)
def validate_audit_dsl(
    audit_id: str, payload: ValidateDslRequest | None = None
) -> dict[str, Any]:
    """修正 DSL 干跑校验与编译预览（仅编译，绝不执行或修改业务数仓）。"""
    body = payload or ValidateDslRequest()
    try:
        return annotation_service.validate_audit_dsl(
            audit_id,
            dsl_json=body.dsl_json,
            sample_user=body.sample_user or "admin",
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/audit/{audit_id}/annotate", response_model=AnnotateAuditResponse)
def annotate_audit(
    audit_id: str,
    payload: AnnotateAuditRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """保存审计日志标注，并可选沉淀至黄金标注集 / Few-Shot。"""
    try:
        return annotation_service.annotate_audit_log(
            audit_id, payload, current_user
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


# ---------------------------------------------------------------------------
# 多版本 / LoRA 模型路由 CRUD（变更自动热同步 cokeai）
# ---------------------------------------------------------------------------


@router.get("/routes", response_model=list[ModelRouteOut])
def list_model_routes() -> list[dict[str, Any]]:
    try:
        return model_routing_service.list_model_routes()
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/routes", response_model=ModelRouteOut)
async def create_model_route(payload: ModelRouteCreate) -> dict[str, Any]:
    try:
        created = model_routing_service.create_model_route(payload)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    await model_routing_service.notify_model_routes_changed()
    return created


@router.get("/routes/{route_id}", response_model=ModelRouteOut)
def get_model_route(route_id: str) -> dict[str, Any]:
    try:
        return model_routing_service.get_model_route(route_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.put("/routes/{route_id}", response_model=ModelRouteOut)
async def update_model_route(
    route_id: str, payload: ModelRouteUpdate
) -> dict[str, Any]:
    try:
        updated = model_routing_service.update_model_route(route_id, payload)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    await model_routing_service.notify_model_routes_changed()
    return updated


@router.delete("/routes/{route_id}", response_model=DeleteResponse)
async def delete_model_route(route_id: str) -> DeleteResponse:
    try:
        model_routing_service.delete_model_route(route_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    await model_routing_service.notify_model_routes_changed()
    return DeleteResponse(success=True, message=f"模型路由 {route_id} 已删除")


# ---------------------------------------------------------------------------
# 离线回归评测与线上 AB 指标聚合
# ---------------------------------------------------------------------------


@router.post("/eval/run", response_model=EvalRunDetailOut)
async def run_evaluation(
    payload: EvalRunRequest | None = None,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """对 VERIFIED 黄金用例执行批量回归评测并落库。"""
    body = payload or EvalRunRequest()
    try:
        return await evaluation_service.run_evaluation(body, current_user)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/eval/runs", response_model=EvalRunListResponse)
def list_evaluation_runs(
    model_version: str | None = Query(default=None),
    domain_id: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    try:
        return evaluation_service.list_eval_runs(
            model_version=model_version,
            domain_id=domain_id,
            limit=page_size,
            page=page,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/eval/runs/{eval_id}", response_model=EvalRunDetailOut)
def get_evaluation_run(eval_id: str) -> dict[str, Any]:
    try:
        return evaluation_service.get_evaluation_run(eval_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/ab-metrics", response_model=AbMetricsResponse)
def get_ab_metrics(
    days: int = Query(default=7, ge=1, le=90),
    domain_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """分模型版本 / Prompt 模式的请求量、成功率、点赞率、P50/P95 与 Token 节省率聚合。"""
    try:
        return model_routing_service.get_ab_metrics(
            days=days, domain_id=domain_id
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


# ---------------------------------------------------------------------------
# 黄金标注集 CRUD 与微调 JSONL 导出
# ---------------------------------------------------------------------------


@router.get("/golden", response_model=list[GoldenCaseOut])
def list_golden_cases(
    domain_id: str | None = Query(default=None),
    split: str | None = Query(default=None),
    status: str | None = Query(default=None),
    tag: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    try:
        return annotation_service.list_golden_cases(
            domain_id=domain_id, split=split, status=status, tag=tag
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/golden", response_model=GoldenCaseOut)
def create_golden_case(
    payload: GoldenCaseCreate,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        return annotation_service.create_golden_case(payload, current_user)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/golden/export-jsonl")
def export_golden_jsonl(
    domain_id: str | None = Query(default=None),
    split: str | None = Query(default=None),
    fmt: str = Query(default="openai"),
    format: str | None = Query(default=None),
    prompt_mode: str = Query(default="FULL"),
) -> StreamingResponse:
    """流式导出带 PII 清洗且与线上 Prompt 一致的微调 JSONL。"""
    export_fmt = format or fmt or "openai"
    try:
        stream = annotation_service.export_training_jsonl(
            domain_id=domain_id,
            split=split,
            fmt=export_fmt,
            prompt_mode=prompt_mode,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    filename = (
        f"golden_{(split or 'all').upper()}_"
        f"{str(prompt_mode).upper()}_{str(export_fmt).lower()}.jsonl"
    )
    return StreamingResponse(
        stream,
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/golden/{case_id}", response_model=GoldenCaseOut)
def get_golden_case(case_id: str) -> dict[str, Any]:
    try:
        return annotation_service.get_golden_case(case_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.put("/golden/{case_id}", response_model=GoldenCaseOut)
def update_golden_case(
    case_id: str, payload: GoldenCaseUpdate
) -> dict[str, Any]:
    try:
        return annotation_service.update_golden_case(case_id, payload)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.delete("/golden/{case_id}", response_model=DeleteResponse)
def delete_golden_case(case_id: str) -> DeleteResponse:
    try:
        annotation_service.delete_golden_case(case_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return DeleteResponse(success=True, message=f"黄金用例 {case_id} 已删除")


# ---------------------------------------------------------------------------
# Phase 8：脱敏 PENDING 记忆审核收件箱（强制 ADMIN 角色）
# ---------------------------------------------------------------------------


@router.get("/memories")
def list_memories(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """查询脱敏候选记忆列表（可按 PENDING / APPROVED / REJECTED 过滤）。"""
    try:
        return memory_feedback_service.list_memories(status=status, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/memories/{memory_id}")
def get_memory(memory_id: str) -> dict[str, Any]:
    """查询单条脱敏候选记忆详情。"""
    try:
        return memory_feedback_service.get_memory(memory_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/memories/{memory_id}/approve")
async def approve_memory(
    memory_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """一键转正候选记忆写入 meta_few_shot 并热刷新 cokeai 内存索引。"""
    try:
        return await memory_feedback_service.approve_memory(
            memory_id, reviewer=current_user.user_id
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/memories/{memory_id}/reject")
async def reject_memory(
    memory_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """拒绝候选记忆（不写入 Few-Shot）。"""
    try:
        return await memory_feedback_service.reject_memory(
            memory_id, reviewer=current_user.user_id
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


# ---------------------------------------------------------------------------
# Phase 10A：Few-Shot 兼容别名（与 /api/v1/meta/few-shots 同源，便于新页统一调用）
# ---------------------------------------------------------------------------


@router.get("/few-shots", response_model=list[FewShotOut])
def list_few_shots(
    domain_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    try:
        return meta_service.list_few_shots(domain_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/few-shots", response_model=FewShotOut)
async def create_few_shot(payload: FewShotCreate) -> dict[str, Any]:
    try:
        result = meta_service.create_few_shot(payload)
        await meta_service.notify_ai_index_changed()
        return result
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.put("/few-shots/{shot_id}", response_model=FewShotOut)
async def update_few_shot(
    shot_id: str, payload: FewShotUpdate
) -> dict[str, Any]:
    try:
        result = meta_service.update_few_shot(shot_id, payload)
        await meta_service.notify_ai_index_changed()
        return result
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.delete("/few-shots/{shot_id}", response_model=DeleteResponse)
async def delete_few_shot(shot_id: str) -> DeleteResponse:
    try:
        meta_service.delete_few_shot(shot_id)
        await meta_service.notify_ai_index_changed()
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return DeleteResponse(success=True, message=f"Few-Shot 样例 {shot_id} 已删除")
