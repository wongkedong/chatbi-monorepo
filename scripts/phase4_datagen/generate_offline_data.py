"""Phase 4 Task 1：11.2 万行确定性离线造数引擎。

固定随机种子 seed = 20261220，使用 numpy.random.default_rng 与 Faker('zh_CN')，
按「交易日历 → 维表 → 事实表 → 派生汇总表」顺序产出 12 张表
（PostgreSQL 7 张业务表 + dim_trade_calendar，ClickHouse 4 张业务表），
每张表同时写出 .parquet 与 .csv，并生成 manifest.json。

运行方式（仓库根目录）：
    python scripts/phase4_datagen/generate_offline_data.py
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from faker import Faker

# ---------------------------------------------------------------------------
# 全局常量
# ---------------------------------------------------------------------------
SEED = 20261220
REPO_ROOT = Path(__file__).resolve().parents[2]
OUTPUT_DIR = REPO_ROOT / "datasets" / "phase4_offline"

LATEST_VAL_DATE = "2026-12-18"
PREV_VAL_DATE = "2026-12-17"
PREV_MONTH_DATE = "2026-11-18"
LAST_YEAR_DATE = "2025-12-18"
CALENDAR_START = date(2024, 1, 1)
CALENDAR_END = date(2026, 12, 31)

DEPARTMENTS: dict[str, str] = {
    "DEPT_CREDIT": "信用投资部",
    "DEPT_MARKET": "市场投资部",
    "DEPT_EQUITY": "权益投资部",
}
# desk_id -> (dept_code, desk_name)
DESKS: dict[str, tuple[str, str]] = {
    "DESK_A": ("DEPT_CREDIT", "信用交易台A"),
    "DESK_B": ("DEPT_MARKET", "市场交易台B"),
    "DESK_C": ("DEPT_CREDIT", "信用交易台C"),
    "DESK_D": ("DEPT_MARKET", "市场交易台D"),
    "DESK_E": ("DEPT_EQUITY", "权益交易台E"),
    "DESK_F": ("DEPT_EQUITY", "权益交易台F"),
}
DESK_ORDER = list(DESKS.keys())

# 法定节假日区间（含起止，按中国 A 股休市安排近似；周末一律休市）
HOLIDAY_RANGES: list[tuple[str, str]] = [
    # 2024
    ("2024-01-01", "2024-01-01"),
    ("2024-02-09", "2024-02-17"),
    ("2024-04-04", "2024-04-06"),
    ("2024-05-01", "2024-05-05"),
    ("2024-06-10", "2024-06-10"),
    ("2024-09-15", "2024-09-17"),
    ("2024-10-01", "2024-10-07"),
    # 2025
    ("2025-01-01", "2025-01-01"),
    ("2025-01-28", "2025-02-04"),
    ("2025-04-04", "2025-04-06"),
    ("2025-05-01", "2025-05-05"),
    ("2025-05-31", "2025-06-02"),
    ("2025-10-01", "2025-10-08"),
    # 2026
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
]

# 现有演示产品（与 init_seed.py 保持一致）
EXISTING_PRODUCTS: list[tuple[str, str, str, str]] = [
    ("Y001", "Y产品(稳健权益)", "01", "R3"),
    ("Y002", "蓝筹精选混合", "03", "R4"),
    ("Y003", "稳健固收一号", "02", "R2"),
    ("Y004", "均衡配置精选", "03", "R3"),
    ("Y005", "增益纯债债券", "02", "R2"),
    ("Y006", "成长优选权益", "01", "R4"),
]
# 高相似名称 3 组（埋点 1）
SIMILAR_PRODUCT_GROUPS: dict[str, list[str]] = {
    "稳健系列": ["稳健成长1号", "稳健双债A", "稳健量化B"],
    "蓝筹系列": ["蓝筹精选A", "蓝筹价值B", "蓝筹成长C"],
    "价值系列": ["价值成长A", "价值优选B", "价值精选C"],
}
CLUSTER_PRODUCTS: list[tuple[str, str, str, str]] = [
    ("Y007", "稳健成长1号", "01", "R3"),
    ("Y008", "稳健双债A", "02", "R2"),
    ("Y009", "稳健量化B", "03", "R3"),
    ("Y010", "稳健成长2号", "01", "R3"),
    ("Y011", "稳健双债B", "02", "R2"),
    ("Y012", "稳健量化A", "03", "R4"),
    ("Y013", "蓝筹精选A", "03", "R4"),
    ("Y014", "蓝筹价值B", "03", "R3"),
    ("Y015", "蓝筹成长C", "01", "R4"),
    ("Y016", "蓝筹红利A", "03", "R3"),
    ("Y017", "蓝筹优选B", "01", "R3"),
    ("Y018", "价值成长A", "01", "R4"),
    ("Y019", "价值优选B", "03", "R3"),
    ("Y020", "价值精选C", "03", "R3"),
    ("Y021", "价值稳健D", "02", "R2"),
    ("Y022", "价值成长B", "01", "R3"),
]

# 无上月基期成交的产品（埋点 5，共 10 只）
NO_PREV_MONTH_PRODUCTS: list[str] = [f"Y{i:03d}" for i in range(111, 121)]
CORE_PRODUCTS: list[str] = [f"Y{i:03d}" for i in range(1, 11)]

LIMIT_TYPES: list[str] = [
    "集中度限额",
    "单一产品限额",
    "组合敞口限额",
    "权益敞口限额",
    "信用风险限额",
    "流动性限额",
    "回撤限额",
    "杠杆率限额",
]

TRADE_CHANNELS = ["交易所竞价", "大宗交易", "询价交易", "盘后固定价格"]
FLOW_CHANNELS = ["直销中心", "银行代销", "券商代销", "第三方平台"]
FLOW_TYPES = ["SUBSCRIBE", "REDEEM", "DIVIDEND"]

BROKERS: list[tuple[str, str, str]] = [
    ("BRK01", "中信证券", "citicsec.cn"),
    ("BRK02", "华泰证券", "htsc.cn"),
    ("BRK03", "国泰君安", "gtja.cn"),
    ("BRK04", "招商证券", "cmschina.cn"),
    ("BRK05", "广发证券", "gf.com.cn"),
    ("BRK06", "中金公司", "cicc.cn"),
]


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _calendar_rows() -> list[dict[str, Any]]:
    holidays: set[date] = set()
    for start_s, end_s in HOLIDAY_RANGES:
        cur = date.fromisoformat(start_s)
        end = date.fromisoformat(end_s)
        while cur <= end:
            holidays.add(cur)
            cur += timedelta(days=1)

    rows: list[dict[str, Any]] = []
    cur = CALENDAR_START
    while cur <= CALENDAR_END:
        is_trading = cur.weekday() < 5 and cur not in holidays
        rows.append({"cal_date": cur.isoformat(), "is_trading_day": bool(is_trading)})
        cur += timedelta(days=1)
    return rows


def _unique_names(fake: Faker, count: int, used: set[str]) -> list[str]:
    names: list[str] = []
    while len(names) < count:
        candidate = fake.name().strip().replace(" ", "")
        if candidate and candidate not in used:
            used.add(candidate)
            names.append(candidate)
    return names


def _unique_phones(rng: np.random.Generator, count: int) -> list[str]:
    used: set[str] = set()
    phones: list[str] = []
    while len(phones) < count:
        second = int(rng.integers(3, 10))
        tail = int(rng.integers(0, 100_000_000))
        phone = f"1{second}{tail:09d}"
        if phone not in used:
            used.add(phone)
            phones.append(phone)
    return phones


def _trading_list(cal_df: pd.DataFrame) -> list[str]:
    return sorted(cal_df.loc[cal_df["is_trading_day"], "cal_date"].tolist())


# ---------------------------------------------------------------------------
# 1. 交易日历
# ---------------------------------------------------------------------------
def build_dim_trade_calendar(rng: np.random.Generator) -> pd.DataFrame:
    del rng
    return pd.DataFrame(_calendar_rows(), columns=["cal_date", "is_trading_day"])


# ---------------------------------------------------------------------------
# 2. 组织层级 dwd_org_hierarchy（60 行：3 部门 / 6 交易台 / 60 位基金经理）
# ---------------------------------------------------------------------------
def _manager_ids() -> list[str]:
    ids = ["MGR_A", "MGR_B"]
    for j in range(58):
        first = chr(65 + j // 26)
        second = chr(65 + j % 26)
        ids.append(f"MGR_{first}{second}")
    return ids


def build_dwd_org_hierarchy(
    rng: np.random.Generator,
    fake: Faker,
    trading_days: list[str],
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    manager_ids = _manager_ids()
    assert len(manager_ids) == 60
    used_names = {"张明", "李华"}
    other_names = _unique_names(fake, 58, used_names)
    manager_names = ["张明", "李华", *other_names]

    # 交易台目标人数：6 台 × 10 人 = 60 人；A/B 已有各 1 人，其余 58 人补齐
    desk_target = {"DESK_A": 10, "DESK_B": 10, "DESK_C": 10, "DESK_D": 10, "DESK_E": 10, "DESK_F": 10}
    assigned = {"DESK_A": 1, "DESK_B": 1, "DESK_C": 0, "DESK_D": 0, "DESK_E": 0, "DESK_F": 0}
    desk_for_manager: list[str] = ["DESK_A", "DESK_B"]
    remaining = 58
    while remaining > 0:
        for desk in DESK_ORDER:
            if remaining <= 0:
                break
            if assigned[desk] < desk_target[desk]:
                desk_for_manager.append(desk)
                assigned[desk] += 1
                remaining -= 1
    assert len(desk_for_manager) == 60

    setup_pool = [d for d in trading_days if "2024-01-02" <= d <= "2024-12-31"]
    rows: list[dict[str, Any]] = []
    org_records: list[dict[str, Any]] = []
    for idx, manager_id in enumerate(manager_ids):
        desk_id = desk_for_manager[idx]
        dept_code, desk_name = DESKS[desk_id]
        dept_name = DEPARTMENTS[dept_code]
        manager_name = manager_names[idx]
        hire_date = setup_pool[int(rng.integers(0, len(setup_pool)))]
        record = {
            "manager_id": manager_id,
            "manager_name": manager_name,
            "dept_code": dept_code,
            "dept_name": dept_name,
            "desk_id": desk_id,
            "desk_name": desk_name,
            "role_code": "FUND_MANAGER",
            "role_name": "基金经理",
            "org_path": f"{dept_code}/{desk_id}/{manager_id}",
            "email": f"{manager_id.lower()}@cokeam.cn",
            "hire_date": hire_date,
            "status": "ACTIVE",
        }
        rows.append(record)
        org_records.append(record)

    df = pd.DataFrame(rows)
    return df, org_records


# ---------------------------------------------------------------------------
# 3. 产品主数据 dwd_prod_info（120 行）
# ---------------------------------------------------------------------------
def _products_120(rng: np.random.Generator) -> list[tuple[str, str, str, str]]:
    products: list[tuple[str, str, str, str]] = [*EXISTING_PRODUCTS, *CLUSTER_PRODUCTS]
    prefixes = [
        "科技先锋", "消费升级", "医药创新", "新能源车", "高端制造",
        "红利低波", "量化增强", "纯债优选", "短债精选", "信用精选",
        "利率债", "产业升级", "成长精选", "均衡优选", "周期轮动",
        "港股通", "ESG精选", "科创成长", "中证500增强", "灵活配置",
        "固收增强", "价值发现", "质量优选", "稳健回报", "进取成长",
    ]
    suffixes = ["1号", "2号", "A", "B", "C", "D", "E"]
    used_names = {p[1] for p in products}
    seq = 23
    for prefix in prefixes:
        for suffix in suffixes:
            if seq > 120:
                break
            name = f"{prefix}{suffix}"
            if name in used_names:
                continue
            used_names.add(name)
            if any(k in name for k in ("纯债", "短债", "利率债", "固收")):
                prod_type = "02"
            elif any(k in name for k in ("量化", "增强")):
                prod_type = "03"
            else:
                prod_type = str(rng.choice(["01", "02", "03"], p=[0.45, 0.20, 0.35]))
            if prod_type == "01":
                risk_level = str(rng.choice(["R3", "R4"], p=[0.55, 0.45]))
            elif prod_type == "02":
                risk_level = str(rng.choice(["R2", "R3"], p=[0.70, 0.30]))
            else:
                risk_level = str(rng.choice(["R3", "R4"], p=[0.50, 0.50]))
            products.append((f"Y{seq:03d}", name, prod_type, risk_level))
            seq += 1
        if seq > 120:
            break
    assert len(products) == 120, f"expected 120 products, got {len(products)}"
    return products


def build_dwd_prod_info(
    rng: np.random.Generator,
    fake: Faker,
    org_df: pd.DataFrame,
    trading_days: list[str],
) -> tuple[pd.DataFrame, dict[str, dict[str, Any]]]:
    products = _products_120(rng)
    org_by_manager = {r["manager_id"]: r for r in org_df.to_dict("records")}

    # Y001-Y004 归 MGR_A，Y005-Y006 归 MGR_B；其余 114 只轮流分配给其余 58 位经理
    manager_order = ["MGR_A", "MGR_B"] + [m for m in org_df["manager_id"].tolist() if m not in ("MGR_A", "MGR_B")]
    other_managers = manager_order[2:]
    product_manager: list[str] = ["MGR_A"] * 4 + ["MGR_B"] * 2
    for i in range(114):
        product_manager.append(other_managers[i % len(other_managers)])
    assert len(product_manager) == 120

    used_contact_names: set[str] = set()
    contact_names = _unique_names(fake, 120, used_contact_names)
    contact_phones = _unique_phones(rng, 120)

    setup_pool = [d for d in trading_days if "2024-01-02" <= d <= "2024-12-31"]
    rows: list[dict[str, Any]] = []
    prod_by_code: dict[str, dict[str, Any]] = {}
    for idx, (prod_code, prod_name, prod_type, risk_level) in enumerate(products):
        manager_id = product_manager[idx]
        manager = org_by_manager[manager_id]
        if idx < 6:
            setup_date = {
                "Y001": "2021-03-15",
                "Y002": "2020-06-01",
                "Y003": "2019-09-10",
                "Y004": "2022-01-20",
                "Y005": "2018-11-05",
                "Y006": "2023-04-12",
            }[prod_code]
        else:
            setup_date = setup_pool[int(rng.integers(0, len(setup_pool)))]

        if "量化" in prod_name or "增强" in prod_name:
            invest_style = "量化投资"
        elif any(k in prod_name for k in ("科创", "中证", "ESG", "港股通", "指数")):
            invest_style = "指数投资"
        elif prod_type == "01":
            invest_style = "权益投资"
        elif prod_type == "02":
            invest_style = "固定收益"
        else:
            invest_style = "混合配置"

        if prod_type == "01":
            benchmark = "中证800指数收益率×85%+中债综合指数收益率×15%"
        elif prod_type == "02":
            benchmark = "中债新综合财富(总值)指数收益率×95%+一年期定期存款利率×5%"
        else:
            benchmark = "沪深300指数收益率×55%+中债综合指数收益率×45%"

        management_fee = round(float(rng.uniform(0.003, 0.015)), 4)
        custodian_fee = round(float(rng.uniform(0.0008, 0.0025)), 4)
        min_purchase = float(rng.choice([10.0, 100.0, 1000.0, 10000.0]))
        fund_size_limit = round(float(rng.uniform(5e9, 5e10)), 2)

        record = {
            "prod_code": prod_code,
            "prod_name": prod_name,
            "prod_type": prod_type,
            "risk_level": risk_level,
            "manager_id": manager_id,
            "manager_name": manager["manager_name"],
            "setup_date": setup_date,
            "prod_status": "ACTIVE",
            "dept_code": manager["dept_code"],
            "desk_id": manager["desk_id"],
            "invest_style": invest_style,
            "benchmark": benchmark,
            "currency": "CNY",
            "management_fee_rate": management_fee,
            "custodian_fee_rate": custodian_fee,
            "min_purchase_amount": min_purchase,
            "nav_frequency": "DAILY",
            "fund_size_limit": fund_size_limit,
            "contact_name": contact_names[idx],
            "contact_phone": contact_phones[idx],
        }
        rows.append(record)
        prod_by_code[prod_code] = record

    df = pd.DataFrame(rows)
    return df, prod_by_code


# ---------------------------------------------------------------------------
# 4. 产品每日估值 dws_prod_val_daily（14,400 行）
# ---------------------------------------------------------------------------
def _valuation_dates(trading_days: list[str]) -> list[str]:
    idx = trading_days.index(LATEST_VAL_DATE)
    recent_118 = trading_days[idx - 117 : idx + 1]
    assert len(recent_118) == 118
    dates = sorted(set(recent_118) | {LAST_YEAR_DATE, "2025-12-17"})
    assert len(dates) == 120, f"expected 120 val dates, got {len(dates)}"
    assert PREV_MONTH_DATE in dates and LAST_YEAR_DATE in dates
    return dates


def build_dws_prod_val_daily(
    rng: np.random.Generator,
    prod_df: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str]]:
    trading_days = sorted(_CAL_TRADING_DAYS)
    val_dates = _valuation_dates(trading_days)

    rows: list[dict[str, Any]] = []
    for prod in prod_df.to_dict("records"):
        prod_code = prod["prod_code"]
        prod_type = prod["prod_type"]
        if prod_type == "01":
            base_nav = float(rng.uniform(1.15, 2.60))
            drift, vol = 0.00045, 0.011
            eq_low, eq_high = 0.72, 0.95
            lev_low, lev_high = 0.02, 0.35
        elif prod_type == "02":
            base_nav = float(rng.uniform(1.01, 1.16))
            drift, vol = 0.00012, 0.0014
            eq_low, eq_high = 0.0, 0.12
            lev_low, lev_high = 0.0, 0.15
        else:
            base_nav = float(rng.uniform(1.05, 1.85))
            drift, vol = 0.00026, 0.0055
            eq_low, eq_high = 0.35, 0.75
            lev_low, lev_high = 0.0, 0.22

        acc_mult = float(rng.uniform(1.02, 1.75))
        holding_share = int(rng.integers(20_000_000, 350_000_000)) // 1000 * 1000
        nav = round(base_nav, 4)

        for day_idx, trade_date in enumerate(val_dates):
            if day_idx > 0:
                holding_share = int(
                    round(holding_share * (1.0 + float(rng.normal(0.0, 0.006))))
                )
                holding_share = max(5_000_000, holding_share // 1000 * 1000)
                nav = round(max(0.50, nav * (1.0 + float(rng.normal(drift, vol)))), 4)
            aum = round(nav * holding_share, 2)
            rows.append(
                {
                    "prod_code": prod_code,
                    "trade_date": trade_date,
                    "holding_share": holding_share,
                    "nav": nav,
                    "accumulated_nav": round(nav * acc_mult, 4),
                    "aum": aum,
                    "leverage_ratio": round(float(rng.uniform(lev_low, lev_high)), 4),
                    "cash_ratio": round(float(rng.uniform(0.02, 0.30)), 4),
                    "equity_position_ratio": round(float(rng.uniform(eq_low, eq_high)), 4),
                    "manager_id": prod["manager_id"],
                    "dept_code": prod["dept_code"],
                    "desk_id": prod["desk_id"],
                }
            )
    df = pd.DataFrame(rows)
    assert len(df) == 14_400
    return df, val_dates


# ---------------------------------------------------------------------------
# 5. 产品每日业绩 dws_prod_perf_daily（14,280 行，截止 2026-12-17）
# ---------------------------------------------------------------------------
def build_dws_prod_perf_daily(
    rng: np.random.Generator,
    prod_df: pd.DataFrame,
    val_dates: list[str],
) -> tuple[pd.DataFrame, list[str]]:
    perf_dates = [d for d in val_dates if d != LATEST_VAL_DATE]
    assert len(perf_dates) == 119
    assert max(perf_dates) == PREV_VAL_DATE
    last_idx = len(perf_dates) - 1

    rows: list[dict[str, Any]] = []
    for prod in prod_df.to_dict("records"):
        base_r1m = float(rng.uniform(0.20, 3.80))
        base_ytd = float(rng.uniform(1.50, 18.50))
        base_mdd = float(rng.uniform(-12.0, -0.40))
        base_sharpe = float(rng.uniform(0.35, 2.60))
        base_vol = float(rng.uniform(1.80, 24.0))
        base_bench = float(rng.uniform(0.10, 2.60))

        for day_idx, trade_date in enumerate(perf_dates):
            progress = day_idx / last_idx  # 0 → 1
            return_1m = round(
                base_r1m * (0.75 + 0.25 * progress) + float(rng.normal(0.0, 0.04)), 2
            )
            return_ytd = round(
                base_ytd * (0.70 + 0.30 * progress) + float(rng.normal(0.0, 0.08)), 2
            )
            max_drawdown = round(base_mdd * (0.60 + 0.40 * progress), 2)
            sharpe_ratio = round(base_sharpe * (0.80 + 0.20 * progress), 2)
            volatility = round(base_vol * (0.90 + 0.10 * progress), 2)
            benchmark_return = round(
                base_bench * (0.75 + 0.25 * progress) + float(rng.normal(0.0, 0.03)), 2
            )
            excess_return = round(return_1m - benchmark_return, 2)
            rows.append(
                {
                    "prod_code": prod["prod_code"],
                    "trade_date": trade_date,
                    "return_1m": return_1m,
                    "return_ytd": return_ytd,
                    "max_drawdown": max_drawdown,
                    "sharpe_ratio": sharpe_ratio,
                    "annualized_volatility": volatility,
                    "benchmark_return": benchmark_return,
                    "excess_return": excess_return,
                    "manager_id": prod["manager_id"],
                    "dept_code": prod["dept_code"],
                    "desk_id": prod["desk_id"],
                }
            )
    df = pd.DataFrame(rows)
    assert len(df) == 14_280
    return df, perf_dates


# ---------------------------------------------------------------------------
# 6. 申赎流水明细 dwd_prod_flow_detail（18,000 行，N:M 多对多）
# ---------------------------------------------------------------------------
def build_dwd_prod_flow_detail(
    rng: np.random.Generator,
    prod_df: pd.DataFrame,
    val_df: pd.DataFrame,
    val_dates: list[str],
) -> pd.DataFrame:
    nav_map = {
        (row["prod_code"], row["trade_date"]): row["nav"]
        for row in val_df[["prod_code", "trade_date", "nav"]].to_dict("records")
    }
    products = prod_df.to_dict("records")
    combos = [(p["prod_code"], d) for p in products for d in val_dates]
    assert len(combos) == 14_400

    # 每组合至少 1 笔；随机 600 组合各 3 笔、2400 组合各 2 笔，其余 1 笔 → 18,000 行
    order = rng.permutation(len(combos))
    extra_map: dict[int, int] = {}
    for rank, combo_idx in enumerate(order):
        combo_idx = int(combo_idx)
        if rank < 600:
            extra_map[combo_idx] = 3
        elif rank < 3000:
            extra_map[combo_idx] = 2
        else:
            extra_map[combo_idx] = 1
    assert sum(extra_map.values()) == 18_000

    prod_by_code = {p["prod_code"]: p for p in products}
    rows: list[dict[str, Any]] = []
    seq = 0
    for combo_idx, (prod_code, trade_date) in enumerate(combos):
        n_rows = extra_map[combo_idx]
        prod = prod_by_code[prod_code]
        nav = nav_map[(prod_code, trade_date)]
        for flow_idx in range(n_rows):
            seq += 1
            flow_type = str(rng.choice(FLOW_TYPES, p=[0.45, 0.35, 0.20]))
            amount = round(float(rng.uniform(50_000.0, 5_000_000.0)), 2)
            channel = str(rng.choice(FLOW_CHANNELS))
            rows.append(
                {
                    "flow_id": f"FL{seq:06d}",
                    "prod_code": prod_code,
                    "trade_date": trade_date,
                    "flow_type": flow_type,
                    "amount": amount,
                    "channel": channel,
                    "confirm_share": round(amount / nav, 2),
                    "manager_id": prod["manager_id"],
                    "dept_code": prod["dept_code"],
                    "desk_id": prod["desk_id"],
                }
            )
    df = pd.DataFrame(rows)
    assert len(df) == 18_000
    return df


# ---------------------------------------------------------------------------
# 7. 合规限额规则 dwd_limit_rule（80 行，含 2 条 limit_cap = 0）
# ---------------------------------------------------------------------------
def build_dwd_limit_rule(
    rng: np.random.Generator,
    fake: Faker,
    prod_df: pd.DataFrame,
    val_df: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str]]:
    products = prod_df.to_dict("records")
    latest_aum = {
        row["prod_code"]: row["aum"]
        for row in val_df.loc[val_df["trade_date"] == LATEST_VAL_DATE, ["prod_code", "aum"]].to_dict("records")
    }
    used_owner_names: set[str] = set()
    owner_names = _unique_names(fake, 80, used_owner_names)
    owner_phones = _unique_phones(rng, 80)

    zero_cap_products = {"Y003", "Y006"}  # MGR_A 与 MGR_B 各 1 条
    rows: list[dict[str, Any]] = []
    for i in range(80):
        prod = products[i]
        prod_code = prod["prod_code"]
        limit_id = f"LIM{i + 1:03d}"
        limit_type = LIMIT_TYPES[i % len(LIMIT_TYPES)]
        if prod_code in zero_cap_products:
            limit_cap = 0.0
        else:
            limit_cap = round(latest_aum[prod_code] * float(rng.uniform(0.55, 1.35)), 2)
            limit_cap = max(1_000_000.0, limit_cap)
        rows.append(
            {
                "limit_id": limit_id,
                "limit_name": f"{prod['prod_name']}-{limit_type}",
                "portfolio_id": prod_code,
                "desk_id": prod["desk_id"],
                "dept_code": prod["dept_code"],
                "manager_id": prod["manager_id"],
                "limit_type": limit_type,
                "limit_cap": limit_cap,
                "warn_ratio": 0.80,
                "owner_name": owner_names[i],
                "owner_phone": owner_phones[i],
                "effective_date": "2025-01-02",
                "rule_status": "ACTIVE",
            }
        )
    df = pd.DataFrame(rows)
    assert len(df) == 80
    assert int((df["limit_cap"] == 0).sum()) == 2
    return df, sorted(zero_cap_products)


# ---------------------------------------------------------------------------
# 8. 限额每日占用 dws_limit_usage_daily（12,000 行）
# ---------------------------------------------------------------------------
def build_dws_limit_usage_daily(
    rng: np.random.Generator,
    rule_df: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str]]:
    trading_days = sorted(_CAL_TRADING_DAYS)
    idx = trading_days.index(LATEST_VAL_DATE)
    usage_dates = trading_days[idx - 149 : idx + 1]
    assert len(usage_dates) == 150
    n_days = len(usage_dates)
    last_idx = n_days - 1

    rows: list[dict[str, Any]] = []
    for i, rule in enumerate(rule_df.to_dict("records")):
        cap = float(rule["limit_cap"])
        if cap > 0:
            state = i % 3  # 0 正常 / 1 预警 / 2 超限
            if state == 0:
                latest_ratio = float(rng.uniform(0.45, 0.75))
            elif state == 1:
                latest_ratio = float(rng.uniform(0.80, 0.97))
            else:
                latest_ratio = float(rng.uniform(1.02, 1.36))
            start_ratio = max(0.15, latest_ratio * float(rng.uniform(0.55, 0.80)))
            for day_idx, trade_date in enumerate(usage_dates):
                ratio = start_ratio + (latest_ratio - start_ratio) * day_idx / last_idx
                used = round(cap * ratio, 2)
                rows.append(
                    {
                        "limit_id": rule["limit_id"],
                        "trade_date": trade_date,
                        "used_exposure": used,
                        "desk_id": rule["desk_id"],
                        "dept_code": rule["dept_code"],
                        "manager_id": rule["manager_id"],
                    }
                )
        else:
            # limit_cap = 0 边界：占用为正数，供除零保护 / NULLIF 测试
            base = float(rng.uniform(500_000.0, 9_000_000.0))
            for day_idx, trade_date in enumerate(usage_dates):
                used = round(base * (0.80 + 0.40 * day_idx / last_idx), 2)
                rows.append(
                    {
                        "limit_id": rule["limit_id"],
                        "trade_date": trade_date,
                        "used_exposure": used,
                        "desk_id": rule["desk_id"],
                        "dept_code": rule["dept_code"],
                        "manager_id": rule["manager_id"],
                    }
                )
    df = pd.DataFrame(rows)
    assert len(df) == 12_000
    return df, usage_dates


# ---------------------------------------------------------------------------
# 9. 证券信息维表 dim_security_info（200 行）
# ---------------------------------------------------------------------------
def _security_master() -> list[dict[str, Any]]:
    # 显式相似名称股票簇（埋点 1：相似简称消歧）
    explicit_stocks: list[tuple[str, str, str, str, str, str]] = [
        ("600519.SH", "贵州茅台", "消费", "白酒", "SH", "贵州茅台酒股份有限公司"),
        ("000001.SZ", "平安银行", "金融", "银行", "SZ", "平安银行股份有限公司"),
        ("601318.SH", "中国平安", "金融", "保险", "SH", "中国平安保险(集团)股份有限公司"),
        ("600036.SH", "招商银行", "金融", "银行", "SH", "招商银行股份有限公司"),
        ("600999.SH", "招商证券", "金融", "证券", "SH", "招商证券股份有限公司"),
        ("001979.SZ", "招商蛇口", "地产", "房地产", "SZ", "招商局蛇口工业区股份有限公司"),
        ("600030.SH", "中信证券", "金融", "证券", "SH", "中信证券股份有限公司"),
        ("601066.SH", "中信建投", "金融", "证券", "SH", "中信建投证券股份有限公司"),
        ("601998.SH", "中信银行", "金融", "银行", "SH", "中信银行股份有限公司"),
        ("688981.SH", "中芯国际", "科技", "半导体", "SH", "中芯国际集成电路制造有限公司"),
        ("688012.SH", "中微公司", "科技", "半导体", "SH", "中微半导体设备(上海)股份有限公司"),
        ("002371.SZ", "北方华创", "科技", "半导体", "SZ", "北方华创科技集团股份有限公司"),
        ("600900.SH", "长江电力", "公用事业", "电力", "SH", "中国长江电力股份有限公司"),
        ("000783.SZ", "长江证券", "金融", "证券", "SZ", "长江证券股份有限公司"),
        ("300750.SZ", "宁德时代", "制造", "电池", "SZ", "宁德时代新能源科技股份有限公司"),
        ("002594.SZ", "比亚迪", "制造", "汽车", "SZ", "比亚迪股份有限公司"),
        ("002140.SZ", "东华科技", "制造", "工程", "SZ", "东华工程科技股份有限公司"),
        ("002221.SZ", "东华能源", "能源", "石油石化", "SZ", "东华能源股份有限公司"),
        ("002065.SZ", "东华软件", "科技", "计算机", "SZ", "东华软件股份有限公司"),
    ]
    suffix_industry: dict[str, tuple[str, str]] = {
        "银行": ("金融", "银行"),
        "证券": ("金融", "证券"),
        "保险": ("金融", "保险"),
        "科技": ("科技", "电子"),
        "电子": ("科技", "电子"),
        "软件": ("科技", "计算机"),
        "通信": ("科技", "通信"),
        "半导体": ("科技", "半导体"),
        "医药": ("医药", "化学制药"),
        "生物": ("医药", "生物制品"),
        "医疗": ("医药", "医疗器械"),
        "能源": ("能源", "石油石化"),
        "煤炭": ("能源", "煤炭"),
        "化工": ("材料", "基础化工"),
        "材料": ("材料", "新材料"),
        "钢铁": ("材料", "钢铁"),
        "有色": ("材料", "有色金属"),
        "机械": ("制造", "机械设备"),
        "制造": ("制造", "专用设备"),
        "电气": ("制造", "电力设备"),
        "汽车": ("制造", "汽车"),
        "电池": ("制造", "电池"),
        "地产": ("地产", "房地产"),
        "环境": ("公用事业", "环保"),
        "电力": ("公用事业", "电力"),
        "传媒": ("传媒", "传媒"),
        "物流": ("交运", "物流"),
        "食品": ("消费", "食品饮料"),
        "农牧": ("消费", "农林牧渔"),
        "控股": ("综合", "综合"),
    }
    prefix_list = [
        "华夏", "东方", "南方", "北辰", "中科", "国信", "海通", "广发", "兴业", "光大",
        "银河", "天风", "浙商", "财通", "华安", "东北", "西南", "西北", "华东", "中原",
        "天山", "昆仑", "大华", "新希望", "三一", "京东方", "潍柴", "隆基", "通威", "紫金",
    ]
    suffix_list = [
        "银行", "证券", "保险", "科技", "电子", "软件", "通信", "半导体", "医药", "生物",
        "医疗", "能源", "煤炭", "化工", "材料", "钢铁", "有色", "机械", "制造", "电气",
        "汽车", "电池", "地产", "环境", "电力", "传媒", "物流", "食品", "农牧", "控股",
    ]
    rows: list[dict[str, Any]] = []
    used_codes = {code for code, *_ in explicit_stocks}
    used_names = {name for _, name, *_ in explicit_stocks}

    for code, name, l1, l2, exchange, issuer in explicit_stocks:
        rows.append(
            {
                "sec_code": code,
                "sec_name": name,
                "asset_class": "股票",
                "industry_l1": l1,
                "industry_l2": l2,
                "exchange": exchange,
                "credit_rating": "UNRATED",
                "issuer": issuer,
            }
        )

    # 补足 120 只股票（当前 19 只）
    stock_target = 120
    sh_prefixes = ["600", "601", "603", "605", "688"]
    sz_prefixes = ["000", "002", "300"]
    counter = 0
    for prefix in prefix_list:
        for suffix in suffix_list:
            if len(rows) >= stock_target:
                break
            name = f"{prefix}{suffix}"
            if name in used_names:
                continue
            # 构造确定性证券代码
            candidate = ""
            for attempt in range(1000):
                if counter % 2 == 0:
                    pfx = sh_prefixes[(counter // 2) % len(sh_prefixes)]
                    code = f"{pfx}{int((counter * 17 + attempt) % 1000):03d}.SH"
                else:
                    pfx = sz_prefixes[(counter // 2) % len(sz_prefixes)]
                    code = f"{pfx}{int((counter * 13 + attempt) % 1000):03d}.SZ"
                if code not in used_codes:
                    candidate = code
                    break
            counter += 1
            if not candidate:
                continue
            used_codes.add(candidate)
            used_names.add(name)
            l1, l2 = suffix_industry[suffix]
            exchange = candidate[-2:]
            rows.append(
                {
                    "sec_code": candidate,
                    "sec_name": name,
                    "asset_class": "股票",
                    "industry_l1": l1,
                    "industry_l2": l2,
                    "exchange": exchange,
                    "credit_rating": "UNRATED",
                    "issuer": f"{name}股份有限公司",
                }
            )
        if len(rows) >= stock_target:
            break
    assert len(rows) == 120, f"expected 120 stocks, got {len(rows)}"

    # 60 只债券
    rating_pool = ["AAA", "AAA", "AAA", "AA+", "AA+", "AA", "AA", "AA-", "A+", "A", "BBB+"]
    bond_issuers = [
        ("财政部", "利率债", "国债"),
        ("国家开发银行", "利率债", "政策性金融债"),
        ("中国工商银行", "信用债", "金融债"),
        ("中国建设银行", "信用债", "金融债"),
        ("招商银行", "信用债", "二级资本债"),
        ("兴业银行", "信用债", "二级资本债"),
        ("中信证券", "信用债", "公司债"),
        ("华泰证券", "信用债", "公司债"),
        ("中国石油", "信用债", "公司债"),
        ("国家电网", "信用债", "公司债"),
    ]
    for i in range(60):
        code = f"24{i + 1:04d}.IB"
        issuer, l2, bond_type = bond_issuers[i % len(bond_issuers)]
        rating = rating_pool[i % len(rating_pool)]
        if l2 == "利率债":
            rating = "AAA"
        name = f"{issuer}{24}年{bond_type}{i + 1:02d}期"
        rows.append(
            {
                "sec_code": code,
                "sec_name": name,
                "asset_class": "债券",
                "industry_l1": "固定收益",
                "industry_l2": l2,
                "exchange": "IB",
                "credit_rating": rating,
                "issuer": issuer,
            }
        )

    # 15 只基金
    fund_names = [
        "华夏沪深300ETF", "南方中证500ETF", "华泰柏瑞红利ETF", "易方达消费精选",
        "广发科技先锋混合", "招商产业债券A", "中金优选成长", "国泰医药健康",
        "天风量化增强", "东方价值发现", "兴业新能源主题", "光大高端制造",
        "银河稳健回报", "中原稳健配置", "浙商短债优选",
    ]
    for i, fund_name in enumerate(fund_names):
        exchange = "SH" if i % 2 == 0 else "SZ"
        code = f"51{i + 1:04d}.{exchange}"
        rows.append(
            {
                "sec_code": code,
                "sec_name": fund_name,
                "asset_class": "基金",
                "industry_l1": "基金",
                "industry_l2": "指数基金" if "ETF" in fund_name else "混合基金",
                "exchange": exchange,
                "credit_rating": "AA+" if i % 3 else "AAA",
                "issuer": fund_name[:2] + "基金管理有限公司",
            }
        )

    # 5 只同业存单
    cd_banks = ["工商银行", "建设银行", "招商银行", "兴业银行", "平安银行"]
    for i, bank in enumerate(cd_banks):
        rows.append(
            {
                "sec_code": f"24{900 + i:04d}.IB",
                "sec_name": f"{bank}24年第{i + 1}期同业存单",
                "asset_class": "同业存单",
                "industry_l1": "固定收益",
                "industry_l2": "同业存单",
                "exchange": "IB",
                "credit_rating": "AAA",
                "issuer": f"{bank}股份有限公司",
            }
        )

    assert len(rows) == 200, f"expected 200 securities, got {len(rows)}"
    return rows


def build_dim_security_info(
    rng: np.random.Generator,
    trading_days: list[str],
) -> pd.DataFrame:
    rows = _security_master()
    listing_pool = [d for d in trading_days if "2010-01-04" <= d <= "2024-12-31"]
    par_map = {"股票": 1.0, "基金": 1.0, "债券": 100.0, "同业存单": 100.0}
    for row in rows:
        row["listing_date"] = listing_pool[int(rng.integers(0, len(listing_pool)))]
        row["par_value"] = par_map[row["asset_class"]]
        row["currency"] = "CNY"
        row["coupon_rate"] = (
            round(float(rng.uniform(1.8, 4.8)), 2)
            if row["asset_class"] in ("债券", "同业存单")
            else 0.0
        )
        row["status"] = "ACTIVE"
    cols = [
        "sec_code", "sec_name", "asset_class", "industry_l1", "industry_l2",
        "exchange", "credit_rating", "issuer", "listing_date", "par_value",
        "currency", "coupon_rate", "status",
    ]
    df = pd.DataFrame(rows, columns=cols).sort_values("sec_code", kind="mergesort").reset_index(drop=True)
    assert len(df) == 200
    return df


# ---------------------------------------------------------------------------
# 10. 交易员与经纪商维表 dim_trader_broker（40 行）
# ---------------------------------------------------------------------------
def build_dim_trader_broker(
    rng: np.random.Generator,
    fake: Faker,
    trading_days: list[str],
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    depts = list(DEPARTMENTS.keys())
    pairs = [(desk_id, dept_code) for desk_id in DESK_ORDER for dept_code in depts]  # 18 组
    assert len(pairs) == 18

    legacy_names = ["张伟", "李娜", "王强", "赵敏", "孙悦", "周杰"]
    used_names = set(legacy_names)
    other_names = _unique_names(fake, 34, used_names)
    names = legacy_names + other_names
    legacy_phones = [
        "13800138001", "13900139002", "13700137003",
        "13600136004", "13500135005", "13400134006",
    ]
    phones = legacy_phones + _unique_phones(rng, 34)
    assert len(set(phones)) == 40

    hire_pool = [d for d in trading_days if "2016-01-04" <= d <= "2024-12-31"]
    rows: list[dict[str, Any]] = []
    for i in range(40):
        trader_id = f"TRD{i + 1:03d}"
        desk_id, dept_code = pairs[i % len(pairs)]
        broker_code, broker_name, domain = BROKERS[i % len(BROKERS)]
        if i % 10 == 0:
            role = "交易主管"
        elif i % 3 == 0:
            role = "高级交易员"
        else:
            role = "交易员"
        email = f"{trader_id.lower()}@{domain}"
        rows.append(
            {
                "trader_id": trader_id,
                "trader_name": names[i],
                "trader_phone": phones[i],
                "trader_email": email,
                "desk_id": desk_id,
                "dept_code": dept_code,
                "broker_code": broker_code,
                "broker_name": broker_name,
                "role": role,
                "license_no": f"S{100000 + i * 37:06d}",
                "status": "ACTIVE",
                "hire_date": hire_pool[int(rng.integers(0, len(hire_pool)))],
            }
        )
    df = pd.DataFrame(rows)
    assert len(df) == 40
    return df, rows


# ---------------------------------------------------------------------------
# 11. 逐笔成交明细 dwd_trade_execution（40,000 行）
# ---------------------------------------------------------------------------
def _execution_dates(trading_days: list[str]) -> list[str]:
    dec_days = [d for d in trading_days if "2026-12-01" <= d <= LATEST_VAL_DATE]
    dates = sorted(set(dec_days) | {PREV_MONTH_DATE})
    assert len(dates) == 15, f"expected 15 execution dates, got {len(dates)}: {dates}"
    return dates


def build_dwd_trade_execution(
    rng: np.random.Generator,
    prod_df: pd.DataFrame,
    sec_df: pd.DataFrame,
    trader_df: pd.DataFrame,
    trader_records: list[dict[str, Any]],
) -> tuple[pd.DataFrame, list[str]]:
    trading_days = sorted(_CAL_TRADING_DAYS)
    exec_dates = _execution_dates(trading_days)
    next_trading_day = {
        trading_days[i]: trading_days[i + 1] for i in range(len(trading_days) - 1)
    }

    prod_codes = sorted(prod_df["prod_code"].tolist())
    sec_codes = sorted(sec_df["sec_code"].tolist())
    depts = list(DEPARTMENTS.keys())
    desk_dept_pairs = [(desk_id, dept_code) for desk_id in DESK_ORDER for dept_code in depts]
    traders_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for record in trader_records:
        traders_by_pair.setdefault((record["desk_id"], record["dept_code"]), []).append(record)
    for pair in desk_dept_pairs:
        assert pair in traders_by_pair and traders_by_pair[pair], f"missing trader pair {pair}"

    # 每个产品选取 100 个 (trade_date, desk_id, dept_code) 组合 → 120 × 100 = 12,000 dws 行
    combos_all = [(d, desk_id, dept_code) for d in exec_dates for desk_id, dept_code in desk_dept_pairs]
    assert len(combos_all) == 15 * 18 == 270

    no_prev_set = set(NO_PREV_MONTH_PRODUCTS)
    all_groups: list[tuple[str, str, str, str]] = []  # (prod_code, trade_date, desk_id, dept_code)
    group_row_counts: list[int] = []

    for p_idx, prod_code in enumerate(prod_codes):
        eligible = [
            c for c in combos_all
            if not (prod_code in no_prev_set and c[0] == PREV_MONTH_DATE)
        ]
        forced: list[tuple[str, str, str, str, str]] = []
        # 强制包含最新日 2026-12-18，以及（除空基期产品外）2026-11-18
        latest_candidates = [c for c in eligible if c[0] == LATEST_VAL_DATE]
        chosen_latest = latest_candidates[p_idx % len(latest_candidates)]
        forced.append(chosen_latest)
        if prod_code not in no_prev_set:
            prev_candidates = [c for c in eligible if c[0] == PREV_MONTH_DATE]
            chosen_prev = prev_candidates[p_idx % len(prev_candidates)]
            if chosen_prev != chosen_latest:
                forced.append(chosen_prev)
        forced_set = set(forced)
        remaining = [c for c in eligible if c not in forced_set]
        pick_n = 100 - len(forced)
        picked_idx = rng.choice(len(remaining), size=pick_n, replace=False)
        selected = forced + [remaining[int(i)] for i in picked_idx]
        selected = sorted(selected)
        assert len(selected) == 100
        for trade_date, desk_id, dept_code in selected:
            all_groups.append((prod_code, trade_date, desk_id, dept_code))
            if prod_code in CORE_PRODUCTS:
                group_row_counts.append(20)  # 前 10 核心产品 1,000 组 × 20 = 20,000 笔
            else:
                group_row_counts.append(1)

    assert len(all_groups) == 12_000
    assert sum(group_row_counts) == 31_000  # 20,000 core + 11,000 non-core base

    # 非核心产品额外补 9,000 笔（每组最多 +1 → 每组 1~2 笔），使非核心共 20,000 笔
    noncore_indices = [
        i for i, g in enumerate(all_groups) if g[0] not in CORE_PRODUCTS
    ]
    assert len(noncore_indices) == 11_000
    extra_pick = rng.choice(len(noncore_indices), size=9_000, replace=False)
    for pick in extra_pick:
        group_row_counts[noncore_indices[int(pick)]] += 1
    assert sum(group_row_counts) == 40_000

    rows: list[dict[str, Any]] = []
    for (prod_code, trade_date, desk_id, dept_code), n_rows in zip(all_groups, group_row_counts):
        traders = traders_by_pair[(desk_id, dept_code)]
        for _ in range(n_rows):
            trader = traders[int(rng.integers(0, len(traders)))]
            sec_code = sec_codes[int(rng.integers(0, len(sec_codes)))]
            side = str(rng.choice(["BUY", "SELL"], p=[0.50, 0.50]))
            quantity = int(rng.integers(1, 1000)) * 100
            price = round(float(rng.uniform(2.0, 300.0)), 2)
            trade_amount = round(quantity * price, 2)
            fee_amount = round(trade_amount * float(rng.uniform(0.0002, 0.0005)), 2)
            commission_amount = round(fee_amount * 0.80, 2)
            slippage_bps = round(float(np.clip(rng.normal(4.5, 5.5), -25.0, 40.0)), 2)
            rows.append(
                {
                    "exec_id": "",
                    "sec_code": sec_code,
                    "trader_id": trader["trader_id"],
                    "prod_code": prod_code,
                    "trade_date": trade_date,
                    "side": side,
                    "quantity": quantity,
                    "price": price,
                    "trade_amount": trade_amount,
                    "fee_amount": fee_amount,
                    "commission_amount": commission_amount,
                    "slippage_bps": slippage_bps,
                    "desk_id": desk_id,
                    "dept_code": dept_code,
                    "trader_name": trader["trader_name"],
                    "trader_phone": trader["trader_phone"],
                    "trade_channel": str(rng.choice(TRADE_CHANNELS)),
                    "settlement_date": next_trading_day[trade_date],
                }
            )
    assert len(rows) == 40_000

    rows.sort(
        key=lambda r: (r["trade_date"], r["prod_code"], r["desk_id"], r["dept_code"], r["sec_code"])
    )
    for seq, row in enumerate(rows, start=1):
        row["exec_id"] = f"EX{seq:06d}"
    df = pd.DataFrame(rows)
    expected_cols = [
        "exec_id", "sec_code", "trader_id", "prod_code", "trade_date", "side",
        "quantity", "price", "trade_amount", "fee_amount", "commission_amount",
        "slippage_bps", "desk_id", "dept_code", "trader_name", "trader_phone",
        "trade_channel", "settlement_date",
    ]
    df = df[expected_cols]
    assert len(df) == 40_000
    return df, exec_dates


# ---------------------------------------------------------------------------
# 12. 每日资金流汇总 dws_trade_flow_daily（12,000 行，严格由成交明细派生）
# ---------------------------------------------------------------------------
def build_dws_trade_flow_daily(exec_df: pd.DataFrame) -> pd.DataFrame:
    df = exec_df.copy()
    df["buy_amt"] = np.where(df["side"] == "BUY", df["trade_amount"], 0.0)
    df["sell_amt"] = np.where(df["side"] == "SELL", df["trade_amount"], 0.0)
    df["is_buy"] = (df["side"] == "BUY").astype(int)
    df["is_sell"] = (df["side"] == "SELL").astype(int)
    keys = ["prod_code", "trade_date", "desk_id", "dept_code"]
    agg = (
        df.groupby(keys, sort=True)
        .agg(
            trade_count=("exec_id", "count"),
            buy_count=("is_buy", "sum"),
            sell_count=("is_sell", "sum"),
            buy_amount=("buy_amt", "sum"),
            sell_amount=("sell_amt", "sum"),
            total_trade_amount=("trade_amount", "sum"),
            total_fee_amount=("fee_amount", "sum"),
            avg_slippage_bps=("slippage_bps", "mean"),
        )
        .reset_index()
    )
    for col in ("buy_amount", "sell_amount", "total_trade_amount", "total_fee_amount"):
        agg[col] = agg[col].round(2)
    agg["inflow_amount"] = agg["buy_amount"]
    agg["outflow_amount"] = agg["sell_amount"]
    agg["net_inflow"] = (agg["buy_amount"] - agg["sell_amount"]).round(2)
    agg["net_flow"] = agg["net_inflow"]
    agg["avg_slippage_bps"] = agg["avg_slippage_bps"].round(4)
    for col in ("trade_count", "buy_count", "sell_count"):
        agg[col] = agg[col].astype(int)
    cols = [
        "prod_code", "trade_date", "desk_id", "dept_code",
        "buy_amount", "sell_amount", "inflow_amount", "outflow_amount",
        "net_inflow", "net_flow", "trade_count", "buy_count", "sell_count",
        "total_trade_amount", "total_fee_amount", "avg_slippage_bps",
    ]
    agg = agg[cols]
    assert len(agg) == 12_000, f"expected 12000 dws rows, got {len(agg)}"
    return agg


# ---------------------------------------------------------------------------
# 写出文件并构建 manifest
# ---------------------------------------------------------------------------
def _write_table(
    df: pd.DataFrame,
    table_name: str,
    output_dir: Path,
    engine: str,
) -> dict[str, Any]:
    parquet_path = output_dir / f"{table_name}.parquet"
    csv_path = output_dir / f"{table_name}.csv"
    df.to_parquet(parquet_path, index=False)
    df.to_csv(csv_path, index=False, encoding="utf-8", lineterminator="\n")
    return {
        "engine": engine,
        "row_count": int(len(df)),
        "columns": list(df.columns),
        "files": {
            "parquet": {
                "path": parquet_path.name,
                "bytes": parquet_path.stat().st_size,
                "sha256": _sha256(parquet_path),
            },
            "csv": {
                "path": csv_path.name,
                "bytes": csv_path.stat().st_size,
                "sha256": _sha256(csv_path),
            },
        },
    }


def _build_highlights(
    org_df: pd.DataFrame,
    prod_df: pd.DataFrame,
    val_df: pd.DataFrame,
    perf_df: pd.DataFrame,
    flow_df: pd.DataFrame,
    rule_df: pd.DataFrame,
    usage_df: pd.DataFrame,
    sec_df: pd.DataFrame,
    trader_df: pd.DataFrame,
    exec_df: pd.DataFrame,
    dws_df: pd.DataFrame,
    val_dates: list[str],
    perf_dates: list[str],
    exec_dates: list[str],
) -> dict[str, Any]:
    # 1. 相似名称实体消歧
    prod_name_to_code = dict(zip(prod_df["prod_name"], prod_df["prod_code"]))
    product_groups = {
        group: [
            {"prod_code": prod_name_to_code[name], "prod_name": name}
            for name in names
        ]
        for group, names in SIMILAR_PRODUCT_GROUPS.items()
    }
    sec_prefix_groups: dict[str, list[dict[str, str]]] = {}
    for row in sec_df.loc[sec_df["asset_class"] == "股票"].to_dict("records"):
        key = row["sec_name"][:2]
        if len(key) == 2:
            sec_prefix_groups.setdefault(key, []).append(
                {"sec_code": row["sec_code"], "sec_name": row["sec_name"]}
            )
    sec_similar_groups = {
        k: v for k, v in sorted(sec_prefix_groups.items()) if len(v) >= 2
    }
    security_groups = dict(list(sec_similar_groups.items())[:8])

    # 2. 估值/业绩 1 日水位错位
    watermark = {
        "valuation_latest_date": str(val_df["trade_date"].max()),
        "perf_latest_date": str(perf_df["trade_date"].max()),
        "valuation_trade_date_count": len(val_dates),
        "perf_trade_date_count": len(perf_dates),
        "valuation_latest_row_count": int(
            (val_df["trade_date"] == LATEST_VAL_DATE).sum()
        ),
        "perf_has_valuation_latest_date": bool(
            (perf_df["trade_date"] == LATEST_VAL_DATE).any()
        ),
        "description": "估值表最新交易日 2026-12-18，业绩表故意滞后 1 个交易日至 2026-12-17",
    }

    # 3. 估值/流水 N:M 多对多
    flow_counts = (
        flow_df.groupby(["prod_code", "trade_date"]).size().reset_index(name="flow_row_count")
    )
    multi_counts = flow_counts[flow_counts["flow_row_count"] > 1]
    example_combo = multi_counts.sort_values(
        ["prod_code", "trade_date"], kind="mergesort"
    ).iloc[0]
    ex_prod = str(example_combo["prod_code"])
    ex_date = str(example_combo["trade_date"])
    example_val = val_df.loc[
        (val_df["prod_code"] == ex_prod) & (val_df["trade_date"] == ex_date)
    ]
    example_flows = flow_df.loc[
        (flow_df["prod_code"] == ex_prod) & (flow_df["trade_date"] == ex_date)
    ]
    nm = {
        "valuation_product_date_combos": int(
            val_df.groupby(["prod_code", "trade_date"]).ngroups
        ),
        "flow_rows": int(len(flow_df)),
        "flow_product_date_combos": int(len(flow_counts)),
        "multi_flow_combos": int(len(multi_counts)),
        "combos_with_3_rows": int((flow_counts["flow_row_count"] == 3).sum()),
        "combos_with_2_rows": int((flow_counts["flow_row_count"] == 2).sum()),
        "example": {
            "prod_code": ex_prod,
            "trade_date": ex_date,
            "valuation_row": example_val.iloc[0][["prod_code", "trade_date", "aum", "nav"]].to_dict(),
            "flow_rows": example_flows[
                ["flow_id", "flow_type", "amount", "channel"]
            ].to_dict("records"),
            "join_row_count_if_not_preaggregated": int(len(example_flows)),
        },
    }

    # 4. limit_cap = 0 除零边界
    zero_rules = rule_df.loc[rule_df["limit_cap"] == 0].sort_values("limit_id")
    zero_samples = []
    for rule in zero_rules.to_dict("records"):
        usage_rows = usage_df.loc[usage_df["limit_id"] == rule["limit_id"]]
        zero_samples.append(
            {
                "limit_id": rule["limit_id"],
                "limit_name": rule["limit_name"],
                "portfolio_id": rule["portfolio_id"],
                "desk_id": rule["desk_id"],
                "limit_cap": float(rule["limit_cap"]),
                "usage_row_count": int(len(usage_rows)),
                "sample_used_exposure": float(usage_rows.iloc[-1]["used_exposure"]),
            }
        )
    zero_cap = {
        "count": int(len(zero_rules)),
        "rules": zero_samples,
        "description": "limit_cap = 0 且占用敞口为正，用于除零/NULLIF 边界测试",
    }

    # 5. CK 上月基期空成交
    prev_exec = exec_df.loc[exec_df["trade_date"] == PREV_MONTH_DATE]
    prev_dws = dws_df.loc[dws_df["trade_date"] == PREV_MONTH_DATE]
    products_with_prev = sorted(prev_exec["prod_code"].unique().tolist())
    empty_prev = [p for p in sorted(prod_df["prod_code"].tolist()) if p not in products_with_prev]
    ck_prev_empty = {
        "base_date": PREV_MONTH_DATE,
        "products_without_execution_count": len(empty_prev),
        "products_without_execution": empty_prev,
        "products_with_execution_count": len(products_with_prev),
        "execution_rows_on_base_date": int(len(prev_exec)),
        "dws_rows_on_base_date": int(len(prev_dws)),
        "sample_present_products": products_with_prev[:5],
        "description": "部分产品在 2026-11-18 无成交明细与资金流汇总，供 join_use_nulls=1 验证",
    }

    # 6. PII / 多级 RLS
    pii_counts = []
    for table_name, frame, cols in (
        ("dwd_prod_info", prod_df, ["contact_name", "contact_phone"]),
        ("dwd_limit_rule", rule_df, ["owner_name", "owner_phone"]),
        ("dim_trader_broker", trader_df, ["trader_name", "trader_phone", "trader_email"]),
        ("dwd_trade_execution", exec_df, ["trader_name", "trader_phone"]),
    ):
        for col in cols:
            pii_counts.append(
                {
                    "table": table_name,
                    "column": col,
                    "non_null_rows": int(frame[col].notna().sum()),
                    "total_rows": int(len(frame)),
                    "masked_example": "***",
                    "raw_example_for_test_only": str(frame[col].iloc[0]),
                }
            )
    mgr_a_products = sorted(prod_df.loc[prod_df["manager_id"] == "MGR_A", "prod_code"].tolist())
    mgr_b_products = sorted(prod_df.loc[prod_df["manager_id"] == "MGR_B", "prod_code"].tolist())
    demo_accounts = [
        {
            "user": "mgr_a",
            "manager_id": "MGR_A",
            "dept_code": "DEPT_CREDIT",
            "desk_id": "DESK_A",
            "accessible_product_codes": mgr_a_products,
            "valuation_rows": int(val_df["prod_code"].isin(mgr_a_products).sum()),
        },
        {
            "user": "mgr_b",
            "manager_id": "MGR_B",
            "dept_code": "DEPT_MARKET",
            "desk_id": "DESK_B",
            "accessible_product_codes": mgr_b_products,
            "valuation_rows": int(val_df["prod_code"].isin(mgr_b_products).sum()),
        },
    ]
    pii_rls = {
        "pii_columns": pii_counts,
        "rls_org_summary": {
            "department_count": int(org_df["dept_code"].nunique()),
            "departments": sorted(org_df["dept_code"].unique().tolist()),
            "desk_count": int(org_df["desk_id"].nunique()),
            "desks": sorted(org_df["desk_id"].unique().tolist()),
            "manager_count": int(org_df["manager_id"].nunique()),
        },
        "demo_accounts": demo_accounts,
    }

    # 其他校验汇总
    zero_cap_ids = set(zero_rules["limit_id"].tolist())
    cap_df = usage_df.loc[~usage_df["limit_id"].isin(zero_cap_ids)].merge(
        rule_df[["limit_id", "limit_cap"]], on="limit_id", how="left"
    )
    latest_usage = cap_df.loc[cap_df["trade_date"] == LATEST_VAL_DATE].copy()
    latest_usage["ratio"] = latest_usage["used_exposure"] / latest_usage["limit_cap"]
    limit_states = {
        "latest_date": LATEST_VAL_DATE,
        "normal_count": int((latest_usage["ratio"] < 0.80).sum()),
        "warning_count": int(((latest_usage["ratio"] >= 0.80) & (latest_usage["ratio"] < 1.0)).sum()),
        "breach_count": int((latest_usage["ratio"] >= 1.0).sum()),
    }

    top_counts = exec_df["prod_code"].value_counts()
    core_share = float(top_counts.head(10).sum() / len(exec_df))

    return {
        "1_similar_name_disambiguation": {
            "product_groups": product_groups,
            "security_similar_groups_count": int(len(sec_similar_groups)),
            "security_groups_sample": security_groups,
        },
        "2_valuation_perf_one_day_watermark": watermark,
        "3_valuation_flow_n_to_m": nm,
        "4_limit_cap_zero_division_boundary": zero_cap,
        "5_ck_prev_month_empty_trade": ck_prev_empty,
        "6_pii_and_multi_level_rls": pii_rls,
        "extra_summary": {
            "limit_usage_latest_states": limit_states,
            "execution_top10_product_share": round(core_share, 4),
            "execution_dates": exec_dates,
            "valuation_dates_include": [LAST_YEAR_DATE, PREV_MONTH_DATE, LATEST_VAL_DATE],
            "perf_dates_include": [LAST_YEAR_DATE, PREV_MONTH_DATE, PREV_VAL_DATE],
            "flow_detail_rows_by_flow_type": {
                str(k): int(v) for k, v in flow_df["flow_type"].value_counts().sort_index().items()
            },
        },
    }


_CAL_TRADING_DAYS: list[str] = []


def generate_all(output_dir: Path = OUTPUT_DIR) -> dict[str, Any]:
    global _CAL_TRADING_DAYS
    output_dir.mkdir(parents=True, exist_ok=True)

    rng = np.random.default_rng(SEED)
    Faker.seed(SEED)
    fake = Faker("zh_CN")

    # 1) 交易日历
    cal_df = build_dim_trade_calendar(rng)
    _CAL_TRADING_DAYS = _trading_list(cal_df)

    for required in (LATEST_VAL_DATE, PREV_VAL_DATE, PREV_MONTH_DATE, LAST_YEAR_DATE):
        assert required in _CAL_TRADING_DAYS, f"{required} must be a trading day"
    assert "2026-12-19" not in _CAL_TRADING_DAYS

    # 2) PG 维表
    org_df, org_records = build_dwd_org_hierarchy(rng, fake, _CAL_TRADING_DAYS)
    prod_df, _ = build_dwd_prod_info(rng, fake, org_df, _CAL_TRADING_DAYS)

    # 3) PG 事实表与派生表
    val_df, val_dates = build_dws_prod_val_daily(rng, prod_df)
    perf_df, perf_dates = build_dws_prod_perf_daily(rng, prod_df, val_dates)
    flow_df = build_dwd_prod_flow_detail(rng, prod_df, val_df, val_dates)
    rule_df, _ = build_dwd_limit_rule(rng, fake, prod_df, val_df)
    usage_df, _ = build_dws_limit_usage_daily(rng, rule_df)

    # 4) CK 维表 → 事实表 → 派生表
    sec_df = build_dim_security_info(rng, _CAL_TRADING_DAYS)
    trader_df, trader_records = build_dim_trader_broker(rng, fake, _CAL_TRADING_DAYS)
    exec_df, exec_dates = build_dwd_trade_execution(
        rng, prod_df, sec_df, trader_df, trader_records
    )
    dws_ck_df = build_dws_trade_flow_daily(exec_df)

    tables: list[tuple[str, pd.DataFrame, str]] = [
        ("dim_trade_calendar", cal_df, "postgres"),
        ("dwd_org_hierarchy", org_df, "postgres"),
        ("dwd_prod_info", prod_df, "postgres"),
        ("dws_prod_val_daily", val_df, "postgres"),
        ("dws_prod_perf_daily", perf_df, "postgres"),
        ("dwd_prod_flow_detail", flow_df, "postgres"),
        ("dwd_limit_rule", rule_df, "postgres"),
        ("dws_limit_usage_daily", usage_df, "postgres"),
        ("dim_security_info", sec_df, "clickhouse"),
        ("dim_trader_broker", trader_df, "clickhouse"),
        ("dwd_trade_execution", exec_df, "clickhouse"),
        ("dws_trade_flow_daily", dws_ck_df, "clickhouse"),
    ]

    manifest_tables: dict[str, Any] = {}
    for name, frame, engine in tables:
        manifest_tables[name] = _write_table(frame, name, output_dir, engine)

    total_rows = sum(t["row_count"] for t in manifest_tables.values())
    business_rows = total_rows - manifest_tables["dim_trade_calendar"]["row_count"]

    highlights = _build_highlights(
        org_df, prod_df, val_df, perf_df, flow_df, rule_df, usage_df,
        sec_df, trader_df, exec_df, dws_ck_df, val_dates, perf_dates, exec_dates,
    )

    manifest = {
        "dataset": "phase4_offline",
        "version": "1.0.0",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seed": SEED,
        "generator": "scripts/phase4_datagen/generate_offline_data.py",
        "output_dir": str(output_dir.relative_to(REPO_ROOT)).replace("\\", "/"),
        "total_rows": total_rows,
        "business_rows_excluding_calendar": business_rows,
        "table_count": len(manifest_tables),
        "tables": manifest_tables,
        "highlights": highlights,
    }
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main() -> None:
    manifest = generate_all(OUTPUT_DIR)
    print(f"[generate_offline_data] seed={manifest['seed']} output={OUTPUT_DIR}")
    for name, meta in manifest["tables"].items():
        print(f"  - {name:<24} rows={meta['row_count']:>7} engine={meta['engine']}")
    print(
        f"[generate_offline_data] tables={manifest['table_count']} "
        f"total_rows={manifest['total_rows']} "
        f"business_rows={manifest['business_rows_excluding_calendar']}"
    )
    print(f"[generate_offline_data] manifest written: {OUTPUT_DIR / 'manifest.json'}")


if __name__ == "__main__":
    main()
