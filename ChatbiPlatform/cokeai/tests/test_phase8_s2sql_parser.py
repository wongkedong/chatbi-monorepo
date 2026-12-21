"""Phase 8 Task 2 验收测试：两轮解析、S2SQL 生成、OnePassSC 投票与规则修正链。"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.services import (
    llm_service,
    recall_service,
    rule_corrector,
    s2sql_parser,
    s2sql_prompt_builder,
)
from app.services.rule_corrector import (
    AggCorrector,
    GrammarCorrector,
    RuleCorrectionError,
    RuleCorrector,
    SchemaCorrector,
    TimeCorrector,
)

DOMAINS: list[dict[str, Any]] = [
    {
        "domain_id": "dom_product",
        "domain_name": "产品域",
        "entity_name": "产品",
        "status": "ACTIVE",
    }
]

POOLS: list[dict[str, Any]] = [
    {
        "pool_id": "pool_prod_code",
        "pool_name": "产品代码",
        "pool_desc": "产品唯一代码标识，如 Y001",
        "data_type": "STRING",
        "unit": None,
        "is_time_axis": False,
        "synonyms": ["产品编码", "代码", "产品编号"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "additivity": "ADDITIVE",
    },
    {
        "pool_id": "pool_prod_type",
        "pool_name": "产品类型",
        "pool_desc": "产品分类：权益类、固收类、混合类",
        "data_type": "STRING",
        "unit": None,
        "is_time_axis": False,
        "synonyms": ["类型", "产品类别", "产品分类"],
        "enum_values": {"权益类": "01", "固收类": "02", "混合类": "03"},
        "dict_id": "dict_prod_type",
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "additivity": "ADDITIVE",
    },
    {
        "pool_id": "pool_holding_share",
        "pool_name": "持仓份额",
        "pool_desc": "产品持有份额数量（份）",
        "data_type": "NUMBER",
        "unit": "份",
        "is_time_axis": False,
        "synonyms": ["份额", "持有份额", "头寸"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "additivity": "SEMI_ADDITIVE_LAST",
    },
    {
        "pool_id": "pool_trade_date",
        "pool_name": "交易日期",
        "pool_desc": "估值与业绩数据的交易日",
        "data_type": "DATE",
        "unit": None,
        "is_time_axis": True,
        "synonyms": ["日期", "交易日", "估值日期"],
        "enum_values": None,
        "status": "ACTIVE",
        "domain_id": "dom_product",
        "pool_kind": "BASE",
        "additivity": "ADDITIVE",
    },
]


@pytest.fixture(autouse=True)
def reset_hooks() -> Iterator[None]:
    s2sql_parser.reset_mock_simulation()
    llm_service.reset_dsl_mock_simulation()
    yield
    s2sql_parser.reset_mock_simulation()
    llm_service.reset_dsl_mock_simulation()


def _reload_snapshot() -> None:
    recall_service.reload_snapshot(
        domains=DOMAINS,
        pools=POOLS,
        few_shots=[],
        entities=[],
        broken_pools=[],
    )


def test_one_pass_sc_three_votes_consensus_067() -> None:
    baseline = "SELECT pool_prod_type, SUM(pool_holding_share) FROM ontology GROUP BY pool_prod_type"
    candidates = [
        baseline,
        "SELEC broken FROM",  # 1 路语法出错
        "select pool_prod_type,  sum(pool_holding_share) from ontology  group by pool_prod_type",
    ]
    result = s2sql_parser.OnePassSC(votes=3).vote(candidates)
    assert result.sql == baseline
    assert result.sc_consensus_score == 0.67
    assert result.consensus_score == 0.67
    assert result.max_votes == 2
    assert result.total_votes == 3
    assert result.valid_votes == 2
    assert str(result) == baseline


def test_one_pass_sc_normalizes_keyword_whitespace_and_column_order() -> None:
    candidates = [
        "select a, b from t",
        "SELECT b, a FROM t",
        "select a,   b from t",
    ]
    result = s2sql_parser.one_pass_sc_vote(candidates)
    assert result.sc_consensus_score == 1.0
    assert result.sql == "SELECT a, b FROM t"
    assert result.max_votes == 3


def test_rule_corrector_schema_agg_time_and_grammar() -> None:
    corrector = RuleCorrector(pools=POOLS)
    raw = "SELECT 产品类型, 持仓份额 FROM ontology GROUP BY 产品类型"
    corrected = corrector.correct(raw)
    assert "pool_prod_type" in corrected
    assert "持仓份额" not in corrected
    assert "SUM(pool_holding_share)" in corrected
    assert any("字段名/别名归一" in note for note in corrected.corrections)
    assert any("聚合补全" in note for note in corrected.corrections)
    assert "AGG" in corrected.applied_rules and "SCHEMA" in corrected.applied_rules

    markdown_wrapped = (
        "```sql\nSELECT 产品类型, 持仓份额 FROM ontology "
        "WHERE 交易日期 >= '2026/12/07' GROUP BY 产品类型;\n```"
    )
    fixed = corrector.correct(markdown_wrapped)
    assert fixed.startswith("SELECT ")
    assert "SUM(pool_holding_share)" in fixed
    assert "'2026-12-07'" in fixed
    assert "```" not in fixed
    assert not fixed.endswith(";")

    between = TimeCorrector(pools=POOLS).correct(
        "SELECT pool_trade_date FROM ontology "
        "WHERE pool_trade_date BETWEEN '2026/12/31' AND '2026/12/01'"
    )
    assert "BETWEEN '2026-12-01' AND '2026-12-31'" in between

    with pytest.raises(RuleCorrectionError):
        GrammarCorrector().correct("DROP TABLE ontology")
    with pytest.raises(RuleCorrectionError):
        corrector.correct("DELETE FROM ontology WHERE id = 1")
    with pytest.raises(RuleCorrectionError):
        corrector.correct("UPDATE ontology SET a = 1")


def test_rule_corrector_metadata_only_metric_aggs_and_standalone_correctors() -> None:
    agg_only = RuleCorrector(metric_aggs={"pool_holding_share": "SUM"}).correct(
        "SELECT pool_prod_type, pool_holding_share FROM ontology GROUP BY pool_prod_type"
    )
    assert "SUM(pool_holding_share)" in agg_only

    schema = SchemaCorrector(pools=POOLS).correct(
        "SELECT 产品类型 AS 类型, 持仓份额 FROM ontology"
    )
    assert "pool_prod_type AS 类型" in schema
    assert "SUM" not in schema
    assert isinstance(schema, str)


def test_compact_schema_and_locked_few_shots() -> None:
    grounding = {
        "dict_matches": [
            {
                "pool_id": "pool_prod_type",
                "logical_code": "01",
                "display_label": "权益类",
                "dict_id": "dict_prod_type",
            }
        ],
        "master_matches": [],
    }
    schema = s2sql_prompt_builder.build_compact_schema(
        POOLS, value_grounding=grounding, current_date="2026-12-18"
    )
    assert (
        "<pool_holding_share NAME '持仓份额' ALIAS '份额' AGG 'SUM' COMMENT '产品持有份额数量（份）'>"
        in schema
    )
    assert "<pool_prod_type NAME '产品类型' DICT 'dict_prod_type'>" in schema
    assert "<pool_prod_type='01'>" in schema
    assert "Values=[" in schema
    assert "CurrentDate=[2026-12-18]" in schema

    locked_question = "查一下目前各产品的产品代码和持仓份额"
    few_shots = [
        {
            "shot_id": "shot_locked",
            "question": locked_question,
            "dsl_json": {
                "status": "READY",
                "select": [
                    {"pool_id": "pool_prod_code", "agg": "NONE"},
                    {"pool_id": "pool_holding_share", "agg": "SUM"},
                ],
            },
        },
        {"shot_id": "shot_a", "question": "查一下产品类型分布", "dsl_json": {}},
        {"shot_id": "shot_b", "question": "查一下交易日期范围", "dsl_json": {}},
        {"shot_id": "shot_c", "question": "查询限额使用率超过80%的限额", "dsl_json": {}},
    ]
    routes = s2sql_prompt_builder.sample_few_shots(
        locked_question, few_shots, votes=3, top_k=2
    )
    assert len(routes) == 3
    for route in routes:
        ids = [shot["shot_id"] for shot in route]
        assert "shot_locked" in ids
        assert len(route) <= 2
    # 锁定样例在每一路，其余样例允许按路随机组合
    assert s2sql_prompt_builder.few_shot_similarity(locked_question, few_shots[0]) > 0.989

    prompt = s2sql_prompt_builder.build_s2sql_prompt(
        locked_question,
        POOLS,
        few_shots=few_shots,
        vote_index=1,
        votes=3,
    )
    assert "Metrics=[" in prompt["system_prompt"]
    assert "Dimensions=[" in prompt["system_prompt"]
    assert "禁止" in prompt["system_prompt"]
    assert "shot_locked" in [
        shot["shot_id"] for shot in prompt["few_shots"]
    ]


def test_mock_parse_s2sql_one_pass_sc_and_rule_correction() -> None:
    plain = asyncio.run(
        s2sql_parser.parse_s2sql(
            "按产品类型分组统计持仓份额", POOLS, sc_votes=3
        )
    )
    assert plain.parsed_s2sql
    assert plain.corrected_s2sql
    assert "SUM(pool_holding_share)" in plain.corrected_s2sql
    assert plain.sc_consensus_score == 1.0
    assert any("聚合补全" in note for note in plain.rule_corrections)
    assert _no_physical_or_join(plain.corrected_s2sql)

    # 故意注入 1 路漂移，被另外 2 路共识纠正
    s2sql_parser.configure_mock_simulation(drift_vote_index=1)
    drifted = asyncio.run(
        s2sql_parser.parse_s2sql(
            "按产品类型分组统计持仓份额", POOLS, sc_votes=3
        )
    )
    assert drifted.sc_consensus_score == 0.67
    assert drifted.max_votes == 2
    assert "SUM(pool_holding_share)" in drifted.corrected_s2sql
    assert "drift_count" not in drifted.corrected_s2sql


def test_mock_parse_s2sql_temperature_retry_and_complex_sql() -> None:
    # 温度 0 语法失败 -> 自动调至 0.5 重试一次并成功
    s2sql_parser.configure_mock_simulation(fail_vote_index=1)
    retried = asyncio.run(
        s2sql_parser.parse_s2sql(
            "查一下目前各产品的产品代码和持仓份额", POOLS, sc_votes=3
        )
    )
    assert retried.retry_count == 1
    assert retried.parsed_s2sql
    assert retried.sc_consensus_score == 1.0

    # 1 路永久语法错误（重试后仍失败）：2/3 共识
    s2sql_parser.configure_mock_simulation(
        drift_vote_index=1,
        drift_hook=lambda _index, _sql: "SELEC still_broken FROM",
    )
    partial = asyncio.run(
        s2sql_parser.parse_s2sql(
            "查一下目前各产品的产品代码和持仓份额", POOLS, sc_votes=3
        )
    )
    assert partial.retry_count == 1
    assert partial.sc_consensus_score == 0.67
    assert partial.max_votes == 2

    # HAVING / CASE WHEN 复杂 S2SQL 输出
    s2sql_parser.reset_mock_simulation()
    complex_result = asyncio.run(
        s2sql_parser.parse_s2sql(
            "按产品类型分组统计持仓份额超过1000的层级", POOLS, sc_votes=3
        )
    )
    assert "CASE WHEN" in complex_result.corrected_s2sql
    assert "HAVING" in complex_result.corrected_s2sql
    assert complex_result.sc_consensus_score == 1.0


def test_llm_service_engine_mode_dispatch_s2sql_and_dsl_consensus() -> None:
    _reload_snapshot()
    s2_result = asyncio.run(
        llm_service.parse_dsl_with_intent(
            "查一下目前各产品的产品代码和持仓份额",
            recalled_pools=POOLS,
            domains=DOMAINS,
            few_shots=[],
            engine_mode="S2SQL",
            sc_votes=3,
        )
    )
    assert s2_result.engine_mode == "S2SQL"
    assert s2_result.sc_votes == 3
    assert s2_result.dsl.status == "READY"
    assert s2_result.parsed_s2sql
    assert s2_result.corrected_s2sql
    assert s2_result.sc_consensus_score == 1.0
    assert "SUM(pool_holding_share)" in s2_result.corrected_s2sql
    assert s2_result.prompt_tokens > 0

    dsl_result = asyncio.run(
        llm_service.parse_dsl_with_intent(
            "查一下目前各产品的产品代码和持仓份额",
            recalled_pools=POOLS,
            domains=DOMAINS,
            few_shots=[],
            engine_mode="DSL",
            sc_votes=3,
        )
    )
    assert dsl_result.engine_mode == "DSL"
    assert dsl_result.sc_votes == 3
    assert dsl_result.parsed_s2sql is None
    assert dsl_result.sc_consensus_score == 1.0

    # A2：DSL 模式下 1 路漂移被 2 路共识纠正
    llm_service.configure_dsl_mock_simulation(drift_vote_index=1)
    drifted_dsl = asyncio.run(
        llm_service.parse_dsl_with_intent(
            "查一下目前各产品的产品代码和持仓份额",
            recalled_pools=POOLS,
            domains=DOMAINS,
            few_shots=[],
            engine_mode="DSL",
            sc_votes=3,
        )
    )
    assert drifted_dsl.sc_consensus_score == 0.67
    assert drifted_dsl.dsl.status == "READY"


def _no_physical_or_join(sql: str) -> bool:
    upper = sql.upper()
    return "JOIN" not in upper and "DWD_" not in upper and "DWS_" not in upper


def test_cokeai_remains_zero_database_and_redis_direct() -> None:
    """cokeai 全部源码不得直连 PostgreSQL/MySQL/Redis/ClickHouse 等业务存储。"""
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
    app_root = SERVICE_ROOT / "app"
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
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
                    offenders.append(f"{path.relative_to(SERVICE_ROOT)}: {module}")
    assert offenders == [], offenders
