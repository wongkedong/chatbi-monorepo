"""Phase 9 Task 4：零幻觉异步流式总结、伴随全局聚合与 RLS 声明全栈黑盒 E2E。

针对 http://localhost:8080 覆盖 8 项验收场景：
1. 未截断多行自动流式总结（result → summary_start → summary_chunk → summary_done）；
2. LIMIT 截断触发同源伴随全局聚合，总行数与全量 SUM 与底库真值一致；
3. 伴随聚合超时降级为 SAMPLE_TOP_N 并在总结中明确声明样本范围；
4. 跨多日半可加指标严禁跨天求和；
5. mgr_a 伴随聚合 RLS 严格隔离且 rls_scope_text 明确声明个人权限范围；
6. Mock 幻觉数字注入被逐句核验拦截并最终降级 TEMPLATE_FALLBACK；
7. 0 行与单行单标量自动跳过 LLM 总结（SKIPPED）；
8. 快照回跳完整保留总结与 RLS 声明、跨用户隔离与 cokeai 零数据库/Redis 边界复核。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
COKEAI_ROOT = REPO_ROOT / "ChatbiPlatform" / "cokeai"
BIG_DATASET_COUNT = 1005
PRODUCT_QUESTION = "查一下目前各产品的产品代码和持仓份额"
MULTIDAY_QUESTION = "查Y001产品近5个交易日每日持仓份额及近5交易日均值"

_AUTH_TOKENS: dict[str, str] = {}


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post(
            "/api/v1/auth/sso/mock-login", json={"user_id": user_id}
        )
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


def _parse_sse(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not name:
            continue
        raw = "\n".join(data_lines)
        payload: Any = None
        if raw and raw != "[DONE]":
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
        events.append((name, payload))
    return events


def _stream_events(
    client: httpx.Client, question: str, user_id: str = "admin"
) -> tuple[httpx.Response, list[tuple[str, Any]]]:
    response = client.post(
        "/api/v1/query/ask/stream",
        headers=_headers(client, user_id),
        json={"question": question},
    )
    assert response.status_code == 200, response.text
    return response, _parse_sse(response.text)


def _payload(events: list[tuple[str, Any]], event_name: str) -> dict[str, Any]:
    for name, payload in events:
        if name == event_name:
            assert isinstance(payload, dict), (event_name, payload)
            return payload
    raise AssertionError(f"未收到事件：{event_name}，实际事件：{[name for name, _ in events]}")


def _chunks(events: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [
        payload
        for name, payload in events
        if name == "summary_chunk" and isinstance(payload, dict)
    ]


def _summary_text(events: list[tuple[str, Any]]) -> str:
    return "".join(str(chunk.get("sentence") or "") for chunk in _chunks(events))


def _assert_summary_order(events: list[tuple[str, Any]]) -> None:
    names = [name for name, _payload in events]
    assert "error" not in names, [payload for name, payload in events if name == "error"]
    assert names[-1] == "done", names
    assert "result" in names and "summary_start" in names
    result_idx = names.index("result")
    start_idx = names.index("summary_start")
    chunk_indices = [index for index, name in enumerate(names) if name == "summary_chunk"]
    done_idx = names.index("summary_done")
    assert chunk_indices, "应至少收到一条 summary_chunk"
    assert result_idx < start_idx < min(chunk_indices)
    assert max(chunk_indices) < done_idx
    assert done_idx < len(names) - 1


def _run_cmd(
    args: list[str], timeout: int = 60, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=str(REPO_ROOT),
    )


def _clear_result_cache() -> None:
    script = "redis-cli --scan --pattern 'chatbi:cache:result:*' | xargs -r redis-cli del"
    try:
        _run_cmd(["docker", "exec", "chatbi-redis", "sh", "-c", script], timeout=20)
    except Exception:  # noqa: BLE001
        pass


def _psql_warehouse(sql: str) -> str:
    proc = _run_cmd(
        [
            "docker",
            "exec",
            "chatbi-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "chatbi_warehouse",
            "-t",
            "-A",
            "-F",
            "|",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ],
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc.stdout.strip()


def _seed_big_dataset() -> None:
    sql = f"""
    DELETE FROM dws_prod_val_daily WHERE prod_code LIKE 'P9E2E_%';
    DELETE FROM dwd_prod_info WHERE prod_code LIKE 'P9E2E_%';
    INSERT INTO dwd_prod_info
        (prod_code, prod_name, prod_type, risk_level, manager_id, manager_name, setup_date)
    SELECT 'P9E2E_' || g, 'P9E2E_PRODUCT_' || g, '01', 'R3', 'MGR_A', 'MING',
           DATE '2024-01-01'
    FROM generate_series(1, {BIG_DATASET_COUNT}) AS g;
    INSERT INTO dws_prod_val_daily
        (prod_code, trade_date, holding_share, nav, aum, manager_id)
    SELECT 'P9E2E_' || g, DATE '2026-12-18', 1000000 + g, 1.0,
           1000000.0 + g, 'MGR_A'
    FROM generate_series(1, {BIG_DATASET_COUNT}) AS g;
    """
    _psql_warehouse(sql)


def _cleanup_big_dataset() -> None:
    try:
        _psql_warehouse(
            "DELETE FROM dws_prod_val_daily WHERE prod_code LIKE 'P9E2E_%'; "
            "DELETE FROM dwd_prod_info WHERE prod_code LIKE 'P9E2E_%';"
        )
    except Exception:  # noqa: BLE001
        pass


def _latest_truth(manager_id: str | None = None) -> tuple[int, Decimal]:
    where = "WHERE trade_date = DATE '2026-12-18'"
    if manager_id:
        where += f" AND manager_id = '{manager_id}'"
    raw = _psql_warehouse(
        "SELECT COUNT(*), COALESCE(SUM(holding_share), 0) "
        f"FROM dws_prod_val_daily {where}"
    )
    count_text, sum_text = raw.splitlines()[-1].split("|")
    return int(count_text), Decimal(sum_text)


def _container_env(container: str, key: str) -> str:
    proc = _run_cmd(["docker", "exec", container, "printenv", key], timeout=15)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _wait_container_health(container: str, timeout: float = 75.0) -> None:
    port = 8001 if container == "cokeai" else 8000
    script = (
        "import urllib.request; "
        f"r=urllib.request.urlopen('http://127.0.0.1:{port}/health', timeout=2); "
        "raise SystemExit(0 if r.status == 200 else 1)"
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        proc = _run_cmd(["docker", "exec", container, "python", "-c", script], timeout=10)
        if proc.returncode == 0:
            return
        time.sleep(1.0)
    raise AssertionError(f"{container} 在 {timeout}s 内未恢复健康")


def _wait_gateway(timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            response = httpx.get(
                f"{BASE_URL}/api/v1/auth/sso/users", timeout=3.0, trust_env=False
            )
            if response.status_code == 200:
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    raise AssertionError(f"网关 {BASE_URL} 在 {timeout}s 内不可用")


def _recreate_service(service: str, overrides: dict[str, str]) -> None:
    env = os.environ.copy()
    if service == "cokeai":
        current_mode = _container_env("cokeai", "LLM_MODE") or "mock"
        env["LLM_MODE"] = current_mode
    env.update(overrides)
    proc = _run_cmd(
        ["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", service],
        timeout=240,
        env=env,
    )
    assert proc.returncode == 0, f"重建 {service} 失败：{proc.stderr}\n{proc.stdout}"
    if service == "cokecatalog":
        _wait_container_health("cokecatalog")
        # 刷新 nginx 对重建后 cokecatalog 容器 IP 的上游解析
        _run_cmd(["docker", "compose", "restart", "cokeweb"], timeout=90)
        _wait_gateway()
    else:
        _wait_container_health(service)


@pytest.fixture(scope="module", autouse=True)
def big_dataset_guard() -> Iterator[None]:
    _cleanup_big_dataset()
    _clear_result_cache()
    yield
    _cleanup_big_dataset()
    _clear_result_cache()


@pytest.fixture()
def big_dataset() -> Iterator[None]:
    _cleanup_big_dataset()
    _seed_big_dataset()
    _clear_result_cache()
    try:
        yield
    finally:
        _cleanup_big_dataset()
        _clear_result_cache()


# ---------------------------------------------------------------------------
# 场景 1：未截断多行自动流式总结
# ---------------------------------------------------------------------------


def test_01_untruncated_multiline_auto_stream_summary() -> None:
    with httpx.Client(
        base_url=BASE_URL, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False
    ) as client:
        _clear_result_cache()
        _response, events = _stream_events(client, PRODUCT_QUESTION, "admin")
        _assert_summary_order(events)
        result = _payload(events, "result")
        assert result["row_count"] == 6
        assert result.get("is_truncated") is False

        start = _payload(events, "summary_start")
        assert start["aggregation_scope"] == "FULL_MEMORY"
        assert start["total_rows"] == 6
        assert "全量授权口径" in start["rls_scope_text"]

        chunks = _chunks(events)
        assert chunks and all(chunk.get("verified") is True for chunk in chunks)
        assert all(str(chunk.get("sentence") or "").strip() for chunk in chunks)
        done_summary = _payload(events, "summary_done")
        assert done_summary["summary_mode"] == "LLM_VERIFIED"
        assert done_summary["verified"] is True
        assert done_summary["aggregation_scope"] == "FULL_MEMORY"
        summary_text = _summary_text(events)
        assert "6" in summary_text
        assert "持仓份额" in summary_text


# ---------------------------------------------------------------------------
# 场景 2：LIMIT 截断伴随全局聚合，真值对账
# ---------------------------------------------------------------------------


def test_02_truncated_companion_aggregation_matches_truth(
    big_dataset: None,
) -> None:
    truth_count, truth_sum = _latest_truth(None)
    assert truth_count == 6 + BIG_DATASET_COUNT
    with httpx.Client(
        base_url=BASE_URL, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False
    ) as client:
        _clear_result_cache()
        _response, events = _stream_events(client, PRODUCT_QUESTION, "admin")
        _assert_summary_order(events)
        result = _payload(events, "result")
        assert result["row_count"] == 1000
        assert result.get("is_truncated") is True

        start = _payload(events, "summary_start")
        assert start["aggregation_scope"] == "FULL_COMPANION_AGG"
        assert start["is_truncated"] is True
        assert start["total_rows"] == truth_count
        done_summary = _payload(events, "summary_done")
        assert done_summary["summary_mode"] == "LLM_VERIFIED"
        assert done_summary["aggregation_scope"] == "FULL_COMPANION_AGG"
        assert done_summary["verified"] is True

        summary_text = _summary_text(events)
        assert f"{truth_count:,}" in summary_text
        assert f"{truth_sum:,.2f}" in summary_text
        assert "全量" in summary_text


# ---------------------------------------------------------------------------
# 场景 3：伴随聚合超时降级 SAMPLE_TOP_N
# ---------------------------------------------------------------------------


def test_03_companion_timeout_degrades_to_sample_scope() -> None:
    _recreate_service("cokecatalog", {"COMPANION_AGG_TIMEOUT_SEC": "0"})
    try:
        _seed_big_dataset()
        _clear_result_cache()
        with httpx.Client(
            base_url=BASE_URL,
            timeout=httpx.Timeout(180.0, connect=10.0),
            trust_env=False,
        ) as client:
            _response, events = _stream_events(client, PRODUCT_QUESTION, "admin")
            _assert_summary_order(events)
            result = _payload(events, "result")
            assert result["row_count"] == 1000
            assert result.get("is_truncated") is True

            start = _payload(events, "summary_start")
            assert start["aggregation_scope"] == "SAMPLE_TOP_N"
            assert start["is_truncated"] is True
            done_summary = _payload(events, "summary_done")
            assert done_summary["aggregation_scope"] == "SAMPLE_TOP_N"
            assert done_summary["verified"] is True

            summary_text = _summary_text(events)
            assert "仅基于前" in summary_text and "样本" in summary_text
            assert "1,000" in summary_text
    finally:
        _cleanup_big_dataset()
        _recreate_service("cokecatalog", {"COMPANION_AGG_TIMEOUT_SEC": "3.5"})
        _clear_result_cache()


# ---------------------------------------------------------------------------
# 场景 4：跨多日半可加防伪汇总
# ---------------------------------------------------------------------------


def test_04_multiday_semi_additive_never_summed() -> None:
    with httpx.Client(
        base_url=BASE_URL, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False
    ) as client:
        _clear_result_cache()
        _response, events = _stream_events(client, MULTIDAY_QUESTION, "admin")
        _assert_summary_order(events)
        result = _payload(events, "result")
        assert result["row_count"] >= 2
        trade_dates = {
            str(row.get("交易日期"))[:10]
            for row in result.get("rows") or []
            if row.get("交易日期")
        }
        assert len(trade_dates) >= 2

        start = _payload(events, "summary_start")
        assert start["aggregation_scope"] == "FULL_MEMORY"
        summary_text = _summary_text(events)
        assert "持仓份额合计" not in summary_text
        assert "未做跨日合计" in summary_text
        assert "持仓份额" in summary_text
        done_summary = _payload(events, "summary_done")
        assert done_summary["verified"] is True


# ---------------------------------------------------------------------------
# 场景 5：mgr_a RLS 权限范围强制声明与伴随聚合隔离
# ---------------------------------------------------------------------------


def test_05_mgr_a_rls_scope_and_companion_isolation(big_dataset: None) -> None:
    mgr_a_count, mgr_a_sum = _latest_truth("MGR_A")
    admin_count, _admin_sum = _latest_truth(None)
    assert mgr_a_count == 4 + BIG_DATASET_COUNT
    assert mgr_a_count < admin_count
    with httpx.Client(
        base_url=BASE_URL, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False
    ) as client:
        _clear_result_cache()
        _response, events = _stream_events(client, PRODUCT_QUESTION, "mgr_a")
        _assert_summary_order(events)
        result = _payload(events, "result")
        assert result["row_count"] == 1000
        assert result.get("is_truncated") is True

        start = _payload(events, "summary_start")
        assert start["aggregation_scope"] == "FULL_COMPANION_AGG"
        assert start["total_rows"] == mgr_a_count
        assert "权限范围" in start["rls_scope_text"]
        assert "MGR_A" in start["rls_scope_text"]
        assert "全量授权口径" not in start["rls_scope_text"]

        done_summary = _payload(events, "summary_done")
        assert done_summary["aggregation_scope"] == "FULL_COMPANION_AGG"
        assert "MGR_A" in done_summary["rls_scope_text"]
        assert done_summary["verified"] is True

        summary_text = _summary_text(events)
        assert "MGR_A" in summary_text and "权限范围" in summary_text
        assert f"{mgr_a_count:,}" in summary_text
        assert f"{mgr_a_sum:,.2f}" in summary_text


# ---------------------------------------------------------------------------
# 场景 6：幻觉数字注入被拦截并降级 TEMPLATE_FALLBACK
# ---------------------------------------------------------------------------


def test_06_hallucination_injection_falls_back_to_template() -> None:
    _recreate_service(
        "cokeai",
        {
            "SUMMARY_MOCK_HALLUCINATION": "99.99",
            "SUMMARY_MOCK_HALLUCINATION_ALWAYS": "1",
        },
    )
    try:
        _clear_result_cache()
        with httpx.Client(
            base_url=BASE_URL,
            timeout=httpx.Timeout(180.0, connect=10.0),
            trust_env=False,
        ) as client:
            response, events = _stream_events(client, PRODUCT_QUESTION, "admin")
            assert "99.99" not in response.text
            _assert_summary_order(events)
            result = _payload(events, "result")
            assert result["row_count"] == 6

            done_summary = _payload(events, "summary_done")
            assert done_summary["summary_mode"] == "TEMPLATE_FALLBACK"
            assert done_summary["verified"] is True
            summary_text = _summary_text(events)
            assert summary_text
            assert "99.99" not in summary_text
            assert "全量" in summary_text
            assert "6" in summary_text
    finally:
        _recreate_service(
            "cokeai",
            {
                "SUMMARY_MOCK_HALLUCINATION": "",
                "SUMMARY_MOCK_HALLUCINATION_ALWAYS": "0",
            },
        )
        _clear_result_cache()


# ---------------------------------------------------------------------------
# 场景 7：0 行与单行单标量自动跳过 LLM 总结
# ---------------------------------------------------------------------------


def test_07_zero_rows_and_single_scalar_skip_summary() -> None:
    cases = (
        ("查一下2026-12-19各产品的产品名称和持仓份额", 0),
        ("查一下Y001产品最新交易日的持仓份额", 1),
    )
    with httpx.Client(
        base_url=BASE_URL, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False
    ) as client:
        for question, expected_rows in cases:
            _clear_result_cache()
            _response, events = _stream_events(client, question, "admin")
            names = [name for name, _payload in events]
            assert "error" not in names, [
                payload for name, payload in events if name == "error"
            ]
            result = _payload(events, "result")
            assert result["row_count"] == expected_rows
            assert "summary_start" not in names
            assert "summary_chunk" not in names
            done_summary = _payload(events, "summary_done")
            assert done_summary["summary_mode"] == "SKIPPED"
            assert names.index("result") < names.index("summary_done")
            assert names[-1] == "done"


# ---------------------------------------------------------------------------
# 场景 8：快照回跳持久化、跨用户隔离与科研边界复核
# ---------------------------------------------------------------------------


def _docker_exec(container: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def test_08_snapshot_persistence_isolation_and_isolation_boundaries() -> None:
    with httpx.Client(
        base_url=BASE_URL, timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False
    ) as client:
        _clear_result_cache()
        _response, events = _stream_events(client, PRODUCT_QUESTION, "mgr_a")
        _assert_summary_order(events)
        result = _payload(events, "result")
        snapshot_id = str(result["snapshot_id"])
        summary_text = _summary_text(events)
        start = _payload(events, "summary_start")
        done_summary = _payload(events, "summary_done")
        assert done_summary["summary_mode"] == "LLM_VERIFIED"

        owner_snapshot = client.get(
            f"/api/v1/snapshots/{snapshot_id}", headers=_headers(client, "mgr_a")
        )
        assert owner_snapshot.status_code == 200, owner_snapshot.text
        snapshot = owner_snapshot.json()
        assert snapshot["summary_text"] == summary_text
        assert snapshot["summary"] == summary_text
        assert snapshot["rls_scope_text"] == start["rls_scope_text"]
        assert "MGR_A" in snapshot["rls_scope_text"]
        assert snapshot["summary_mode"] == "LLM_VERIFIED"
        assert snapshot["aggregation_scope"] == "FULL_MEMORY"
        assert snapshot["is_truncated"] is False

        forbidden = client.get(
            f"/api/v1/snapshots/{snapshot_id}", headers=_headers(client, "mgr_b")
        )
        assert forbidden.status_code == 403, forbidden.text

        admin_snapshot = client.get(
            f"/api/v1/snapshots/{snapshot_id}", headers=_headers(client, "admin")
        )
        assert admin_snapshot.status_code == 200, admin_snapshot.text
        assert admin_snapshot.json()["rls_scope_text"] == snapshot["rls_scope_text"]

        # 审计日志同样持久化总结文本、核验模式与 RLS 声明
        logs_resp = client.get("/api/v1/audit/logs?limit=20", headers=_headers(client, "admin"))
        assert logs_resp.status_code == 200, logs_resp.text
        audit = next(
            (item for item in logs_resp.json() if item.get("trace_id") == result["trace_id"]),
            None,
        )
        assert audit is not None
        assert audit.get("summary_text") == summary_text
        assert audit.get("summary_mode") == "LLM_VERIFIED"
        assert audit.get("rls_scope_text") == start["rls_scope_text"]

        # 前序核心问数回归
        baseline = client.post(
            "/api/v1/query/ask",
            headers=_headers(client, "admin"),
            json={"question": PRODUCT_QUESTION},
        )
        assert baseline.status_code == 200, baseline.text
        assert baseline.json()["status"] == "SUCCESS"
        assert baseline.json()["row_count"] == 6

    # cokeai 仍保持零业务数据库 / 零 Redis 驱动直连边界
    requirements = (COKEAI_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for token in ("psycopg", "redis", "pymysql", "clickhouse", "sqlalchemy", "asyncpg"):
        assert token not in requirements, f"cokeai requirements 不得包含 {token}"

    cokeai_net = _run_cmd(
        ["docker", "inspect", "cokeai", "--format", "{{json .NetworkSettings.Networks}}"],
        timeout=30,
    )
    assert cokeai_net.returncode == 0, cokeai_net.stderr
    networks = json.loads(cokeai_net.stdout.strip())
    assert len(networks) == 1 and next(iter(networks)).endswith("internal_ai_net")

    prohibited_script = """
import json, os, socket
keys = [
    key for key in os.environ
    if key.startswith(('POSTGRES_', 'META_DB_', 'WH_', 'REDIS_URL', 'MYSQL_', 'CLICKHOUSE_'))
]
result = {'env_keys': keys}
for host, port in [('postgres', 5432), ('redis', 6379), ('mysql-risk', 3306), ('clickhouse-trade', 8123)]:
    try:
        conn = socket.create_connection((host, port), timeout=1)
        conn.close()
        result[host] = 'connected'
    except Exception:
        result[host] = 'blocked'
print(json.dumps(result))
"""
    proc = _docker_exec("cokeai", prohibited_script)
    assert proc.returncode == 0, proc.stderr
    outcome = json.loads(proc.stdout.strip().splitlines()[-1])
    assert outcome.get("env_keys") == [], outcome
    for host in ("postgres", "redis", "mysql-risk", "clickhouse-trade"):
        assert outcome.get(host) == "blocked", outcome
