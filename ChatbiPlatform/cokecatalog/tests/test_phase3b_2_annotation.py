"""Phase 3B-2 Task 1 验收测试：标注校验、黄金集沉淀与脱敏 JSONL 导出。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.db.database import get_meta_conn
from app.db.init_seed import apply_phase3b_2_migration, init_all
from app.main import app
from app.security.auth import build_auth_headers

VALID_PRODUCT_DSL: dict[str, Any] = {
    "status": "READY",
    "select": [
        {"pool_id": "pool_holding_share", "agg": "NONE"},
        {"pool_id": "pool_nav", "agg": "NONE"},
    ],
    "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
    "filters": {
        "logic": "AND",
        "conditions": [
            {
                "pool_id": "pool_prod_name",
                "agg": "NONE",
                "op": "EQ",
                "value": ["Y001"],
            }
        ],
    },
    "order_by": [],
    "limit": 1000,
}

INVALID_POOL_DSL: dict[str, Any] = {
    "status": "READY",
    "select": [{"pool_id": "pool_not_exist_xyz", "agg": "NONE"}],
    "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
    "filters": {"logic": "AND", "conditions": []},
    "order_by": [],
    "limit": 1000,
}

SEED_CASE_IDS = [
    f"3b200000-0000-4000-8000-{index:012d}" for index in range(1, 9)
]


def _admin_headers() -> dict[str, str]:
    return build_auth_headers("admin")


def _insert_audit(question: str, dsl: dict[str, Any] | None = None) -> int:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO query_audit_log "
            "(trace_id, user_id, question, dsl, status, user_feedback) "
            "VALUES (%s, 'mgr_a', %s, %s, 'SUCCESS', 'DISLIKE') RETURNING log_id",
            (
                f"trace_3b2_{question[:12]}",
                question,
                Jsonb(dsl) if dsl is not None else None,
            ),
        ).fetchone()
        conn.commit()
        return int(row["log_id"])
    finally:
        conn.close()


def _count(table: str, where: str, params: tuple[Any, ...]) -> int:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM {table} WHERE {where}", params
        ).fetchone()
        return int(row["cnt"])
    finally:
        conn.close()


def test_migration_seed_routes_and_golden_cases_idempotent() -> None:
    init_all()
    conn = get_meta_conn()
    try:
        # 幂等重复执行不报错且不产生重复种子
        apply_phase3b_2_migration(conn)
        apply_phase3b_2_migration(conn)

        route = conn.execute(
            "SELECT * FROM ai_model_route WHERE route_id = 'base-27b'"
        ).fetchone()
        assert route is not None
        assert route["prompt_mode"] == "FULL"
        assert int(route["traffic_weight"]) == 100
        assert bool(route["is_fallback"]) is True
        assert bool(route["is_enabled"]) is True

        lora = conn.execute(
            "SELECT * FROM ai_model_route WHERE route_id = 'lora-finance-v1'"
        ).fetchone()
        assert lora is not None
        assert lora["prompt_mode"] == "COMPACT_LORA"
        assert int(lora["traffic_weight"]) == 0
        assert bool(lora["is_enabled"]) is True

        rows = conn.execute(
            "SELECT case_id::text AS case_id, split, domain_id, status "
            "FROM ai_golden_dataset WHERE case_id::text = ANY(%s)",
            (SEED_CASE_IDS,),
        ).fetchall()
        assert len(rows) == 8
        assert sum(1 for row in rows if row["split"] == "TRAIN") == 4
        assert sum(1 for row in rows if row["split"] == "EVAL") == 4
        assert all(row["status"] == "VERIFIED" for row in rows)
        domains = {row["domain_id"] for row in rows}
        assert {"dom_product", "dom_limit", "dom_credit_risk", "dom_trade_flow"} <= domains

        # 审计表扩展列存在
        columns = {
            row["column_name"]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'query_audit_log'"
            ).fetchall()
        }
        assert {
            "model_version",
            "prompt_mode",
            "prompt_tokens",
            "completion_tokens",
            "annotation_status",
            "corrected_dsl_json",
            "annotated_by",
            "annotated_at",
        } <= columns
    finally:
        conn.close()


def test_non_admin_modelops_returns_403() -> None:
    client = TestClient(app)
    headers = build_auth_headers("mgr_a")
    audit_id = _insert_audit("查一下Y001最新持仓份额和单位净值")

    response = client.get("/api/v1/modelops/golden", headers=headers)
    assert response.status_code == 403

    response = client.post(
        f"/api/v1/modelops/audit/{audit_id}/validate-dsl",
        headers=headers,
        json={"dsl_json": VALID_PRODUCT_DSL, "sample_user": "admin"},
    )
    assert response.status_code == 403

    response = client.get(
        "/api/v1/modelops/golden/export-jsonl",
        headers=headers,
        params={"split": "TRAIN", "fmt": "openai", "prompt_mode": "FULL"},
    )
    assert response.status_code == 403

    # 未携带令牌时返回 401
    response = client.get("/api/v1/modelops/golden")
    assert response.status_code == 401


def test_validate_dsl_dryrun_valid_and_invalid_pool() -> None:
    client = TestClient(app)
    headers = _admin_headers()
    audit_id = _insert_audit("查一下Y001最新持仓份额和单位净值", VALID_PRODUCT_DSL)

    response = client.post(
        f"/api/v1/modelops/audit/{audit_id}/validate-dsl",
        headers=headers,
        json={"dsl_json": VALID_PRODUCT_DSL, "sample_user": "admin"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True, body
    assert body["error"] is None
    assert "SELECT" in (body["compiled_sql"] or "").upper()
    assert "cte_obj_prod_master" in body["compiled_sql"]
    assert "Y001" in body["compiled_sql"]
    assert body["dialect"] == "postgres"
    assert body["datasource_id"] == "ds_default_pg"

    response = client.post(
        f"/api/v1/modelops/audit/{audit_id}/validate-dsl",
        headers=headers,
        json={"dsl_json": INVALID_POOL_DSL, "sample_user": "admin"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["compiled_sql"] is None
    assert "pool_not_exist_xyz" in (body["error"] or "")
    assert "语义字段" in (body["error"] or "")


def test_annotate_promotes_to_golden_and_few_shot() -> None:
    client = TestClient(app)
    headers = _admin_headers()
    question = "查一下Y001最新交易日的持仓份额和单位净值"
    audit_id = _insert_audit(question)

    response = client.post(
        f"/api/v1/modelops/audit/{audit_id}/annotate",
        headers=headers,
        json={
            "annotation_status": "CORRECTED",
            "corrected_dsl_json": VALID_PRODUCT_DSL,
            "promote_to_golden": True,
            "promote_to_few_shot": True,
            "domain_id": "dom_product",
            "split": "TRAIN",
            "tags": ["badcase", "holdings"],
            "note": "在线校正沉淀",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["audit_id"] == audit_id
    assert body["annotation_status"] == "CORRECTED"
    assert body["golden_case_id"]
    assert body["few_shot_id"] == f"shot_audit_{audit_id}"
    assert body["few_shot_created"] is True
    assert body["golden_case"]["expected_dsl_json"]["select"][0]["pool_id"] == (
        "pool_holding_share"
    )

    conn = get_meta_conn()
    try:
        audit_row = conn.execute(
            "SELECT * FROM query_audit_log WHERE log_id = %s", (audit_id,)
        ).fetchone()
        assert audit_row["annotation_status"] == "CORRECTED"
        assert audit_row["annotated_by"] == "admin"
        assert audit_row["annotated_at"] is not None
        assert audit_row["corrected_dsl_json"]["select"][0]["pool_id"] == (
            "pool_holding_share"
        )

        golden_row = conn.execute(
            "SELECT * FROM ai_golden_dataset WHERE case_id::text = %s",
            (body["golden_case_id"],),
        ).fetchone()
        assert golden_row is not None
        assert int(golden_row["source_audit_id"]) == audit_id
        assert golden_row["domain_id"] == "dom_product"
        assert golden_row["split"] == "TRAIN"
        assert golden_row["status"] == "VERIFIED"
        assert golden_row["question"] == question
        assert list(golden_row["tags"]) == ["badcase", "holdings"]
        assert golden_row["expected_dsl_json"]["status"] == "READY"

        shot_row = conn.execute(
            "SELECT * FROM meta_few_shot WHERE shot_id = %s",
            (body["few_shot_id"],),
        ).fetchone()
        assert shot_row is not None
        assert shot_row["domain_id"] == "dom_product"
        assert shot_row["question"] == question
        assert shot_row["dsl_json"]["select"][0]["pool_id"] == "pool_holding_share"
        assert shot_row["status"] == "ACTIVE"
    finally:
        conn.close()

    # 黄金集 CRUD 与筛选接口验证
    detail = client.get(
        f"/api/v1/modelops/golden/{body['golden_case_id']}", headers=headers
    )
    assert detail.status_code == 200
    assert detail.json()["question"] == question

    listed = client.get(
        "/api/v1/modelops/golden",
        headers=headers,
        params={"domain_id": "dom_product", "split": "TRAIN", "tag": "badcase"},
    )
    assert listed.status_code == 200
    ids = {item["case_id"] for item in listed.json()}
    assert body["golden_case_id"] in ids

    updated = client.put(
        f"/api/v1/modelops/golden/{body['golden_case_id']}",
        headers=headers,
        json={"tags": ["badcase", "verified"], "status": "VERIFIED"},
    )
    assert updated.status_code == 200
    assert updated.json()["tags"] == ["badcase", "verified"]


def test_export_jsonl_redacts_pii_for_openai_and_sharegpt() -> None:
    init_all()
    client = TestClient(app)
    headers = _admin_headers()

    phone = "13812345678"
    id_card = "110101199001011234"
    email = "alice@example.com"
    question = f"客户手机号 {phone}，身份证号 {id_card}，邮箱 {email}，查最新持仓份额"
    expected_dsl = {
        "status": "READY",
        "select": [{"pool_id": "pool_holding_share", "agg": "NONE"}],
        "time_range": {"time_pool_id": "pool_trade_date", "type": "LATEST"},
        "filters": {
            "logic": "AND",
            "conditions": [
                {
                    "pool_id": "pool_prod_name",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": [phone],
                },
                {
                    "pool_id": "pool_prod_name",
                    "agg": "NONE",
                    "op": "EQ",
                    "value": [id_card],
                },
            ],
        },
        "order_by": [],
        "limit": 1000,
    }

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO ai_golden_dataset "
            "(domain_id, question, expected_dsl_json, tags, split, status, created_by) "
            "VALUES ('dom_product', %s, %s, %s, 'TRAIN', 'VERIFIED', 'test') "
            "RETURNING case_id::text AS case_id",
            (question, Jsonb(expected_dsl), ["pii_test"]),
        ).fetchone()
        conn.commit()
        pii_case_id = row["case_id"]
    finally:
        conn.close()

    for fmt, key_name in (("openai", "messages"), ("sharegpt", "conversations")):
        response = client.get(
            "/api/v1/modelops/golden/export-jsonl",
            headers=headers,
            params={
                "domain_id": "dom_product",
                "split": "TRAIN",
                "fmt": fmt,
                "prompt_mode": "COMPACT_LORA",
            },
        )
        assert response.status_code == 200, response.text
        assert "attachment" in response.headers.get("content-disposition", "")
        text = response.text
        lines = [line for line in text.splitlines() if line.strip()]
        assert len(lines) >= 2

        # 明文手机号、身份证号、邮箱绝不能出现在导出语料中
        assert phone not in text
        assert id_card not in text
        assert email not in text

        parsed_records: list[dict[str, Any]] = []
        for line in lines:
            record = json.loads(line)
            assert isinstance(record, dict)
            assert key_name in record
            parsed_records.append(record)

        # 定位含 PII 的样本，确认占位符生效且格式结构合法
        found_target = False
        for record in parsed_records:
            if key_name == "messages":
                contents = [message["content"] for message in record["messages"]]
                roles = [message["role"] for message in record["messages"]]
                assert roles == ["system", "user", "assistant"]
                combined = "\n".join(contents)
            else:
                values = [turn["value"] for turn in record["conversations"]]
                roles = [turn["from"] for turn in record["conversations"]]
                assert roles == ["system", "human", "gpt"]
                combined = "\n".join(values)
            if "[PHONE_REDACTED]" in combined and "[ID_REDACTED]" in combined:
                found_target = True
                assert "[EMAIL_REDACTED]" in combined
                # assistant DSL 仍为合法 JSON 且字面量已被脱敏
                assistant_text = (
                    record["messages"][2]["content"]
                    if key_name == "messages"
                    else record["conversations"][2]["value"]
                )
                assistant_dsl = json.loads(assistant_text)
                values = [
                    cond["value"][0]
                    for cond in assistant_dsl["filters"]["conditions"]
                ]
                assert values == ["[PHONE_REDACTED]", "[ID_REDACTED]"]
        assert found_target is True, f"{fmt} 导出未找到脱敏样本"

    # 确认目标样本 case 存在且未被误删
    assert _count(
        "ai_golden_dataset", "case_id::text = %s", (pii_case_id,)
    ) == 1
