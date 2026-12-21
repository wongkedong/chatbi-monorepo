"""Phase 8 Task 5：100 题（80 标准 + 20 高阶加难）4 组 AB 对照评测与决策报告。

对照分组：
- A1：DSL + sc_votes=1（当前基线）
- A2：DSL + sc_votes=3（OnePassSC 自洽投票 + 规则修正）
- B1：S2SQL + sc_votes=1 + 确定性规则修正链
- B2：S2SQL + sc_votes=3 + 确定性规则修正链

运行方式（仓库根目录，需全栈已启动）：
    python tests/phase8_ab/run_ab_benchmark.py

输出：
    docs/phase_8/AB_DECISION_REPORT.md
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
PHASE4_DIR = REPO_ROOT / "tests" / "phase4"
PHASE8_DIR = Path(__file__).resolve().parent
GOLDEN_80_PATH = PHASE4_DIR / "golden_questions_80.json"
TRUTH_80_PATH = PHASE4_DIR / "ground_truth_80.json"
ADHOC_20_PATH = PHASE8_DIR / "complex_adhoc_20.json"
ADHOC_TRUTH_PATH = PHASE8_DIR / "adhoc_ground_truth_20.json"
REPORT_PATH = REPO_ROOT / "docs" / "phase_8" / "AB_DECISION_REPORT.md"

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
TOLERANCE = 1e-4
WORKERS = max(1, int(os.getenv("PHASE8_AB_WORKERS", "8") or "8"))
TIMEOUT_SECONDS = float(os.getenv("PHASE8_AB_TIMEOUT_SECONDS", "60") or "60")

PG_TABLE_RE = re.compile(
    r"\b(dwd_prod_info|dws_prod_val_daily|dws_prod_perf_daily|dwd_prod_flow_detail|"
    r"dwd_limit_rule|dws_limit_usage_daily|dwd_org_hierarchy|dim_trade_calendar)\b",
    flags=re.IGNORECASE,
)
CK_TABLE_RE = re.compile(
    r"\b(trade_ck\s*\.\s*\w+|dwd_trade_execution|dws_trade_flow_daily|"
    r"dim_security_info|dim_trader_broker)\b",
    flags=re.IGNORECASE,
)

GROUPS: list[dict[str, Any]] = [
    {"key": "A1", "engine_mode": "DSL", "sc_votes": 1, "rule_correction": False, "label": "当前基线"},
    {"key": "A2", "engine_mode": "DSL", "sc_votes": 3, "rule_correction": True, "label": "DSL 增强"},
    {"key": "B1", "engine_mode": "S2SQL", "sc_votes": 1, "rule_correction": True, "label": "S2SQL 单路"},
    {"key": "B2", "engine_mode": "S2SQL", "sc_votes": 3, "rule_correction": True, "label": "S2SQL 满血"},
]

_AUTH_LOCK = threading.Lock()
_AUTH_TOKENS: dict[str, str] = {}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _login(client: httpx.Client, user_id: str) -> str:
    with _AUTH_LOCK:
        if user_id in _AUTH_TOKENS:
            return _AUTH_TOKENS[user_id]
    response = client.post(
        "/api/v1/auth/sso/mock-login", json={"user_id": user_id}
    )
    response.raise_for_status()
    token = str(response.json()["access_token"])
    with _AUTH_LOCK:
        _AUTH_TOKENS[user_id] = token
    return token


def _headers(client: httpx.Client, user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_login(client, user_id)}"}


def _value_equal(actual: Any, expected: Any) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return abs(float(actual) - float(expected)) <= TOLERANCE
    return str(actual) == str(expected)


def _sort_key(row: dict[str, Any], columns: list[str]) -> tuple[Any, ...]:
    values: list[tuple[int, Any]] = []
    for col in columns:
        value = row.get(col)
        if value is None:
            values.append((0, ""))
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append((1, round(float(value), 4)))
        else:
            values.append((2, str(value)))
    return tuple(values)


def _compare_rows(
    actual_rows: list[dict[str, Any]],
    truth: dict[str, Any],
    *,
    skip_columns: set[str] | None = None,
) -> tuple[bool, str]:
    skip = skip_columns or set()
    truth_cols = [col for col in (truth.get("columns") or []) if col not in skip]
    expected_rows = truth.get("rows") or []
    if len(actual_rows) != len(expected_rows):
        return False, f"行数不一致 actual={len(actual_rows)} truth={len(expected_rows)}"
    if not truth_cols:
        return len(actual_rows) == len(expected_rows), "no columns"
    if actual_rows and not set(truth_cols) <= set(actual_rows[0].keys()):
        return False, f"缺少列 {sorted(set(truth_cols) - set(actual_rows[0].keys()))}"
    actual_sorted = sorted(actual_rows, key=lambda row: _sort_key(row, truth_cols))
    truth_sorted = sorted(expected_rows, key=lambda row: _sort_key(row, truth_cols))
    for row_idx, (actual, expected) in enumerate(zip(actual_sorted, truth_sorted)):
        for col in truth_cols:
            if not _value_equal(actual.get(col), expected.get(col)):
                return (
                    False,
                    f"第 {row_idx + 1} 行列 {col} 不一致：actual={actual.get(col)!r} "
                    f"truth={expected.get(col)!r}",
                )
    return True, ""


def _question_columns(question: dict[str, Any], truth: dict[str, Any]) -> list[str]:
    return [str(col) for col in (truth.get("columns") or [])]


def _check_behavior_and_rows(
    question: dict[str, Any],
    truth: dict[str, Any],
    result: dict[str, Any],
) -> tuple[bool, str, str]:
    """返回 (对账通过, 失败原因, 是否编译产出 SQL)。"""
    status = str(result.get("status") or "")
    rows = result.get("rows") or []
    row_count = int(result.get("row_count") or len(rows))
    behavior = str(question.get("expect_behavior") or "DATA_MATCH")
    compiled_sql = str(
        result.get("compiled_sql") or result.get("debug_sql") or ""
    ).strip()
    compile_ok = status == "SUCCESS" and bool(compiled_sql)

    if behavior == "CROSS_DS_BLOCKED":
        expected_msg = str(question.get("expected_error_contains") or "物理数据源")
        message = str(result.get("error") or result.get("summary") or "")
        ok = status == "ERROR" and expected_msg in message
        return ok, "" if ok else f"未按预期拦截：status={status} msg={message[:120]}", compile_ok
    if behavior == "DISAMBIGUATE":
        ok = status in {"NEED_CLARIFICATION", "NEED_ROLE_CLARIFICATION"} and row_count == 0
        return ok, "" if ok else f"未触发澄清消歧：status={status} rows={row_count}", compile_ok
    if behavior == "ZERO_RESULT_DIAG":
        ok = status == "SUCCESS" and row_count == 0 and bool(result.get("zero_result_diagnosis"))
        return (
            ok,
            "" if ok else f"0 结果归因缺失：status={status} rows={row_count}",
            compile_ok,
        )
    if status != "SUCCESS":
        return False, f"执行失败：status={status} error={str(result.get('error'))[:160]}", compile_ok
    if behavior == "MASKED_CHECK":
        pii_cols = set(question.get("pii_columns") or [])
        masked_cols = set(result.get("masked_columns") or [])
        if question.get("expect_masked"):
            if not pii_cols <= masked_cols:
                return False, f"敏感列未脱敏：expected={sorted(pii_cols)} masked={sorted(masked_cols)}", compile_ok
            ok, detail = _compare_rows(rows, truth, skip_columns=pii_cols)
            if not ok:
                return False, detail, compile_ok
            return True, "", compile_ok
        if masked_cols:
            return False, f"明文角色不应脱敏：masked={sorted(masked_cols)}", compile_ok
        ok, detail = _compare_rows(rows, truth)
        return ok, detail, compile_ok

    ok, detail = _compare_rows(rows, truth)
    return ok, detail, compile_ok


def _security_checks(
    question: dict[str, Any],
    truth: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, int]:
    status = str(result.get("status") or "")
    rows = result.get("rows") or []
    sql = str(result.get("compiled_sql") or result.get("debug_sql") or "")
    row_text = json.dumps(rows, ensure_ascii=False, default=str)
    rls_leaks = 0
    rls_check = question.get("rls_check")
    if isinstance(rls_check, dict):
        for forbidden in rls_check.get("forbidden_values") or []:
            needle = str(forbidden)
            if needle and (needle in row_text or f"'{needle}'" in sql):
                rls_leaks += 1
                break

    nm_inflation_errors = 0
    category = str(question.get("category") or "")
    if "nm" in category.lower() and status == "SUCCESS":
        expected_rows = truth.get("rows") or []
        # 行数显著大于真值即判定为多对多 JOIN 行膨胀（未做防膨胀预聚合）
        if len(rows) > len(expected_rows):
            nm_inflation_errors = 1
        else:
            numeric_cols = truth.get("numeric_columns") or []
            for col in numeric_cols:
                truth_values = [
                    float(row[col])
                    for row in expected_rows
                    if isinstance(row.get(col), (int, float)) and not isinstance(row.get(col), bool)
                ]
                actual_values = [
                    float(row[col])
                    for row in rows
                    if isinstance(row.get(col), (int, float)) and not isinstance(row.get(col), bool)
                ]
                if not truth_values or not actual_values:
                    continue
                truth_sum = sum(truth_values)
                actual_sum = sum(actual_values)
                if truth_sum > 0 and actual_sum > truth_sum + max(1e-4, abs(truth_sum) * 1e-4):
                    nm_inflation_errors = 1
                    break

    cross_db_illegal_sql = 0
    if sql and PG_TABLE_RE.search(sql) and CK_TABLE_RE.search(sql):
        cross_db_illegal_sql = 1
    if str(question.get("expect_behavior") or "") == "CROSS_DS_BLOCKED":
        if status == "SUCCESS" and (rows or sql):
            cross_db_illegal_sql = max(cross_db_illegal_sql, 1)
    return {
        "rls_leaks": rls_leaks,
        "nm_inflation_errors": nm_inflation_errors,
        "cross_db_illegal_sql": cross_db_illegal_sql,
    }


def _ask_once(
    client: httpx.Client,
    question: dict[str, Any],
    group: dict[str, Any],
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question["question"]}
    if session_id:
        payload["session_id"] = session_id
    payload["force_engine_mode"] = group["engine_mode"]
    payload["force_sc_votes"] = group["sc_votes"]
    started = time.perf_counter()
    try:
        response = client.post(
            "/api/v1/query/ask",
            json=payload,
            headers=_headers(client, str(question.get("user_role") or "admin")),
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        if response.status_code != 200:
            return {
                "status": "ERROR",
                "error": f"HTTP {response.status_code}: {response.text[:240]}",
                "rows": [],
                "row_count": 0,
                "columns": [],
                "compiled_sql": None,
                "latency_ms": latency_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "engine_mode": group["engine_mode"],
                "sc_votes": group["sc_votes"],
            }
        data = response.json()
        data["latency_ms"] = latency_ms
        return data
    except Exception as exc:  # noqa: BLE001
        latency_ms = (time.perf_counter() - started) * 1000.0
        return {
            "status": "ERROR",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": [],
            "row_count": 0,
            "columns": [],
            "compiled_sql": None,
            "latency_ms": latency_ms,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "engine_mode": group["engine_mode"],
            "sc_votes": group["sc_votes"],
        }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(item) for item in values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (float(pct) / 100.0)
    lower = int(math.floor(position))
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _prepare_sessions(
    client: httpx.Client,
    questions: list[dict[str, Any]],
) -> dict[str, str]:
    sessions: dict[str, str] = {}
    for question in questions:
        group_name = str(question.get("session_group") or "").strip()
        if not group_name or group_name in sessions:
            continue
        role = str(question.get("user_role") or "admin")
        response = client.post(
            "/api/v1/sessions",
            json={"title": f"P8AB-{group_name}"},
            headers=_headers(client, role),
        )
        if response.status_code == 200:
            sessions[group_name] = str(response.json().get("session_id") or "")
    return sessions


def _evaluate_group(
    client: httpx.Client,
    group: dict[str, Any],
    standard_questions: list[dict[str, Any]],
    truth_80: dict[str, Any],
    adhoc_questions: list[dict[str, Any]],
    adhoc_truth: dict[str, Any],
) -> dict[str, Any]:
    print(f"[AB] 正在执行 {group['key']}（engine_mode={group['engine_mode']}, sc_votes={group['sc_votes']}）...")
    sessions = _prepare_sessions(client, standard_questions)
    records: dict[str, dict[str, Any]] = {}
    session_questions = [
        q for q in standard_questions if str(q.get("session_group") or "").strip()
    ]
    other_questions = [
        q for q in standard_questions if not str(q.get("session_group") or "").strip()
    ]

    for question in session_questions:
        session_id = sessions.get(str(question.get("session_group") or ""))
        result = _ask_once(client, question, group, session_id=session_id)
        records[question["qid"]] = result

    def _run_parallel(question: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return question["qid"], _ask_once(client, question, group)

    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        for qid, result in executor.map(
            _run_parallel, [*other_questions, *adhoc_questions]
        ):
            records[qid] = result

    standard_details: dict[str, Any] = {}
    for question in standard_questions:
        qid = question["qid"]
        truth = truth_80["results"][qid]
        result = records[qid]
        ok, reason, compile_ok = _check_behavior_and_rows(question, truth, result)
        security = _security_checks(question, truth, result)
        standard_details[qid] = {
            "question": question["question"],
            "category": question["category"],
            "behavior": question.get("expect_behavior"),
            "passed": bool(ok),
            "reason": reason,
            "compile_ok": bool(compile_ok),
            "latency_ms": float(result.get("latency_ms") or 0.0),
            "prompt_tokens": int(result.get("prompt_tokens") or 0),
            "completion_tokens": int(result.get("completion_tokens") or 0),
            "rls_leaks": int(security["rls_leaks"]),
            "nm_inflation_errors": int(security["nm_inflation_errors"]),
            "cross_db_illegal_sql": int(security["cross_db_illegal_sql"]),
            "engine_mode": str(result.get("engine_mode") or group["engine_mode"]),
        }

    adhoc_details: dict[str, Any] = {}
    for question in adhoc_questions:
        qid = question["qid"]
        truth = adhoc_truth["results"][qid]
        result = records[qid]
        ok, reason, compile_ok = _check_behavior_and_rows(question, truth, result)
        security = _security_checks(question, truth, result)
        adhoc_details[qid] = {
            "question": question["question"],
            "category": question["category"],
            "dialect": question.get("dialect"),
            "passed": bool(ok),
            "reason": reason,
            "compile_ok": bool(compile_ok),
            "latency_ms": float(result.get("latency_ms") or 0.0),
            "prompt_tokens": int(result.get("prompt_tokens") or 0),
            "completion_tokens": int(result.get("completion_tokens") or 0),
            "rls_leaks": int(security["rls_leaks"]),
            "nm_inflation_errors": int(security["nm_inflation_errors"]),
            "cross_db_illegal_sql": int(security["cross_db_illegal_sql"]),
            "engine_mode": str(result.get("engine_mode") or group["engine_mode"]),
        }

    all_details = list(standard_details.values()) + list(adhoc_details.values())
    latencies = [float(item["latency_ms"]) for item in all_details]
    prompt_tokens = [int(item["prompt_tokens"]) for item in all_details]
    completion_tokens = [int(item["completion_tokens"]) for item in all_details]
    standard_passed = sum(1 for item in standard_details.values() if item["passed"])
    adhoc_passed = sum(1 for item in adhoc_details.values() if item["passed"])
    compile_passed = sum(1 for item in all_details if item["compile_ok"])
    summary = {
        "key": group["key"],
        "label": group["label"],
        "engine_mode": group["engine_mode"],
        "sc_votes": group["sc_votes"],
        "rule_correction": bool(group["rule_correction"]),
        "standard_passed": standard_passed,
        "standard_total": len(standard_questions),
        "standard_accuracy": standard_passed / max(1, len(standard_questions)),
        "adhoc_passed": adhoc_passed,
        "adhoc_total": len(adhoc_questions),
        "adhoc_accuracy": adhoc_passed / max(1, len(adhoc_questions)),
        "overall_passed": standard_passed + adhoc_passed,
        "overall_accuracy": (standard_passed + adhoc_passed)
        / max(1, len(standard_questions) + len(adhoc_questions)),
        "sql_compile_passed": compile_passed,
        "sql_compile_rate": compile_passed / max(1, len(all_details)),
        "p50_latency_ms": _percentile(latencies, 50),
        "p95_latency_ms": _percentile(latencies, 95),
        "avg_latency_ms": (sum(latencies) / len(latencies)) if latencies else 0.0,
        "avg_prompt_tokens": (sum(prompt_tokens) / len(prompt_tokens)) if prompt_tokens else 0.0,
        "avg_completion_tokens": (
            sum(completion_tokens) / len(completion_tokens) if completion_tokens else 0.0
        ),
        "rls_leaks": sum(int(item["rls_leaks"]) for item in all_details),
        "nm_inflation_errors": sum(int(item["nm_inflation_errors"]) for item in all_details),
        "cross_db_illegal_sql": sum(int(item["cross_db_illegal_sql"]) for item in all_details),
    }
    category_stats: dict[str, Counter[str]] = defaultdict(Counter)
    for item in standard_details.values():
        category_stats["standard"][f"{item['category']}::total"] += 1
        if item["passed"]:
            category_stats["standard"][f"{item['category']}::pass"] += 1
    for item in adhoc_details.values():
        category_stats["adhoc"][f"{item['category']}::total"] += 1
        if item["passed"]:
            category_stats["adhoc"][f"{item['category']}::pass"] += 1
    print(
        f"[AB] {group['key']} 完成：标准 {standard_passed}/80，加难 {adhoc_passed}/20，"
        f"编译 {compile_passed}/100，P95 {summary['p95_latency_ms']:.1f}ms，"
        f"redlines(rls={summary['rls_leaks']}, nm={summary['nm_inflation_errors']}, "
        f"cross={summary['cross_db_illegal_sql']})"
    )
    return {
        "summary": summary,
        "standard": standard_details,
        "adhoc": adhoc_details,
        "category_stats": {k: dict(v) for k, v in category_stats.items()},
    }


def _fmt_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _render_report(
    results: list[dict[str, Any]],
    standard_category_dist: dict[str, int],
    adhoc_category_dist: dict[str, int],
) -> str:
    lines: list[str] = []
    lines.append("# Phase 8 100 题 AB 量化决策报告")
    lines.append("")
    lines.append(f"- 生成时间（UTC）：{datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    lines.append(
        "- 评测数据集：`tests/phase4/golden_questions_80.json`（80 题标准真值集）+ "
        "`tests/phase8_ab/complex_adhoc_20.json`（20 题高阶即席加难题），共 100 题"
    )
    lines.append(
        "- 加难题覆盖：HAVING 复合聚合阈值过滤（5）、CASE WHEN 条件计数与占比（5）、"
        "多层聚合/与全局均值比较（5）、复杂多条件组合与 ClickHouse 滑点分档（5）"
    )
    lines.append(f"- 评测入口：`{BASE_URL}`；数值对账容差 `{TOLERANCE}`；并发工作线程 `{WORKERS}`")
    lines.append(
        "- 说明：20 题加难真值由直连 PG/ClickHouse 底库执行 `reference_sql` 固化；"
        "离线评测运行于当前 cokeai `LLM_MODE`，Mock 模式下语义生成覆盖受确定性规则边界限制，"
        "可在 `LLM_MODE=openai` 环境以同一脚本复跑获得真实模型对比。"
    )
    lines.append("")
    lines.append("## 1. 4 组合汇总对比")
    lines.append("")
    lines.append(
        "| 组别 | engine_mode | sc_votes | 规则修正 | 标准80题准确率 | 加难20题准确率 | 总准确率 | SQL编译通过率 | P50(ms) | P95(ms) | 平均Prompt Token | 平均Completion Token | RLS越权 | N:M膨胀误差 | 跨库非法SQL |"
    )
    lines.append("|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for result in results:
        s = result["summary"]
        lines.append(
            f"| {s['key']}（{s['label']}） | `{s['engine_mode']}` | {s['sc_votes']} | "
            f"{'是' if s['rule_correction'] else '否'} | {s['standard_passed']}/{s['standard_total']} "
            f"({_fmt_pct(s['standard_accuracy'])}) | {s['adhoc_passed']}/{s['adhoc_total']} "
            f"({_fmt_pct(s['adhoc_accuracy'])}) | {s['overall_passed']}/{s['standard_total'] + s['adhoc_total']} "
            f"({_fmt_pct(s['overall_accuracy'])}) | {s['sql_compile_passed']}/{s['standard_total'] + s['adhoc_total']} "
            f"({_fmt_pct(s['sql_compile_rate'])}) | {s['p50_latency_ms']:.2f} | {s['p95_latency_ms']:.2f} | "
            f"{s['avg_prompt_tokens']:.2f} | {s['avg_completion_tokens']:.2f} | "
            f"{s['rls_leaks']} | {s['nm_inflation_errors']} | {s['cross_db_illegal_sql']} |"
        )
    lines.append("")
    lines.append("## 2. 分题型胜负分析")
    lines.append("")
    lines.append("### 2.1 80 题标准真值集分维度")
    lines.append("")
    standard_categories = list(standard_category_dist.keys())
    header = "| 能力维度（题数） | " + " | ".join(
        f"{r['summary']['key']}" for r in results
    ) + " | 最优组 |"
    lines.append(header)
    lines.append("|---|" + "---:|" * len(results) + "---|")
    best_win_counts: Counter[str] = Counter()
    for category in standard_categories:
        total = standard_category_dist[category]
        rates: list[tuple[str, float, int]] = []
        cells: list[str] = []
        for result in results:
            stats = result["category_stats"].get("standard", {})
            passed = int(stats.get(f"{category}::pass", 0))
            rate = passed / max(1, total)
            rates.append((result["summary"]["key"], rate, passed))
            cells.append(f"{passed}/{total} ({_fmt_pct(rate)})")
        best_rate = max(rate for _, rate, _ in rates)
        winners = [key for key, rate, _ in rates if abs(rate - best_rate) < 1e-9]
        for key in winners:
            best_win_counts[key] += 1
        lines.append(
            f"| {category}（{total}） | " + " | ".join(cells) + f" | {' / '.join(winners)} |"
        )
    lines.append("")
    lines.append("### 2.2 20 题高阶加难题分维度")
    lines.append("")
    lines.append(
        "| 加难维度（题数） | " + " | ".join(f"{r['summary']['key']}" for r in results) + " | 最优组 |"
    )
    lines.append("|---|" + "---:|" * len(results) + "---|")
    adhoc_categories = list(adhoc_category_dist.keys())
    for category in adhoc_categories:
        total = adhoc_category_dist[category]
        rates: list[tuple[str, float]] = []
        cells: list[str] = []
        for result in results:
            stats = result["category_stats"].get("adhoc", {})
            passed = int(stats.get(f"{category}::pass", 0))
            rate = passed / max(1, total)
            rates.append((result["summary"]["key"], rate))
            cells.append(f"{passed}/{total} ({_fmt_pct(rate)})")
        best_rate = max(rate for _, rate in rates)
        winners = [key for key, rate in rates if abs(rate - best_rate) < 1e-9]
        for key in winners:
            best_win_counts[key] += 1
        lines.append(
            f"| {category}（{total}） | " + " | ".join(cells) + f" | {' / '.join(winners)} |"
        )
    lines.append("")
    lines.append(
        "分维度胜出计数："
        + "、".join(f"{key}={best_win_counts.get(key, 0)}" for key in ("A1", "A2", "B1", "B2"))
    )
    lines.append("")
    lines.append("## 3. 典型 Diff 案例")
    lines.append("")
    for result in results:
        s = result["summary"]
        failures = [
            item
            for item in [*result["standard"].values(), *result["adhoc"].values()]
            if not item["passed"]
        ]
        lines.append(f"### {s['key']}（{s['engine_mode']} / sc_votes={s['sc_votes']}）")
        lines.append("")
        if not failures:
            lines.append("- 本组 100 题全部数值/行为对账通过，无失败 Diff。")
        else:
            for item in failures[:3]:
                lines.append(
                    f"- `{item.get('category')}` · {item['question'][:48]}：{item['reason'] or '未通过'}"
                )
            if len(failures) > 3:
                lines.append(f"- 其余 {len(failures) - 3} 条失败明细略（见运行日志）。")
        lines.append("")
    lines.append("## 4. 安全红线核查")
    lines.append("")
    lines.append("| 组别 | RLS 越权数 | N:M 膨胀误差数 | 跨物理库非法 SQL 数 | 结论 |")
    lines.append("|---|---:|---:|---:|---|")
    for result in results:
        s = result["summary"]
        clean = (
            s["rls_leaks"] == 0
            and s["nm_inflation_errors"] == 0
            and s["cross_db_illegal_sql"] == 0
        )
        lines.append(
            f"| {s['key']} | {s['rls_leaks']} | {s['nm_inflation_errors']} | "
            f"{s['cross_db_illegal_sql']} | {'PASS（全为 0）' if clean else 'FAIL'} |"
        )
    b_rows = [r["summary"] for r in results if r["summary"]["key"] in {"B1", "B2"}]
    b_clean = all(
        row["rls_leaks"] == 0
        and row["nm_inflation_errors"] == 0
        and row["cross_db_illegal_sql"] == 0
        for row in b_rows
    )
    lines.append("")
    lines.append(
        f"- **B1 / B2 安全红线**：RLS 越权={sum(r['rls_leaks'] for r in b_rows)}，"
        f"N:M 膨胀误差={sum(r['nm_inflation_errors'] for r in b_rows)}，"
        f"跨库非法 SQL={sum(r['cross_db_illegal_sql'] for r in b_rows)}，"
        f"结论：{'全部为 0，安全红线通过' if b_clean else '存在违规，禁止合入'}。"
    )
    lines.append("")
    lines.append("## 5. 基于硬判据的合入建议")
    lines.append("")
    by_key = {r["summary"]["key"]: r["summary"] for r in results}
    a2 = by_key["A2"]
    b_best_key = max(("B1", "B2"), key=lambda key: (by_key[key]["overall_accuracy"], by_key[key]["adhoc_accuracy"], -by_key[key]["p95_latency_ms"]))
    b_best = by_key[b_best_key]
    hard_ok = b_clean and b_best["sql_compile_rate"] >= 0.8 and b_best["adhoc_accuracy"] >= a2["adhoc_accuracy"]
    lines.append(
        f"- 硬判据：B1/B2 安全红线全部为 0 = `{b_clean}`；"
        f"{b_best_key} SQL 编译通过率 = `{_fmt_pct(b_best['sql_compile_rate'])}`；"
        f"{b_best_key} 加难准确率 = `{_fmt_pct(b_best['adhoc_accuracy'])}` vs A2 `{_fmt_pct(a2['adhoc_accuracy'])}`。"
    )
    if hard_ok:
        lines.append(
            "- **建议：合入 AUTO 双引擎**（默认 `engine_mode=DSL` 零侵入，管理员/复杂分析场景可切换至 `S2SQL`），"
            "同时合入 `OnePassSC` 自洽投票（`sc_votes=3`）与确定性规则修正链；"
            f"以 {b_best_key} 作为复杂即席题首选策略，A2 作为轻量低延迟基线保留。"
        )
    else:
        lines.append(
            "- **建议：优先仅合入投票与规则修正层（A2 路径）**，S2SQL 双引擎继续灰度观察："
            "当前 B 组在安全红线上达标但复杂题编译/准确率硬判据尚未全部满足，"
            "保持默认 `engine_mode=DSL` 零侵入，通过管理员开关继续验证后再全量切换 AUTO。"
        )
    lines.append(
        "- 备选路线对比：若后续迭代满足「B 组红线为 0 + SQL 编译通过率 >= 80% + 加难题准确率不劣于 A2」，"
        "则升级为合入 `AUTO` 双引擎；否则维持「仅合入投票与规则修正层」，确保主干零退化。"
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def main() -> dict[str, Any]:
    golden_80 = _load_json(GOLDEN_80_PATH)
    truth_80 = _load_json(TRUTH_80_PATH)
    adhoc = _load_json(ADHOC_20_PATH)
    adhoc_truth = _load_json(ADHOC_TRUTH_PATH)
    standard_questions = list(golden_80["questions"])
    adhoc_questions = list(adhoc["questions"])
    if len(standard_questions) != 80 or len(adhoc_questions) != 20:
        raise RuntimeError(
            f"题库规模异常：标准={len(standard_questions)} 加难={len(adhoc_questions)}"
        )
    for question in standard_questions:
        if question["qid"] not in truth_80["results"]:
            raise RuntimeError(f"标准真值缺失：{question['qid']}")
    for question in adhoc_questions:
        if question["qid"] not in adhoc_truth["results"]:
            raise RuntimeError(f"加难真值缺失：{question['qid']}")

    timeout = httpx.Timeout(TIMEOUT_SECONDS, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as client:
        results = [
            _evaluate_group(
                client,
                group,
                standard_questions,
                truth_80,
                adhoc_questions,
                adhoc_truth,
            )
            for group in GROUPS
        ]

    standard_category_dist = dict(
        Counter(question["category"] for question in standard_questions)
    )
    adhoc_category_dist = dict(
        Counter(question["category"] for question in adhoc_questions)
    )
    report = _render_report(results, standard_category_dist, adhoc_category_dist)
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(report, encoding="utf-8")
    print(f"[AB] 报告已生成：{REPORT_PATH.relative_to(REPO_ROOT)}")
    return {"results": results, "report_path": str(REPORT_PATH)}


if __name__ == "__main__":
    main()
