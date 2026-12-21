"""Phase 3A Task 2 验收测试：隔离 Python 沙箱执行与安全红线。"""

from __future__ import annotations

import importlib
import statistics
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

SERVICE_ROOT = Path(__file__).resolve().parents[1]


def _purge_app_modules() -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            sys.modules.pop(name, None)


@pytest.fixture
def sandbox_stack() -> Iterator[tuple[Any, Any, Any]]:
    """隔离导入 cokesandbox 的 app 包，避免与 cokeai 的同名 app 包冲突。"""
    for path in list(sys.path):
        if path.endswith("cokesandbox") or path.endswith("cokeai"):
            sys.path.remove(path)
    sys.path.insert(0, str(SERVICE_ROOT))
    _purge_app_modules()
    executor = importlib.import_module("app.executor")
    main_module = importlib.import_module("app.main")
    try:
        yield executor, main_module.app, main_module
    finally:
        _purge_app_modules()
        if str(SERVICE_ROOT) in sys.path:
            sys.path.remove(str(SERVICE_ROOT))


ANALYSIS_CODE = '''
import pandas as pd
import numpy as np

def analyze(df: pd.DataFrame) -> dict:
    stats = df.groupby("产品名称")["单位净值"].std().reset_index()
    stats.columns = ["产品名称", "波动率"]
    stats = stats.dropna(subset=["波动率"])
    stats = stats.sort_values("波动率", ascending=False).reset_index(drop=True)
    stats = stats.head(2).reset_index(drop=True)
    stats.insert(0, "排名", range(1, len(stats) + 1))
    rows = stats.to_dict("records")
    return {
        "columns": list(stats.columns),
        "rows": rows,
        "insights": ["净值波动率前 2 名已计算完成"],
    }
'''


def _nav_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    patterns = {
        "产品A": [1.00, 1.01, 1.00, 1.02, 1.01, 1.03, 1.02, 1.04, 1.03, 1.05],
        "产品B": [1.00, 1.08, 0.96, 1.10, 0.95, 1.12, 0.93, 1.14, 0.92, 1.16],
        "产品C": [1.00, 1.001, 1.002, 1.003, 1.004, 1.005, 1.006, 1.007, 1.008, 1.009],
    }
    for product, navs in patterns.items():
        for idx, nav in enumerate(navs):
            rows.append(
                {
                    "产品名称": product,
                    "交易日期": f"2026-12-{7 + idx:02d}",
                    "单位净值": nav,
                }
            )
    return rows


def test_sandbox_success_nav_std_ranking(sandbox_stack: tuple[Any, Any, Any]) -> None:
    executor, _, _ = sandbox_stack
    result = executor.run_code(
        ANALYSIS_CODE,
        columns=["产品名称", "交易日期", "单位净值"],
        rows=_nav_rows(),
        timeout_sec=5,
    )
    assert result["status"] == "OK", result
    assert result["columns"] == ["排名", "产品名称", "波动率"]
    assert len(result["rows"]) == 2
    assert [row["排名"] for row in result["rows"]] == [1, 2]
    assert [row["产品名称"] for row in result["rows"]] == ["产品B", "产品A"]
    expected_b = statistics.stdev(
        [r["单位净值"] for r in _nav_rows() if r["产品名称"] == "产品B"]
    )
    expected_a = statistics.stdev(
        [r["单位净值"] for r in _nav_rows() if r["产品名称"] == "产品A"]
    )
    assert abs(float(result["rows"][0]["波动率"]) - expected_b) < 1e-6
    assert abs(float(result["rows"][1]["波动率"]) - expected_a) < 1e-6
    assert result["insights"]
    assert result["error"] is None


@pytest.mark.parametrize(
    "malicious_code",
    [
        "import os\nos.system('id')\ndef analyze(df): return {}",
        "import subprocess\nsubprocess.run(['id'])\ndef analyze(df): return {}",
        "import socket\ndef analyze(df): return {}",
        "def analyze(df):\n    return open('/etc/passwd').read()",
        "def analyze(df):\n    return eval('1+1')",
        "def analyze(df):\n    exec('x = 1')\n    return {}",
        "def analyze(df):\n    return compile('1+1', 'x', 'eval')",
        "def analyze(df):\n    return __import__('os')",
        "def analyze(df):\n    return ().__class__.__base__.__subclasses__()",
        "def analyze(df):\n    return __builtins__",
    ],
)
def test_sandbox_security_red_lines_rejected(
    sandbox_stack: tuple[Any, Any, Any], malicious_code: str
) -> None:
    executor, _, _ = sandbox_stack
    result = executor.run_code(
        malicious_code, columns=["x"], rows=[{"x": 1}], timeout_sec=5
    )
    assert result["status"] == "SECURITY_REJECTED", result
    assert result["columns"] == []
    assert result["rows"] == []
    assert result["error"]


def test_sandbox_timeout_hard_kill(sandbox_stack: tuple[Any, Any, Any]) -> None:
    executor, _, _ = sandbox_stack
    infinite_code = """
def analyze(df):
    while True:
        pass
"""
    result = executor.run_code(
        infinite_code, columns=["x"], rows=[{"x": 1}], timeout_sec=1
    )
    assert result["status"] == "TIMEOUT", result
    assert result["error"]


def test_sandbox_runtime_error_and_whitelist_imports(sandbox_stack: tuple[Any, Any, Any]) -> None:
    executor, _, _ = sandbox_stack
    err_result = executor.run_code(
        'def analyze(df):\n    raise ValueError("boom")\n',
        columns=["x"],
        rows=[{"x": 1}],
        timeout_sec=5,
    )
    assert err_result["status"] == "RUNTIME_ERROR", err_result
    assert "boom" in str(err_result["error"])

    ok_code = (
        "from math import sqrt\n"
        "import statistics\n"
        "import numpy as np\n"
        "def analyze(df):\n"
        "    values = [float(row['x']) for row in df.to_dict('records')]\n"
        "    return {'columns': ['mean', 'root'], 'rows': [{'mean': statistics.mean(values), "
        "'root': float(np.mean(np.sqrt(np.array(values))))}], 'insights': []}\n"
    )
    ok_result = executor.run_code(ok_code, columns=["x"], rows=[{"x": 1}, {"x": 4}], timeout_sec=5)
    assert ok_result["status"] == "OK", ok_result
    assert ok_result["rows"][0]["mean"] == 2.5


def test_sandbox_http_endpoints_and_dockerfile(sandbox_stack: tuple[Any, Any, Any]) -> None:
    _, app, _ = sandbox_stack
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["service"] == "cokesandbox"

        response = client.post(
            "/execute",
            json={
                "code": ANALYSIS_CODE,
                "columns": ["产品名称", "交易日期", "单位净值"],
                "rows": _nav_rows(),
                "timeout_sec": 5,
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "OK", data
        assert set(data.keys()) == {"status", "columns", "rows", "insights", "error"}
        assert data["rows"][0]["产品名称"] == "产品B"

        rejected = client.post(
            "/execute",
            json={
                "code": "import os\nos.system('id')\ndef analyze(df): return {}",
                "columns": [],
                "rows": [],
                "timeout_sec": 5,
            },
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "SECURITY_REJECTED"

    dockerfile = (SERVICE_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER sandboxuser" in dockerfile
    assert "sandboxuser" in dockerfile
