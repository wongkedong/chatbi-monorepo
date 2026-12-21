"""Phase 3A Task 2 验收测试：cokeai 图表推荐与归因脚本生成接口。"""

from __future__ import annotations

import importlib
import os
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


def _unregister_chatbi_metrics() -> None:
    from prometheus_client import REGISTRY

    for collector, names in list(REGISTRY._collector_to_names.items()):
        if any(str(name).startswith("chatbi_") for name in names):
            try:
                REGISTRY.unregister(collector)
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture
def cokeai_client() -> Iterator[tuple[TestClient, Any]]:
    """隔离导入 cokeai 的 app 包，确保可与 cokesandbox 测试同进程执行。"""
    os.environ["LLM_MODE"] = "mock"
    os.environ["CORE_SERVICE_URL"] = ""
    for path in list(sys.path):
        if path.endswith("cokeai") or path.endswith("cokesandbox"):
            sys.path.remove(path)
    sys.path.insert(0, str(SERVICE_ROOT))
    _purge_app_modules()
    _unregister_chatbi_metrics()
    main_module = importlib.import_module("app.main")
    settings_module = importlib.import_module("app.config")
    settings = settings_module.get_settings()
    headers = {"X-Internal-Token": settings.INTERNAL_TOKEN}
    try:
        with TestClient(main_module.app) as client:
            yield client, headers
    finally:
        _purge_app_modules()
        if str(SERVICE_ROOT) in sys.path:
            sys.path.remove(str(SERVICE_ROOT))


def _recommend(client: TestClient, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    response = client.post("/internal/v1/chart/recommend", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert set(data.keys()) >= {"chart_type", "title", "x_axis", "series", "y_axes", "reason"}
    assert data["chart_type"] in {"line", "bar", "pie", "combo", "kpi", "table_only"}
    return data


def test_chart_recommend_requires_internal_token(cokeai_client: tuple[TestClient, Any]) -> None:
    client, _ = cokeai_client
    assert client.post("/internal/v1/chart/recommend", json={"question": "x"}).status_code == 401


def test_chart_recommend_kpi(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    spec = _recommend(
        client,
        headers,
        {
            "question": "核心指标概览",
            "columns": ["持仓份额", "资产规模"],
            "rows": [{"持仓份额": 122_250_000, "资产规模": 150_000_000}],
        },
    )
    assert spec["chart_type"] == "kpi"
    assert len(spec["series"]) == 2
    assert {item["name"] for item in spec["series"]} == {"持仓份额", "资产规模"}
    assert spec["title"]


def test_chart_recommend_line(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    rows = [
        {"交易日期": f"2026-12-{day:02d}", "持仓份额": 100 + day}
        for day in range(10, 15)
    ]
    spec = _recommend(
        client,
        headers,
        {"question": "近 5 交易日持仓趋势", "columns": ["交易日期", "持仓份额"], "rows": rows},
    )
    assert spec["chart_type"] == "line"
    assert spec["x_axis"] == "交易日期"
    assert any(item["name"] == "持仓份额" for item in spec["series"])


def test_chart_recommend_combo(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    rows = [
        {"产品名称": "Y001", "持仓份额": 120_000_000, "环比增长率": 4.71},
        {"产品名称": "Y002", "持仓份额": 80_000_000, "环比增长率": -4.81},
        {"产品名称": "Y003", "持仓份额": 200_000_000, "环比增长率": 3.59},
    ]
    spec = _recommend(
        client,
        headers,
        {"question": "各产品持仓份额及环比变化", "columns": ["产品名称", "持仓份额", "环比增长率"], "rows": rows},
    )
    assert spec["chart_type"] == "combo"
    assert spec["x_axis"] == "产品名称"
    assert len(spec["y_axes"]) == 2
    assert len(spec["series"]) == 2
    axes = {item["name"]: item["y_axis_index"] for item in spec["series"]}
    assert axes["持仓份额"] == 0
    assert axes["环比增长率"] == 1


def test_chart_recommend_pie(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    rows = [
        {"产品类型": "权益类", "持仓份额": 50},
        {"产品类型": "固收类", "持仓份额": 30},
        {"产品类型": "混合类", "持仓份额": 20},
    ]
    spec = _recommend(
        client,
        headers,
        {"question": "各产品类型持仓份额占比分布", "columns": ["产品类型", "持仓份额"], "rows": rows},
    )
    assert spec["chart_type"] == "pie"
    assert spec["x_axis"] == "产品类型"
    assert spec["series"][0]["type"] == "pie"


def test_chart_recommend_bar(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    rows = [
        {"产品名称": "Y001", "持仓份额": 120_000_000},
        {"产品名称": "Y002", "持仓份额": 80_000_000},
        {"产品名称": "Y003", "持仓份额": 200_000_000},
    ]
    spec = _recommend(
        client,
        headers,
        {"question": "各产品持仓份额", "columns": ["产品名称", "持仓份额"], "rows": rows},
    )
    assert spec["chart_type"] == "bar"
    assert spec["x_axis"] == "产品名称"
    assert len(spec["series"]) == 1


def test_chart_recommend_table_only(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    empty_spec = _recommend(
        client,
        headers,
        {"question": "查各产品持仓份额", "columns": ["产品名称", "持仓份额"], "rows": []},
    )
    assert empty_spec["chart_type"] == "table_only"
    assert empty_spec["series"] == []

    wide_rows = [
        {"产品名称": f"P{idx}", "a": idx, "b": idx + 1, "c": idx + 2}
        for idx in range(3)
    ]
    wide_spec = _recommend(
        client,
        headers,
        {"question": "查多指标明细", "columns": ["产品名称", "a", "b", "c"], "rows": wide_rows},
    )
    assert wide_spec["chart_type"] == "table_only"


def test_generate_analysis_code_mock(cokeai_client: tuple[TestClient, Any]) -> None:
    client, headers = cokeai_client
    rows = [
        {"产品名称": "Y001", "交易日期": "2026-12-18", "单位净值": 1.0608},
        {"产品名称": "Y002", "交易日期": "2026-12-18", "单位净值": 1.3380},
    ]
    response = client.post(
        "/internal/v1/semantic/generate-analysis-code",
        json={
            "objective": "查近 10 交易日净值波动率前 2 名并归因",
            "rows_preview": rows,
            "columns": ["产品名称", "交易日期", "单位净值"],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert "def analyze(df: pd.DataFrame) -> dict" in data["code"]
    assert data["analysis_code"] == data["code"]
    assert "import pandas as pd" in data["code"]
    assert "std" in data["code"]
    assert "top_n = 2" in data["code"]
