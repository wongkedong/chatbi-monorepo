"""Phase 10C Task 3：召回白盒理由、全链路去旧术语与架构隔离全栈黑盒验收。

针对 http://localhost:8080 覆盖 3 大场景：
1. 泛化主题问句的 SSE `result` 与审计日志均包含完整 `recall_trace`（分组、规则、确定性理由、噪声过滤）；
2. 完整 SSE 流（stage / result / summary）与 CaliberCard 文本零“字段池 / 公共池”残留；
3. cokeai 零数据库/零 Redis 直连，前端构建产物静态加载正常且已包含 Phase 10C 收纳与建模指南能力。
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

BASE_URL = os.getenv("CHATBI_BASE_URL", "http://localhost:8080").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
COKEAI_APP_ROOT = REPO_ROOT / "ChatbiPlatform" / "cokeai" / "app"

QUESTION = "查一下存续产品的风险情况"
BANNED_TERMS = ("字段池", "公共池", "锁定字段池", "召回字段池")
ALLOWED_CHANNELS = {
    "BM25_EXACT",
    "VECTOR_RERANK",
    "GROUP_EXPANSION",
    "VALUE_GROUNDING",
    "GRAPH_COMPLETION",
    "BUSINESS_RULE",
}

STATUS_POOL_ID = "pool_prod_status"
MASTER_OBJECT_ID = "obj_prod_master"
ORIGINAL_MASTER_SQL = "SELECT * FROM dwd_prod_info"
MASTER_SQL_WITH_STATUS = (
    "SELECT prod_code, prod_name, prod_type, risk_level, manager_id, "
    "manager_name, setup_date, '存续'::text AS status FROM dwd_prod_info"
)
NOISE_POOL_ID = "pool_p10c_e2e_join_only_code"

_AUTH_TOKENS: dict[str, str] = {}
_STATE: dict[str, Any] = {
    "status_pool_created": False,
    "status_mapping_created": False,
    "master_template_modified": False,
}


def _headers(client: httpx.Client, user_id: str = "admin") -> dict[str, str]:
    if user_id not in _AUTH_TOKENS:
        response = client.post("/api/v1/auth/sso/mock-login", json={"user_id": user_id})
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
    response = client.post("/api/v1/meta/sync-ai", headers=_headers(client, "admin"))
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
    """确保「存续产品」规则引用字段与 JOIN_ONLY 噪声列在种子库中可执行。"""
    admin = _headers(client, "admin")
    _delete_quiet(client, f"/api/v1/meta/pools/{NOISE_POOL_ID}")

    original_sql = _psql_meta(
        f"SELECT sql_template FROM meta_data_object WHERE obj_id = '{MASTER_OBJECT_ID}'"
    )
    _STATE["original_master_sql"] = original_sql or ORIGINAL_MASTER_SQL
    _STATE["master_template_modified"] = False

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
                "pool_desc": "Phase 10C E2E 产品存续状态语义字段",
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

    # 构造真实 JOIN_ONLY 噪声列，校验 filtered_noise 记录
    noise_resp = client.post(
        "/api/v1/meta/pools",
        headers=admin,
        json={
            "pool_id": NOISE_POOL_ID,
            "pool_name": "产品代码",
            "pool_desc": "Phase 10C E2E 从表外键 JOIN_ONLY 噪声列",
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


def parse_sse(text: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if not event_name:
            continue
        raw_data = "\n".join(data_lines)
        payload: Any
        if raw_data == "[DONE]":
            payload = "[DONE]"
        else:
            payload = json.loads(raw_data) if raw_data else None
        events.append((event_name, payload))
    return events


def _stream_ask(client: httpx.Client, question: str = QUESTION) -> tuple[str, list[tuple[str, Any]]]:
    response = client.post(
        "/api/v1/query/ask/stream",
        headers=_headers(client, "admin"),
        json={"question": question},
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return response.text, parse_sse(response.text)


def _assert_recall_trace_contract(trace: dict[str, Any]) -> None:
    assert isinstance(trace, dict), trace
    for key in (
        "entities",
        "field_groups",
        "fields",
        "value_groundings",
        "business_rules",
        "filtered_noise",
    ):
        assert key in trace, f"recall_trace 缺少字段：{key}"
    assert isinstance(trace["fields"], list) and trace["fields"], trace["fields"]
    for field in trace["fields"]:
        assert field.get("pool_id")
        assert field.get("field_name")
        assert field.get("source_channel") in ALLOWED_CHANNELS, field
        reason = str(field.get("reason") or "").strip()
        assert reason, field
        assert re.search(r"[\u4e00-\u9fff]", reason), reason
        assert isinstance(field.get("score"), (int, float)), field
    noise = trace["filtered_noise"]
    assert isinstance(noise.get("count"), int), noise
    assert noise["count"] >= 0
    assert isinstance(noise.get("samples"), list), noise
    assert len(noise["samples"]) <= 10


# ---------------------------------------------------------------------------
# 场景 1：召回白盒与理由完整性（SSE result + 审计日志）
# ---------------------------------------------------------------------------


def test_01_recall_trace_complete_in_sse_result_and_audit(
    client: httpx.Client,
) -> None:
    _, events = _stream_ask(client)
    event_names = [name for name, _ in events]
    assert "stage" in event_names and "result" in event_names and "done" in event_names
    assert "error" not in event_names

    stages = [payload for name, payload in events if name == "stage" and isinstance(payload, dict)]
    semantic_done = next(
        payload
        for payload in stages
        if payload.get("step_key") == "SEMANTIC_PARSE"
        and payload.get("status") == "done"
    )
    stage_trace = semantic_done["recall_trace"]
    _assert_recall_trace_contract(stage_trace)

    result_payload = next(
        payload for name, payload in events if name == "result" and isinstance(payload, dict)
    )
    execution_trace = result_payload.get("execution_trace") or {}
    recall_trace = execution_trace.get("recall_trace")
    assert recall_trace, execution_trace
    _assert_recall_trace_contract(recall_trace)
    assert result_payload.get("recall_trace") == recall_trace

    group_ids = {
        str(item.get("group_id") or "")
        for item in recall_trace.get("field_groups") or []
        if isinstance(item, dict)
    }
    assert "grp_prod_risk" in group_ids, recall_trace.get("field_groups")
    risk_group = next(
        item
        for item in recall_trace["field_groups"]
        if item.get("group_id") == "grp_prod_risk"
    )
    assert risk_group.get("group_name") == "风险指标"
    assert risk_group.get("reason")

    rule_ids = {
        str(item.get("rule_id") or "")
        for item in recall_trace.get("business_rules") or []
        if isinstance(item, dict)
    }
    assert "rule_active_prod" in rule_ids, recall_trace.get("business_rules")
    active_rule = next(
        item
        for item in recall_trace["business_rules"]
        if item.get("rule_id") == "rule_active_prod"
    )
    assert active_rule.get("rule_name") == "存续产品"
    assert active_rule.get("reason")

    field_ids = {str(item.get("pool_id") or "") for item in recall_trace["fields"]}
    assert {"pool_max_drawdown", "pool_return_1m"} & field_ids
    assert NOISE_POOL_ID not in field_ids

    noise = recall_trace["filtered_noise"]
    assert noise["count"] >= 1
    assert any("JOIN_ONLY" in str(sample) for sample in noise["samples"])

    # 审计日志持久化完整 recall_trace
    logs_resp = client.get("/api/v1/audit/logs", headers=_headers(client, "admin"))
    assert logs_resp.status_code == 200, logs_resp.text
    logs = logs_resp.json()
    target = next(
        (log for log in logs if log.get("trace_id") == result_payload.get("trace_id")),
        None,
    )
    assert target is not None, result_payload.get("trace_id")
    audit_trace = (target.get("execution_trace") or {}).get("recall_trace")
    assert audit_trace, target.get("execution_trace")
    _assert_recall_trace_contract(audit_trace)
    assert target.get("recall_trace") == audit_trace
    assert audit_trace["fields"] == recall_trace["fields"]


# ---------------------------------------------------------------------------
# 场景 2：全链路零“字段池 / 公共池”旧术语
# ---------------------------------------------------------------------------


def test_02_sse_stream_and_caliber_card_free_of_legacy_terms(
    client: httpx.Client,
) -> None:
    raw_stream, events = _stream_ask(client)
    result_payload = next(
        payload for name, payload in events if name == "result" and isinstance(payload, dict)
    )
    caliber_card = result_payload.get("caliber_card") or {}
    caliber_text = json.dumps(caliber_card, ensure_ascii=False)
    assert caliber_text and caliber_card

    # 全部 stage / result / summary 事件序列化文本均不得包含旧术语
    collected: list[str] = [raw_stream]
    for name, payload in events:
        if name in {"stage", "result"} or name.startswith("summary"):
            collected.append(json.dumps(payload, ensure_ascii=False, default=str))
    combined = "\n".join(collected)
    for term in BANNED_TERMS:
        assert term not in combined, f"SSE 流中仍包含旧术语：{term}"
        assert term not in caliber_text, f"CaliberCard 中仍包含旧术语：{term}"

    # 校准说明书包含白盒规则与召回阶段摘要时仍保持语义字段术语
    assert "语义字段" in raw_stream or "召回" in raw_stream


# ---------------------------------------------------------------------------
# 场景 3：cokeai 隔离红线 + 前端静态产物加载
# ---------------------------------------------------------------------------


def test_03_cokeai_zero_direct_storage_and_frontend_assets(
    client: httpx.Client,
) -> None:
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
                    offenders.append(f"{path.relative_to(REPO_ROOT)}: {module}")
    assert offenders == [], offenders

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

    # 前端首页与构建产物 JS/CSS 正常加载，且已包含 Phase 10C 收纳与建模指南文案
    index_resp = httpx.get(f"{BASE_URL}/", timeout=10.0, trust_env=False)
    assert index_resp.status_code == 200, index_resp.text[:300]
    html = index_resp.text
    assert "<html" in html.lower() and "<script" in html.lower()
    asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
    assert asset_paths, f"index.html 未引用构建产物：{html[:500]}"
    bundle_texts: list[str] = []
    for asset in asset_paths:
        asset_resp = httpx.get(f"{BASE_URL}{asset}", timeout=20.0, trust_env=False)
        assert asset_resp.status_code == 200, f"静态资源 {asset} 加载失败"
        assert len(asset_resp.content) > 1000, f"静态资源 {asset} 内容异常为空"
        if asset.endswith(".js"):
            bundle_texts.append(asset_resp.text)
    joined_bundle = "\n".join(bundle_texts)
    assert "建模指南" in joined_bundle
    assert "召回详情" in joined_bundle
    for term in BANNED_TERMS:
        assert term not in joined_bundle
