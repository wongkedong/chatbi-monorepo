"""Phase 4 Task 2：PostgreSQL 与 ClickHouse 高速批量灌库与可逆还原工具。

用法（仓库根目录）：
    python scripts/phase4_datagen/load_pg_ck.py --reset         # 灌入 11.2 万行离线数据集
    python scripts/phase4_datagen/load_pg_ck.py --verify-only   # 仅比对两库实时行数与 manifest
    python scripts/phase4_datagen/load_pg_ck.py --restore-lite  # 一键还原 Phase 1~3B 轻量种子

实现要点：
- PostgreSQL：应用 ddl_phase4_pg.sql（含复合索引/外键/只读授权），
  使用 COPY ... FROM STDIN (FORMAT csv) 高速灌入 8 张表（约 5.9 万行）；
- ClickHouse：应用 ddl_phase4_ck.sql（MergeTree 按月分区），
  使用 clickhouse-connect 的 insert_df 高速灌入 4 张表（约 5.2 万行）；
- --restore-lite：删除 Phase 4 表后调用现有 init_seed.py 与 infra/clickhouse/init_trade.sql；
- 灌入耗时写入 datasets/phase4_offline/load_timings.json，供 --verify-only 与测试复核。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import clickhouse_connect
import pandas as pd
import psycopg

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "datasets" / "phase4_offline"
MANIFEST_PATH = DATA_DIR / "manifest.json"
TIMINGS_PATH = DATA_DIR / "load_timings.json"
PG_DDL_PATH = Path(__file__).resolve().parent / "ddl_phase4_pg.sql"
CK_DDL_PATH = Path(__file__).resolve().parent / "ddl_phase4_ck.sql"
INIT_SEED_PATH = REPO_ROOT / "ChatbiPlatform" / "cokecatalog" / "app" / "db" / "init_seed.py"
CK_LITE_SQL_PATH = REPO_ROOT / "infra" / "clickhouse" / "init_trade.sql"

PG_RESET_TABLES: list[str] = [
    "dim_trade_calendar",
    "dwd_org_hierarchy",
    "dwd_prod_info",
    "dws_prod_val_daily",
    "dws_prod_perf_daily",
    "dwd_prod_flow_detail",
    "dwd_limit_rule",
    "dws_limit_usage_daily",
]
CK_RESET_TABLES: list[str] = [
    "dim_security_info",
    "dim_trader_broker",
    "dwd_trade_execution",
    "dws_trade_flow_daily",
]
CK_DATE_COLUMNS: dict[str, list[str]] = {
    "dim_security_info": ["listing_date"],
    "dim_trader_broker": ["hire_date"],
    "dwd_trade_execution": ["trade_date", "settlement_date"],
    "dws_trade_flow_daily": ["trade_date"],
}
# PostgreSQL 灌入顺序：日历 → 组织/产品维表 → 事实/派生表（满足 FK 依赖）
PG_LOAD_ORDER: list[str] = [
    "dim_trade_calendar",
    "dwd_org_hierarchy",
    "dwd_prod_info",
    "dws_prod_val_daily",
    "dws_prod_perf_daily",
    "dwd_prod_flow_detail",
    "dwd_limit_rule",
    "dws_limit_usage_daily",
]
CK_LOAD_ORDER: list[str] = [
    "dim_security_info",
    "dim_trader_broker",
    "dwd_trade_execution",
    "dws_trade_flow_daily",
]


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------
def _load_dotenv() -> None:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _pg_admin_cfg() -> dict[str, Any]:
    _load_dotenv()
    return {
        "host": os.getenv("POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.getenv("POSTGRES_PORT", "5432")),
        "dbname": os.getenv("WH_DB_NAME", "chatbi_warehouse"),
        "user": os.getenv("WH_ADMIN_USER") or os.getenv("POSTGRES_USER", "postgres"),
        "password": os.getenv("WH_ADMIN_PASSWORD") or os.getenv("POSTGRES_PASSWORD", "postgres"),
    }


def _pg_ro_cfg() -> dict[str, Any]:
    _load_dotenv()
    return {
        "host": os.getenv("POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.getenv("POSTGRES_PORT", "5432")),
        "dbname": os.getenv("WH_DB_NAME", "chatbi_warehouse"),
        "user": os.getenv("WH_RO_USER", "wh_readonly"),
        "password": os.getenv("WH_RO_PASSWORD", "wh_readonly_pwd"),
    }


def _ck_host_port() -> tuple[str, int]:
    _load_dotenv()
    host = os.getenv("CLICKHOUSE_TRADE_HOST", "127.0.0.1")
    port = int(
        os.getenv("CLICKHOUSE_TRADE_HTTP_PORT")
        or os.getenv("CLICKHOUSE_TRADE_PORT")
        or "8123"
    )
    return host, port


def _ck_admin_cfg() -> dict[str, Any]:
    host, port = _ck_host_port()
    return {
        "host": host,
        "port": port,
        "username": os.getenv("CLICKHOUSE_TRADE_ADMIN_USER", "ck_admin"),
        "password": os.getenv("CLICKHOUSE_TRADE_ADMIN_PASSWORD", "ck_admin_pass"),
        "database": "default",
    }


def _ck_ro_cfg() -> dict[str, Any]:
    host, port = _ck_host_port()
    return {
        "host": host,
        "port": port,
        "username": os.getenv("CLICKHOUSE_TRADE_RO_USER", "ck_ro"),
        "password": os.getenv("CLICKHOUSE_TRADE_RO_PASSWORD", "ck_ro_pass"),
        "database": os.getenv("CLICKHOUSE_TRADE_DB", "trade_ck"),
    }


def _connect_pg(cfg: dict[str, Any]) -> psycopg.Connection:
    return psycopg.connect(**cfg)


def _connect_ck(cfg: dict[str, Any]) -> Any:
    return clickhouse_connect.get_client(
        host=cfg["host"],
        port=cfg["port"],
        username=cfg["username"],
        password=cfg["password"],
        database=cfg["database"],
        connect_timeout=10,
    )


# ---------------------------------------------------------------------------
# SQL 拆分与 manifest 读取
# ---------------------------------------------------------------------------
def _split_sql_statements(sql_text: str) -> list[str]:
    """按行剔除 `--` 注释后按分号拆分语句（Phase 4 SQL 无函数体/字符串内分号）。"""
    filtered: list[str] = []
    for line in sql_text.splitlines():
        if line.strip().startswith("--"):
            continue
        filtered.append(line)
    joined = "\n".join(filtered)
    return [stmt.strip() for stmt in joined.split(";") if stmt.strip()]


def _load_manifest() -> dict[str, Any]:
    if not MANIFEST_PATH.is_file():
        raise FileNotFoundError(
            f"manifest.json 不存在：{MANIFEST_PATH}，请先执行 Task 1 造数脚本"
        )
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _read_parquet(table_name: str) -> pd.DataFrame:
    path = DATA_DIR / f"{table_name}.parquet"
    if not path.is_file():
        raise FileNotFoundError(f"离线 Parquet 文件不存在：{path}")
    return pd.read_parquet(path)


# ---------------------------------------------------------------------------
# PostgreSQL：--reset 灌入
# ---------------------------------------------------------------------------
def _pg_reset(manifest: dict[str, Any]) -> dict[str, Any]:
    ddl_seconds = 0.0
    table_times: dict[str, float] = {}
    conn = _connect_pg(_pg_admin_cfg())
    try:
        ddl_start = time.perf_counter()
        ddl_sql = PG_DDL_PATH.read_text(encoding="utf-8")
        with conn.cursor() as cur:
            for statement in _split_sql_statements(ddl_sql):
                cur.execute(statement)
        conn.commit()
        ddl_seconds = time.perf_counter() - ddl_start

        for table_name in PG_LOAD_ORDER:
            df = _read_parquet(table_name)
            columns = list(df.columns)
            csv_text = df.to_csv(index=False, header=False, lineterminator="\n")
            copy_sql = (
                f"COPY {table_name} ({', '.join(columns)}) "
                f"FROM STDIN WITH (FORMAT csv)"
            )
            start = time.perf_counter()
            with conn.cursor() as cur:
                with cur.copy(copy_sql) as copy:
                    copy.write(csv_text)
            conn.commit()
            elapsed = time.perf_counter() - start
            table_times[table_name] = elapsed
            print(
                f"  [PG] {table_name:<24} rows={len(df):>7} "
                f"copy={elapsed:.3f}s"
            )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    pg_total = ddl_seconds + sum(table_times.values())
    return {
        "ddl_seconds": round(ddl_seconds, 4),
        "total_seconds": round(pg_total, 4),
        "tables": table_times,
    }


# ---------------------------------------------------------------------------
# ClickHouse：--reset 灌入
# ---------------------------------------------------------------------------
def _prepare_ck_df(table_name: str, df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for date_col in CK_DATE_COLUMNS.get(table_name, []):
        out[date_col] = pd.to_datetime(out[date_col]).dt.date
    return out


def _ck_reset(manifest: dict[str, Any]) -> dict[str, Any]:
    ddl_seconds = 0.0
    table_times: dict[str, float] = {}
    client = _connect_ck(_ck_admin_cfg())
    try:
        ddl_start = time.perf_counter()
        ddl_sql = CK_DDL_PATH.read_text(encoding="utf-8")
        for statement in _split_sql_statements(ddl_sql):
            client.command(statement)
        ddl_seconds = time.perf_counter() - ddl_start

        for table_name in CK_LOAD_ORDER:
            df = _prepare_ck_df(table_name, _read_parquet(table_name))
            start = time.perf_counter()
            client.insert_df(
                table=table_name,
                df=df,
                database="trade_ck",
                column_names=list(df.columns),
            )
            elapsed = time.perf_counter() - start
            table_times[table_name] = elapsed
            print(
                f"  [CK] {table_name:<24} rows={len(df):>7} "
                f"insert_df={elapsed:.3f}s"
            )
    finally:
        client.close()
    ck_total = ddl_seconds + sum(table_times.values())
    return {
        "ddl_seconds": round(ddl_seconds, 4),
        "total_seconds": round(ck_total, 4),
        "tables": table_times,
    }


# ---------------------------------------------------------------------------
# 行数比对（只读账号）
# ---------------------------------------------------------------------------
def _fetch_live_counts(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    pg_tables = [
        name
        for name, meta in manifest["tables"].items()
        if meta["engine"] == "postgres"
    ]
    ck_tables = [
        name
        for name, meta in manifest["tables"].items()
        if meta["engine"] == "clickhouse"
    ]

    pg_conn = _connect_pg(_pg_ro_cfg())
    try:
        with pg_conn.cursor() as cur:
            for table_name in pg_tables:
                start = time.perf_counter()
                cur.execute(f"SELECT COUNT(*) FROM {table_name}")
                (count,) = cur.fetchone()
                results[table_name] = {
                    "engine": "postgres",
                    "live_count": int(count),
                    "query_seconds": round(time.perf_counter() - start, 4),
                }
        pg_conn.rollback()
    finally:
        pg_conn.close()

    ck_client = _connect_ck(_ck_ro_cfg())
    try:
        for table_name in ck_tables:
            start = time.perf_counter()
            rows = ck_client.query(
                f"SELECT count() FROM trade_ck.{table_name}"
            ).result_rows
            results[table_name] = {
                "engine": "clickhouse",
                "live_count": int(rows[0][0]),
                "query_seconds": round(time.perf_counter() - start, 4),
            }
    finally:
        ck_client.close()
    return results


def _verify_counts(
    manifest: dict[str, Any],
    show_report: bool,
    timings_data: dict[str, Any] | None = None,
) -> bool:
    live = _fetch_live_counts(manifest)
    timings: dict[str, Any] = timings_data if timings_data is not None else {}
    if timings_data is None and TIMINGS_PATH.is_file():
        try:
            timings = json.loads(TIMINGS_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            timings = {}
    timing_tables = timings.get("tables", {})

    if show_report:
        print(
            f"{'table':<24} {'engine':<10} {'manifest':>8} {'live':>8} "
            f"{'match':>6} {'load_s':>8}"
        )
        print("-" * 72)
    all_match = True
    for table_name, meta in manifest["tables"].items():
        live_count = live[table_name]["live_count"]
        expected = int(meta["row_count"])
        matched = live_count == expected
        all_match = all_match and matched
        entry = timing_tables.get(table_name)
        if isinstance(entry, dict):
            load_s = entry.get("load_seconds")
        else:
            load_s = entry
        load_str = f"{load_s:.3f}" if isinstance(load_s, (int, float)) else "-"
        if show_report:
            print(
                f"{table_name:<24} {meta['engine']:<10} {expected:>8} "
                f"{live_count:>8} {'OK' if matched else 'DIFF':>6} {load_str:>8}"
            )
        elif not matched:
            print(
                f"  [MISMATCH] {table_name}: manifest={expected} live={live_count}"
            )
    return all_match


# ---------------------------------------------------------------------------
# 模式实现
# ---------------------------------------------------------------------------
def run_reset() -> int:
    wall_start = time.perf_counter()
    manifest = _load_manifest()
    print("[load_pg_ck] --reset：开始灌入 Phase 4 离线数据集")
    pg_result = _pg_reset(manifest)
    ck_result = _ck_reset(manifest)

    timings: dict[str, Any] = {
        "mode": "reset",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seed": manifest.get("seed"),
        "pg_ddl_seconds": pg_result["ddl_seconds"],
        "pg_load_seconds": pg_result["total_seconds"],
        "ck_ddl_seconds": ck_result["ddl_seconds"],
        "ck_load_seconds": ck_result["total_seconds"],
        "load_total_seconds": round(
            pg_result["total_seconds"] + ck_result["total_seconds"], 4
        ),
        "wall_total_seconds": 0.0,
        "tables": {
            **{
                name: {
                    "engine": "postgres",
                    "load_seconds": round(seconds, 4),
                    "row_count": manifest["tables"][name]["row_count"],
                }
                for name, seconds in pg_result["tables"].items()
            },
            **{
                name: {
                    "engine": "clickhouse",
                    "load_seconds": round(seconds, 4),
                    "row_count": manifest["tables"][name]["row_count"],
                }
                for name, seconds in ck_result["tables"].items()
            },
        },
    }

    print("[load_pg_ck] 校验两库实时行数（wh_readonly / ck_ro）")
    counts_ok = _verify_counts(manifest, show_report=True, timings_data=timings)
    wall_elapsed = time.perf_counter() - wall_start
    timings["wall_total_seconds"] = round(wall_elapsed, 4)
    TIMINGS_PATH.write_text(
        json.dumps(timings, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"[load_pg_ck] PG ddl={pg_result['ddl_seconds']:.3f}s "
        f"load={pg_result['total_seconds']:.3f}s | "
        f"CK ddl={ck_result['ddl_seconds']:.3f}s "
        f"load={ck_result['total_seconds']:.3f}s | "
        f"total={timings['load_total_seconds']:.3f}s "
        f"wall={wall_elapsed:.3f}s"
    )
    if not counts_ok:
        print("[load_pg_ck] 行数校验失败：与 manifest.json 不一致")
        return 1
    print("[load_pg_ck] --reset 完成，全部表行数与 manifest.json 100% 一致")
    return 0


def run_verify_only() -> int:
    manifest = _load_manifest()
    print("[load_pg_ck] --verify-only：比对两库实时行数与 manifest.json")
    ok = _verify_counts(manifest, show_report=True)
    if TIMINGS_PATH.is_file():
        timings = json.loads(TIMINGS_PATH.read_text(encoding="utf-8"))
        print(
            f"[load_pg_ck] 最近一次灌库耗时：load_total={timings.get('load_total_seconds')}s "
            f"(PG={timings.get('pg_load_seconds')}s, CK={timings.get('ck_load_seconds')}s)"
        )
    if not ok:
        print("[load_pg_ck] --verify-only 失败：存在行数与 manifest.json 不一致的表")
        return 1
    print("[load_pg_ck] --verify-only 通过：全部表行数与 manifest.json 100% 一致")
    return 0


def _drop_pg_phase4_tables(conn: psycopg.Connection) -> None:
    drop_order = [
        "dws_limit_usage_daily",
        "dwd_prod_flow_detail",
        "dws_prod_val_daily",
        "dws_prod_perf_daily",
        "dwd_limit_rule",
        "dwd_prod_info",
        "dwd_org_hierarchy",
        "dim_trade_calendar",
    ]
    with conn.cursor() as cur:
        for table_name in drop_order:
            cur.execute(f"DROP TABLE IF EXISTS {table_name} CASCADE")
    conn.commit()


def run_restore_lite() -> int:
    wall_start = time.perf_counter()
    print("[load_pg_ck] --restore-lite：还原 Phase 1~3B 轻量种子数据（PG + ClickHouse）")

    # 1) PostgreSQL：删除 Phase 4 表后调用现有 init_seed.py 重建轻量数仓与元数据
    conn = _connect_pg(_pg_admin_cfg())
    try:
        _drop_pg_phase4_tables(conn)
    finally:
        conn.close()
    print("[load_pg_ck] 已清理 Phase 4 PostgreSQL 表，开始执行 init_seed.py")
    proc = subprocess.run(
        [sys.executable, str(INIT_SEED_PATH)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print("[load_pg_ck] init_seed.py 执行失败：")
        print(proc.stdout)
        print(proc.stderr)
        return proc.returncode
    for line in (proc.stdout or "").strip().splitlines()[-4:]:
        print(f"  {line}")

    # 2) ClickHouse：删除 Phase 4 表后重放 infra/clickhouse/init_trade.sql
    ck_client = _connect_ck(_ck_admin_cfg())
    try:
        with ck_client:
            for table_name in CK_RESET_TABLES:
                ck_client.command(f"DROP TABLE IF EXISTS trade_ck.{table_name}")
            lite_sql = CK_LITE_SQL_PATH.read_text(encoding="utf-8")
            for statement in _split_sql_statements(lite_sql):
                ck_client.command(statement)
    finally:
        ck_client.close()

    # 3) 轻量种子行数复核
    pg_conn = _connect_pg(_pg_ro_cfg())
    try:
        with pg_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM dwd_prod_info")
            (pg_products,) = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM dws_prod_val_daily")
            (pg_val_rows,) = cur.fetchone()
        pg_conn.rollback()
    finally:
        pg_conn.close()
    ck_ro = _connect_ck(_ck_ro_cfg())
    try:
        (ck_exec_rows,) = ck_ro.query("SELECT count() FROM dwd_trade_execution").result_rows[0]
        (ck_dws_rows,) = ck_ro.query("SELECT count() FROM dws_trade_flow_daily").result_rows[0]
    finally:
        ck_ro.close()

    if TIMINGS_PATH.exists():
        TIMINGS_PATH.unlink()

    wall_elapsed = time.perf_counter() - wall_start
    print(
        f"[load_pg_ck] 轻量种子已还原：PG dwd_prod_info={pg_products} 行、"
        f"dws_prod_val_daily={pg_val_rows} 行；CK dwd_trade_execution={ck_exec_rows} 行、"
        f"dws_trade_flow_daily={ck_dws_rows} 行（耗时 {wall_elapsed:.2f}s）"
    )
    if pg_products != 6 or ck_exec_rows < 30 or ck_dws_rows < 30:
        print("[load_pg_ck] --restore-lite 复核失败：轻量种子行数不符合预期")
        return 1
    print("[load_pg_ck] --restore-lite 完成")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Phase 4 PG/ClickHouse 高速批量灌库与可逆还原工具"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--reset", action="store_true", help="灌入 11.2 万行 Phase 4 离线数据集")
    mode.add_argument("--verify-only", action="store_true", help="仅比对两库行数与 manifest.json")
    mode.add_argument("--restore-lite", action="store_true", help="一键还原 Phase 1~3B 轻量种子数据")
    args = parser.parse_args()

    if args.reset:
        return run_reset()
    if args.verify_only:
        return run_verify_only()
    return run_restore_lite()


if __name__ == "__main__":
    sys.exit(main())
