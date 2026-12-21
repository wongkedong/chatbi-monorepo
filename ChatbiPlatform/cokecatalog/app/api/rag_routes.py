"""Phase 6B RAG 管理路由：索引版本、离线评测、三元组导出与在线调试（仅 ADMIN）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.models.meta import DeleteResponse
from app.models.rag import (
    RagDebugRecallRequest,
    RagDebugRecallResponse,
    RagEvalRunDetailOut,
    RagEvalRunListResponse,
    RagEvalRunRequest,
    RagVersionBuildRequest,
    RagVersionOut,
)
from app.security.auth import AuthUser, get_current_user, require_roles
from app.services import ai_client, rag_eval_service, rag_index_service
from app.services.ai_client import AIServiceError
from app.services.rag_eval_service import (
    RagEvalError,
    RagEvalNotFoundError,
    RagEvalValidationError,
)
from app.services.rag_index_service import (
    RagIndexError,
    RagIndexNotFoundError,
    RagIndexValidationError,
)

router = APIRouter(
    prefix="/api/v1/rag",
    tags=["rag"],
    dependencies=[Depends(require_roles(["ADMIN"]))],
)


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (RagIndexNotFoundError, RagEvalNotFoundError)):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (RagIndexValidationError, RagEvalValidationError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, (RagIndexError, RagEvalError, AIServiceError)):
        return HTTPException(status_code=500, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/versions", response_model=list[RagVersionOut])
def list_rag_versions() -> list[dict[str, Any]]:
    """列出全部向量索引版本（含线上活跃与历史最佳标记）。"""
    try:
        return rag_index_service.list_versions()
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/versions/build", response_model=RagVersionOut)
def build_rag_version(
    payload: RagVersionBuildRequest | None = None,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """构建新的 ES 8.x 物理索引版本（不自动切换活跃别名）。"""
    body = payload or RagVersionBuildRequest()
    try:
        return rag_index_service.build_new_version(
            embedding_model=body.embedding_model,
            bm25_weight=body.bm25_weight,
            vector_weight=body.vector_weight,
            notes=body.notes,
            admin_user=current_user,
            rrf_k=body.rrf_k,
            version_id=body.version_id,
            embedding_dim=body.embedding_dim,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/versions/{version_id}/activate", response_model=RagVersionOut)
def activate_rag_version(version_id: str) -> dict[str, Any]:
    """将 ``coke_semantic_active`` 别名原子切换至指定 READY 版本。"""
    try:
        return rag_index_service.activate_version(version_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/versions/{version_id}/mark-best", response_model=RagVersionOut)
def mark_best_rag_version(version_id: str) -> dict[str, Any]:
    """将指定 READY 版本标记为历史最佳留存版本。"""
    try:
        return rag_index_service.mark_best_version(version_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.delete("/versions/{version_id}", response_model=DeleteResponse)
def delete_rag_version(version_id: str) -> DeleteResponse:
    """删除历史废弃版本并同步清理 ES 物理索引（禁止删除当前线上活跃版本）。"""
    try:
        result = rag_index_service.delete_version(version_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return DeleteResponse(
        success=bool(result.get("success", True)),
        message=str(result.get("message") or f"索引版本 {version_id} 已删除"),
    )


# ---------------------------------------------------------------------------
# 离线召回评测
# ---------------------------------------------------------------------------


@router.post("/eval/run", response_model=RagEvalRunDetailOut)
def run_rag_eval(
    payload: RagEvalRunRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """对指定索引版本运行 Recall@5/10、MRR、NDCG@10 离线评测并落库。"""
    try:
        return rag_eval_service.run_rag_evaluation(
            payload.version_id,
            payload.dataset_tag,
            current_user,
            auto_mark_best=payload.auto_mark_best,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/eval/runs", response_model=RagEvalRunListResponse)
def list_rag_eval_runs(
    version_id: str | None = Query(default=None),
    dataset_tag: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    """分页查询召回离线评测报告列表。"""
    try:
        return rag_eval_service.list_eval_runs(
            version_id=version_id,
            dataset_tag=dataset_tag,
            page=page,
            page_size=page_size,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.get("/eval/runs/{eval_id}", response_model=RagEvalRunDetailOut)
def get_rag_eval_run(eval_id: str) -> dict[str, Any]:
    """返回召回离线评测报告详情（含逐题预期/召回字段与分路诊断）。"""
    try:
        return rag_eval_service.get_eval_run(eval_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


# ---------------------------------------------------------------------------
# 三元组脱敏导出与在线调试代理
# ---------------------------------------------------------------------------


@router.get("/export-triplets")
def export_rag_triplets(
    version_id: str | None = Query(default=None),
    dataset_tag: str = Query(default="ALL"),
    max_cases: int = Query(default=500, ge=1, le=10000),
    current_user: AuthUser = Depends(get_current_user),
) -> StreamingResponse:
    """流式导出脱敏对比学习三元组 JSONL（query / positive / hard_negatives）。"""
    try:
        stream = rag_eval_service.export_embedding_triplets(
            version_id=version_id,
            dataset_tag=dataset_tag,
            max_cases=max_cases,
            admin_user=current_user,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    filename = f"embedding_triplets_{(version_id or 'active').strip()}.jsonl"
    return StreamingResponse(
        stream,
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/debug-recall", response_model=RagDebugRecallResponse)
def proxy_rag_debug_recall(payload: RagDebugRecallRequest) -> dict[str, Any]:
    """代理转发至 cokeai ``/internal/v1/rag/debug-recall`` 供管理端沙盒调试。"""
    try:
        data = ai_client.debug_recall_sync(
            payload.question,
            es_index_name=payload.es_index_name,
            top_k=payload.top_k,
            bm25_weight=payload.bm25_weight,
            vector_weight=payload.vector_weight,
            value_weight=payload.value_weight,
            rrf_k=payload.rrf_k,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return RagDebugRecallResponse(**data).model_dump(mode="json")
