"""Phase 10B Task 4：干净四件套、业务规则注入与智能 0-JOIN 全栈黑盒 E2E。

针对 http://localhost:8080 覆盖 5 大场景：
1. 泛化主题问句触发字段分组召回，并隔离全部 JOIN_ONLY 外键噪声列；
2. 命名筛选与默认口径规则生效，SQL 与《取数说明书》透出 triggered_rules；
3. 管理员查询命中 SMART_0_JOIN，单表直查无冗余主表 JOIN；
4. 增加主表属性 / 切换 mgr_a RLS 隔离强制回退 ANCHOR_JOIN，0 越权 0 漏过滤；
5. DSL 与 S2SQL 双引擎行为一致，且 cokeai 保持零 DB/Redis 直连。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
COKEAI_APP_ROOT = REPO_ROOT / "ChatbiPlatform" / "cokeai" / "app"

NOISE_POOL_ID = "pool_p10b_e2e_join_only_code"
STATUS_POOL_ID = "pool_prod_status"
MASTER_OBJECT_ID = "obj_prod_master"
ORIGINAL_MASTER_SQL = "SELECT * FROM dwd_prod_info"
MASTER_SQL_WITH_STATUS = (
    "SELECT prod_code, prod_name, prod_type, risk_level, manager_id, "
    "manager_name, setup_date, '存续'::text AS status FROM dwd_prod_info"
)

RISK_QUESTION = "查一下产品的风险情况"
RULE_QUESTION = "查一下存续产品的持仓份额"
SMART_QUESTION = "按产品代码看最新持仓份额前 5"
NAME_QUESTION = "按产品代码和产品名称看最新持仓份额前 5"
ENGINES = ("DSL", "S2SQL")

_AUTH_TOKENS: dict[str, str] = {}
_STATE: dict[str, Any] = {
    "status_pool_created": False,
    "status_mapping_created": False,
    "master_template_modified": False,
}


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post(
            "/api/v1/auth/sso/mock-login", json={"user_id": user_id}
        )
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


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


def _psql_meta(sql: str) -> str:
    proc = _run_cmd(
        [
            "docker",
            "exec",
            "chatbi-postgres",
            "psql",
            "-U",
            "postgres",
            "-d",
            "chatbi_meta",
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


def _docker_exec(
    container: str, script: str, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _sync_ai(client: httpx.Client) -> None:
    response = client.post(
        "/api/v1/meta/sync-ai", headers=_headers(client, "admin")
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload.get("success") is True, payload


def _clear_result_cache() -> None:
    script = "redis-cli --scan --pattern 'chatbi:cache:result:*' | xargs -r redis-cli del"
    try:
        _run_cmd(
            ["docker", "exec", "chatbi-redis", "sh", "-c", script], timeout=20
        )
    except Exception:  # noqa: BLE001
        pass


def _delete_quiet(client: httpx.Client, path: str) -> None:
    try:
        client.delete(path, headers=_headers(client, "admin"))
    except Exception:  # noqa: BLE001
        pass


def _setup_fixtures(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    # 清理上次异常中断残留的测试噪声列
    _delete_quiet(client, f"/api/v1/meta/pools/{NOISE_POOL_ID}")

    original_sql = _psql_meta(
        f"SELECT sql_template FROM meta_data_object WHERE obj_id = '{MASTER_OBJECT_ID}'"
    )
    _STATE["original_master_sql"] = original_sql or ORIGINAL_MASTER_SQL

    # 1) 为默认规则 rule_active_prod 的 pool_prod_status 提供可执行的 status 物理列与字段池
    if original_sql != MASTER_SQL_WITH_STATUS:
        escaped = MASTER_SQL_WITH_STATUS.replace("'", "''")
        _psql_meta(
            f"UPDATE meta_data_object SET sql_template = '{escaped}' "
            f"WHERE obj_id = '{MASTER_OBJECT_ID}'"
        )
        _STATE["master_template_modified"] = True

    existing_pool = _psql_meta(
        f"SELECT COUNT(*) FROM meta_field_pool WHERE pool_id = '{STATUS_POOL_ID}'"
    )
    if existing_pool == "0":
        response = client.post(
            "/api/v1/meta/pools",
            headers=admin,
            json={
                "pool_id": STATUS_POOL_ID,
                "pool_name": "产品状态",
                "pool_desc": "Phase 10B E2E 产品存续状态字段",
                "data_type": "STRING",
                "lock_level": "HARD",
                "is_time_axis": False,
                "synonyms": ["状态", "运作状态", "存续状态"],
                "status": "ACTIVE",
                "domain_id": "dom_product",
                "pool_kind": "BASE",
                "additivity": "ADDITIVE",
                "entity_id": "ent_product",
                "group_id": "grp_prod_basic",
                "ai_visible": True,
                "is_join_only": False,
                "column_comment": "产品状态",
            },
        )
        assert response.status_code == 200, response.text
        _STATE["status_pool_created"] = True

    existing_mapping = _psql_meta(
        "SELECT COUNT(*) FROM meta_pool_mapping "
        f"WHERE pool_id = '{STATUS_POOL_ID}' AND obj_id = '{MASTER_OBJECT_ID}' "
        "AND field_name = 'status'"
    )
    if existing_mapping == "0":
        response = client.post(
            "/api/v1/meta/mappings",
            headers=admin,
            json={
                "pool_id": STATUS_POOL_ID,
                "obj_id": MASTER_OBJECT_ID,
                "field_name": "status",
                "is_primary": True,
            },
        )
        assert response.status_code == 200, response.text
        _STATE["status_mapping_created"] = True

    # 2) 构造一个真实的 is_join_only / ai_visible=false 外键噪声列
    noise_resp = client.post(
        "/api/v1/meta/pools",
        headers=admin,
        json={
            "pool_id": NOISE_POOL_ID,
            "pool_name": "产品代码",
            "pool_desc": "Phase 10B E2E 从表外键 JOIN_ONLY 噪声列",
            "data_type": "STRING",
            "lock_level": "SOFT",
            "is_time_axis": False,
            "synonyms": ["外部关联代码", "噪声代码"],
            "status": "ACTIVE",
            "domain_id": "dom_product",
            "pool_kind": "BASE",
            "additivity": "ADDITIVE",
            "entity_id": "ent_product",
            "group_id": None,
            "ai_visible": False,
            "is_join_only": True,
            "column_comment": "JOIN_ONLY 噪声外键列",
        },
    )
    assert noise_resp.status_code == 200, noise_resp.text
    noise_mapping = client.post(
        "/api/v1/meta/mappings",
        headers=admin,
        json={
            "pool_id": NOISE_POOL_ID,
            "obj_id": "obj_prod_valuation",
            "field_name": "prod_code",
            "is_primary": True,
        },
    )
    assert noise_mapping.status_code == 200, noise_mapping.text
    _sync_ai(client)


def _cleanup_fixtures(client: httpx.Client) -> None:
    admin = _headers(client, "admin")
    _delete_quiet(client, f"/api/v1/meta/pools/{NOISE_POOL_ID}")

    if _STATE.get("status_pool_created"):
        _delete_quiet(client, f"/api/v1/meta/pools/{STATUS_POOL_ID}")
    elif _STATE.get("status_mapping_created"):
        try:
            mappings = client.get("/api/v1/meta/mappings", headers=admin).json()
            for mapping in mappings or []:
                if (
                    mapping.get("pool_id") == STATUS_POOL_ID
                    and mapping.get("obj_id") == MASTER_OBJECT_ID
                    and mapping.get("field_name") == "status"
                ):
                    _delete_quiet(
                        client, f"/api/v1/meta/mappings/{mapping['mapping_id']}"
                    )
        except Exception:  # noqa: BLE001
            pass

    if _STATE.get("master_template_modified"):
        original = str(_STATE.get("original_master_sql") or ORIGINAL_MASTER_SQL)
        escaped = original.replace("'", "''")
        try:
            _psql_meta(
                f"UPDATE meta_data_object SET sql_template = '{escaped}' "
                f"WHERE obj_id = '{MASTER_OBJECT_ID}'"
            )
        except Exception:  # noqa: BLE001
            pass
        _STATE["master_template_modified"] = False

    try:
        _sync_ai(client)
    except Exception:  # noqa: BLE001
        pass
    _clear_result_cache()


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    timeout = httpx.Timeout(180.0, connect=10.0)
    with httpx.Client(
        base_url=BASE_URL, timeout=timeout, trust_env=False
    ) as http_client:
        _clear_result_cache()
        _setup_fixtures(http_client)
        try:
            yield http_client
        finally:
            _cleanup_fixtures(http_client)


def _ask(
    client: httpx.Client,
    user_id: str,
    question: str,
    engine_mode: str = "DSL",
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/ask",
        headers=_headers(client, user_id),
        json={"question": question, "force_engine_mode": engine_mode},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _parse(
    client: httpx.Client,
    user_id: str,
    question: str,
    engine_mode: str = "DSL",
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/query/parse",
        headers=_headers(client, user_id),
        json={"question": question, "force_engine_mode": engine_mode},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload.get("status") == "READY", payload
    return payload


def _card_rule_ids(card: dict[str, Any]) -> set[str]:
    return {
        str(item.get("rule_id") or "")
        for item in card.get("triggered_rules") or []
        if isinstance(item, dict)
    }


def _has_master_join_business_key(sql: str) -> bool:
    upper = sql.upper()
    return "JOIN" in upper and "CTE_OBJ_PROD_MASTER" in upper


# ---------------------------------------------------------------------------
# 场景 1：泛化主题问句触发字段分组召回 + 噪声列严格隔离
# ---------------------------------------------------------------------------


def test_01_topic_group_recall_and_noise_isolation(client: httpx.Client) -> None:
    response = client.post(
        "/api/v1/rag/debug-recall",
        headers=_headers(client, "admin"),
        json={"question": RISK_QUESTION, "top_k": 15},
    )
    assert response.status_code == 200, response.text
    diagnostics = response.json()
    matched_groups = {
        str(item.get("group_id") or "")
        for item in diagnostics.get("matched_field_groups") or []
        if isinstance(item, dict)
    }
    assert "grp_prod_risk" in matched_groups, diagnostics.get("matched_field_groups")
    risk_group = next(
        item
        for item in diagnostics["matched_field_groups"]
        if item.get("group_id") == "grp_prod_risk"
    )
    assert {"pool_max_drawdown", "pool_return_1m"} <= set(
        risk_group.get("pool_ids") or []
    )
    final_ids = [
        str(item.get("pool_id") or "")
        for item in diagnostics.get("final_results") or []
        if isinstance(item, dict)
    ]
    assert "pool_max_drawdown" in final_ids
    assert "pool_return_1m" in final_ids
    assert int(diagnostics.get("filtered_noise_count") or 0) >= 1
    assert NOISE_POOL_ID not in final_ids
    assert NOISE_POOL_ID not in {
        str(item.get("pool_id") or "")
        for item in diagnostics.get("recommended_pools") or []
        if isinstance(item, dict)
    }
    assert all(
        item.get("is_join_only") is not True
        for item in diagnostics.get("final_results") or []
        if isinstance(item, dict)
    )

    ask_data = _ask(client, "admin", RISK_QUESTION, "DSL")
    assert ask_data["status"] == "SUCCESS", ask_data
    assert ask_data["row_count"] >= 1
    assert NOISE_POOL_ID not in (ask_data.get("recalled_pool_ids") or [])
    assert NOISE_POOL_ID not in str(ask_data.get("compiled_sql") or "")


# ---------------------------------------------------------------------------
# 场景 2：命名筛选与默认口径规则生效
# ---------------------------------------------------------------------------


def test_02_named_filter_and_default_scope_rules_effective(client: httpx.Client) -> None:
    data = _ask(client, "admin", RULE_QUESTION, "DSL")
    assert data["status"] == "SUCCESS", data
    card = data.get("caliber_card") or {}
    rule_ids = _card_rule_ids(card)
    assert "rule_active_prod" in rule_ids
    assert "rule_latest_trade_date" in rule_ids
    triggered = {item["rule_id"]: item for item in card.get("triggered_rules") or []}
    active_rule = triggered["rule_active_prod"]
    assert active_rule.get("rule_name") == "存续产品"
    assert active_rule.get("rule_type") == "NAMED_FILTER"
    assert active_rule.get("rule_prompt_text")
    latest_rule = triggered["rule_latest_trade_date"]
    assert latest_rule.get("rule_type") == "DEFAULT_SCOPE"
    assert "最新交易日" in str(latest_rule.get("rule_name") or "")

    sql = str(data.get("compiled_sql") or "")
    assert '"status"' in sql and "'存续'" in sql
    assert '"trade_date"' in sql and "'2026-12-18'" in sql
    assert data["row_count"] >= 1


# ---------------------------------------------------------------------------
# 场景 3：智能 0-JOIN 单表直查
# ---------------------------------------------------------------------------


def test_03_smart_0join_single_snapshot_without_master_join(
    client: httpx.Client,
) -> None:
    for engine in ENGINES:
        parsed = _parse(client, "admin", SMART_QUESTION, engine)
        card = parsed.get("caliber_card") or {}
        sql = str(parsed.get("physical_sql") or "")
        assert card.get("join_strategy") == "SMART_0_JOIN", (engine, card)
        assert card.get("join_strategy_reason"), (engine, card)
        assert card.get("source_object_ids") == ["obj_prod_valuation"], (engine, card)
        assert "JOIN" not in sql.upper(), (engine, sql)
        assert "cte_obj_prod_master" not in sql, (engine, sql)
        assert "cte_obj_prod_valuation" in sql


# ---------------------------------------------------------------------------
# 场景 4：主表属性 / RLS 强制回退 Anchor JOIN
# ---------------------------------------------------------------------------


def test_04_anchor_join_fallback_for_master_attr_and_rls(client: httpx.Client) -> None:
    for engine in ENGINES:
        parsed = _parse(client, "admin", NAME_QUESTION, engine)
        card = parsed.get("caliber_card") or {}
        sql = str(parsed.get("physical_sql") or "")
        assert card.get("join_strategy") == "ANCHOR_JOIN", (engine, card)
        assert _has_master_join_business_key(sql), (engine, sql)
        assert card.get("is_downgraded") is False

        mgr_parsed = _parse(client, "mgr_a", SMART_QUESTION, engine)
        mgr_card = mgr_parsed.get("caliber_card") or {}
        mgr_sql = str(mgr_parsed.get("physical_sql") or "")
        assert mgr_card.get("join_strategy") == "ANCHOR_JOIN", (engine, mgr_card)
        assert _has_master_join_business_key(mgr_sql), (engine, mgr_sql)
        assert "manager_id IN ('MGR_A')" in mgr_sql
        assert "MGR_B" not in mgr_sql

    # 实际执行 mgr_a 查询，严格仅返回 MGR_A 可见产品，无越权
    for engine in ENGINES:
        result = _ask(client, "mgr_a", SMART_QUESTION, engine)
        assert result["status"] == "SUCCESS", result
        card = result.get("caliber_card") or {}
        sql = str(result.get("compiled_sql") or "")
        assert card.get("join_strategy") == "ANCHOR_JOIN"
        assert _has_master_join_business_key(sql)
        assert "manager_id IN ('MGR_A')" in sql
        assert "MGR_B" not in sql
        rows = result.get("rows") or []
        assert rows, (engine, result)
        serialized = json.dumps(rows, ensure_ascii=False)
        assert "Y005" not in serialized and "Y006" not in serialized
        if "产品代码" in (result.get("columns") or []):
            codes = {str(row.get("产品代码")) for row in rows}
            assert codes <= {"Y001", "Y002", "Y003", "Y004"}, codes


# ---------------------------------------------------------------------------
# 场景 5：双引擎一致性与安全隔离红线
# ---------------------------------------------------------------------------


def test_05_dual_engine_consistency_and_cokeai_zero_direct_storage(
    client: httpx.Client,
) -> None:
    for engine in ENGINES:
        parsed = _parse(client, "admin", RULE_QUESTION, engine)
        card = parsed.get("caliber_card") or {}
        rule_ids = _card_rule_ids(card)
        assert {"rule_active_prod", "rule_latest_trade_date"} <= rule_ids, (
            engine,
            rule_ids,
        )
        sql = str(parsed.get("physical_sql") or "")
        assert "'存续'" in sql and '"status"' in sql
        assert '"trade_date" = \'2026-12-18\'' in sql
        assert card.get("join_strategy") in {"SMART_0_JOIN", "ANCHOR_JOIN"}

        # 同一组问句的双引擎策略一致性复核
        smart_parsed = _parse(client, "admin", SMART_QUESTION, engine)
        assert (smart_parsed.get("caliber_card") or {}).get(
            "join_strategy"
        ) == "SMART_0_JOIN"
        name_parsed = _parse(client, "admin", NAME_QUESTION, engine)
        assert (name_parsed.get("caliber_card") or {}).get(
            "join_strategy"
        ) == "ANCHOR_JOIN"
        mgr_parsed = _parse(client, "mgr_a", SMART_QUESTION, engine)
        assert (mgr_parsed.get("caliber_card") or {}).get(
            "join_strategy"
        ) == "ANCHOR_JOIN"

    # cokeai 源码零 DB/Redis 直连驱动导入
    forbidden = {
        "psycopg",
        "psycopg2",
        "asyncpg",
        "sqlalchemy",
        "redis",
        "pymysql",
        "mysql",
        "clickhouse_driver",
        "clickhouse_connect",
        "pgvector",
    }
    offenders: list[str] = []
    for path in COKEAI_APP_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            for module in modules:
                root = module.split(".", 1)[0].lower()
                if root in forbidden:
                    offenders.append(
                        f"{path.relative_to(REPO_ROOT)}: {module}"
                    )
    assert offenders == [], offenders
