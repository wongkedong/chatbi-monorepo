"""Phase 4 Task 3 验收测试：万级测试集零代码元数据配置包与治理巡检验证。

前置条件：已执行 `python scripts/phase4_datagen/apply_meta_bundle.py`。
覆盖 DoD：
1. 4 业务域 / 12 数据对象（PG + CK）/ 60+ 字段池 / 8+ 衍生公式 / 132 映射 /
   12 关联边 / 3 高基数实体索引 / 多域 Few-Shot 全部通过网关 API 零代码导入；
2. 多级 RLS（rls_manager / rls_desk / rls_dept）与 7 处 PII 脱敏列配置完整；
3. 全量巡检 PG 与 CK 全部对象均为 HEALTHY（0 WARNING / 0 BROKEN）；
4. 血缘图谱包含全部物理表（含 12 表）与衍生公式节点；
5. ES 实体对齐：搜索“稳健”返回多候选 AMBIGUOUS；搜索具体标的简称“贵州茅台”返回 EXACT_MATCH，
   且 3 个实体索引文档数精确为 120 / 200 / 80；
6. 非默认 CK 数据源实体配置校验回归（真实引擎 Bug 定点修复）；
7. 衍生公式池 NULLIF 防除零与多域 Few-Shot 完整性。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_PATH = REPO_ROOT / "configs" / "phase4" / "phase4_full_meta_bundle.json"
MANIFEST_PATH = REPO_ROOT / "datasets" / "phase4_offline" / "manifest.json"
BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")

_AUTH_TOKENS: dict[str, str] = {}


def _bundle() -> dict[str, Any]:
    return json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))


def _manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _auth_headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post(
            "/api/v1/auth/sso/mock-login", json={"user_id": user_id}
        )
        assert response.status_code == 200, response.text
        _AUTH_TOKENS[user_id] = response.json()["access_token"]
    return {"Authorization": f"Bearer {_AUTH_TOKENS[user_id]}"}


@pytest.fixture(scope="module")
def client() -> Any:
    timeout = httpx.Timeout(120.0, connect=10.0)
    with httpx.Client(base_url=BASE_URL, timeout=timeout, trust_env=False) as http_client:
        yield http_client


def _get_admin(client: httpx.Client, path: str) -> Any:
    resp = client.get(path, headers=_auth_headers(client, "admin"))
    assert resp.status_code == 200, f"GET {path} 失败：{resp.status_code} {resp.text}"
    return resp.json()


def _docker_exec(container: str, script: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# 1. 配置包结构与 API 导入结果
# ---------------------------------------------------------------------------
def test_01_metadata_bundle_counts_and_import(client: httpx.Client) -> None:
    bundle = _bundle()
    base_pools = [p for p in bundle["pools"] if p["pool_kind"] == "BASE"]
    formula_pools = [p for p in bundle["pools"] if p["pool_kind"] == "FORMULA"]
    assert len(base_pools) >= 60, len(base_pools)
    assert len(formula_pools) >= 8, len(formula_pools)
    assert len(bundle["domains"]) == 4
    assert {d["domain_id"] for d in bundle["domains"]} == {
        "dom_product",
        "dom_limit",
        "dom_trade_flow",
        "dom_org_security",
    }
    assert len(bundle["objects"]) >= 10
    bundle_tables = {o["table_name"] for o in bundle["objects"]}
    manifest_tables = set(_manifest()["tables"].keys())
    assert manifest_tables <= bundle_tables, sorted(manifest_tables - bundle_tables)
    assert {o["datasource_id"] for o in bundle["objects"]} == {
        "ds_default_pg",
        "ds_ck_trade",
    }

    # 通过网关 API 验证导入结果
    domains = _get_admin(client, "/api/v1/meta/domains")
    domain_ids = {d["domain_id"] for d in domains}
    assert {"dom_product", "dom_limit", "dom_trade_flow", "dom_org_security"} <= domain_ids

    objects = _get_admin(client, "/api/v1/meta/objects")
    obj_map = {o["obj_id"]: o for o in objects}
    for obj in bundle["objects"]:
        assert obj["obj_id"] in obj_map, obj["obj_id"]
        actual = obj_map[obj["obj_id"]]
        assert actual["table_name"] == obj["table_name"]
        assert actual["datasource_id"] == obj["datasource_id"]

    pools = _get_admin(client, "/api/v1/meta/pools")
    pool_map = {p["pool_id"]: p for p in pools}
    for pool in bundle["pools"]:
        assert pool["pool_id"] in pool_map, pool["pool_id"]
    api_base = [p for p in pools if p["pool_kind"] == "BASE" and p["status"] == "ACTIVE"]
    api_formula = [p for p in pools if p["pool_kind"] == "FORMULA" and p["status"] == "ACTIVE"]
    assert len(api_base) >= 60, len(api_base)
    assert len(api_formula) >= 8, len(api_formula)

    mappings = _get_admin(client, "/api/v1/meta/mappings")
    mapping_tuples = {
        (m["pool_id"], m["obj_id"], m["field_name"], bool(m.get("is_primary")))
        for m in mappings
    }
    for desired in bundle["mappings"]:
        key = (
            desired["pool_id"],
            desired["obj_id"],
            desired["field_name"],
            bool(desired.get("is_primary", False)),
        )
        assert key in mapping_tuples, f"缺少映射：{key}"

    edges = _get_admin(client, "/api/v1/meta/edges")
    edge_map = {(e["left_obj_id"], e["right_obj_id"]): e for e in edges}
    for desired_edge in bundle["edges"]:
        pair = (desired_edge["left_obj_id"], desired_edge["right_obj_id"])
        assert pair in edge_map, f"缺少关联边：{pair}"
        assert edge_map[pair]["cardinality"] == desired_edge["cardinality"]
        actual_keys = {
            (k["left_field"], k["right_field"])
            for k in edge_map[pair].get("join_keys") or []
        }
        desired_keys = {
            (k["left_field"], k["right_field"])
            for k in desired_edge["join_keys"]
        }
        assert actual_keys == desired_keys, f"关联键不一致：{pair}"

    entities = _get_admin(client, "/api/v1/meta/entities")
    entity_map = {e["entity_index_key"]: e for e in entities}
    for config in bundle["entity_configs"]:
        assert config["entity_index_key"] in entity_map, config["entity_index_key"]

    shots = _get_admin(client, "/api/v1/meta/few-shots")
    shot_ids = {s["shot_id"] for s in shots}
    for shot in bundle["few_shots"]:
        assert shot["shot_id"] in shot_ids, shot["shot_id"]
    for domain_id in ("dom_product", "dom_limit", "dom_trade_flow", "dom_org_security"):
        domain_shots = [s for s in shots if s["domain_id"] == domain_id and s["status"] == "ACTIVE"]
        assert len(domain_shots) >= 3, f"{domain_id} Few-Shot 不足 3 条：{len(domain_shots)}"


# ---------------------------------------------------------------------------
# 2. 多级 RLS 与 PII 脱敏配置
# ---------------------------------------------------------------------------
def test_02_multi_level_rls_policies(client: httpx.Client) -> None:
    bundle = _bundle()
    rules = {r["policy_key"]: r for r in _get_admin(client, "/api/v1/meta/rls-rules")}
    for required in ("rls_manager", "rls_desk", "rls_dept"):
        assert required in rules, required
    assert rules["rls_manager"]["filter_expr"] == "manager_id IN (:allowed_values)"
    assert rules["rls_manager"]["user_attr_key"] == "allowed_manager_ids"
    assert {"ADMIN", "COMPLIANCE_OFFICER"} <= set(rules["rls_manager"]["allow_bypass_roles"])
    assert rules["rls_desk"]["filter_expr"] == "desk_id IN (:allowed_values)"
    assert rules["rls_desk"]["user_attr_key"] == "allowed_desk_ids"
    assert {"ADMIN", "COMPLIANCE_OFFICER"} <= set(rules["rls_desk"]["allow_bypass_roles"])
    assert rules["rls_dept"]["filter_expr"] == "dept_code IN (:allowed_values)"
    assert rules["rls_dept"]["user_attr_key"] == "allowed_dept_codes"
    assert "ADMIN" in rules["rls_dept"]["allow_bypass_roles"]

    objects = {o["obj_id"]: o for o in _get_admin(client, "/api/v1/meta/objects")}
    expected_policy = {
        "obj_prod_master": "rls_manager",
        "obj_prod_valuation": "rls_manager",
        "obj_prod_perf": "rls_manager",
        "obj_prod_flow_detail": "rls_manager",
        "obj_limit_rule": "rls_desk",
        "obj_limit_usage": "rls_desk",
        "obj_trader_broker": "rls_desk",
        "obj_trade_execution": "rls_desk",
        "obj_trade_flow_daily": "rls_desk",
        "obj_org_hierarchy": "rls_dept",
    }
    for obj_id, policy_key in expected_policy.items():
        assert objects[obj_id]["rls_policy_key"] == policy_key, obj_id
    assert objects["obj_security_info"]["rls_policy_key"] in (None, "")
    assert objects["obj_trade_calendar"]["rls_policy_key"] in (None, "")

    users = {u["user_id"]: u for u in client.get("/api/v1/auth/sso/users").json()}
    assert users["mgr_a"]["attributes"]["allowed_manager_ids"] == ["MGR_A"]
    assert users["mgr_b"]["attributes"]["allowed_manager_ids"] == ["MGR_B"]
    assert users["compliance_01"]["attributes"]["allowed_dept_codes"] == [
        "DEPT_CREDIT",
        "DEPT_MARKET",
    ]
    assert bundle["required_rls_policies"] == ["rls_manager", "rls_desk", "rls_dept"]


def test_03_pii_masking_columns(client: httpx.Client) -> None:
    pools = {p["pool_id"]: p for p in _get_admin(client, "/api/v1/meta/pools")}
    mappings = _get_admin(client, "/api/v1/meta/mappings")
    mappings_by_pool: dict[str, list[tuple[str, str]]] = {}
    for item in mappings:
        mappings_by_pool.setdefault(item["pool_id"], []).append(
            (item["obj_id"], item["field_name"])
        )

    expected_fields = {
        "contact_name": "NAME",
        "contact_phone": "PHONE",
        "owner_name": "NAME",
        "owner_phone": "PHONE",
        "trader_name": "NAME",
        "trader_phone": "PHONE",
        "trader_email": "EMAIL",
    }
    found: dict[str, tuple[str, str]] = {}
    for pool in pools.values():
        if pool.get("masking_rule", "NONE") == "NONE":
            continue
        for _obj_id, field_name in mappings_by_pool.get(pool["pool_id"], []):
            if field_name in expected_fields:
                found[field_name] = (pool["masking_rule"], pool["pool_id"])
                assert pool["masking_rule"] == expected_fields[field_name], (
                    field_name,
                    pool["masking_rule"],
                )
                assert {"ADMIN", "COMPLIANCE_OFFICER"} <= set(pool.get("unmask_roles") or [])
    assert set(expected_fields) <= set(found), sorted(set(expected_fields) - set(found))
    assert len(found) >= 6

    # 关键 PII 字段映射对象正确
    mapping_set = {(m["pool_id"], m["obj_id"], m["field_name"]) for m in mappings}
    market_pools = {field: found[field][1] for field in found}
    assert (market_pools["contact_name"], "obj_prod_master", "contact_name") in mapping_set
    assert (market_pools["contact_phone"], "obj_prod_master", "contact_phone") in mapping_set
    assert (market_pools["owner_name"], "obj_limit_rule", "owner_name") in mapping_set
    assert (market_pools["owner_phone"], "obj_limit_rule", "owner_phone") in mapping_set
    assert (market_pools["trader_name"], "obj_trade_execution", "trader_name") in mapping_set
    assert (market_pools["trader_name"], "obj_trader_broker", "trader_name") in mapping_set
    assert (market_pools["trader_phone"], "obj_trade_execution", "trader_phone") in mapping_set
    assert (market_pools["trader_phone"], "obj_trader_broker", "trader_phone") in mapping_set
    assert (market_pools["trader_email"], "obj_trader_broker", "trader_email") in mapping_set


# ---------------------------------------------------------------------------
# 3. 全量自动巡检与血缘图谱
# ---------------------------------------------------------------------------
def test_04_full_inspection_all_healthy(client: httpx.Client) -> None:
    bundle = _bundle()
    resp = client.post(
        "/api/v1/governance/inspection/run",
        json={},
        headers=_auth_headers(client, "admin"),
    )
    assert resp.status_code == 200, resp.text
    run = resp.json()
    assert run["broken_count"] == 0, run
    assert run["warning_count"] == 0, run
    assert run["healthy_count"] == run["total_objects"], run
    assert run["total_objects"] >= 10
    items = {item["object_id"]: item for item in run["items"]}
    for obj in bundle["objects"]:
        assert obj["obj_id"] in items, obj["obj_id"]
        item = items[obj["obj_id"]]
        assert item["curr_status"] == "HEALTHY", item
        assert item["error_code"] == "OK", item
        assert not item.get("missing_columns"), item.get("missing_columns")

    summary = _get_admin(client, "/api/v1/governance/inspection/summary")
    assert summary["broken_count"] == 0
    assert summary["warning_count"] == 0
    assert summary["healthy_count"] == summary["total_objects"]
    dialects = summary.get("dialects") or summary.get("by_dialect")
    assert dialects["postgres"]["broken_count"] == 0
    assert dialects["postgres"]["healthy_count"] == dialects["postgres"]["total_objects"]
    assert dialects["postgres"]["total_objects"] >= 6
    assert dialects["clickhouse"]["broken_count"] == 0
    assert dialects["clickhouse"]["healthy_count"] == dialects["clickhouse"]["total_objects"]
    assert dialects["clickhouse"]["total_objects"] == 4
    for obj in summary["objects"]:
        assert obj["health_status"] == "HEALTHY", obj


def test_05_lineage_graph_physical_tables_and_formulas(client: httpx.Client) -> None:
    bundle = _bundle()
    rebuild = client.post(
        "/api/v1/governance/lineage/rebuild",
        headers=_auth_headers(client, "admin"),
    )
    assert rebuild.status_code == 200, rebuild.text
    rebuilt = rebuild.json()
    assert rebuilt.get("success") is True
    assert rebuilt.get("edge_count", 0) > 0

    graph = _get_admin(client, "/api/v1/governance/lineage/graph")
    nodes = graph["nodes"]
    physical_ids = {n["node_id"] for n in nodes if n["node_type"] == "PHYSICAL_TABLE"}
    assert len(physical_ids) >= 10, len(physical_ids)
    for table_name, meta in _manifest()["tables"].items():
        # 物理表节点契约：<datasource_id>::<table_name>
        expected_pg = f"ds_default_pg::{table_name}"
        expected_ck = f"ds_ck_trade::{table_name}"
        assert expected_pg in physical_ids or expected_ck in physical_ids, (
            table_name,
            "未出现在血缘物理表节点中",
        )

    formula_nodes = {n["node_id"] for n in nodes if n["node_type"] == "FORMULA_POOL"}
    bundle_formula_ids = {
        p["pool_id"] for p in bundle["pools"] if p["pool_kind"] == "FORMULA"
    }
    assert len(formula_nodes) >= 8
    assert bundle_formula_ids <= formula_nodes, sorted(bundle_formula_ids - formula_nodes)
    field_nodes = {n["node_id"] for n in nodes if n["node_type"] == "FIELD_POOL"}
    assert len(field_nodes) >= 60
    assert graph["node_count"] == len(nodes)
    assert graph["edge_count"] == len(graph["edges"])


# ---------------------------------------------------------------------------
# 4. ES 实体索引与对齐接口
# ---------------------------------------------------------------------------
def test_06_es_entity_indices_and_grounding(client: httpx.Client) -> None:
    bundle = _bundle()
    configs = {c["entity_index_key"]: c for c in _get_admin(client, "/api/v1/meta/entities")}
    assert {"idx_product", "idx_security", "idx_limit_rule"} <= set(configs)
    assert configs["idx_product"]["source_object_id"] == "obj_prod_master"
    assert configs["idx_security"]["source_object_id"] == "obj_security_info"
    assert configs["idx_limit_rule"]["source_object_id"] == "obj_limit_rule"
    expected_configs = {c["entity_index_key"]: c for c in bundle["entity_configs"]}
    for key, config in expected_configs.items():
        assert configs[key]["domain_id"] == config["domain_id"]
        assert configs[key]["target_code_pool_id"] == config["target_code_pool_id"]

    script = r"""
import json, os, urllib.request

token = os.environ["INTERNAL_TOKEN"]

def ground(key, value, top_k=5):
    req = urllib.request.Request(
        "http://127.0.0.1:8001/internal/v1/entity/ground",
        data=json.dumps({"entity_index_key": key, "raw_value": value, "top_k": top_k}).encode(),
        headers={"Content-Type": "application/json", "X-Internal-Token": token},
        method="POST",
    )
    return json.loads(urllib.request.urlopen(req, timeout=10).read().decode())

def es_count(index):
    with urllib.request.urlopen(f"http://elasticsearch:9200/{index}/_count", timeout=10) as resp:
        return json.loads(resp.read().decode())["count"]

result = {
    "product_ambiguous": ground("idx_product", "稳健"),
    "security_exact": ground("idx_security", "贵州茅台"),
    "limit_exact": ground("idx_limit_rule", "LIM001"),
    "counts": {
        "product": es_count("chatbi_entity_idx_product"),
        "security": es_count("chatbi_entity_idx_security"),
        "limit": es_count("chatbi_entity_idx_limit_rule"),
    },
}
print(json.dumps(result, ensure_ascii=False))
"""
    proc = _docker_exec("cokeai", script, timeout=90)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])

    amb = payload["product_ambiguous"]
    assert amb["match_status"] == "AMBIGUOUS", amb
    assert amb["resolved_code"] is None
    assert len(amb["candidates"]) >= 2, amb
    candidate_names = [item["name"] for item in amb["candidates"]]
    assert any("稳健" in name for name in candidate_names), candidate_names

    exact = payload["security_exact"]
    assert exact["match_status"] == "EXACT_MATCH", exact
    assert exact["resolved_code"] == "600519.SH", exact
    assert exact["resolved_name"] == "贵州茅台", exact

    limit_exact = payload["limit_exact"]
    assert limit_exact["match_status"] == "EXACT_MATCH", limit_exact
    assert limit_exact["resolved_code"] == "LIM001", limit_exact

    assert payload["counts"] == {"product": 120, "security": 200, "limit": 80}, payload["counts"]


def test_07_entity_config_validation_uses_object_datasource(client: httpx.Client) -> None:
    """回归测试：非默认 CK 数据源来源对象在实体配置创建/更新校验中正确路由。"""
    configs = {c["entity_index_key"]: c for c in _get_admin(client, "/api/v1/meta/entities")}
    target = configs["idx_security"]
    payload = {
        "domain_id": target["domain_id"],
        "display_name": target["display_name"],
        "source_object_id": target["source_object_id"],
        "code_col": target["code_col"],
        "name_col": target["name_col"],
        "alias_cols": target["alias_cols"],
        "target_code_pool_id": target["target_code_pool_id"],
        "status": target["status"],
    }
    resp = client.put(
        "/api/v1/meta/entities/idx_security",
        json=payload,
        headers=_auth_headers(client, "admin"),
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["source_object_id"] == "obj_security_info"
    assert updated["code_col"] == "sec_code"
    assert updated["name_col"] == "sec_name"


# ---------------------------------------------------------------------------
# 5. 衍生公式防除零与 Few-Shot 完整性
# ---------------------------------------------------------------------------
def test_08_formula_pools_nullif_and_few_shots(client: httpx.Client) -> None:
    bundle = _bundle()
    formula_defs = [p for p in bundle["pools"] if p["pool_kind"] == "FORMULA"]
    assert len(formula_defs) >= 8
    expected_key_pools = {
        "pool_limit_usage_rate",
        "pool_avg_excess_return",
        "pool_net_inflow_ratio",
        "pool_avg_slippage_per_trade",
        "pool_fee_rate_bps",
        "pool_cash_position_percent",
        "pool_equity_position_weighted",
        "pool_net_subscribe_amount",
    }
    assert expected_key_pools <= {p["pool_id"] for p in formula_defs}

    api_pools = {p["pool_id"]: p for p in _get_admin(client, "/api/v1/meta/pools")}
    for formula in formula_defs:
        actual = api_pools[formula["pool_id"]]
        assert actual["pool_kind"] == "FORMULA"
        assert actual["status"] == "ACTIVE"
        assert actual["formula_expr"], formula["pool_id"]
        assert actual["formula_deps"], formula["pool_id"]
        placeholders = set(
            re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", actual["formula_expr"])
        )
        assert placeholders == set(actual["formula_deps"]), (
            formula["pool_id"],
            placeholders,
            actual["formula_deps"],
        )
        if "/" in actual["formula_expr"]:
            assert "NULLIF" in actual["formula_expr"], (
                f"衍生公式缺少 NULLIF 防除零保护：{formula['pool_id']}"
            )
        for dep in actual["formula_deps"]:
            assert dep in api_pools, f"{formula['pool_id']} 依赖缺失：{dep}"

    shots = _get_admin(client, "/api/v1/meta/few-shots")
    by_id = {s["shot_id"]: s for s in shots}
    for shot in bundle["few_shots"]:
        saved = by_id[shot["shot_id"]]
        assert saved["question"] == shot["question"]
        assert saved["dsl_json"].get("select"), shot["shot_id"]
    domain_counts: dict[str, int] = {}
    for shot in shots:
        if shot["status"] == "ACTIVE":
            domain_counts[shot["domain_id"]] = domain_counts.get(shot["domain_id"], 0) + 1
    for domain_id in ("dom_product", "dom_limit", "dom_trade_flow", "dom_org_security"):
        assert domain_counts.get(domain_id, 0) >= 3, (domain_id, domain_counts)
