"""隔离 Python 归因沙箱执行器。

安全边界：
- 静态 AST 审计：仅允许 pandas/numpy/math/statistics 白名单模块，禁止相对/星号导入、
  禁止双下划线属性访问以及 open/eval/exec/compile/__import__ 等危险名称；
- 独立 multiprocessing 子进程加载受限 ``__builtins__``，仅接收已脱敏数据快照；
- 硬超时控制（默认/上限 5 秒），超时立即 terminate/kill 子进程。
"""

from __future__ import annotations

import ast
import builtins as _builtins
import math
import multiprocessing
import os
from datetime import date, datetime, time as dt_time
from decimal import Decimal
from typing import Any

ALLOWED_MODULES = frozenset({"pandas", "numpy", "math", "statistics"})
FORBIDDEN_NAMES = frozenset(
    {
        "open",
        "eval",
        "exec",
        "compile",
        "__import__",
        "input",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "breakpoint",
        "exit",
        "quit",
        "help",
        "memoryview",
    }
)
DEFAULT_TIMEOUT_SEC = 5.0
MAX_TIMEOUT_SEC = 5.0


class SecurityRejectedError(ValueError):
    """代码未通过静态安全审计。"""


def _is_dunder(name: str) -> bool:
    return bool(name) and (name.startswith("__") or name.endswith("__") or "__" in name)


def audit_code(code: str) -> tuple[bool, str | None]:
    """AST 静态安全审计，返回 (是否通过, 拒绝原因)。"""
    if not isinstance(code, str) or not code.strip():
        return False, "执行代码不能为空"
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"代码语法错误：{exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = str(alias.name or "").split(".")[0]
                if root not in ALLOWED_MODULES:
                    return False, f"禁止导入非白名单模块：{alias.name}"
                if alias.name and _is_dunder(alias.name):
                    return False, f"禁止导入双下划线模块：{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                return False, "禁止相对导入"
            module_name = str(node.module or "")
            root = module_name.split(".")[0]
            if root not in ALLOWED_MODULES:
                return False, f"禁止导入非白名单模块：{module_name}"
            for alias in node.names:
                if alias.name == "*":
                    return False, "禁止星号导入"
                if _is_dunder(alias.name):
                    return False, f"禁止导入双下划线成员：{alias.name}"
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                return False, f"禁止使用危险名称：{node.id}"
            if _is_dunder(node.id):
                return False, f"禁止访问双下划线名称：{node.id}"
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_NAMES:
                return False, f"禁止访问危险属性：{node.attr}"
            if _is_dunder(node.attr):
                return False, f"禁止访问双下划线属性：{node.attr}"
        elif isinstance(node, ast.Global):
            for name in node.names:
                if _is_dunder(name):
                    return False, f"禁止声明双下划线全局变量：{name}"
    return True, None


security_audit = audit_code


def _safe_builtins() -> dict[str, Any]:
    """构造受限 builtins：仅暴露安全内置函数与白名单 import 包装器。"""
    allowed: dict[str, Any] = {
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "dict": dict,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "format": format,
        "frozenset": frozenset,
        "int": int,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "pow": pow,
        "range": range,
        "reversed": reversed,
        "round": round,
        "set": set,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "zip": zip,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "print": print,
        "ValueError": ValueError,
        "TypeError": TypeError,
        "KeyError": KeyError,
        "IndexError": IndexError,
        "ZeroDivisionError": ZeroDivisionError,
        "AttributeError": AttributeError,
        "RuntimeError": RuntimeError,
        "ArithmeticError": ArithmeticError,
        "Exception": Exception,
        "StopIteration": StopIteration,
        "True": True,
        "False": False,
        "None": None,
    }
    real_import = _builtins.__import__

    def _restricted_import(
        name: str,
        globals_: dict[str, Any] | None = None,
        locals_: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if level not in (0, None):
            raise ImportError("禁止相对导入")
        root = str(name or "").split(".")[0]
        if root not in ALLOWED_MODULES:
            raise ImportError(f"禁止导入非白名单模块：{name}")
        return real_import(name, globals_, locals_, fromlist, level)

    allowed["__import__"] = _restricted_import
    return allowed


def _safe_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, Decimal):
        as_float = float(value)
        return as_float if math.isfinite(as_float) else None
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _safe_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_safe_json_value(item) for item in value]
    # numpy 标量：优先 .item()
    item_method = getattr(value, "item", None)
    if callable(item_method) and type(value).__module__.startswith(("numpy", "pandas")):
        try:
            return _safe_json_value(item_method())
        except Exception:  # noqa: BLE001
            pass
    try:
        if value != value:  # NaN / NaT
            return None
    except Exception:  # noqa: BLE001
        pass
    return str(value)


def _normalize_analysis_result(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise ValueError("analyze(df) 必须返回 dict")
    raw_rows = result.get("rows")
    if raw_rows is None:
        for key in ("data", "result", "table"):
            if key in result:
                raw_rows = result.get(key)
                break
    if raw_rows is None:
        raw_rows = []
    if not isinstance(raw_rows, (list, tuple)):
        raise ValueError("analyze(df) 返回值中的 rows 必须为数组")
    raw_columns = result.get("columns")
    columns: list[str] = []
    if isinstance(raw_columns, (list, tuple)):
        columns = [str(item) for item in raw_columns]
    normalized_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        if isinstance(row, dict):
            normalized_rows.append(
                {str(key): _safe_json_value(value) for key, value in row.items()}
            )
        elif isinstance(row, (list, tuple)):
            keys = columns or [str(idx) for idx in range(len(row))]
            normalized_rows.append(
                {
                    (keys[idx] if idx < len(keys) else str(idx)): _safe_json_value(value)
                    for idx, value in enumerate(row)
                }
            )
        else:
            normalized_rows.append({"value": _safe_json_value(row)})
    if not columns and normalized_rows:
        columns = list(normalized_rows[0].keys())

    raw_insights = result.get("insights")
    if raw_insights is None:
        raw_insights = result.get("insight", result.get("summary"))
    if isinstance(raw_insights, str):
        insights = [raw_insights] if raw_insights.strip() else []
    elif isinstance(raw_insights, (list, tuple)):
        insights = [str(item) for item in raw_insights if str(item).strip()]
    else:
        insights = []
    return {"columns": columns, "rows": normalized_rows, "insights": insights}


def _build_dataframe(columns: list[Any], rows: list[Any]) -> Any:
    import pandas as pd

    column_names = [str(item) for item in (columns or [])]
    if not rows:
        return pd.DataFrame(columns=column_names or None)
    if all(isinstance(row, dict) for row in rows):
        if not column_names:
            column_names = [str(key) for key in rows[0].keys()]
        return pd.DataFrame(list(rows), columns=column_names)
    if all(isinstance(row, (list, tuple)) for row in rows):
        return pd.DataFrame(
            [list(row) for row in rows], columns=column_names or None
        )
    return pd.DataFrame(list(rows), columns=column_names or None)


def _worker_entry(
    code: str,
    columns: list[Any],
    rows: list[Any],
    conn: Any,
) -> None:
    try:
        df = _build_dataframe(columns, rows)
        scope: dict[str, Any] = {
            "__builtins__": _safe_builtins(),
            "__name__": "__sandbox__",
        }
        compiled_code = compile(code, "<sandbox>", "exec")
        exec(compiled_code, scope, scope)  # noqa: S102 - 已通过白名单 AST 审计
        analyze_fn = scope.get("analyze")
        if not callable(analyze_fn):
            raise ValueError("代码必须定义 analyze(df: pd.DataFrame) -> dict 函数")
        analysis = _normalize_analysis_result(analyze_fn(df))
        conn.send(
            {
                "status": "OK",
                "columns": analysis["columns"],
                "rows": analysis["rows"],
                "insights": analysis["insights"],
                "error": None,
            }
        )
    except Exception as exc:  # noqa: BLE001 - 沙箱内异常统一转为 RUNTIME_ERROR
        try:
            conn.send(
                {
                    "status": "RUNTIME_ERROR",
                    "columns": [],
                    "rows": [],
                    "insights": [],
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _empty_result(status: str, error: str | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "columns": [],
        "rows": [],
        "insights": [],
        "error": error,
    }


def _resolve_timeout(timeout_sec: Any) -> float:
    try:
        value = float(timeout_sec if timeout_sec is not None else DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_SEC
    if value <= 0:
        value = DEFAULT_TIMEOUT_SEC
    return min(max(value, 0.5), MAX_TIMEOUT_SEC)


def run_code(
    code: str,
    columns: list[Any] | None = None,
    rows: list[Any] | None = None,
    timeout_sec: float | int | None = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """执行已审计的分析代码，返回契约化结果。"""
    ok, reason = audit_code(code)
    if not ok:
        return _empty_result("SECURITY_REJECTED", reason)

    timeout = _resolve_timeout(timeout_sec)
    # POSIX 容器优先使用 fork（低开销、避免主模块重载）；Windows 使用 spawn
    ctx = multiprocessing.get_context("fork" if hasattr(os, "fork") else "spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    process = ctx.Process(
        target=_worker_entry,
        args=(code, list(columns or []), list(rows or []), child_conn),
        daemon=True,
    )
    process.start()
    child_conn.close()
    process.join(timeout)
    if process.is_alive():
        process.terminate()
        process.join(0.5)
        if process.is_alive():
            process.kill()
            process.join(0.5)
        try:
            parent_conn.close()
        except Exception:  # noqa: BLE001
            pass
        return _empty_result("TIMEOUT", f"执行超时（>{timeout:g} 秒），进程已强制终止")

    result: Any = None
    if parent_conn.poll(0.2):
        try:
            result = parent_conn.recv()
        except (EOFError, OSError):
            result = None
    try:
        parent_conn.close()
    except Exception:  # noqa: BLE001
        pass
    if not isinstance(result, dict):
        return _empty_result(
            "RUNTIME_ERROR",
            f"沙箱子进程未返回结果（exitcode={process.exitcode}）",
        )
    return {
        "status": str(result.get("status") or "RUNTIME_ERROR"),
        "columns": list(result.get("columns") or []),
        "rows": list(result.get("rows") or []),
        "insights": list(result.get("insights") or []),
        "error": result.get("error"),
    }


execute_code = run_code
execute_in_sandbox = run_code


__all__ = [
    "ALLOWED_MODULES",
    "DEFAULT_TIMEOUT_SEC",
    "FORBIDDEN_NAMES",
    "SecurityRejectedError",
    "audit_code",
    "security_audit",
    "run_code",
    "execute_code",
    "execute_in_sandbox",
]
