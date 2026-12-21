"""隔离 Python 归因分析沙箱服务入口（仅内网 sandbox_net 可达）。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from app.executor import run_code

app = FastAPI(
    title="ChatBI Sandbox Service",
    description="受限 AST 审计 + 独立子进程超时控制的 Python 归因分析沙箱",
    version="3.0.0",
)


class ExecuteRequest(BaseModel):
    code: str
    columns: list[Any] = Field(default_factory=list)
    rows: list[Any] = Field(default_factory=list)
    timeout_sec: float = 5.0


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok", "service": "cokesandbox"}


@app.post("/execute", tags=["sandbox"])
def execute(payload: ExecuteRequest) -> dict[str, Any]:
    return run_code(
        payload.code,
        columns=payload.columns,
        rows=payload.rows,
        timeout_sec=payload.timeout_sec,
    )
