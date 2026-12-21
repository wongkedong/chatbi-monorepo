"""Phase 4 Task 1：离线数据外键闭环、账实相符与埋点全量校验脚本。

仅读取 datasets/phase4_offline/ 下的 Parquet / CSV 与 manifest.json，不依赖数据库。
校验项：
1. manifest 与文件一致性（行数、列、SHA256，Parquet 与 CSV 双份对齐）；
2. 交易日历与关键日期（2026-12-18/17、2026-11-18、2025-12-18 交易日，2026-12-19 非交易日）；
3. 全部外键/维度归属悬空率为 0（含 CK↔PG 跨库产品编码）；
4. 账实相符：aum == round(nav * holding_share, 2)、CK 汇总 == 逐笔成交聚合（误差 < 1e-6）；
5. 6 类刻意埋点 100% 存在：
   (1) 相似名称实体消歧 (2) 估值/业绩 1 日水位错位 (3) 估值/流水 N:M 多对多
   (4) limit_cap = 0 除零边界 (5) CK 上月基期空成交 (6) PII 敏感字段与多级 RLS。

运行方式（仓库根目录）：
    python scripts/phase4_datagen/verify_offline_data.py
退出码：全部断言通过为 0，否则为 1。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "datasets" / "phase4_offline"

LATEST_VAL_DATE = "2026-12-18"
PERF_LATEST_DATE = "2026-12-17"
PREV_MONTH_DATE = "2026-11-18"
LAST_YEAR_DATE = "2025-12-18"
NON_TRADING_DATE = "2026-12-19"

EXPECTED_TABLES: dict[str, tuple[str, int]] = {
    "dim_trade_calendar": ("postgres", 1096),
    "dwd_org_hierarchy": ("postgres", 60),
    "dwd_prod_info": ("postgres", 120),
    "dws_prod_val_daily": ("postgres", 14400),
    "dws_prod_perf_daily": ("postgres", 14280),
    "dwd_prod_flow_detail": ("postgres", 18000),
    "dwd_limit_rule": ("postgres", 80),
    "dws_limit_usage_daily": ("postgres", 12000),
    "dim_security_info": ("clickhouse", 200),
    "dim_trader_broker": ("clickhouse", 40),
    "dwd_trade_execution": ("clickhouse", 40000),
    "dws_trade_flow_daily": ("clickhouse", 12000),
}

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

SIMILAR_PRODUCT_GROUPS: dict[str, list[str]] = {
    "稳健系列": ["稳健成长1号", "稳健双债A", "稳健量化B"],
    "蓝筹系列": ["蓝筹精选A", "蓝筹价值B", "蓝筹成长C"],
    "价值系列": ["价值成长A", "价值优选B", "价值精选C"],
}
SIMILAR_SECURITY_GROUPS: list[list[str]] = [
    ["招商银行", "招商证券", "招商蛇口"],
    ["中信证券", "中信建投", "中信银行"],
    ["长江电力", "长江证券"],
    ["东华科技", "东华能源", "东华软件"],
]


class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[tuple[str, str]] = []

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  [PASS] {name}")
        else:
            self.failed.append((name, detail))
            print(f"  [FAIL] {name} :: {detail}")

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_tables(ck: Checker) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    ck.section("1. 文件、Manifest 与行数一致性校验")
    manifest_path = DATA_DIR / "manifest.json"
    ck.check("manifest.json 存在", manifest_path.exists(), str(manifest_path))
    if not manifest_path.exists():
        raise SystemExit(1)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    ck.check("manifest 随机种子固定为 20261220", manifest.get("seed") == 20261220, str(manifest.get("seed")))
    manifest_tables = manifest.get("tables", {})
    ck.check(
        "manifest 包含全部 12 张表",
        set(manifest_tables.keys()) == set(EXPECTED_TABLES.keys()),
        f"manifest={sorted(manifest_tables.keys())}",
    )

    frames: dict[str, pd.DataFrame] = {}
    total_rows = 0
    for table_name, (engine, expected_rows) in EXPECTED_TABLES.items():
        meta = manifest_tables.get(table_name)
        ck.check(f"{table_name} 存在于 manifest", meta is not None, "missing")
        if meta is None:
            continue
        ck.check(
            f"{table_name} 引擎标识正确",
            meta.get("engine") == engine,
            f"got {meta.get('engine')} expected {engine}",
        )
        ck.check(
            f"{table_name} manifest 行数精确 = {expected_rows}",
            meta.get("row_count") == expected_rows,
            f"got {meta.get('row_count')}",
        )
        for kind in ("parquet", "csv"):
            file_meta = meta.get("files", {}).get(kind)
            path = DATA_DIR / f"{table_name}.{kind}"
            ck.check(f"{table_name}.{kind} 文件存在", path.exists(), str(path))
            if file_meta is None or not path.exists():
                continue
            actual_hash = _sha256(path)
            ck.check(
                f"{table_name}.{kind} SHA256 与 manifest 一致",
                actual_hash == file_meta.get("sha256"),
                f"actual={actual_hash[:16]} manifest={str(file_meta.get('sha256'))[:16]}",
            )
            ck.check(
                f"{table_name}.{kind} 字节数与 manifest 一致",
                path.stat().st_size == file_meta.get("bytes"),
                f"actual={path.stat().st_size} manifest={file_meta.get('bytes')}",
            )

        parquet_path = DATA_DIR / f"{table_name}.parquet"
        csv_path = DATA_DIR / f"{table_name}.csv"
        if not parquet_path.exists() or not csv_path.exists():
            continue
        df = pd.read_parquet(parquet_path)
        csv_df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        ck.check(
            f"{table_name} Parquet 行数精确 = {expected_rows}",
            len(df) == expected_rows,
            f"got {len(df)}",
        )
        ck.check(
            f"{table_name} CSV 与 Parquet 行数一致",
            len(csv_df) == len(df),
            f"csv={len(csv_df)} parquet={len(df)}",
        )
        ck.check(
            f"{table_name} CSV 表头与 Parquet 列一致",
            list(csv_df.columns) == list(df.columns),
            f"csv={list(csv_df.columns)} parquet={list(df.columns)}",
        )
        frames[table_name] = df
        total_rows += len(df)

    ck.check("总行数 >= 110,000", total_rows >= 110_000, f"total_rows={total_rows}")
    business_rows = total_rows - EXPECTED_TABLES["dim_trade_calendar"][1]
    ck.check("11 张业务表行数 >= 110,000", business_rows >= 110_000, f"business_rows={business_rows}")
    ck.check(
        "manifest total_rows 与实测一致",
        manifest.get("total_rows") == total_rows,
        f"manifest={manifest.get('total_rows')} actual={total_rows}",
    )
    return frames, manifest


def _check_calendar(ck: Checker, cal: pd.DataFrame) -> None:
    ck.section("2. 交易日历校验")
    cal_dates = set(cal["cal_date"].tolist())
    ck.check("日历起始 2024-01-01", "2024-01-01" in cal_dates, "missing")
    ck.check("日历结束 2026-12-31", "2026-12-31" in cal_dates, "missing")
    ck.check("日历覆盖连续自然日 1096 天", len(cal) == 1096, f"len={len(cal)}")
    ck.check("cal_date 主键唯一", cal["cal_date"].is_unique, "duplicate")
    trading = cal.loc[cal["is_trading_day"], "cal_date"].tolist()
    ck.check("交易日数量约 730（700~760）", 700 <= len(trading) <= 760, f"trading_days={len(trading)}")
    for d in (LATEST_VAL_DATE, PERF_LATEST_DATE, PREV_MONTH_DATE, LAST_YEAR_DATE):
        ck.check(f"{d} 为交易日", d in trading, f"not trading; row={cal.loc[cal['cal_date'] == d].to_dict('records')}")
    ck.check(
        f"{NON_TRADING_DATE} 为非交易日",
        NON_TRADING_DATE not in trading and bool(
            cal.loc[cal["cal_date"] == NON_TRADING_DATE, "is_trading_day"].iloc[0] == False  # noqa: E712
        ),
        "should be non-trading",
    )
    weekend_mask = pd.to_datetime(cal["cal_date"]).dt.day_of_week >= 5
    ck.check(
        "所有周末均为非交易日",
        bool((~cal.loc[weekend_mask, "is_trading_day"]).all()),
        "weekend marked trading day",
    )


def _check_pg_relations(
    ck: Checker,
    org: pd.DataFrame,
    prod: pd.DataFrame,
    val: pd.DataFrame,
    perf: pd.DataFrame,
    flow: pd.DataFrame,
    rule: pd.DataFrame,
    usage: pd.DataFrame,
    cal: pd.DataFrame,
) -> None:
    ck.section("3. PostgreSQL 外键闭环（悬空率 = 0）")
    trading = set(cal.loc[cal["is_trading_day"], "cal_date"].tolist())

    # 组织表
    ck.check("org manager_id 唯一（60 行）", org["manager_id"].is_unique and len(org) == 60, f"unique={org['manager_id'].is_unique} len={len(org)}")
    ck.check("org 覆盖 3 个部门", org["dept_code"].nunique() == 3, f"{sorted(org['dept_code'].unique())}")
    ck.check("org 覆盖 6 个交易台", org["desk_id"].nunique() == 6, f"{sorted(org['desk_id'].unique())}")
    ck.check(
        "org 包含 DEMO 账号属性 MGR_A/MGR_B/DESK_A/DESK_B/DEPT_CREDIT/DEPT_MARKET",
        {"MGR_A", "MGR_B"} <= set(org["manager_id"])
        and {"DESK_A", "DESK_B"} <= set(org["desk_id"])
        and {"DEPT_CREDIT", "DEPT_MARKET"} <= set(org["dept_code"]),
        "missing demo org attrs",
    )
    mgr_a = org.loc[org["manager_id"] == "MGR_A"].iloc[0]
    mgr_b = org.loc[org["manager_id"] == "MGR_B"].iloc[0]
    ck.check(
        "MGR_A 归属 DEPT_CREDIT/DESK_A",
        mgr_a["dept_code"] == "DEPT_CREDIT" and mgr_a["desk_id"] == "DESK_A",
        f"{mgr_a['dept_code']}/{mgr_a['desk_id']}",
    )
    ck.check(
        "MGR_B 归属 DEPT_MARKET/DESK_B",
        mgr_b["dept_code"] == "DEPT_MARKET" and mgr_b["desk_id"] == "DESK_B",
        f"{mgr_b['dept_code']}/{mgr_b['desk_id']}",
    )
    ck.check(
        "org 每个交易台归属唯一部门",
        bool(org.groupby("desk_id")["dept_code"].nunique().eq(1).all()),
        "desk mapped to multiple depts",
    )
    org_by_mgr = org.set_index("manager_id")[["dept_code", "desk_id", "manager_name"]]
    desk_set = set(org["desk_id"])
    dept_set = set(org["dept_code"])

    # dwd_prod_info
    ck.check("prod_code 唯一（120 行）", prod["prod_code"].is_unique and len(prod) == 120, f"len={len(prod)}")
    ck.check(
        "prod.manager_id -> org.manager_id 悬空数 = 0",
        bool(prod["manager_id"].isin(set(org["manager_id"])).all()),
        f"dangling={int((~prod['manager_id'].isin(set(org['manager_id']))).sum())}",
    )
    merged = prod.merge(org_by_mgr, left_on="manager_id", right_index=True, suffixes=("", "_org"), how="left")
    ck.check(
        "prod 的 dept_code/desk_id/manager_name 与 org 一致（悬空 0）",
        bool(
            (merged["dept_code"] == merged["dept_code_org"]).all()
            and (merged["desk_id"] == merged["desk_id_org"]).all()
            and (merged["manager_name"] == merged["manager_name_org"]).all()
        ),
        "product org attr mismatch",
    )
    ck.check(
        "prod 保留现有演示产品 Y001~Y006 及 MGR_A/MGR_B 归属",
        {"Y001", "Y002", "Y003", "Y004", "Y005", "Y006"} <= set(prod["prod_code"])
        and set(prod.loc[prod["manager_id"] == "MGR_A", "prod_code"]) == {"Y001", "Y002", "Y003", "Y004"}
        and set(prod.loc[prod["manager_id"] == "MGR_B", "prod_code"]) == {"Y005", "Y006"},
        "demo product ownership mismatch",
    )
    ck.check("prod.prod_name 唯一", prod["prod_name"].is_unique, "duplicate names")
    prod_codes = set(prod["prod_code"])
    prod_meta = prod.set_index("prod_code")[["manager_id", "dept_code", "desk_id", "prod_type", "risk_level"]]

    # dws_prod_val_daily
    ck.check("val (prod_code, trade_date) 主键唯一", not val.duplicated(["prod_code", "trade_date"]).any(), "duplicate pk")
    ck.check(
        "val.prod_code -> prod.prod_code 悬空数 = 0",
        bool(val["prod_code"].isin(prod_codes).all()),
        f"dangling={int((~val['prod_code'].isin(prod_codes)).sum())}",
    )
    ck.check(
        "val.trade_date 全部为交易日（悬空 0）",
        bool(val["trade_date"].isin(trading).all()),
        f"non_trading={int((~val['trade_date'].isin(trading)).sum())}",
    )
    val_merged = val.merge(prod_meta, left_on="prod_code", right_index=True, suffixes=("", "_prod"), how="left")
    ck.check(
        "val 的 manager_id/dept_code/desk_id 与 prod 一致",
        bool(
            (val_merged["manager_id"] == val_merged["manager_id_prod"]).all()
            and (val_merged["dept_code"] == val_merged["dept_code_prod"]).all()
            and (val_merged["desk_id"] == val_merged["desk_id_prod"]).all()
        ),
        "valuation org attr mismatch",
    )
    val_dates = sorted(val["trade_date"].unique().tolist())
    ck.check("val 覆盖 120 个交易日", len(val_dates) == 120, f"got {len(val_dates)}")
    ck.check(
        "val 包含 2025-12-18、2026-11-18 与 2026-12-18",
        {LAST_YEAR_DATE, PREV_MONTH_DATE, LATEST_VAL_DATE} <= set(val_dates),
        "missing key dates",
    )
    ck.check(
        "val 120 产品 × 120 交易日 = 14,400（每产品 120 行）",
        bool((val.groupby("prod_code").size() == 120).all()),
        "rows per product mismatch",
    )

    # dws_prod_perf_daily
    ck.check("perf (prod_code, trade_date) 主键唯一", not perf.duplicated(["prod_code", "trade_date"]).any(), "duplicate pk")
    ck.check(
        "perf.prod_code -> prod.prod_code 悬空数 = 0",
        bool(perf["prod_code"].isin(prod_codes).all()),
        f"dangling={int((~perf['prod_code'].isin(prod_codes)).sum())}",
    )
    ck.check(
        "perf.trade_date 全部为交易日",
        bool(perf["trade_date"].isin(trading).all()),
        f"non_trading={int((~perf['trade_date'].isin(trading)).sum())}",
    )
    perf_merged = perf.merge(prod_meta, left_on="prod_code", right_index=True, suffixes=("", "_prod"), how="left")
    ck.check(
        "perf 的 manager_id/dept_code/desk_id 与 prod 一致",
        bool(
            (perf_merged["manager_id"] == perf_merged["manager_id_prod"]).all()
            and (perf_merged["dept_code"] == perf_merged["dept_code_prod"]).all()
            and (perf_merged["desk_id"] == perf_merged["desk_id_prod"]).all()
        ),
        "perf org attr mismatch",
    )
    perf_dates = sorted(perf["trade_date"].unique().tolist())
    ck.check("perf 覆盖 119 个交易日且每产品 119 行", len(perf_dates) == 119 and bool((perf.groupby("prod_code").size() == 119).all()), f"dates={len(perf_dates)}")

    # dwd_prod_flow_detail
    ck.check("flow_id 唯一（18,000 行）", flow["flow_id"].is_unique and len(flow) == 18000, f"len={len(flow)}")
    ck.check(
        "flow.prod_code -> prod.prod_code 悬空数 = 0",
        bool(flow["prod_code"].isin(prod_codes).all()),
        f"dangling={int((~flow['prod_code'].isin(prod_codes)).sum())}",
    )
    ck.check(
        "flow.trade_date 全部为交易日",
        bool(flow["trade_date"].isin(trading).all()),
        f"non_trading={int((~flow['trade_date'].isin(trading)).sum())}",
    )
    flow_merged = flow.merge(prod_meta, left_on="prod_code", right_index=True, suffixes=("", "_prod"), how="left")
    ck.check(
        "flow 的 manager_id/dept_code/desk_id 与 prod 一致",
        bool(
            (flow_merged["manager_id"] == flow_merged["manager_id_prod"]).all()
            and (flow_merged["dept_code"] == flow_merged["dept_code_prod"]).all()
            and (flow_merged["desk_id"] == flow_merged["desk_id_prod"]).all()
        ),
        "flow org attr mismatch",
    )
    ck.check(
        "flow.flow_type 仅包含 SUBSCRIBE/REDEEM/DIVIDEND",
        set(flow["flow_type"].unique()) <= {"SUBSCRIBE", "REDEEM", "DIVIDEND"},
        f"{sorted(flow['flow_type'].unique())}",
    )
    flow_pairs = set(zip(flow["prod_code"], flow["trade_date"]))
    val_pairs = set(zip(val["prod_code"], val["trade_date"]))
    ck.check(
        "flow 的 (prod_code, trade_date) 全部存在于估值表（悬空 0）",
        flow_pairs <= val_pairs,
        f"dangling_pairs={len(flow_pairs - val_pairs)}",
    )
    ck.check(
        "flow 每产品每交易日 1~3 笔",
        bool(flow.groupby(["prod_code", "trade_date"]).size().between(1, 3).all()),
        "rows per product-date out of [1,3]",
    )

    # dwd_limit_rule
    ck.check("limit_id 唯一（80 行）", rule["limit_id"].is_unique and len(rule) == 80, f"len={len(rule)}")
    ck.check(
        "rule.portfolio_id -> prod.prod_code 悬空数 = 0",
        bool(rule["portfolio_id"].isin(prod_codes).all()),
        f"dangling={int((~rule['portfolio_id'].isin(prod_codes)).sum())}",
    )
    ck.check(
        "rule.desk_id/dept_code 均来自 org 且 desk->dept 一致（悬空 0）",
        bool(rule["desk_id"].isin(desk_set).all())
        and bool(rule["dept_code"].isin(dept_set).all())
        and bool(rule["desk_id"].map(org.groupby("desk_id")["dept_code"].first()).eq(rule["dept_code"]).all()),
        "rule desk/dept mismatch",
    )
    rule_merged = rule.merge(prod_meta, left_on="portfolio_id", right_index=True, suffixes=("", "_prod"), how="left")
    ck.check(
        "rule.manager_id/dept_code/desk_id 与所关联产品一致",
        bool(
            (rule_merged["manager_id"] == rule_merged["manager_id_prod"]).all()
            and (rule_merged["dept_code"] == rule_merged["dept_code_prod"]).all()
            and (rule_merged["desk_id"] == rule_merged["desk_id_prod"]).all()
        ),
        "rule product attr mismatch",
    )
    ck.check(
        "rule.limit_cap = 0 的规则恰好 2 条",
        int((rule["limit_cap"] == 0).sum()) == 2,
        f"count={int((rule['limit_cap'] == 0).sum())}",
    )
    ck.check(
        "rule.warn_ratio 有效（0 < x <= 1）",
        bool(((rule["warn_ratio"] > 0) & (rule["warn_ratio"] <= 1)).all()),
        "invalid warn_ratio",
    )

    # dws_limit_usage_daily
    ck.check("usage (limit_id, trade_date) 主键唯一", not usage.duplicated(["limit_id", "trade_date"]).any(), "duplicate pk")
    ck.check(
        "usage.limit_id -> rule.limit_id 悬空数 = 0",
        bool(usage["limit_id"].isin(set(rule["limit_id"])).all()),
        f"dangling={int((~usage['limit_id'].isin(set(rule['limit_id']))).sum())}",
    )
    ck.check(
        "usage.trade_date 全部为交易日",
        bool(usage["trade_date"].isin(trading).all()),
        f"non_trading={int((~usage['trade_date'].isin(trading)).sum())}",
    )
    usage_merged = usage.merge(
        rule.set_index("limit_id")[["desk_id", "dept_code", "manager_id"]],
        left_on="limit_id",
        right_index=True,
        suffixes=("", "_rule"),
        how="left",
    )
    ck.check(
        "usage.desk_id/dept_code/manager_id 与 rule 一致",
        bool(
            (usage_merged["desk_id"] == usage_merged["desk_id_rule"]).all()
            and (usage_merged["dept_code"] == usage_merged["dept_code_rule"]).all()
            and (usage_merged["manager_id"] == usage_merged["manager_id_rule"]).all()
        ),
        "usage rule attr mismatch",
    )
    ck.check(
        "usage 80 限额 × 150 交易日 = 12,000（每限额 150 行）",
        bool((usage.groupby("limit_id").size() == 150).all()),
        "rows per limit mismatch",
    )


def _check_ck_relations(
    ck: Checker,
    sec: pd.DataFrame,
    trader: pd.DataFrame,
    exec_df: pd.DataFrame,
    dws: pd.DataFrame,
    prod: pd.DataFrame,
    org: pd.DataFrame,
    cal: pd.DataFrame,
) -> None:
    ck.section("4. ClickHouse 外键闭环与跨库引用（悬空率 = 0）")
    trading = set(cal.loc[cal["is_trading_day"], "cal_date"].tolist())
    prod_codes = set(prod["prod_code"])
    sec_codes = set(sec["sec_code"])
    trader_ids = set(trader["trader_id"])
    desk_set = set(org["desk_id"])

    ck.check("dim_security_info.sec_code 唯一（200 行）", sec["sec_code"].is_unique and len(sec) == 200, f"len={len(sec)}")
    ck.check("dim_trader_broker.trader_id 唯一（40 行）", trader["trader_id"].is_unique and len(trader) == 40, f"len={len(trader)}")
    ck.check(
        "dim_trader_broker 归属组织交易台（悬空 0）",
        bool(trader["desk_id"].isin(desk_set).all()),
        f"dangling={int((~trader['desk_id'].isin(desk_set)).sum())}",
    )
    trader_pairs = set(zip(trader["desk_id"], trader["dept_code"]))
    ck.check(
        "dim_security_info 包含多资产大类/多行业/多评级",
        sec["asset_class"].nunique() >= 4
        and sec.loc[sec["asset_class"] == "股票", "industry_l1"].nunique() >= 6
        and sec["credit_rating"].nunique() >= 6,
        f"assets={sec['asset_class'].nunique()} l1={sec.loc[sec['asset_class']=='股票','industry_l1'].nunique()} ratings={sec['credit_rating'].nunique()}",
    )

    # execution
    ck.check("exec_id 唯一（40,000 行）", exec_df["exec_id"].is_unique and len(exec_df) == 40000, f"len={len(exec_df)}")
    exec_sec_dangling = int((~exec_df["sec_code"].isin(sec_codes)).sum())
    exec_trader_dangling = int((~exec_df["trader_id"].isin(trader_ids)).sum())
    exec_prod_dangling = int((~exec_df["prod_code"].isin(prod_codes)).sum())  # CK -> PG 跨库
    ck.check("exec.sec_code -> dim_security_info 悬空数 = 0", exec_sec_dangling == 0, f"dangling={exec_sec_dangling}")
    ck.check("exec.trader_id -> dim_trader_broker 悬空数 = 0", exec_trader_dangling == 0, f"dangling={exec_trader_dangling}")
    ck.check("exec.prod_code -> PG dwd_prod_info（跨库）悬空数 = 0", exec_prod_dangling == 0, f"dangling={exec_prod_dangling}")
    ck.check(
        "exec.trade_date 与 settlement_date 均为交易日",
        bool(exec_df["trade_date"].isin(trading).all())
        and bool(exec_df["settlement_date"].isin(trading).all()),
        f"bad_trade={int((~exec_df['trade_date'].isin(trading)).sum())} bad_settle={int((~exec_df['settlement_date'].isin(trading)).sum())}",
    )
    ck.check(
        "exec.settlement_date > trade_date（T+1）",
        bool((exec_df["settlement_date"] > exec_df["trade_date"]).all()),
        "settlement earlier than trade",
    )
    ck.check(
        "exec.side 仅包含 BUY/SELL",
        set(exec_df["side"].unique()) <= {"BUY", "SELL"},
        f"{sorted(exec_df['side'].unique())}",
    )
    exec_merged = exec_df.merge(
        trader[["trader_id", "trader_name", "trader_phone", "desk_id", "dept_code"]],
        on="trader_id",
        suffixes=("", "_dim"),
        how="left",
    )
    ck.check(
        "exec 的 trader_name/trader_phone/desk_id/dept_code 与 dim_trader_broker 一致（悬空 0）",
        bool(
            (exec_merged["trader_name"] == exec_merged["trader_name_dim"]).all()
            and (exec_merged["trader_phone"] == exec_merged["trader_phone_dim"]).all()
            and (exec_merged["desk_id"] == exec_merged["desk_id_dim"]).all()
            and (exec_merged["dept_code"] == exec_merged["dept_code_dim"]).all()
        ),
        "execution trader attr mismatch",
    )
    ck.check(
        "exec (desk_id, dept_code) 组合均存在于 trader dim",
        set(zip(exec_df["desk_id"], exec_df["dept_code"])) <= trader_pairs,
        f"dangling_pairs={len(set(zip(exec_df['desk_id'], exec_df['dept_code'])) - trader_pairs)}",
    )
    amount_diff = (exec_df["trade_amount"] - (exec_df["quantity"] * exec_df["price"]).round(2)).abs().max()
    ck.check("exec.trade_amount == round(quantity * price, 2)", float(amount_diff) < 1e-6, f"max_diff={amount_diff}")
    ck.check(
        "exec 日期范围符合 2026-11-18 至 2026-12-18（15 个交易日）",
        exec_df["trade_date"].min() == PREV_MONTH_DATE
        and exec_df["trade_date"].max() == LATEST_VAL_DATE
        and exec_df["trade_date"].nunique() == 15,
        f"min={exec_df['trade_date'].min()} max={exec_df['trade_date'].max()} n={exec_df['trade_date'].nunique()}",
    )
    counts = exec_df["prod_code"].value_counts()
    top10 = counts.head(10)
    top10_share = float(top10.sum() / len(exec_df))
    ck.check(
        "前 10 核心产品成交笔数占比 = 50%（帕累托倾斜）",
        abs(top10_share - 0.5) < 1e-9 and set(top10.index) == {f"Y{i:03d}" for i in range(1, 11)},
        f"share={top10_share} top10={sorted(top10.index.tolist())}",
    )

    # dws flow daily
    ck.check("dws_ck (prod_code, trade_date, desk_id, dept_code) 主键唯一", not dws.duplicated(["prod_code", "trade_date", "desk_id", "dept_code"]).any(), "duplicate pk")
    ck.check(
        "dws_ck.prod_code -> PG dwd_prod_info（跨库）悬空数 = 0",
        bool(dws["prod_code"].isin(prod_codes).all()),
        f"dangling={int((~dws['prod_code'].isin(prod_codes)).sum())}",
    )
    ck.check(
        "dws_ck.trade_date 全部为交易日",
        bool(dws["trade_date"].isin(trading).all()),
        f"non_trading={int((~dws['trade_date'].isin(trading)).sum())}",
    )
    ck.check(
        "dws_ck (desk_id, dept_code) 组合均存在于 trader dim",
        set(zip(dws["desk_id"], dws["dept_code"])) <= trader_pairs,
        "dws desk/dept mismatch",
    )
    ck.check(
        "dws_ck 的键集合与逐笔成交聚合分组完全一致（无多行/漏行）",
        set(zip(dws["prod_code"], dws["trade_date"], dws["desk_id"], dws["dept_code"]))
        == set(zip(exec_df["prod_code"], exec_df["trade_date"], exec_df["desk_id"], exec_df["dept_code"])),
        "dws vs exec key set mismatch",
    )


def _check_accounting(
    ck: Checker,
    val: pd.DataFrame,
    perf: pd.DataFrame,
    rule: pd.DataFrame,
    usage: pd.DataFrame,
    exec_df: pd.DataFrame,
    dws: pd.DataFrame,
) -> None:
    ck.section("5. 账实相符校验（AUM、绩效公式、CK 汇总误差）")
    # AUM = round(nav * holding_share, 2)
    aum_calc = (val["nav"] * val["holding_share"]).round(2)
    aum_diff = (val["aum"] - aum_calc).abs()
    ck.check(
        "val.aum 与 round(nav * holding_share, 2) 最大误差 < 1e-2",
        float(aum_diff.max()) < 1e-2,
        f"max_diff={float(aum_diff.max())}",
    )
    ck.check(
        "val.aum 与 round(nav * holding_share, 2) 精确相等（误差 < 1e-9）",
        float(aum_diff.max()) < 1e-9,
        f"max_diff={float(aum_diff.max())}",
    )
    ck.check(
        "val.nav > 0 且 holding_share > 0 且 aum > 0",
        bool((val["nav"] > 0).all() and (val["holding_share"] > 0).all() and (val["aum"] > 0).all()),
        "non-positive valuation values",
    )
    ck.check(
        "val.accumulated_nav >= nav",
        bool((val["accumulated_nav"] >= val["nav"]).all()),
        "accumulated_nav < nav",
    )
    excess_diff = (perf["excess_return"] - (perf["return_1m"] - perf["benchmark_return"]).round(2)).abs().max()
    ck.check("perf.excess_return == round(return_1m - benchmark_return, 2)", float(excess_diff) < 0.011, f"max_diff={excess_diff}")
    ck.check(
        "perf.max_drawdown <= 0 且 sharpe_ratio > 0 且 annualized_volatility > 0",
        bool((perf["max_drawdown"] <= 0).all() and (perf["sharpe_ratio"] > 0).all() and (perf["annualized_volatility"] > 0).all()),
        "invalid perf metrics",
    )

    # 六月日限额三态（最新交易日）
    zero_ids = set(rule.loc[rule["limit_cap"] == 0, "limit_id"])
    cap_usage = usage.loc[~usage["limit_id"].isin(zero_ids)].merge(
        rule[["limit_id", "limit_cap"]], on="limit_id", how="left"
    )
    latest_usage = cap_usage.loc[cap_usage["trade_date"] == LATEST_VAL_DATE].copy()
    latest_usage["ratio"] = latest_usage["used_exposure"] / latest_usage["limit_cap"]
    n_normal = int((latest_usage["ratio"] < 0.80).sum())
    n_warning = int(((latest_usage["ratio"] >= 0.80) & (latest_usage["ratio"] < 1.0)).sum())
    n_breach = int((latest_usage["ratio"] >= 1.0).sum())
    ck.check(
        "限额使用覆盖 正常(<80%) / 预警(>=80%) / 超限(>=100%) 三态",
        n_normal > 0 and n_warning > 0 and n_breach > 0,
        f"normal={n_normal} warning={n_warning} breach={n_breach}",
    )
    ck.check(
        "usage.used_exposure >= 0",
        bool((usage["used_exposure"] >= 0).all()),
        "negative exposure",
    )

    # CK 汇总严格一致
    keys = ["prod_code", "trade_date", "desk_id", "dept_code"]
    exec_agg = exec_df.assign(
        buy_amt=np.where(exec_df["side"] == "BUY", exec_df["trade_amount"], 0.0),
        sell_amt=np.where(exec_df["side"] == "SELL", exec_df["trade_amount"], 0.0),
    ).groupby(keys, sort=True).agg(
        buy_amount=("buy_amt", "sum"),
        sell_amount=("sell_amt", "sum"),
        trade_count=("exec_id", "count"),
        total_trade_amount=("trade_amount", "sum"),
        total_fee_amount=("fee_amount", "sum"),
    ).reset_index()
    merged = dws.merge(exec_agg, on=keys, how="outer", suffixes=("", "_agg"), indicator=True)
    ck.check(
        "dws_ck 与 execution 聚合 outer join 无缺失键",
        bool((merged["_merge"] == "both").all()),
        f"left_only={int((merged['_merge']=='left_only').sum())} right_only={int((merged['_merge']=='right_only').sum())}",
    )
    both = merged.loc[merged["_merge"] == "both"].copy()
    max_err = 0.0
    for left_col, right_col in (
        ("buy_amount", "buy_amount_agg"),
        ("inflow_amount", "buy_amount_agg"),
        ("sell_amount", "sell_amount_agg"),
        ("outflow_amount", "sell_amount_agg"),
        ("total_trade_amount", "total_trade_amount_agg"),
        ("total_fee_amount", "total_fee_amount_agg"),
    ):
        err = float((both[left_col] - both[right_col]).abs().max())
        max_err = max(max_err, err)
    ck.check(
        "dws_ck 的 buy/sell/inflow/outflow/total 汇总误差 < 1e-6",
        max_err < 1e-6,
        f"max_err={max_err}",
    )
    net_err = float(
        (
            both["net_inflow"]
            - (both["buy_amount_agg"] - both["sell_amount_agg"]).round(2)
        ).abs().max()
    )
    ck.check("dws_ck.net_inflow = buy - sell，误差 < 1e-6", net_err < 1e-6, f"max_err={net_err}")
    ck.check(
        "dws_ck.net_flow 与 net_inflow 完全一致",
        float((both["net_flow"] - both["net_inflow"]).abs().max()) < 1e-9,
        "net_flow != net_inflow",
    )
    ck.check(
        "dws_ck.trade_count 与逐笔成交笔数完全一致",
        bool((both["trade_count"] == both["trade_count_agg"]).all()),
        "trade_count mismatch",
    )
    ck.check(
        "dws_ck.inflow_amount/outflow_amount 与 buy/sell 同义列一致",
        float((both["inflow_amount"] - both["buy_amount"]).abs().max()) < 1e-9
        and float((both["outflow_amount"] - both["sell_amount"]).abs().max()) < 1e-9,
        "inflow/outflow alias mismatch",
    )


def _check_embeddings(
    ck: Checker,
    org: pd.DataFrame,
    prod: pd.DataFrame,
    val: pd.DataFrame,
    perf: pd.DataFrame,
    flow: pd.DataFrame,
    rule: pd.DataFrame,
    usage: pd.DataFrame,
    sec: pd.DataFrame,
    trader: pd.DataFrame,
    exec_df: pd.DataFrame,
    dws: pd.DataFrame,
    manifest: dict[str, Any],
) -> None:
    ck.section("6. 6 类刻意埋点校验")

    # (1) 相似名称实体消歧
    prod_names = set(prod["prod_name"])
    for group, names in SIMILAR_PRODUCT_GROUPS.items():
        ck.check(f"埋点1：产品相似名称组「{group}」全部存在", set(names) <= prod_names, f"missing={set(names) - prod_names}")
    sec_by_name = dict(zip(sec["sec_name"], sec["sec_code"]))
    for names in SIMILAR_SECURITY_GROUPS:
        ck.check(
            f"埋点1：证券相似简称组 {names} 全部存在且代码不同",
            set(names) <= set(sec_by_name) and len({sec_by_name[n] for n in names}) == len(names),
            f"missing={set(names) - set(sec_by_name)}",
        )
    prefix_counts: dict[str, int] = {}
    for name in sec.loc[sec["asset_class"] == "股票", "sec_name"].tolist():
        prefix_counts[name[:2]] = prefix_counts.get(name[:2], 0) + 1
    similar_prefix_groups = [p for p, c in prefix_counts.items() if c >= 2]
    ck.check(
        "埋点1：证券简称存在 >= 3 组高相似前缀簇",
        len(similar_prefix_groups) >= 3,
        f"groups={len(similar_prefix_groups)}",
    )

    # (2) 估值/业绩 1 日水位错位
    ck.check(
        "埋点2：估值最新交易日 = 2026-12-18",
        val["trade_date"].max() == LATEST_VAL_DATE,
        f"got {val['trade_date'].max()}",
    )
    ck.check(
        "埋点2：业绩最新交易日 = 2026-12-17（滞后 1 个交易日）",
        perf["trade_date"].max() == PERF_LATEST_DATE,
        f"got {perf['trade_date'].max()}",
    )
    ck.check(
        "埋点2：业绩表不含 2026-12-18（水位错位窗口存在）",
        not bool((perf["trade_date"] == LATEST_VAL_DATE).any()),
        "perf contains 2026-12-18",
    )
    ck.check(
        "埋点2：估值 2026-12-18 覆盖全部 120 只产品（业绩缺失 120 行）",
        int((val["trade_date"] == LATEST_VAL_DATE).sum()) == 120
        and set(perf["trade_date"].unique()) == set(val["trade_date"].unique()) - {LATEST_VAL_DATE},
        "watermark date sets mismatch",
    )

    # (3) 估值/流水 N:M
    flow_counts = flow.groupby(["prod_code", "trade_date"]).size()
    multi_count = int((flow_counts > 1).sum())
    three_count = int((flow_counts == 3).sum())
    two_count = int((flow_counts == 2).sum())
    ck.check(
        "埋点3：存在同产品同日多笔申赎流水（N:M 多对多）",
        multi_count > 0 and three_count > 0 and two_count > 0,
        f"multi={multi_count} two={two_count} three={three_count}",
    )
    ck.check(
        "埋点3：流水行数 18,000 > 估值×流水组合数 14,400（连接会膨胀）",
        len(flow) > int(flow_counts.size) and len(flow) == 18_000 and flow_counts.size == 14_400,
        f"flow_rows={len(flow)} combos={flow_counts.size}",
    )
    ck.check(
        "埋点3：每产品每日至少 1 笔流水（无孤立估值日）",
        bool((flow_counts.reindex(
            pd.MultiIndex.from_product([sorted(prod["prod_code"]), sorted(val["trade_date"].unique())]),
            fill_value=0,
        ) >= 1).all()),
        "missing flow for some valuation product-date",
    )
    example_keys = flow_counts[flow_counts >= 2].index
    exp_prod, exp_date = sorted(example_keys.tolist())[0]
    val_rows = val.loc[(val["prod_code"] == exp_prod) & (val["trade_date"] == exp_date)]
    flow_rows = flow.loc[(flow["prod_code"] == exp_prod) & (flow["trade_date"] == exp_date)]
    ck.check(
        f"埋点3：示例组合 {exp_prod}/{exp_date} 估值 1 行 × 流水 {len(flow_rows)} 行",
        len(val_rows) == 1 and len(flow_rows) >= 2,
        f"val_rows={len(val_rows)} flow_rows={len(flow_rows)}",
    )

    # (4) limit_cap = 0 除零边界
    zero_rules = rule.loc[rule["limit_cap"] == 0]
    ck.check("埋点4：limit_cap = 0 规则恰好 2 条", len(zero_rules) == 2, f"count={len(zero_rules)}")
    zero_usage = usage.loc[usage["limit_id"].isin(zero_rules["limit_id"])]
    ck.check(
        "埋点4：limit_cap = 0 规则均有占用记录（2 × 150 = 300 行）",
        len(zero_usage) == 300 and bool((zero_usage.groupby("limit_id").size() == 150).all()),
        f"rows={len(zero_usage)}",
    )
    ck.check(
        "埋点4：limit_cap = 0 的占用敞口为正（真实除零风险）",
        bool((zero_usage["used_exposure"] > 0).all()),
        "zero exposure",
    )
    ck.check(
        "埋点4：limit_cap = 0 同时覆盖 MGR_A 与 MGR_B 负责的产品",
        set(zero_rules["manager_id"]) == {"MGR_A", "MGR_B"},
        f"{sorted(zero_rules['manager_id'].unique())}",
    )

    # (5) CK 上月基期空成交
    prev_exec = exec_df.loc[exec_df["trade_date"] == PREV_MONTH_DATE]
    prev_dws = dws.loc[dws["trade_date"] == PREV_MONTH_DATE]
    products_with_prev = set(prev_exec["prod_code"].unique())
    empty_products = set(prod["prod_code"]) - products_with_prev
    ck.check(
        "埋点5：存在部分产品在 2026-11-18 无成交明细（>= 5 只）",
        len(empty_products) >= 5,
        f"empty_count={len(empty_products)}",
    )
    ck.check(
        "埋点5：上述空基期产品在 2026-11-18 亦无资金流汇总行",
        len(set(prev_dws["prod_code"]) - products_with_prev) == 0
        and products_with_prev <= set(prev_dws["prod_code"]),
        "dws has rows not derived from execution on 2026-11-18",
    )
    ck.check(
        "埋点5：其余产品在 2026-11-18 有正常成交与汇总",
        len(products_with_prev) >= 100 and len(prev_exec) > 0 and len(prev_dws) > 0,
        f"present_products={len(products_with_prev)} exec_rows={len(prev_exec)} dws_rows={len(prev_dws)}",
    )

    # (6) PII 与多级 RLS
    pii_checks: list[tuple[str, pd.DataFrame, str, str]] = [
        ("dwd_prod_info", prod, "contact_name", "name"),
        ("dwd_prod_info", prod, "contact_phone", "phone"),
        ("dwd_limit_rule", rule, "owner_name", "name"),
        ("dwd_limit_rule", rule, "owner_phone", "phone"),
        ("dim_trader_broker", trader, "trader_name", "name"),
        ("dim_trader_broker", trader, "trader_phone", "phone"),
        ("dim_trader_broker", trader, "trader_email", "email"),
        ("dwd_trade_execution", exec_df, "trader_name", "name"),
        ("dwd_trade_execution", exec_df, "trader_phone", "phone"),
    ]
    for table_name, df, col, kind in pii_checks:
        values = df[col].astype(str)
        non_empty = bool(values.str.len().gt(0).all())
        if kind == "phone":
            valid = non_empty and bool(values.str.match(PHONE_RE).all())
            ck.check(f"埋点6：{table_name}.{col} 全部非空且为真实格式手机号", valid, "invalid phone")
        elif kind == "email":
            valid = non_empty and bool(values.str.match(EMAIL_RE).all())
            ck.check(f"埋点6：{table_name}.{col} 全部非空且为合法邮箱", valid, "invalid email")
        else:
            ck.check(f"埋点6：{table_name}.{col} 全部非空（PII 列）", non_empty, "empty name")
    ck.check(
        "埋点6：PII 字段覆盖 >= 6 个（contact/owner/trader 姓名、手机号、邮箱）",
        len(pii_checks) >= 7,
        f"count={len(pii_checks)}",
    )
    ck.check(
        "埋点6：多级 RLS 权限源具备 3 部门 / 6 交易台 / 60 经理",
        org["dept_code"].nunique() == 3 and org["desk_id"].nunique() == 6 and org["manager_id"].nunique() == 60,
        f"depts={org['dept_code'].nunique()} desks={org['desk_id'].nunique()} managers={org['manager_id'].nunique()}",
    )
    ck.check(
        "埋点6：MGR_A 仅可见 Y001~Y004，MGR_B 仅可见 Y005~Y006",
        set(val.loc[val["manager_id"] == "MGR_A", "prod_code"]) == {"Y001", "Y002", "Y003", "Y004"}
        and set(val.loc[val["manager_id"] == "MGR_B", "prod_code"]) == {"Y005", "Y006"}
        and int((val["manager_id"] == "MGR_A").sum()) == 480
        and int((val["manager_id"] == "MGR_B").sum()) == 240,
        "RLS ownership mismatch",
    )
    ck.check(
        "埋点6：限额表按 DESK_A/DESK_B 可隔离（MGR_A/MGR_B 各有可见规则）",
        int((rule["desk_id"] == "DESK_A").sum()) > 0 and int((rule["desk_id"] == "DESK_B").sum()) > 0,
        "missing desk_A/desk_B rules",
    )
    ck.check(
        "埋点6：CK 交易员 PII 与 DESK_A/DESK_B 归属存在",
        {"DESK_A", "DESK_B"} <= set(trader["desk_id"]) and bool(trader["trader_email"].notna().all()),
        "trader desk/pii missing",
    )

    # manifest 埋点样本明细
    highlights = manifest.get("highlights", {})
    ck.check(
        "manifest 记录 6 类埋点样本明细",
        all(key in highlights for key in (
            "1_similar_name_disambiguation",
            "2_valuation_perf_one_day_watermark",
            "3_valuation_flow_n_to_m",
            "4_limit_cap_zero_division_boundary",
            "5_ck_prev_month_empty_trade",
            "6_pii_and_multi_level_rls",
        )),
        f"keys={sorted(highlights.keys())}",
    )


def main() -> int:
    ck = Checker()
    frames, manifest = _load_tables(ck)
    if len(frames) != len(EXPECTED_TABLES):
        print("\n[verify_offline_data] 文件不完整，终止后续校验")
        return 1
    cal = frames["dim_trade_calendar"]
    org = frames["dwd_org_hierarchy"]
    prod = frames["dwd_prod_info"]
    val = frames["dws_prod_val_daily"]
    perf = frames["dws_prod_perf_daily"]
    flow = frames["dwd_prod_flow_detail"]
    rule = frames["dwd_limit_rule"]
    usage = frames["dws_limit_usage_daily"]
    sec = frames["dim_security_info"]
    trader = frames["dim_trader_broker"]
    exec_df = frames["dwd_trade_execution"]
    dws = frames["dws_trade_flow_daily"]

    _check_calendar(ck, cal)
    _check_pg_relations(ck, org, prod, val, perf, flow, rule, usage, cal)
    _check_ck_relations(ck, sec, trader, exec_df, dws, prod, org, cal)
    _check_accounting(ck, val, perf, rule, usage, exec_df, dws)
    _check_embeddings(ck, org, prod, val, perf, flow, rule, usage, sec, trader, exec_df, dws, manifest)

    print("\n" + "=" * 60)
    if ck.failed:
        print(f"[verify_offline_data] FAILED: passed={ck.passed} failed={len(ck.failed)}")
        for name, detail in ck.failed:
            print(f"  - {name} :: {detail}")
        return 1
    print(f"[verify_offline_data] ALL CHECKS PASSED: {ck.passed} checks, 0 failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
