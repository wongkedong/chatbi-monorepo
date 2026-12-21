"""会话治理 API Pydantic 模型（重命名、置顶、归档与批量操作）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class SessionUpdateRequest(BaseModel):
    """PATCH /api/v1/sessions/{session_id} 请求体。"""

    title: str | None = None
    is_pinned: bool | None = None
    is_archived: bool | None = None

    @model_validator(mode="after")
    def _require_any_field(self) -> "SessionUpdateRequest":
        if self.title is None and self.is_pinned is None and self.is_archived is None:
            raise ValueError("至少需要提供 title、is_pinned、is_archived 之一")
        if self.title is not None and not self.title.strip():
            raise ValueError("title 不能为空")
        return self


class SessionBatchRequest(BaseModel):
    """POST /api/v1/sessions/batch 请求体。"""

    session_ids: list[str] = Field(min_length=1)
    action: Literal["ARCHIVE", "UNARCHIVE", "DELETE"]

    @model_validator(mode="after")
    def _normalize_session_ids(self) -> "SessionBatchRequest":
        cleaned = [str(item).strip() for item in self.session_ids if str(item).strip()]
        if not cleaned:
            raise ValueError("session_ids 不能为空")
        self.session_ids = list(dict.fromkeys(cleaned))
        return self


__all__ = ["SessionUpdateRequest", "SessionBatchRequest"]
