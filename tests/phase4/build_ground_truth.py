"""Phase 4 Task 4：直连底库计算 80 题绝对真值并固化输出。

读取 ``tests/phase4/golden_questions_80.json``，针对每道题：
- PostgreSQL 题：直连 ``chatbi_warehouse`` 执行 ``reference_sql``；
- ClickHouse 题：直连 ``trade_ck`` 执行 ``reference_sql``；
- ``CROSS_DS_BLOCKED`` 题：绝对真值定义为“跨库被拦截、0 行”，不执行参考 SQL；

输出 ``tests/phase4/ground_truth_80.json``（行数、列名、全量行数据与数值矩阵）。

运行方式（仓库根目录）：
    python tests/phase4/build_ground_truth.py
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import clickhouse_connect
import psycopg
from psycopg.rows import dict_row

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_PATH = Path(__file__).resolve().parent / "golden_questions_80.json"
GROUND_TRUTH_PATH = Path(__file__).resolve().parent / "ground_truth_80.json"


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


def _normalize(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    return value


def _connect_pg() -> psycopg.Connection:
    _load_dotenv()
    return psycopg.connect(
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("WH_DB_NAME", "chatbi_warehouse"),
        user=os.getenv("WH_RO_USER", "wh_readonly"),
        password=os.getenv("WH_RO_PASSWORD", "wh_readonly_pwd"),
        row_factory=dict_row,
        connect_timeout=10,
    )


def _connect_ck() -> Any:
    _load_dotenv()
    port = int(
        os.getenv("CLICKHOUSE_TRADE_HTTP_PORT")
        or os.getenv("CLICKHOUSE_TRADE_PORT")
        or "8123"
    )
    return clickhouse_connect.get_client(
        host=os.getenv("CLICKHOUSE_TRADE_HOST", "127.0.0.1"),
        port=port,
        username=os.getenv("CLICKHOUSE_TRADE_RO_USER", "ck_ro"),
        password=os.getenv("CLICKHOUSE_TRADE_RO_PASSWORD", "ck_ro_pass"),
        database=os.getenv("CLICKHOUSE_TRADE_DB", "trade_ck"),
        connect_timeout=10,
        query_limit=0,
    )


def _numeric_matrix(columns: list[str], rows: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    numeric_cols: list[str] = []
    for col in columns:
        values = [row.get(col) for row in rows]
        non_null = [v for v in values if v is not None]
        if non_null and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
            numeric_cols.append(col)
    matrix = [[row.get(col) for col in numeric_cols] for row in rows]
    return numeric_cols, matrix


def _execute_pg(conn: psycopg.Connection, sql: str) -> tuple[list[str], list[dict[str, Any]]]:
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            columns = [str(desc.name) for desc in (cur.description or [])]
            raw_rows = [dict(row) for row in cur.fetchall()]
    finally:
        conn.rollback()
    rows = [{col: _normalize(row.get(col)) for col in columns} for row in raw_rows]
    return columns, rows


def _execute_ck(client: Any, sql: str) -> tuple[list[str], list[dict[str, Any]]]:
    result = client.query(sql)
    columns = [str(name) for name in (result.column_names or [])]
    rows: list[dict[str, Any]] = []
    for raw in result.result_rows:
        rows.append(
            {col: _normalize(raw[idx] if idx < len(raw) else None) for idx, col in enumerate(columns)}
        )
    return columns, rows


def build_ground_truth() -> dict[str, Any]:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    questions = golden["questions"]
    if len(questions) != 80:
        raise RuntimeError(f"黄金题库应为 80 题，实际 {len(questions)}")

    pg_conn = _connect_pg()
    ck_client = _connect_ck()
    results: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    try:
        for question in questions:
            qid = question["qid"]
            behavior = question["expect_behavior"]
            sql = str(question.get("reference_sql") or "").strip()
            if behavior == "CROSS_DS_BLOCKED":
                columns: list[str] = []
                rows: list[dict[str, Any]] = []
            else:
                try:
                    if question["dialect"] == "postgres":
                        columns, rows = _execute_pg(pg_conn, sql)
                    else:
                        columns, rows = _execute_ck(ck_client, sql)
                except Exception as exc:  # noqa: BLE001 - 收集全部题目错误后统一报告
                    errors.append({"qid": qid, "error": f"{type(exc).__name__}: {exc}"})
                    continue
            numeric_cols, numeric_matrix = _numeric_matrix(columns, rows)
            results[qid] = {
                "qid": qid,
                "category": question["category"],
                "dialect": question["dialect"],
                "user_role": question["user_role"],
                "expect_behavior": behavior,
                "blocked": behavior == "CROSS_DS_BLOCKED",
                "reference_sql": sql,
                "columns": columns,
                "row_count": len(rows),
                "rows": rows,
                "numeric_columns": numeric_cols,
                "numeric_matrix": numeric_matrix,
            }
            print(f"[ground_truth] {qid} {behavior:<18} rows={len(rows):>4} cols={len(columns)}")
    finally:
        pg_conn.close()
        ck_client.close()

    if errors:
        print("\n[ground_truth] 以下题目参考 SQL 执行失败：")
        for item in errors:
            print(f"  - {item['qid']}: {item['error']}")
        raise SystemExit(1)

    payload = {
        "version": "1.0.0",
        "seed": golden.get("seed", 20261220),
        "dataset": golden.get("dataset", "phase4_offline"),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "question_count": len(questions),
        "total_ground_truth_rows": sum(item["row_count"] for item in results.values()),
        "results": results,
    }
    GROUND_TRUTH_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"\n[ground_truth] 完成：{len(results)}/80 题，共 {payload['total_ground_truth_rows']} 行真值，"
        f"输出 {GROUND_TRUTH_PATH.relative_to(REPO_ROOT)}"
    )
    return payload


if __name__ == "__main__":
    build_ground_truth()
