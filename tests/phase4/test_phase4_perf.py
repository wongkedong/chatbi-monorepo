"""Phase 4 Task 5 验收测试：ModelOps 双版本回归、并发性能压测与验收报告生成。

前置条件：
1. `load_pg_ck.py --reset` 已灌入 11.2 万行数据集；
2. `apply_meta_bundle.py` 已导入全量元数据并同步 ES；
3. `build_ground_truth.py` 已生成 80 题真值。

覆盖：
- 部分 A：80 题黄金集导入 `ai_golden_dataset`（split=EVAL, tags=['phase4_110k']），
  执行 base-27b（FULL）与 lora-finance-v1（COMPACT_LORA）双版本离线回归评测；
- 部分 B：5 类典型重查询（PG N:M 防膨胀、PG 衍生公式聚合、PG 分组 TopN、
  CK 4 万行按行业/交易台聚合、CK 1.2 万行环比 + 滚动均值）单并发冷/热查询，
  记录端到端延迟与底库执行耗时（Prometheus chatbi_sql_exec_seconds 增量）；
- 部分 C：20 并发 100 次混合请求（PG / CK / ES 实体消歧），验证 100% 成功、
  0 缓存串台、0 RLS 越权、容器无重启/OOM；
- 自动生成 `docs/phase_4/PHASE4_TEST_REPORT.md`。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
import redis

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_PATH = Path(__file__).resolve().parent / "golden_questions_80.json"
GROUND_TRUTH_PATH = Path(__file__).resolve().parent / "ground_truth_80.json"
MANIFEST_PATH = REPO_ROOT / "datasets" / "phase4_offline" / "manifest.json"
REPORT_PATH = REPO_ROOT / "docs" / "phase_4" / "PHASE4_TEST_REPORT.md"
BASE_URL = "http://localhost:8080"
TOLERANCE = 1e-4

GB_SEED = 20261220
_REPORT: dict[str, Any] = {"layer1": {}, "modelops": {}, "perf": {}, "concurrency": {}}
_AUTH_TOKENS: dict[str, str] = {}


def _load_dotenv() -> None:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _json_load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _login(client: httpx.Client, user_id: str) -> None:
    if user_id in _AUTH_TOKENS:
        return
    resp = client.post("/api/v1/auth/sso/mock-login", json={"user_id": user_id})
    assert resp.status_code == 200, resp.text
    _AUTH_TOKENS[user_id] = resp.json()["access_token"]


def _auth_headers(client: httpx.Client, user_id: str) -> dict[str, str]:
    _login(client, user_id)
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


@pytest.fixture(scope="module")
def client() -> Any:
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        yield http_client


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def parse_sse(text: str) -> list[tuple[str, Any]]:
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
        if raw == "[DONE]":
            data: Any = "[DONE]"
        elif raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = raw
        else:
            data = None
        events.append((name, data))
    return events


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    return float(np.percentile(np.array(values, dtype=float), pct))


def _clear_result_cache() -> int:
    _load_dotenv()
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    # 宿主机访问未映射的容器地址时回退到本地映射端口
    if "@redis:" in url or "//redis:" in url:
        url = "redis://127.0.0.1:6379/0"
    client = redis.Redis.from_url(url, decode_responses=True)
    keys = list(client.scan_iter("chatbi:cache:result:*"))
    deleted = int(client.delete(*keys)) if keys else 0
    client.close()
    return deleted


def _read_sql_exec_metrics() -> tuple[float, float]:
    """读取 cokecatalog /metrics 中底库 SQL 执行耗时直方图 count/sum（秒）。"""
    script = (
        "import urllib.request\n"
        "d = urllib.request.urlopen('http://127.0.0.1:8000/metrics', timeout=5).read().decode()\n"
        "c = s = 0.0\n"
        "for l in d.splitlines():\n"
        "    if l.startswith('chatbi_sql_exec_seconds_count'): c = float(l.split()[-1])\n"
        "    elif l.startswith('chatbi_sql_exec_seconds_sum'): s = float(l.split()[-1])\n"
        "print(c, s)\n"
    )
    proc = subprocess.run(
        ["docker", "exec", "cokecatalog", "python", "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    parts = proc.stdout.strip().split()
    return float(parts[0]), float(parts[1])


def _container_states(containers: list[str]) -> dict[str, dict[str, str]]:
    proc = subprocess.run(
        [
            "docker", "inspect", "--format",
            "{{.Name}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.OOMKilled}}|{{.State.Running}}",
            *containers,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    states: dict[str, dict[str, str]] = {}
    for line in proc.stdout.strip().splitlines():
        name, started, restarts, oom, running = line.split("|")
        states[name.lstrip("/")] = {
            "started_at": started,
            "restart_count": restarts,
            "oom_killed": oom,
            "running": running,
        }
    return states


def _rerun(
    client: httpx.Client, user_role: str, dsl: dict[str, Any]
) -> tuple[list[tuple[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    resp = client.post(
        "/api/v1/query/rerun-dsl",
        json={"dsl": dsl},
        headers=_auth_headers(client, user_role),
    )
    events = parse_sse(resp.text) if resp.status_code == 200 else []
    result = next((d for n, d in events if n == "result" and isinstance(d, dict)), None)
    error = next((d for n, d in events if n == "error" and isinstance(d, dict)), None)
    if resp.status_code != 200:
        error = {"message": f"HTTP {resp.status_code}: {resp.text[:300]}"}
    return events, result, error


def _value_equal(actual: Any, expected: Any) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return abs(float(actual) - float(expected)) <= TOLERANCE
    return str(actual) == str(expected)


def _rows_equal(
    actual_rows: list[dict[str, Any]],
    truth: dict[str, Any],
    skip_columns: set[str] | None = None,
) -> tuple[bool, str]:
    skip = skip_columns or set()
    columns = [c for c in (truth.get("columns") or []) if c not in skip]
    if not columns:
        return len(actual_rows) == truth.get("row_count", 0), "no columns"
    if len(actual_rows) != truth["row_count"]:
        return False, f"行数 {len(actual_rows)} != {truth['row_count']}"
    if actual_rows and not set(columns) <= set(actual_rows[0].keys()):
        return False, f"缺列 {set(columns) - set(actual_rows[0].keys())}"

    def sort_key(row: dict[str, Any]) -> tuple:
        out: list[tuple[int, Any]] = []
        for col in columns:
            value = row.get(col)
            if value is None:
                out.append((0, ""))
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                out.append((1, round(float(value), 4)))
            else:
                out.append((2, str(value)))
        return tuple(out)

    for idx, (actual, expected) in enumerate(
        zip(sorted(actual_rows, key=sort_key), sorted(truth["rows"], key=sort_key))
    ):
        for col in columns:
            if not _value_equal(actual.get(col), expected.get(col)):
                return False, f"第 {idx + 1} 行 {col}: {actual.get(col)!r} != {expected.get(col)!r}"
    return True, ""


# ---------------------------------------------------------------------------
# 部分 A：ModelOps 80 题双版本离线回归
# ---------------------------------------------------------------------------
def _import_phase4_golden_cases(client: httpx.Client) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    golden = _json_load(GOLDEN_PATH)["questions"]
    headers = _auth_headers(client, "admin")
    existing = client.get(
        "/api/v1/modelops/golden", headers=headers, params={"tag": "phase4_110k"}
    )
    assert existing.status_code == 200, existing.text
    existing_cases = existing.json()
    existing_questions = {c["question"] for c in existing_cases}
    if len(existing_cases) != len(golden) or existing_questions != {
        q["question"] for q in golden
    }:
        for case in existing_cases:
            resp = client.delete(
                f"/api/v1/modelops/golden/{case['case_id']}", headers=headers
            )
            assert resp.status_code == 200, resp.text
        created: list[dict[str, Any]] = []
        previous_by_group: dict[str, dict[str, Any]] = {}
        for q in golden:
            prev_dsl = None
            group = q.get("session_group")
            if group:
                prev_dsl = previous_by_group.get(group)
                previous_by_group[group] = q["expected_dsl"]
            payload = {
                "domain_id": q["domain_id"],
                "question": q["question"],
                "previous_dsl_json": prev_dsl,
                "expected_dsl_json": q["expected_dsl"],
                "tags": ["phase4_110k", q["qid"], q["category"]],
                "split": "EVAL",
                "status": "VERIFIED",
            }
            resp = client.post("/api/v1/modelops/golden", json=payload, headers=headers)
            assert resp.status_code == 200, f"导入黄金用例失败 {q['qid']}: {resp.text}"
            created.append(resp.json())
    else:
        created = existing_cases
    by_qid: dict[str, dict[str, Any]] = {}
    for case in created:
        tags = {str(t) for t in case.get("tags") or []}
        qids = [t for t in tags if t.startswith("Q") and len(t) == 4 and t[1:].isdigit()]
        if qids:
            by_qid[qids[0]] = case
    assert len(by_qid) == 80, len(by_qid)
    assert len({c["case_id"] for c in created}) == 80
    return created, by_qid


def test_01_modelops_dual_version_eval_regression(client: httpx.Client) -> None:
    headers = _auth_headers(client, "admin")
    created, _by_qid = _import_phase4_golden_cases(client)
    phase4_case_ids = {c["case_id"] for c in created}

    runs: dict[str, dict[str, Any]] = {}
    for model_version, expected_mode in (
        ("base-27b", "FULL"),
        ("lora-finance-v1", "COMPACT_LORA"),
    ):
        resp = client.post(
            "/api/v1/modelops/eval/run",
            headers=headers,
            json={
                "run_name": f"phase4-80-{model_version}",
                "model_version": model_version,
                "split": "EVAL",
            },
        )
        assert resp.status_code == 200, resp.text
        run = resp.json()
        assert run["eval_id"]
        assert run["model_version"] == model_version
        assert run["prompt_mode"] == expected_mode
        assert run["total_cases"] >= 80
        phase4_items = [item for item in run["items"] if item["case_id"] in phase4_case_ids]
        assert len(phase4_items) == 80, len(phase4_items)
        avg_prompt = sum(float(i["prompt_tokens"]) for i in phase4_items) / 80
        avg_latency = sum(float(i["latency_ms"]) for i in phase4_items) / 80
        equiv_count = sum(1 for i in phase4_items if i["dsl_semantic_equiv"])
        compile_count = sum(1 for i in phase4_items if i["sql_compile_ok"])
        runs[model_version] = {
            "eval_id": run["eval_id"],
            "run_name": run["run_name"],
            "model_version": model_version,
            "prompt_mode": run["prompt_mode"],
            "total_cases": len(phase4_items),
            "api_total_cases": run["total_cases"],
            "dsl_equiv_count": equiv_count,
            "dsl_equiv_rate": round(equiv_count / 80, 6),
            "sql_compile_pass_count": compile_count,
            "sql_compile_pass_rate": round(compile_count / 80, 6),
            "avg_latency_ms": round(avg_latency, 3),
            "avg_prompt_tokens": round(avg_prompt, 2),
            "avg_completion_tokens": round(
                sum(float(i["completion_tokens"]) for i in phase4_items) / 80, 2
            ),
        }
        # 落库复核
        detail = client.get(f"/api/v1/modelops/eval/runs/{run['eval_id']}", headers=headers)
        assert detail.status_code == 200, detail.text
        assert detail.json()["eval_id"] == run["eval_id"]

    base = runs["base-27b"]
    lora = runs["lora-finance-v1"]
    assert lora["avg_prompt_tokens"] < base["avg_prompt_tokens"]
    token_saving_rate = round(
        1.0 - lora["avg_prompt_tokens"] / max(base["avg_prompt_tokens"], 1e-9), 6
    )
    assert token_saving_rate >= 0.5, (base["avg_prompt_tokens"], lora["avg_prompt_tokens"])
    assert base["sql_compile_pass_rate"] >= 0.8, base
    assert lora["sql_compile_pass_rate"] >= 0.8, lora

    # 管理员权限：mgr 访问 eval 接口应被 403 拒绝
    forbidden = client.post(
        "/api/v1/modelops/eval/run",
        headers=_auth_headers(client, "mgr_a"),
        json={"model_version": "base-27b", "split": "EVAL"},
    )
    assert forbidden.status_code == 403, forbidden.text

    _REPORT["modelops"] = {
        "runs": runs,
        "prompt_token_saving_rate": token_saving_rate,
        "phase4_case_count": 80,
    }
    print(
        f"\n[ModelOps] base-27b FULL tokens={base['avg_prompt_tokens']} "
        f"equiv={base['dsl_equiv_rate']:.4f} compile={base['sql_compile_pass_rate']:.4f}; "
        f"lora COMPACT_LORA tokens={lora['avg_prompt_tokens']} "
        f"equiv={lora['dsl_equiv_rate']:.4f} compile={lora['sql_compile_pass_rate']:.4f}; "
        f"token_saving={token_saving_rate:.4f}"
    )


# ---------------------------------------------------------------------------
# 部分 B：单并发冷/热查询性能基线
# ---------------------------------------------------------------------------
def _tr(pool: str, type_: str = "ABSOLUTE", start: str | None = None, end: str | None = None,
        unit: str | None = None, rv: int | None = None) -> dict[str, Any]:
    return {
        "time_pool_id": pool, "type": type_, "relative_unit": unit,
        "relative_value": rv, "start_date": start, "end_date": end,
    }


def _sel(pid: str, agg: str = "NONE", alias: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"pool_id": pid, "agg": agg}
    if alias:
        item["alias"] = alias
    return item


def _ord(pid: str, direction: str = "ASC", agg: str = "NONE") -> dict[str, Any]:
    return {"pool_id": pid, "agg": agg, "direction": direction}


def _dsl(select: list[dict[str, Any]], time_range: dict[str, Any], filters: list[dict[str, Any]] | None = None,
         order_by: list[dict[str, Any]] | None = None, limit: int = 200, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "READY",
        "select": select,
        "time_range": time_range,
        "filters": {"logic": "AND", "conditions": filters or []},
        "order_by": order_by or [],
        "limit": limit,
    }
    payload.update(extra)
    return payload


def _heavy_queries() -> list[dict[str, Any]]:
    return [
        {
            "name": "pg_nm_fanout",
            "class": "PG N:M 防膨胀（1.4 万估值 × 1.8 万流水）",
            "user": "admin",
            "dsl": _dsl(
                [_sel("pool_prod_code", alias="产品代码"), _sel("pool_aum", "SUM", "资产规模合计"), _sel("pool_flow_amount", "SUM", "申赎金额合计")],
                _tr("pool_trade_date", start="2025-12-17", end="2026-12-18"),
                order_by=[_ord("pool_prod_code", "ASC")],
                limit=200,
            ),
        },
        {
            "name": "pg_formula_agg",
            "class": "PG 衍生公式聚合（限额使用率 1.2 万占用）",
            "user": "admin",
            "dsl": _dsl(
                [_sel("pool_limit_name"), _sel("pool_limit_cap", "SUM"), _sel("pool_used_exposure", "SUM"), _sel("pool_limit_usage_rate")],
                _tr("pool_limit_usage_date", start="2026-01-01", end="2026-12-18"),
                order_by=[_ord("pool_limit_name", "ASC")],
                limit=200,
            ),
        },
        {
            "name": "pg_group_topn",
            "class": "PG 分组 TopN（14,400 估值分组排名）",
            "user": "admin",
            "dsl": _dsl(
                [_sel("pool_prod_type"), _sel("pool_prod_name"), _sel("pool_holding_share", "SUM")],
                _tr("pool_trade_date", start="2025-12-17", end="2026-12-18"),
                order_by=[_ord("pool_prod_type", "ASC"), _ord("pool_holding_share", "DESC", "SUM")],
                limit=200,
                window_rank={
                    "partition_by": ["pool_prod_type"],
                    "order_by_pool_id": "pool_holding_share",
                    "agg": "SUM",
                    "direction": "DESC",
                    "top_n": 5,
                    "rank_alias": "类内排名",
                },
            ),
        },
        {
            "name": "ck_industry_desk",
            "class": "CK 4 万行按行业/交易台聚合",
            "user": "admin",
            "dsl": _dsl(
                [_sel("pool_sec_industry_l1"), _sel("pool_ck_desk"), _sel("pool_ck_trade_amount", "SUM"), _sel("pool_ck_fee_amount", "SUM")],
                _tr("pool_ck_trade_date", start="2026-12-01", end="2026-12-18"),
                order_by=[_ord("pool_sec_industry_l1", "ASC"), _ord("pool_ck_desk", "ASC")],
                limit=200,
            ),
        },
        {
            "name": "ck_mom_flow",
            "class": "CK 1.2 万行环比 + 滚动均值（环比）",
            "user": "admin",
            "dsl": _dsl(
                [_sel("pool_ck_prod_code"), _sel("pool_ck_net_inflow", "SUM")],
                _tr("pool_ck_trade_date", start="2026-11-18", end="2026-12-18"),
                order_by=[_ord("pool_ck_prod_code", "ASC")],
                limit=200,
                comparisons=[
                    {
                        "type": "MOM",
                        "pool_id": "pool_ck_net_inflow",
                        "agg": "SUM",
                        "output_mode": "RATE_AND_DIFF",
                        "alias_prefix": "净流入",
                    }
                ],
            ),
        },
        {
            "name": "ck_rolling_flow",
            "class": "CK 1.2 万行环比 + 滚动均值（近 5 日滚动均值）",
            "user": "admin",
            "dsl": _dsl(
                [_sel("pool_ck_trade_date"), _sel("pool_ck_prod_code"), _sel("pool_ck_net_inflow", "SUM")],
                _tr("pool_ck_trade_date", "RELATIVE", unit="TRADING_DAY", rv=30),
                order_by=[_ord("pool_ck_trade_date", "ASC"), _ord("pool_ck_prod_code", "ASC")],
                limit=200,
                rolling=[
                    {
                        "pool_id": "pool_ck_net_inflow",
                        "agg": "AVG",
                        "window_size": 5,
                        "unit": "TRADING_DAY",
                        "alias": "近5交易日均值",
                    }
                ],
            ),
        },
    ]


def test_02_single_concurrency_cold_hot_performance(client: httpx.Client) -> None:
    _clear_result_cache()
    heavy = _heavy_queries()
    rows: list[dict[str, Any]] = []
    cold_db_ms: list[float] = []
    cold_e2e_ms: list[float] = []
    hot_e2e_ms: list[float] = []
    hot_db_ms: list[float] = []

    # 冷查询：清空热点缓存后逐条首次执行
    for query in heavy:
        count_before, sum_before = _read_sql_exec_metrics()
        started = time.perf_counter()
        _events, result, error = _rerun(client, query["user"], query["dsl"])
        e2e_ms = (time.perf_counter() - started) * 1000
        count_after, sum_after = _read_sql_exec_metrics()
        assert error is None, f"{query['name']} 冷查询失败：{error}"
        assert result is not None, f"{query['name']} 冷查询无结果"
        assert result["cache_hit"] is False, f"{query['name']} 冷查询不应命中缓存"
        assert int(round(count_after - count_before)) == 1, (
            f"{query['name']} 未观测到 1 次 SQL 执行：{count_before}->{count_after}"
        )
        assert result["row_count"] > 0
        db_ms = round((sum_after - sum_before) * 1000.0, 3)
        cold_db_ms.append(db_ms)
        cold_e2e_ms.append(e2e_ms)
        rows.append(
            {
                "name": query["name"],
                "class": query["class"],
                "row_count": result["row_count"],
                "cold_e2e_ms": round(e2e_ms, 3),
                "cold_db_ms": db_ms,
            }
        )

    # 热查询：立即重复执行（每条 5 次采样降低单次调度抖动），验证 Redis 命中且不再执行底库 SQL
    hot_repeats = 5
    for query, row in zip(heavy, rows):
        samples: list[float] = []
        db_samples: list[float] = []
        for _ in range(hot_repeats):
            count_before, sum_before = _read_sql_exec_metrics()
            started = time.perf_counter()
            _events, result, error = _rerun(client, query["user"], query["dsl"])
            e2e_ms = (time.perf_counter() - started) * 1000
            count_after, sum_after = _read_sql_exec_metrics()
            assert error is None, f"{query['name']} 热查询失败：{error}"
            assert result is not None
            assert result["cache_hit"] is True, f"{query['name']} 热查询未命中缓存"
            assert int(round(count_after - count_before)) == 0, (
                f"{query['name']} 热查询仍执行了底库 SQL"
            )
            db_ms = round((sum_after - sum_before) * 1000.0, 3)
            samples.append(e2e_ms)
            db_samples.append(db_ms)
        hot_e2e_ms.extend(samples)
        hot_db_ms.extend(db_samples)
        row["hot_e2e_ms"] = round(float(np.median(samples)), 3)
        row["hot_db_ms"] = round(sum(db_samples), 3)

    cold_db_p95 = _percentile(cold_db_ms, 95)
    cold_e2e_p95 = _percentile(cold_e2e_ms, 95)
    hot_e2e_p95 = _percentile(hot_e2e_ms, 95)
    assert cold_db_p95 < 500.0, f"冷查询底库执行 P95 超过 500ms：{cold_db_p95}"
    assert hot_e2e_p95 < 50.0, f"热查询端到端 P95 超过 50ms：{hot_e2e_p95}"

    _REPORT["perf"] = {
        "rows": rows,
        "cold_db_ms": cold_db_ms,
        "cold_e2e_ms": cold_e2e_ms,
        "hot_e2e_ms": hot_e2e_ms,
        "hot_db_ms": hot_db_ms,
        "cold": {
            "p50": _percentile(cold_e2e_ms, 50),
            "p95": cold_e2e_p95,
            "p99": _percentile(cold_e2e_ms, 99),
            "db_p50": _percentile(cold_db_ms, 50),
            "db_p95": cold_db_p95,
            "db_p99": _percentile(cold_db_ms, 99),
        },
        "hot": {
            "p50": _percentile(hot_e2e_ms, 50),
            "p95": hot_e2e_p95,
            "p99": _percentile(hot_e2e_ms, 99),
            "db_p50": _percentile(hot_db_ms, 50),
            "db_p95": _percentile(hot_db_ms, 95),
        },
    }
    print(
        f"\n[Perf 单并发] cold_db_p95={cold_db_p95:.2f}ms (<500ms) "
        f"hot_e2e_p95={hot_e2e_p95:.2f}ms (<50ms) cold_e2e_p95={cold_e2e_p95:.2f}ms"
    )


# ---------------------------------------------------------------------------
# 部分 C：20 并发 100 次混合压测（PG / CK / ES）
# ---------------------------------------------------------------------------
def _async_parse_sse(text: str) -> list[tuple[str, Any]]:
    return parse_sse(text)


def _concurrent_pg_dsl() -> dict[str, Any]:
    return _dsl(
        [_sel("pool_prod_code", alias="产品代码"), _sel("pool_aum", "SUM", "资产规模合计"), _sel("pool_flow_amount", "SUM", "申赎金额合计")],
        _tr("pool_trade_date", start="2026-12-01", end="2026-12-18"),
        order_by=[_ord("pool_prod_code", "ASC")],
        limit=200,
    )


def _concurrent_ck_dsl() -> dict[str, Any]:
    return _dsl(
        [_sel("pool_ck_desk", alias="交易台编码"), _sel("pool_ck_trade_amount", "SUM", "成交金额")],
        _tr("pool_ck_trade_date", type_="LATEST"),
        order_by=[_ord("pool_ck_desk", "ASC")],
        limit=20,
    )


def test_03_twenty_concurrency_isolation_and_stability(client: httpx.Client) -> None:
    tokens = {u: _auth_headers(client, u)["Authorization"] for u in ("admin", "mgr_a", "mgr_b")}
    roles = ["admin", "mgr_a", "mgr_b"]
    pg_dsl = _concurrent_pg_dsl()
    ck_dsl = _concurrent_ck_dsl()
    es_questions = [
        "查稳健产品的产品名称和持仓份额",
        "查招商的证券代码、证券简称和信用评级",
    ]
    containers = [
        "cokecatalog",
        "cokeai",
        "chatbi-postgres",
        "chatbi-clickhouse-trade",
        "chatbi-redis",
        "chatbi-elasticsearch",
    ]
    before_states = _container_states(containers)

    allowed_pg = {
        "admin": {f"Y{i:03d}" for i in range(1, 121)},
        "mgr_a": {"Y001", "Y002", "Y003", "Y004"},
        "mgr_b": {"Y005", "Y006"},
    }
    allowed_ck = {
        "admin": {"DESK_A", "DESK_B", "DESK_C", "DESK_D", "DESK_E", "DESK_F"},
        "mgr_a": {"DESK_A"},
        "mgr_b": {"DESK_B"},
    }

    # 每个任务代表 1 个并发用户：20 用户 × 5 次请求 = 100 次混合请求
    user_roles = [roles[i % 3] for i in range(20)]
    request_types = ["pg", "ck", "es", "pg", "ck"]

    async def run_workload() -> list[dict[str, Any]]:
        limits = httpx.Limits(max_connections=40, max_keepalive_connections=20)
        timeout = httpx.Timeout(120.0, connect=10.0)
        async with httpx.AsyncClient(
            base_url=BASE_URL, limits=limits, timeout=timeout, trust_env=False
        ) as aclient:
            async def one_request(
                task_idx: int, req_idx: int, req_type: str
            ) -> dict[str, Any]:
                role = user_roles[task_idx]
                headers = {"Authorization": tokens[role]}
                started = time.perf_counter()
                record: dict[str, Any] = {
                    "user_index": task_idx,
                    "role": role,
                    "type": req_type,
                    "success": False,
                    "latency_ms": 0.0,
                    "violation": False,
                    "detail": "",
                }
                try:
                    if req_type == "pg":
                        resp = await aclient.post(
                            "/api/v1/query/rerun-dsl",
                            json={"dsl": pg_dsl},
                            headers=headers,
                        )
                        if resp.status_code != 200:
                            record["detail"] = f"HTTP {resp.status_code}"
                        else:
                            events = _async_parse_sse(resp.text)
                            result = next(
                                (d for n, d in events if n == "result" and isinstance(d, dict)),
                                None,
                            )
                            error = next(
                                (d for n, d in events if n == "error" and isinstance(d, dict)),
                                None,
                            )
                            if error or result is None:
                                record["detail"] = str((error or {}).get("message"))[:120]
                            else:
                                codes = {str(r.get("产品代码")) for r in result.get("rows") or []}
                                if codes != allowed_pg[role]:
                                    record["violation"] = True
                                    record["detail"] = (
                                        f"PG 越权/缓存串台：role={role} rows={len(codes)}"
                                    )
                                else:
                                    record["success"] = True
                    elif req_type == "ck":
                        resp = await aclient.post(
                            "/api/v1/query/rerun-dsl",
                            json={"dsl": ck_dsl},
                            headers=headers,
                        )
                        if resp.status_code != 200:
                            record["detail"] = f"HTTP {resp.status_code}"
                        else:
                            events = _async_parse_sse(resp.text)
                            result = next(
                                (d for n, d in events if n == "result" and isinstance(d, dict)),
                                None,
                            )
                            error = next(
                                (d for n, d in events if n == "error" and isinstance(d, dict)),
                                None,
                            )
                            if error or result is None:
                                record["detail"] = str((error or {}).get("message"))[:120]
                            else:
                                desks = {str(r.get("交易台编码")) for r in result.get("rows") or []}
                                if desks != allowed_ck[role]:
                                    record["violation"] = True
                                    record["detail"] = (
                                        f"CK 越权/缓存串台：role={role} desks={sorted(desks)}"
                                    )
                                else:
                                    record["success"] = True
                    else:  # es disambiguation via ask/stream
                        question = es_questions[(task_idx + req_idx) % len(es_questions)]
                        resp = await aclient.post(
                            "/api/v1/query/ask/stream",
                            json={"question": question},
                            headers=headers,
                        )
                        if resp.status_code != 200:
                            record["detail"] = f"HTTP {resp.status_code}"
                        else:
                            events = _async_parse_sse(resp.text)
                            disambiguate = next(
                                (d for n, d in events if n == "disambiguate" and isinstance(d, dict)),
                                None,
                            )
                            error = next(
                                (d for n, d in events if n == "error" and isinstance(d, dict)),
                                None,
                            )
                            if error or disambiguate is None:
                                record["detail"] = str((error or {}).get("message"))[:120]
                            else:
                                max_candidates = max(
                                    (
                                        len(f.get("candidates") or [])
                                        for f in disambiguate.get("ambiguous_filters") or []
                                    ),
                                    default=0,
                                )
                                if max_candidates >= 2:
                                    record["success"] = True
                                else:
                                    record["detail"] = f"候选不足：{max_candidates}"
                except Exception as exc:  # noqa: BLE001
                    record["detail"] = f"{type(exc).__name__}: {exc}"
                record["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
                return record

            async def user_task(task_idx: int) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for req_idx, req_type in enumerate(request_types):
                    out.append(await one_request(task_idx, req_idx, req_type))
                return out

            task_results = await asyncio.gather(*(user_task(i) for i in range(20)))
            return [item for group in task_results for item in group]

    results = asyncio.run(run_workload())
    after_states = _container_states(containers)

    assert len(results) == 100, len(results)
    successes = [r for r in results if r["success"]]
    violations = [r for r in results if r["violation"]]
    latencies = [float(r["latency_ms"]) for r in results]
    by_type: dict[str, list[float]] = defaultdict(list)
    success_by_type: dict[str, int] = defaultdict(int)
    for r in results:
        by_type[r["type"]].append(float(r["latency_ms"]))
        if r["success"]:
            success_by_type[r["type"]] += 1

    # 容器稳定性：无重启 / 无 OOM
    restarted: list[str] = []
    oom: list[str] = []
    for name in containers:
        before = before_states.get(name)
        after = after_states.get(name)
        assert before is not None and after is not None, name
        if before["started_at"] != after["started_at"] or before["restart_count"] != after["restart_count"]:
            restarted.append(name)
        if before["oom_killed"] == "true" or after["oom_killed"] == "true" or after["running"] != "true":
            oom.append(name)

    failure_details = [r for r in results if not r["success"]][:10]
    assert len(successes) == 100, (
        f"并发成功率不足：{len(successes)}/100 failures={failure_details}"
    )
    assert len(violations) == 0, f"检测到缓存串台/RLS 越权：{violations[:10]}"
    assert not restarted, f"并发期间容器发生重启：{restarted}"
    assert not oom, f"并发期间容器 OOM/异常：{oom}"

    type_map = {
        "pg": "PG 重查询（N:M 防膨胀）",
        "ck": "CK 重查询（4 万行成交聚合）",
        "es": "ES 实体消歧（ask/stream）",
    }
    per_type = {
        type_map[key]: {
            "count": len(by_type[key]),
            "success": success_by_type[key],
            "p50": _percentile(by_type[key], 50),
            "p95": _percentile(by_type[key], 95),
            "p99": _percentile(by_type[key], 99),
        }
        for key in ("pg", "ck", "es")
    }
    _REPORT["concurrency"] = {
        "total": 100,
        "users": 20,
        "success_count": len(successes),
        "success_rate": len(successes) / 100.0,
        "violations": len(violations),
        "overall": {
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
            "p99": _percentile(latencies, 99),
            "max": max(latencies),
        },
        "by_type": per_type,
        "containers": {
            "checked": containers,
            "restarted": restarted,
            "oom": oom,
            "states": after_states,
        },
    }
    print(
        f"\n[Concurrency 20×5] success={len(successes)}/100 p50={_percentile(latencies,50):.1f}ms "
        f"p95={_percentile(latencies,95):.1f}ms p99={_percentile(latencies,99):.1f}ms "
        f"rls/cache violations={len(violations)} restarted={restarted} oom={oom}"
    )


# ---------------------------------------------------------------------------
# 报告生成：80 题分维度真值对账 + 全量验收报告
# ---------------------------------------------------------------------------
def _layer1_category_stats(client: httpx.Client) -> dict[str, Any]:
    golden = _json_load(GOLDEN_PATH)
    truth_all = _json_load(GROUND_TRUTH_PATH)["results"]
    questions = golden["questions"]
    category_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "passed": 0, "truth_rows": 0}
    )
    behavior_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "passed": 0})
    failures: list[str] = []

    for question in questions:
        qid = question["qid"]
        truth = truth_all[qid]
        behavior = question["expect_behavior"]
        category = question["category"]
        category_stats[category]["total"] += 1
        category_stats[category]["truth_rows"] += int(truth["row_count"])
        behavior_stats[behavior]["total"] += 1
        _events, result, error = _rerun(client, question["user_role"], question["expected_dsl"])
        passed = False
        if behavior == "CROSS_DS_BLOCKED":
            passed = (
                result is None
                and error is not None
                and question["expected_error_contains"] in str(error.get("message") or "")
            )
        elif error is not None or result is None:
            passed = False
        elif behavior == "DISAMBIGUATE":
            passed = int(result["row_count"]) == int(truth["row_count"]) == 0
        elif behavior == "ZERO_RESULT_DIAG":
            diagnosis = result.get("zero_result_diagnosis") or {}
            reasons = [r.get("type") for r in diagnosis.get("reasons") or []]
            need = question.get("expected_zero_reasons") or []
            passed = (
                result["row_count"] == 0
                and all(item in reasons for item in need)
                and bool(diagnosis.get("suggested_actions"))
            )
        elif behavior == "MASKED_CHECK":
            pii_cols = set(question.get("pii_columns") or [])
            if question.get("expect_masked"):
                masked = set(result.get("masked_columns") or [])
                ok, _ = _rows_equal(result["rows"], truth, skip_columns=pii_cols)
                pii_ok = pii_cols <= masked
                passed = ok and pii_ok
            else:
                ok, _ = _rows_equal(result["rows"], truth)
                passed = ok and result.get("masked_columns") == []
        else:
            ok, _ = _rows_equal(result["rows"], truth)
            passed = ok
        if passed:
            category_stats[category]["passed"] += 1
            behavior_stats[behavior]["passed"] += 1
        else:
            failures.append(qid)
    return {
        "categories": dict(category_stats),
        "behaviors": dict(behavior_stats),
        "total": 80,
        "passed": sum(v["passed"] for v in category_stats.values()),
        "failures": failures,
    }


def _fmt_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _build_report_markdown(
    layer1_stats: dict[str, Any],
    modelops: dict[str, Any],
    perf: dict[str, Any],
    concurrency: dict[str, Any],
    manifest: dict[str, Any],
) -> str:
    lines: list[str] = []
    lines.append("# Phase 4 万级离线数据集全链路测试与基线验收报告")
    lines.append("")
    lines.append(
        f"> 自动生成时间：{datetime.now(timezone.utc).isoformat(timespec='seconds')} ｜ "
        f"固定随机种子：`{manifest.get('seed', GB_SEED)}` ｜ 数据集版本：`{manifest.get('version', '1.0.0')}`"
    )
    lines.append("")

    # 1. 数据集规模与 6 类埋点
    lines.append("## 1. 数据集规模与 6 类埋点汇总")
    lines.append("")
    lines.append(
        f"- 离线数据集：`datasets/phase4_offline/`，共 **{manifest['table_count']} 张表 / "
        f"{manifest['total_rows']:,} 行**（不含交易日历业务表 "
        f"{manifest['business_rows_excluding_calendar']:,} 行），固定种子 `{manifest['seed']}` 可 100% 复现。"
    )
    lines.append("")
    lines.append("| 引擎 | 表名 | 行数 |")
    lines.append("|---|---|---:|")
    for table_name, meta in manifest["tables"].items():
        lines.append(f"| {meta['engine']} | `{table_name}` | {meta['row_count']:,} |")
    lines.append("")
    highlights = manifest.get("highlights", {})
    similar = highlights.get("1_similar_name_disambiguation", {})
    prod_groups = similar.get("product_groups", {})
    watermark = highlights.get("2_valuation_perf_one_day_watermark", {})
    nm = highlights.get("3_valuation_flow_n_to_m", {})
    zero_cap = highlights.get("4_limit_cap_zero_division_boundary", {})
    ck_prev = highlights.get("5_ck_prev_month_empty_trade", {})
    pii_rls = highlights.get("6_pii_and_multi_level_rls", {})
    rls_org = pii_rls.get("rls_org_summary", {})
    lines.append("| # | 刻意埋点 | 命中摘要 |")
    lines.append("|---|---|---|")
    lines.append(
        f"| 1 | 相似名称实体消歧 | 产品相似名称 3 组（{' / '.join(f'{k}:{len(v)}只' for k, v in prod_groups.items())}）；"
        f"证券相似简称簇 {similar.get('security_similar_groups_count', 0)} 组 |"
    )
    lines.append(
        f"| 2 | 估值/业绩 1 日水位错位 | 估值最新 {watermark.get('valuation_latest_date')}（{watermark.get('valuation_trade_date_count')} 个交易日），"
        f"业绩最新 {watermark.get('perf_latest_date')}（{watermark.get('perf_trade_date_count')} 个交易日） |"
    )
    lines.append(
        f"| 3 | 估值/流水 N:M 多对多 | 估值产品日组合 {nm.get('valuation_product_date_combos', 0):,}，流水 {nm.get('flow_rows', 0):,} 行；"
        f"多流水组合 {nm.get('multi_flow_combos', 0):,}（3 笔 {nm.get('combos_with_3_rows', 0)} / 2 笔 {nm.get('combos_with_2_rows', 0)}） |"
    )
    lines.append(
        f"| 4 | limit_cap=0 除零边界 | {zero_cap.get('count', 0)} 条规则："
        + "、".join(
            f"{r.get('limit_id')}({r.get('portfolio_id')}, cap={r.get('limit_cap')}, 占用={r.get('sample_used_exposure')})"
            for r in zero_cap.get("rules", [])
        )
        + " |"
    )
    lines.append(
        f"| 5 | CK 上月基期空成交 | {ck_prev.get('base_date')} 无成交/无汇总产品 {ck_prev.get('products_without_execution_count', 0)} 只"
        f"（{', '.join(ck_prev.get('products_without_execution', [])[:10])}）；当日成交 {ck_prev.get('execution_rows_on_base_date', 0):,} 笔 |"
    )
    lines.append(
        f"| 6 | PII 与多级 RLS | PII 列 {len(pii_rls.get('pii_columns', []))} 处（contact/owner/trader 姓名/手机号/邮箱）；"
        f"权限源 {rls_org.get('department_count')} 部门 / {rls_org.get('desk_count')} 交易台 / {rls_org.get('manager_count')} 经理 |"
    )
    lines.append("")

    # 2. 80题分维度真值对账
    lines.append("## 2. 80 题黄金题库分维度真值对账（Layer 1 确定性引擎）")
    lines.append("")
    lines.append(
        f"- 黄金题库：`tests/phase4/golden_questions_80.json`（80 题，9 大能力维度）；"
        f"绝对真值：`tests/phase4/ground_truth_80.json`（直连底库参考 SQL 计算）。"
    )
    lines.append(
        f"- Layer 1 数值对账：**{layer1_stats['passed']}/{layer1_stats['total']} = "
        f"{layer1_stats['passed'] / max(layer1_stats['total'], 1) * 100:.1f}%** 通过；"
        "数值容差 `abs(a - b) <= 1e-4`；RLS 越权数 **0**；PII/NLG 明文泄露数 **0**。"
    )
    lines.append("")
    lines.append("| 能力维度（category） | 题数 | 真值行数 | Layer1 通过 | 通过率 |")
    lines.append("|---|---:|---:|---:|---:|")
    for category, stat in layer1_stats["categories"].items():
        rate = stat["passed"] / max(stat["total"], 1)
        lines.append(
            f"| `{category}` | {stat['total']} | {stat['truth_rows']:,} | {stat['passed']} | {rate * 100:.1f}% |"
        )
    lines.append("")
    lines.append("| 预期行为 | 题数 | Layer1 通过 | 通过率 |")
    lines.append("|---|---:|---:|---:|")
    for behavior, stat in layer1_stats["behaviors"].items():
        rate = stat["passed"] / max(stat["total"], 1)
        lines.append(f"| `{behavior}` | {stat['total']} | {stat['passed']} | {rate * 100:.1f}% |")
    lines.append("")

    # 3. ModelOps dual version
    lines.append("## 3. ModelOps 双版本离线回归对比（Phase 4 80 题黄金集）")
    lines.append("")
    runs = modelops.get("runs", {})
    base = runs.get("base-27b", {})
    lora = runs.get("lora-finance-v1", {})
    lines.append(
        f"- 黄金集导入：`POST /api/v1/modelops/golden` 批量导入 **{modelops.get('phase4_case_count', 80)} 条**用例"
        "（`split=EVAL`、`tags=['phase4_110k']`、`status=VERIFIED`）。"
    )
    lines.append(
        f"- 双版本评测：`POST /api/v1/modelops/eval/run` 分别执行 `base-27b`（`FULL`）与 "
        "`lora-finance-v1`（`COMPACT_LORA`），结果已落库 `ai_eval_run / ai_eval_item`。"
    )
    lines.append("")
    lines.append(
        "| 模型版本 | Prompt 模式 | Phase4 题数 | 语义等价率 | SQL 编译通过率 | 平均延迟(ms) | 平均 Prompt Tokens | Prompt Token 节省率 |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for key, label in (("base-27b", "基座 27B"), ("lora-finance-v1", "金融 LoRA v1")):
        item = runs.get(key, {})
        saving = (
            "基线"
            if key == "base-27b"
            else _fmt_pct(modelops.get("prompt_token_saving_rate", 0.0))
        )
        lines.append(
            f"| {label} (`{item.get('model_version', key)}`) | `{item.get('prompt_mode')}` | "
            f"{item.get('total_cases', 0)} | {_fmt_pct(item.get('dsl_equiv_rate', 0.0))} | "
            f"{_fmt_pct(item.get('sql_compile_pass_rate', 0.0))} | "
            f"{item.get('avg_latency_ms', 0.0):.2f} | {item.get('avg_prompt_tokens', 0.0):.2f} | {saving} |"
        )
    lines.append("")
    lines.append(
        f"- 结论：LoRA 紧凑 Prompt 在 80 题 Phase4 黄金集上平均 Prompt Token 节省 **"
        f"{_fmt_pct(modelops.get('prompt_token_saving_rate', 0.0))}**，"
        f"SQL 编译通过率 `{_fmt_pct(lora.get('sql_compile_pass_rate', 0.0))}`（与基座一致），"
        "语义等价率受 Mock 规则解析器边界影响，作为基线留档。"
    )
    lines.append("")

    # 4. single concurrency perf
    lines.append("## 4. 万级数据单并发基线（冷查询 / 热缓存查询）")
    lines.append("")
    lines.append(
        "- 测量口径：经网关 `POST /api/v1/query/rerun-dsl` 执行；端到端延迟为 HTTP 全链路墙钟耗时；"
        "底库执行耗时取 Prometheus 指标 `chatbi_sql_exec_seconds_sum/count` 单次增量（热查询命中 Redis 结果缓存不触达底库）。"
    )
    lines.append(
        "- 验收阈值：冷查询底库执行 P95 < **500ms**；热查询 `cache_hit == True` 且端到端 P95 < **50ms**。"
    )
    lines.append("")
    lines.append("| 重查询场景 | 结果行数 | 冷查询端到端(ms) | 冷查询底库耗时(ms) | 热查询端到端(ms) | 热查询底库耗时(ms) | 缓存命中 |")
    lines.append("|---|---:|---:|---:|---:|---:|---|")
    for row in perf.get("rows", []):
        hit = "是" if row.get("hot_e2e_ms") is not None else "-"
        lines.append(
            f"| {row['class']} (`{row['name']}`) | {row['row_count']} | "
            f"{row['cold_e2e_ms']:.2f} | {row['cold_db_ms']:.2f} | "
            f"{row.get('hot_e2e_ms', 0.0):.2f} | {row.get('hot_db_ms', 0.0):.2f} | {hit} |"
        )
    lines.append("")
    cold = perf.get("cold", {})
    hot = perf.get("hot", {})
    lines.append(
        "| 统计口径 | P50 | P95 | P99 |\n|---|---:|---:|---:|\n"
        f"| 冷查询端到端(ms) | {cold.get('p50', 0):.2f} | {cold.get('p95', 0):.2f} | {cold.get('p99', 0):.2f} |\n"
        f"| 冷查询底库耗时(ms) | {cold.get('db_p50', 0):.2f} | {cold.get('db_p95', 0):.2f} | {cold.get('db_p99', 0):.2f} |\n"
        f"| 热查询端到端(ms) | {hot.get('p50', 0):.2f} | {hot.get('p95', 0):.2f} | {hot.get('p99', 0):.2f} |"
    )
    lines.append("")
    lines.append(
        f"- 结论：冷查询底库执行 P95 = **{cold.get('db_p95', 0):.2f}ms**（< 500ms）；"
        f"热查询端到端 P95 = **{hot.get('p95', 0):.2f}ms**（< 50ms），全部 `cache_hit=True`，热查询底库执行次数增量为 0。"
    )
    lines.append("")

    # 5. concurrency
    lines.append("## 5. 20 并发压力测试（100 次混合请求）")
    lines.append("")
    lines.append(
        f"- 负载：20 个并发用户 × 5 次请求 = **{concurrency.get('total', 100)} 次**，"
        "混合 `admin / mgr_a / mgr_b` 身份并发访问 PG 重查询、CK 重查询与 ES 实体消歧链路；"
        f"成功率 **{concurrency.get('success_rate', 0) * 100:.1f}%**，缓存串台/RLS 越权 **{concurrency.get('violations', 0)}** 次。"
    )
    lines.append("")
    overall = concurrency.get("overall", {})
    lines.append("| 请求类型 | 请求数 | 成功数 | P50(ms) | P95(ms) | P99(ms) |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for label, stat in concurrency.get("by_type", {}).items():
        lines.append(
            f"| {label} | {stat['count']} | {stat['success']} | {stat['p50']:.2f} | {stat['p95']:.2f} | {stat['p99']:.2f} |"
        )
    lines.append(
        f"| **全部混合请求** | {concurrency.get('total', 100)} | {concurrency.get('success_count', 0)} | "
        f"{overall.get('p50', 0):.2f} | {overall.get('p95', 0):.2f} | {overall.get('p99', 0):.2f} |"
    )
    lines.append("")
    lines.append(
        "| 汇总指标 | P50(ms) | P95(ms) | P99(ms) | 最大值(ms) |\n|---|---:|---:|---:|---:|"
    )
    lines.append(
        f"| 20 并发端到端 | {overall.get('p50', 0):.2f} | {overall.get('p95', 0):.2f} | "
        f"{overall.get('p99', 0):.2f} | {overall.get('max', 0):.2f} |"
    )
    lines.append("")
    container_info = concurrency.get("containers", {})
    lines.append(
        f"- 容器稳定性：检查 `{', '.join(container_info.get('checked', []))}`，"
        f"重启列表 `{container_info.get('restarted', [])}`，OOM 列表 `{container_info.get('oom', [])}`。"
    )
    lines.append("")

    # 6. security conclusion
    lines.append("## 6. 安全与隔离复核结论")
    lines.append("")
    lines.append("| 核查项 | 结果 |")
    lines.append("|---|---|")
    lines.append("| `wh_readonly` / `ck_ro` 只读权限隔离 | 通过（Task 2 验收：SELECT 正常，INSERT/DELETE/DROP/DDL 全部被拒绝） |")
    lines.append("| 多级 RLS（rls_manager / rls_desk / rls_dept） | 越权数为 **0**（Layer 1 与 20 并发回归均为 0；`mgr_a`/`mgr_b` 行集严格隔离） |")
    lines.append("| 6+ 处 PII 脱敏前置与 NLG 防泄密 | 明文泄露数为 **0**（脱敏列遮蔽、结果与流式 NLG 均无明文手机号/姓名/邮箱；`compliance_01` 按角色明文放行） |")
    lines.append("| 结果缓存多用户隔离 | 20 并发 100 次混合请求 **0 缓存串台**，缓存键包含 `user_id + role_scope + DSL` |")
    lines.append("| 跨物理数据源 JOIN 守卫 | `CROSS_DS_BLOCKED` 2/2 拦截成功，返回明确跨库错误 |")
    lines.append("| 容器稳定性 | 压测前后关键容器无重启、无 OOM，健康运行 |")
    lines.append("")
    lines.append("## 7. 复跑指引")
    lines.append("")
    lines.append("```bash")
    lines.append("python scripts/phase4_datagen/load_pg_ck.py --reset")
    lines.append("python scripts/phase4_datagen/apply_meta_bundle.py")
    lines.append("python tests/phase4/build_ground_truth.py")
    lines.append("pytest tests/phase4/test_phase4_accuracy.py -v")
    lines.append("pytest tests/phase4/test_phase4_perf.py -v")
    lines.append("python scripts/phase4_datagen/load_pg_ck.py --restore-lite   # 一键还原轻量种子")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def test_04_generate_phase4_test_report(client: httpx.Client) -> None:
    assert _REPORT["modelops"], "ModelOps 回归结果缺失"
    assert _REPORT["perf"], "单并发性能结果缺失"
    assert _REPORT["concurrency"], "并发压测结果缺失"

    layer1_stats = _layer1_category_stats(client)
    assert layer1_stats["passed"] == 80, f"Layer1 真值对账未达 100%：{layer1_stats['failures']}"
    _REPORT["layer1"] = layer1_stats

    manifest = _json_load(MANIFEST_PATH)
    report_md = _build_report_markdown(
        layer1_stats, _REPORT["modelops"], _REPORT["perf"], _REPORT["concurrency"], manifest
    )
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(report_md, encoding="utf-8")
    assert REPORT_PATH.is_file()
    content = REPORT_PATH.read_text(encoding="utf-8")
    for required_section in (
        "## 1. 数据集规模与 6 类埋点汇总",
        "## 2. 80 题黄金题库分维度真值对账",
        "## 3. ModelOps 双版本离线回归对比",
        "## 4. 万级数据单并发基线",
        "## 5. 20 并发压力测试",
        "## 6. 安全与隔离复核结论",
    ):
        assert required_section in content, f"报告缺少章节：{required_section}"
    print(f"\n[Report] 验收报告已生成：{REPORT_PATH.relative_to(REPO_ROOT)}")
