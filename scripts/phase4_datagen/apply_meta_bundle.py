"""Phase 4 Task 3：通过网关 /api/v1/meta/* API 零代码灌入全量元数据配置包。

流程（幂等）：
    admin JWT 登录 → 数据源 / RLS 规则 / 业务域 / 数据对象 / 字段池 / 映射 /
    关联边 / 实体索引配置 / Few-Shot → 重建血缘 → 触发三方言全量巡检 →
    触发 cokeai 全量索引（含 ES 实体索引）同步。

说明：所有元数据均通过外部 API 动态写入，不修改 cokecatalog / cokeai 核心业务代码。

运行方式（仓库根目录）：
    python scripts/phase4_datagen/apply_meta_bundle.py
可选环境变量：
    CHATBI_BASE_URL（默认 http://localhost:8080）
    CHATBI_ADMIN_USER（默认 admin）
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_PATH = REPO_ROOT / "configs" / "phase4" / "phase4_full_meta_bundle.json"
BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
ADMIN_USER = os.getenv("CHATBI_ADMIN_USER", "admin")


class ApplyError(RuntimeError):
    """配置包导入失败。"""


class MetaApiClient:
    def __init__(self, base_url: str) -> None:
        self.client = httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(180.0, connect=10.0),
            trust_env=False,
        )
        self.token: str | None = None
        self._headers: dict[str, str] = {}

    def close(self) -> None:
        self.client.close()

    def login_admin(self) -> None:
        resp = self.client.post(
            "/api/v1/auth/sso/mock-login", json={"user_id": ADMIN_USER}
        )
        if resp.status_code != 200:
            raise ApplyError(f"管理员登录失败：{resp.status_code} {resp.text}")
        self.token = resp.json()["access_token"]
        self._headers = {"Authorization": f"Bearer {self.token}"}

    def request(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        *,
        allow_404: bool = False,
    ) -> Any:
        resp = self.client.request(
            method, path, json=payload, headers=self._headers
        )
        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise ApplyError(
                f"{method} {path} 失败：{resp.status_code} {resp.text[:800]}"
            )
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return resp.text

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, payload: Any | None = None) -> Any:
        return self.request("POST", path, payload if payload is not None else {})

    def put(self, path: str, payload: Any) -> Any:
        return self.request("PUT", path, payload)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path, allow_404=True)


# ---------------------------------------------------------------------------
# 字段比较（幂等跳过）
# ---------------------------------------------------------------------------
def _same(existing: dict[str, Any], desired: dict[str, Any], fields: list[str]) -> bool:
    for field in fields:
        old = existing.get(field)
        new = desired.get(field)
        if isinstance(old, list) and isinstance(new, list):
            if sorted(map(str, old)) != sorted(map(str, new)):
                return False
        elif old != new:
            return False
    return True


def _upsert_datasources(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {item["ds_id"]: item for item in api.get("/api/v1/meta/datasources")}
    fields = [
        "ds_name", "dialect", "host", "port", "database_name", "username",
        "password", "extra_params_json", "is_default", "status",
    ]
    for ds in bundle.get("datasources", []):
        ds_id = ds["ds_id"]
        payload = {k: ds[k] for k in fields if k in ds}
        existing = existing_map.get(ds_id)
        if existing is None:
            created = api.post("/api/v1/meta/datasources", ds)
            print(f"  + datasource {ds_id} ({created['dialect']}@{created['host']}:{created['port']})")
            continue
        # password 在 GET 中恒掩码，更新时保留 bundle 明文重新加密
        existing_for_cmp = dict(existing)
        existing_for_cmp["password"] = payload.get("password")
        if not _same(existing_for_cmp, payload, fields):
            updated = api.put(f"/api/v1/meta/datasources/{ds_id}", payload)
            print(f"  ~ datasource {ds_id} ({updated['dialect']}@{updated['host']}:{updated['port']})")
        else:
            print(f"  = datasource {ds_id} (unchanged)")


def _upsert_rls_rules(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {item["policy_key"]: item for item in api.get("/api/v1/meta/rls-rules")}
    fields = [
        "policy_name", "rule_name", "filter_expr", "description", "value_type",
        "allow_bypass_roles", "user_attr_key", "status", "is_active",
    ]
    for rule in bundle.get("rls_rules", []):
        key = rule["policy_key"]
        payload = {k: rule[k] for k in fields if k in rule}
        existing = existing_map.get(key)
        if existing is None:
            api.post("/api/v1/meta/rls-rules", rule)
            print(f"  + rls_rule {key}")
        elif not _same(existing, payload, fields):
            api.put(f"/api/v1/meta/rls-rules/{key}", payload)
            print(f"  ~ rls_rule {key}")
        else:
            print(f"  = rls_rule {key}")


def _upsert_domains(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {item["domain_id"]: item for item in api.get("/api/v1/meta/domains")}
    fields = ["domain_name", "entity_name", "description", "prompt_hints", "status"]
    for domain in bundle.get("domains", []):
        domain_id = domain["domain_id"]
        payload = {k: domain.get(k) for k in fields}
        existing = existing_map.get(domain_id)
        if existing is None:
            api.post("/api/v1/meta/domains", domain)
            print(f"  + domain {domain_id}")
        elif not _same(existing, payload, fields):
            api.put(f"/api/v1/meta/domains/{domain_id}", payload)
            print(f"  ~ domain {domain_id}")
        else:
            print(f"  = domain {domain_id}")


def _expand_star_sql(api: MetaApiClient, payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 6A 起网关禁止 SELECT *，导入前先调用自动展开接口转为显式投影。"""
    sql_template = str(payload.get("sql_template") or "").strip()
    if not sql_template or "*" not in sql_template:
        return payload
    result = api.post(
        "/api/v1/meta/objects/inspect-and-expand-sql",
        {
            "datasource_id": payload.get("datasource_id") or "ds_default_pg",
            "sql_definition": sql_template,
        },
    )
    if isinstance(result, dict) and result.get("has_star") and result.get("expanded_sql"):
        expanded = dict(payload)
        expanded["sql_template"] = str(result["expanded_sql"]).strip()
        return expanded
    return payload


def _upsert_objects(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {item["obj_id"]: item for item in api.get("/api/v1/meta/objects")}
    fields = [
        "obj_name", "obj_desc", "table_name", "sql_template", "grain",
        "layer_weight", "latest_biz_date", "rls_policy_key", "status",
        "domain_id", "datasource_id",
    ]
    for obj in bundle.get("objects", []):
        obj_id = obj["obj_id"]
        resolved_obj = _expand_star_sql(api, obj)
        payload = {k: resolved_obj.get(k) for k in fields}
        existing = existing_map.get(obj_id)
        if existing is None:
            api.post("/api/v1/meta/objects", resolved_obj)
            print(f"  + object {obj_id} -> {resolved_obj['table_name']} ({resolved_obj['datasource_id']})")
        elif not _same(existing, payload, fields):
            api.put(f"/api/v1/meta/objects/{obj_id}", payload)
            print(f"  ~ object {obj_id} -> {resolved_obj['table_name']} ({resolved_obj['datasource_id']})")
        else:
            print(f"  = object {obj_id}")


def _upsert_pools(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {item["pool_id"]: item for item in api.get("/api/v1/meta/pools")}
    fields = [
        "pool_name", "pool_desc", "data_type", "unit", "lock_level",
        "is_time_axis", "synonyms", "enum_values", "status", "domain_id",
        "pool_kind", "formula_expr", "formula_deps", "additivity",
        "entity_index_key", "masking_rule", "unmask_roles",
    ]
    created = updated = unchanged = 0
    for pool in bundle.get("pools", []):
        pool_id = pool["pool_id"]
        payload = {k: pool.get(k) for k in fields}
        existing = existing_map.get(pool_id)
        if existing is None:
            api.post("/api/v1/meta/pools", pool)
            created += 1
        elif not _same(existing, payload, fields):
            # 注意：update_pool 服务层当前仅更新基础字段；masking 字段在创建时写入
            api.put(f"/api/v1/meta/pools/{pool_id}", payload)
            updated += 1
        else:
            unchanged += 1
    total = len(bundle.get("pools", []))
    print(f"  pools: parsed={total} created={created} updated={updated} unchanged={unchanged}")


def _reconcile_mappings(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing = api.get("/api/v1/meta/mappings")
    pool_ids = {p["pool_id"] for p in bundle.get("pools", [])}
    obj_ids = {o["obj_id"] for o in bundle.get("objects", [])}
    desired = [
        (
            m["pool_id"], m["obj_id"], m["field_name"], bool(m.get("is_primary", False)),
            m,
        )
        for m in bundle.get("mappings", [])
    ]
    desired_tuples = {(p, o, f, b) for p, o, f, b, _ in desired}

    kept: set[tuple[str, str, str, bool]] = set()
    deleted = 0
    for item in existing:
        pool_id = item.get("pool_id")
        obj_id = item.get("obj_id")
        if pool_id not in pool_ids and obj_id not in obj_ids:
            continue
        key = (
            str(pool_id),
            str(obj_id),
            str(item.get("field_name")),
            bool(item.get("is_primary", False)),
        )
        if key in desired_tuples and key not in kept:
            kept.add(key)
            continue
        api.delete(f"/api/v1/meta/mappings/{item['mapping_id']}")
        deleted += 1

    created = 0
    for pool_id, obj_id, field_name, is_primary, mapping in desired:
        key = (pool_id, obj_id, field_name, is_primary)
        if key in kept:
            continue
        api.post("/api/v1/meta/mappings", mapping)
        created += 1
    print(f"  mappings: desired={len(desired)} created={created} deleted={deleted} kept={len(kept)}")


def _normalize_join_keys(keys: Any) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for item in keys or []:
        if isinstance(item, dict):
            result.append((str(item.get("left_field")), str(item.get("right_field"))))
    return result


def _reconcile_edges(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing = api.get("/api/v1/meta/edges")
    obj_ids = {o["obj_id"] for o in bundle.get("objects", [])}
    desired = bundle.get("edges", [])
    desired_map = {
        (edge["left_obj_id"], edge["right_obj_id"]): edge for edge in desired
    }

    kept: set[tuple[str, str]] = set()
    deleted = 0
    for item in existing:
        pair = (item.get("left_obj_id"), item.get("right_obj_id"))
        if pair[0] not in obj_ids and pair[1] not in obj_ids:
            continue
        target = desired_map.get(pair)
        same = (
            target is not None
            and str(target.get("cardinality", "1:1")).upper()
            == str(item.get("cardinality", "1:1")).upper()
            and _normalize_join_keys(target.get("join_keys"))
            == _normalize_join_keys(item.get("join_keys"))
        )
        if same and pair not in kept:
            kept.add(pair)
            continue
        api.delete(f"/api/v1/meta/edges/{item['edge_id']}")
        deleted += 1

    created = 0
    for edge in desired:
        pair = (edge["left_obj_id"], edge["right_obj_id"])
        if pair in kept:
            continue
        api.post("/api/v1/meta/edges", edge)
        created += 1
    print(f"  edges: desired={len(desired)} created={created} deleted={deleted} kept={len(kept)}")


def _upsert_entities(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {
        item["entity_index_key"]: item for item in api.get("/api/v1/meta/entities")
    }
    fields = [
        "domain_id", "display_name", "source_object_id", "code_col", "name_col",
        "alias_cols", "target_code_pool_id", "status",
    ]
    for config in bundle.get("entity_configs", []):
        key = config["entity_index_key"]
        payload = {k: config.get(k) for k in fields}
        existing = existing_map.get(key)
        if existing is None:
            api.post("/api/v1/meta/entities", config)
            print(f"  + entity {key}")
        elif not _same(existing, payload, fields):
            api.put(f"/api/v1/meta/entities/{key}", payload)
            print(f"  ~ entity {key}")
        else:
            print(f"  = entity {key}")


def _upsert_few_shots(api: MetaApiClient, bundle: dict[str, Any]) -> None:
    existing_map = {
        item["shot_id"]: item for item in api.get("/api/v1/meta/few-shots")
    }
    fields = ["domain_id", "question", "dsl_json", "note", "status"]
    for shot in bundle.get("few_shots", []):
        shot_id = shot["shot_id"]
        payload = {k: shot.get(k) for k in fields}
        existing = existing_map.get(shot_id)
        if existing is None:
            api.post("/api/v1/meta/few-shots", shot)
            print(f"  + few_shot {shot_id}")
        elif not _same(existing, payload, fields):
            api.put(f"/api/v1/meta/few-shots/{shot_id}", payload)
            print(f"  ~ few_shot {shot_id}")
        else:
            print(f"  = few_shot {shot_id}")


def apply_bundle(api: MetaApiClient, bundle: dict[str, Any]) -> dict[str, Any]:
    print("[apply_meta_bundle] 1/9 数据源")
    _upsert_datasources(api, bundle)

    print("[apply_meta_bundle] 2/9 通用 RLS 规则")
    _upsert_rls_rules(api, bundle)

    print("[apply_meta_bundle] 3/9 业务域")
    _upsert_domains(api, bundle)

    print("[apply_meta_bundle] 4/9 数据对象")
    _upsert_objects(api, bundle)

    print("[apply_meta_bundle] 5/9 字段池（基础 + 衍生公式）")
    _upsert_pools(api, bundle)

    print("[apply_meta_bundle] 6/9 字段池-对象映射")
    _reconcile_mappings(api, bundle)

    print("[apply_meta_bundle] 7/9 关联拓扑边")
    _reconcile_edges(api, bundle)

    print("[apply_meta_bundle] 8/9 实体索引配置")
    _upsert_entities(api, bundle)

    print("[apply_meta_bundle] 9/9 Few-Shot 样例")
    _upsert_few_shots(api, bundle)

    # 数据源连通性校验
    print("[apply_meta_bundle] 校验数据源连通性")
    ds_results: dict[str, Any] = {}
    for ds in bundle.get("datasources", []):
        ds_id = ds["ds_id"]
        result = api.post(f"/api/v1/meta/datasources/{ds_id}/test")
        ds_results[ds_id] = result
        ok = bool(result.get("success"))
        print(
            f"  datasource {ds_id}: {'OK' if ok else 'FAIL'} "
            f"dialect={result.get('dialect')} latency_ms={result.get('latency_ms')}"
        )
        if not ok:
            raise ApplyError(f"数据源连通性测试失败：{ds_id} -> {result}")

    # 重建血缘图谱
    print("[apply_meta_bundle] 重建全量血缘图谱")
    lineage = api.post("/api/v1/governance/lineage/rebuild")
    print(
        f"  lineage: nodes={lineage.get('node_count')} edges={lineage.get('edge_count')} "
        f"objects={lineage.get('object_count')} duration_ms={lineage.get('duration_ms')}"
    )

    # 触发三方言全量巡检
    print("[apply_meta_bundle] 触发三方言全量自动巡检")
    inspection = api.post("/api/v1/governance/inspection/run", {})
    print(
        f"  inspection: run_id={inspection.get('run_id')} total={inspection.get('total_objects')} "
        f"healthy={inspection.get('healthy_count')} warning={inspection.get('warning_count')} "
        f"broken={inspection.get('broken_count')} duration_ms={inspection.get('duration_ms')}"
    )
    bad_items = [
        item
        for item in inspection.get("items", [])
        if item.get("curr_status") != "HEALTHY"
    ]
    for item in bad_items:
        print(
            f"  [非健康对象] {item.get('object_id')} status={item.get('curr_status')} "
            f"error_code={item.get('error_code')} detail={item.get('error_detail')}"
        )

    # 触发 cokeai 全量索引 + ES 实体索引同步
    print("[apply_meta_bundle] 触发 cokeai 全量索引同步（含 ES 实体索引）")
    sync = api.post("/api/v1/meta/sync-ai", {})
    print(f"  sync-ai: success={sync.get('success')} message={sync.get('message')}")

    return {
        "datasources_tested": len(ds_results),
        "lineage": lineage,
        "inspection": inspection,
        "sync_ai": sync,
        "bad_items": bad_items,
    }


def main() -> int:
    if not BUNDLE_PATH.is_file():
        print(f"[apply_meta_bundle] 配置包不存在：{BUNDLE_PATH}", file=sys.stderr)
        return 1
    bundle = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
    base_pool_count = sum(1 for p in bundle.get("pools", []) if p.get("pool_kind") == "BASE")
    formula_pool_count = sum(
        1 for p in bundle.get("pools", []) if p.get("pool_kind") == "FORMULA"
    )
    print(
        f"[apply_meta_bundle] bundle={BUNDLE_PATH.name} base_pools={base_pool_count} "
        f"formula_pools={formula_pool_count} domains={len(bundle.get('domains', []))} "
        f"objects={len(bundle.get('objects', []))} mappings={len(bundle.get('mappings', []))} "
        f"entities={len(bundle.get('entity_configs', []))} few_shots={len(bundle.get('few_shots', []))}"
    )
    if base_pool_count < 60:
        print(f"[apply_meta_bundle] 基础字段池不足 60：{base_pool_count}", file=sys.stderr)
        return 1
    if formula_pool_count < 8:
        print(f"[apply_meta_bundle] 衍生公式池不足 8：{formula_pool_count}", file=sys.stderr)
        return 1

    api = MetaApiClient(BASE_URL)
    try:
        api.login_admin()
        print(f"[apply_meta_bundle] 管理员 {ADMIN_USER} 登录成功，gateway={BASE_URL}")
        result = apply_bundle(api, bundle)
    except (ApplyError, httpx.HTTPError) as exc:
        print(f"[apply_meta_bundle] 导入失败：{exc}", file=sys.stderr)
        return 1
    finally:
        api.close()

    inspection = result["inspection"]
    if result["bad_items"] or inspection.get("broken_count", 0) or inspection.get("warning_count", 0):
        print("[apply_meta_bundle] 巡检存在非 HEALTHY 对象，导入未达验收标准", file=sys.stderr)
        return 1
    if not result["sync_ai"].get("success"):
        print("[apply_meta_bundle] cokeai 全量索引同步失败", file=sys.stderr)
        return 1

    print(
        f"[apply_meta_bundle] 导入完成：base={base_pool_count} formula={formula_pool_count} "
        f"对象全部 HEALTHY（{inspection.get('healthy_count')}/{inspection.get('total_objects')}），"
        f"血缘 nodes={result['lineage'].get('node_count')} edges={result['lineage'].get('edge_count')}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
