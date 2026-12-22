"""语义解析与结果解读服务（受控 JSON DSL 解码 + Mock 规则引擎 + 流式 NLG）。

- ``parse_dsl(question, recalled_pools)``：
  - LLM_MODE=openai：使用 ``openai.AsyncOpenAI`` 调用 vLLM/OpenAI 兼容端点，
    temperature=0.0，并通过 ``extra_body={"guided_json": schema}``（失败时回退
    标准 ``response_format.json_schema``）约束模型只输出合法 QueryDSL JSON。
  - LLM_MODE=mock：内置确定性规则解析器，无需 GPU/API Key 即可覆盖演示问句。
- ``stream_nlg_summary(...)``：流式生成 2～3 句总结，Mock 模式分段推送，OpenAI 模式
  使用 ``stream=True`` 逐片转发。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import re
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from openai import AsyncOpenAI

from app.config import get_settings
from app.models.dsl import (
    AlternativeInterpretation,
    QueryDSL,
    ValueGroundingResult,
    build_dynamic_dsl_schema,
)
from app.services import (
    model_router,
    prompt_builder,
    recall_service,
    rewrite_service,
    rule_matcher,
    s2sql_parser,
    s2sql_prompt_builder,
    value_grounding_service,
)

# 明确超出金融问数范围的领域关键词（优先判定 OUT_OF_SCOPE）
_OUT_OF_SCOPE_KEYWORDS = (
    "天气",
    "气温",
    "下雨",
    "降雨",
    "空气质量",
    "新闻",
    "菜谱",
    "导航",
    "打车",
    "旅游攻略",
)

# 模糊金融问句提示词（缺少明确指标/范围时触发反问）
_VAGUE_KEYWORDS = (
    "收益",
    "业绩",
    "表现",
    "情况",
    "怎么样",
    "如何",
    "分析一下",
)

# 需要按合计口径聚合的可加性元数据取值（全部来自语义字段元数据，不写死业务指标）
_ADDITIVE_VALUES = {"ADDITIVE", "SEMI_ADDITIVE_LAST", "SEMI_ADDITIVE_AVG"}
# 明确表达“按日/逐日”时间序列诉求的问句线索
_TIME_SERIES_CUES = (
    "变化情况",
    "变化趋势",
    "变化明细",
    "趋势",
    "走势",
    "每日",
    "每天",
    "逐日",
    "按天",
    "按日",
    "各交易日",
    "每个交易日",
    "日度",
    "时间序列",
    "时序",
    "随时间",
)
_COMPARISON_CHANGE_CUES = (
    "较上一交易日变化",
    "较上一交易日",
    "较前一日变化",
    "较前一日",
    "较昨日变化",
    "较昨日",
    "日环比变化",
    "日环比",
    "环比变化",
    "环比",
    "同比变化",
    "同比",
)
_DATE_PART = r"(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d)"
_EXPLICIT_DATE_RANGE_RE = re.compile(
    rf"({_DATE_PART})\s*[号日]?\s*(?:到|至|~|～|—|–|-)\s*({_DATE_PART})\s*[号日]?"
)
_SINGLE_DATE_RE = re.compile(rf"(?<!\d)(\d{{4}}-\d{{1,2}}-\d{{1,2}})(?!\d)")
# 数值比较词 -> DSL CompareOp
_NUMERIC_COMPARATORS: tuple[tuple[str, str], ...] = (
    ("GTE", r"(?:大于等于|大于或等于|不少于|不低于|>=|≥)"),
    ("LTE", r"(?:小于等于|小于或等于|不超过|不高于|<=|≤)"),
    ("GT", r"(?:大于|超过|高于|>)"),
    ("LT", r"(?:小于|低于|不足|<)"),
)
_GENERIC_CODE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]{1,6}\d{3,8})(?![A-Za-z0-9])"
)
_GENERIC_CODE_HINTS = ("代码", "编码", "编号", "code")

logger = logging.getLogger(__name__)


class LLMServiceError(RuntimeError):
    """大模型调用或解析失败。"""


@dataclass
class ParseDslTurnResult:
    """多轮语义解析产物：DSL + 意图类型 + 模型/Token 遥测。"""

    dsl: QueryDSL
    intent_type: str = "NEW_QUERY"
    change_notes: list[str] = field(default_factory=list)
    rewritten_question: str | None = None
    alternative_interpretations: list[AlternativeInterpretation] = field(
        default_factory=list
    )
    model_version: str = "base-27b"
    adapter_model_name: str = "base-27b"
    prompt_mode: str = "FULL"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    value_grounding: ValueGroundingResult | None = None
    role_options: list[Any] = field(default_factory=list)
    entity_value: str | None = None
    # Phase 8：双引擎策略、OnePassSC 自洽投票与三段 SQL 演化字段
    engine_mode: str = "DSL"
    sc_votes: int = 1
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = field(default_factory=list)
    triggered_rules: list[dict[str, Any]] = field(default_factory=list)
    matched_field_groups: list[dict[str, Any]] = field(default_factory=list)
    filtered_noise_count: int = 0
    recall_trace: dict[str, Any] = field(default_factory=dict)


# Phase 8 Mock 多路 DSL 投票漂移钩子（支撑 A2 对照组单测）
MOCK_DSL_DRIFT_VOTE_INDEX: int | None = None
MOCK_DSL_DRIFT_HOOK: Any = None


def configure_dsl_mock_simulation(
    *,
    drift_vote_index: int | None = None,
    drift_hook: Any = None,
) -> None:
    """配置 Mock 模式下多路 DSL 投票的漂移注入钩子（单测用）。"""
    global MOCK_DSL_DRIFT_VOTE_INDEX, MOCK_DSL_DRIFT_HOOK
    MOCK_DSL_DRIFT_VOTE_INDEX = drift_vote_index
    MOCK_DSL_DRIFT_HOOK = drift_hook


def reset_dsl_mock_simulation() -> None:
    configure_dsl_mock_simulation()


def _normalize_engine_mode(value: Any) -> str:
    mode = str(value or "DSL").strip().upper()
    if mode == "AUTO":
        return "DSL"
    return mode if mode in {"DSL", "S2SQL"} else "DSL"


def _normalize_sc_votes(value: Any) -> int:
    try:
        votes = int(value or 1)
    except (TypeError, ValueError):
        votes = 1
    return max(1, min(9, votes))


def _resolve_engine_settings(
    route: dict[str, Any] | None,
    engine_mode: Any = None,
    sc_votes: Any = None,
) -> tuple[str, int]:
    """显式入参优先，否则回退所选模型路由配置（默认 DSL / 1）。"""
    route = route or {}
    raw_mode = engine_mode if engine_mode not in {None, ""} else route.get("engine_mode")
    raw_votes = sc_votes if sc_votes not in {None, ""} else route.get("sc_votes")
    return _normalize_engine_mode(raw_mode), _normalize_sc_votes(raw_votes)


# ---------------------------------------------------------------------------
# 元数据目录（纯内存快照）与 Prompt 构造
# ---------------------------------------------------------------------------


def build_system_prompt(
    recalled_pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    previous_dsl: dict[str, Any] | None = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    value_grounding: Any = None,
    *,
    question: str = "",
    triggered_rules: list[dict[str, Any]] | None = None,
    matched_field_groups: list[dict[str, Any]] | None = None,
) -> str:
    """构造语义解析 System Prompt：干净四件套（实体→字段分组 + 业务口径规则 + 关系白名单）。"""
    return prompt_builder.build_system_prompt(
        recalled_pools,
        domains=domains,
        few_shots=few_shots,
        previous_dsl=previous_dsl,
        previous_question=previous_question,
        history_brief=history_brief,
        value_grounding=value_grounding,
        question=question,
        triggered_rules=triggered_rules,
        matched_field_groups=matched_field_groups,
    )


def _sanitize_non_ready_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """清洗模型在非 READY 状态下偶发返回的空 time_range / 脏 select 字段。"""
    status = str(payload.get("status") or "").strip().upper()
    if status not in {
        "NEED_CLARIFICATION",
        "NEED_ROLE_CLARIFICATION",
        "OUT_OF_SCOPE",
    }:
        return payload
    default_msg = (
        "请补充更明确的指标、业务对象或时间范围。"
        if status == "NEED_CLARIFICATION"
        else (
            "请确认您想查询的主体角色。"
            if status == "NEED_ROLE_CLARIFICATION"
            else "当前问题超出已配置业务域的数据查询范围。"
        )
    )
    sanitized: dict[str, Any] = {
        "status": status,
        "clarification_msg": str(payload.get("clarification_msg") or default_msg),
        "select": [],
        "time_range": None,
        "filters": {"logic": "AND", "conditions": []},
        "order_by": [],
        "limit": 1000,
    }
    for key in ("role_options", "entity_value", "value_grounding"):
        if payload.get(key):
            sanitized[key] = payload[key]
    return sanitized


def _extract_json_text(content: str) -> str:
    """兼容模型偶发输出 Markdown 代码围栏的情况。"""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return text


# ---------------------------------------------------------------------------
# 真实模式：OpenAI / vLLM 调用
# ---------------------------------------------------------------------------


def _build_maintenance_degraded_dsl(question: str) -> QueryDSL | None:
    """问句强命中熔断语义字段且无健康替代时，构造 MAINTENANCE_DEGRADED DSL。"""
    hits = recall_service.match_broken_pools(question)
    if not hits:
        return None
    healthy_ids = set(recall_service.get_catalog().keys())
    active_hits = [hit for hit in hits if str(hit.get("pool_id") or "") not in healthy_ids]
    if not active_hits:
        return None
    degraded_pools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in active_hits:
        pool_id = str(hit.get("pool_id") or "")
        if not pool_id or pool_id in seen:
            continue
        seen.add(pool_id)
        degraded_pools.append(
            {
                "pool_id": pool_id,
                "pool_name": str(hit.get("pool_name") or pool_id),
                "synonyms": list(hit.get("synonyms") or []),
                "domain_id": str(hit.get("domain_id") or ""),
                "reason": str(hit.get("reason") or "语义字段已熔断维护"),
                "matched_term": str(hit.get("matched_term") or ""),
            }
        )
    if not degraded_pools:
        return None
    names = "、".join(
        dict.fromkeys(str(item["pool_name"] or item["pool_id"]) for item in degraded_pools)
    )
    reasons = "；".join(
        dict.fromkeys(str(item["reason"]) for item in degraded_pools if item.get("reason"))
    )
    message = (
        f"您查询的指标【{names}】上游数据对象当前处于熔断维护状态"
        f"（{reasons or '依赖对象异常'}），系统已临时降级该指标的查询能力，"
        "请稍后重试或更换其他健康指标。"
    )
    return QueryDSL(
        status="MAINTENANCE_DEGRADED",
        clarification_msg=message,
        degraded_pools=degraded_pools,
    )


async def _parse_dsl_with_openai(
    question: str,
    recalled_pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    previous_dsl: dict[str, Any] | None = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    prompt_mode: str = "FULL",
    route: dict[str, Any] | None = None,
    telemetry_out: dict[str, Any] | None = None,
    value_grounding: ValueGroundingResult | None = None,
) -> QueryDSL:
    settings = get_settings()
    degraded = _build_maintenance_degraded_dsl(question)
    if degraded is not None:
        return degraded
    allowed_ids = [str(pool["pool_id"]) for pool in recalled_pools if pool.get("pool_id")]
    if not allowed_ids:
        return QueryDSL(
            status="OUT_OF_SCOPE",
            clarification_msg="没有召回到可用的语义字段，请换一种更贴近业务数据的问法。",
        )

    schema = build_dynamic_dsl_schema(allowed_ids)
    selected_route = route or model_router.select_route(
        question, domains=domains, routing_key=question
    )
    # 路由中的 adapter_model_name 是逻辑路由别名（如 base-27b）；
    # 真正发往 OpenAI 兼容端点的模型名以 LLM_MODEL 配置为准。
    adapter_model = str(
        getattr(settings, "LLM_MODEL", "")
        or selected_route.get("adapter_model_name")
        or settings.LLM_MODEL
    )
    effective_mode = str(
        selected_route.get("prompt_mode") or prompt_mode or "FULL"
    ).upper()
    prompt_payload = prompt_builder.build_prompt(
        question,
        recalled_pools,
        domains=domains,
        few_shots=few_shots,
        previous_dsl=previous_dsl,
        previous_question=previous_question,
        history_brief=history_brief,
        prompt_mode=effective_mode,
        value_grounding=value_grounding,
    )
    system_prompt = prompt_payload["system_prompt"]
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": question},
    ]

    async def _create_completion(
        client: AsyncOpenAI, model_name: str, chat_messages: list[dict[str, str]]
    ) -> Any:
        try:
            return await client.chat.completions.create(
                model=model_name,
                messages=chat_messages,
                temperature=0.0,
                extra_body={"guided_json": schema},
            )
        except Exception as guided_exc:  # noqa: BLE001 - 兼容不支持 guided_json 的端点
            try:
                return await client.chat.completions.create(
                    model=model_name,
                    messages=chat_messages,
                    temperature=0.0,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "query_dsl",
                            "strict": True,
                            "schema": schema,
                        },
                    },
                )
            except Exception as fallback_exc:  # noqa: BLE001
                raise LLMServiceError(
                    f"LLM 调用失败（guided_json 与 response_format 均不可用）："
                    f"{guided_exc}; fallback={fallback_exc}"
                ) from fallback_exc

    client = AsyncOpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY)
    try:
        try:
            response = await _create_completion(client, adapter_model, messages)
        except Exception as first_exc:  # noqa: BLE001 - Adapter 超时/404 回退兜底基座重试一次
            fallback_route = model_router.get_fallback_route()
            fallback_model = str(
                getattr(settings, "LLM_MODEL", "")
                or fallback_route.get("adapter_model_name")
                or adapter_model
            )
            if fallback_model == adapter_model:
                raise
            fallback_mode = str(fallback_route.get("prompt_mode") or "FULL").upper()
            logger.warning(
                "Adapter %s 调用失败，自动回退兜底基座 %s 重试一次：%s",
                adapter_model,
                fallback_model,
                first_exc,
            )
            fallback_prompt = prompt_builder.build_prompt(
                question,
                recalled_pools,
                domains=domains,
                few_shots=few_shots,
                previous_dsl=previous_dsl,
                previous_question=previous_question,
                history_brief=history_brief,
                prompt_mode=fallback_mode,
                value_grounding=value_grounding,
            )
            fallback_messages = [
                {"role": "system", "content": fallback_prompt["system_prompt"]},
                {"role": "user", "content": question},
            ]
            response = await _create_completion(
                client, fallback_model, fallback_messages
            )
    finally:
        await client.close()

    if telemetry_out is not None and response is not None:
        usage = getattr(response, "usage", None)
        prompt_tokens = None
        completion_tokens = None
        if usage is not None:
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            completion_tokens = getattr(usage, "completion_tokens", None)
            if prompt_tokens is None and isinstance(usage, dict):
                prompt_tokens = usage.get("prompt_tokens")
            if completion_tokens is None and isinstance(usage, dict):
                completion_tokens = usage.get("completion_tokens")
        if prompt_tokens is not None:
            telemetry_out["prompt_tokens"] = int(prompt_tokens)
        if completion_tokens is not None:
            telemetry_out["completion_tokens"] = int(completion_tokens)

    content = response.choices[0].message.content if response.choices else None
    if not content:
        logger.warning("LLM 返回内容为空，回退确定性 Mock 解析")
        return _parse_dsl_mock(
            question, recalled_pools, domains=domains, grounding=value_grounding
        )

    try:
        raw_payload = json.loads(_extract_json_text(content))
        if not isinstance(raw_payload, dict):
            raise ValueError("模型输出不是 JSON 对象")
        raw_payload = _sanitize_non_ready_payload(raw_payload)
        dsl = QueryDSL.model_validate(raw_payload)
    except Exception as exc:  # noqa: BLE001 - 模型偶发不合规输出时回退确定性规则引擎
        logger.warning("LLM 输出未通过 QueryDSL 校验，回退确定性 Mock 解析：%s", exc)
        return _parse_dsl_mock(
            question, recalled_pools, domains=domains, grounding=value_grounding
        )

    # 双保险：动态 Schema 已限制枚举，这里再校验一次语义字段白名单
    unknown_pools = [pid for pid in dsl.collect_pool_ids() if pid not in set(allowed_ids)]
    if unknown_pools:
        return QueryDSL(
            status="NEED_CLARIFICATION",
            clarification_msg="模型解析到了未召回的字段，请补充更明确的业务指标后重试。",
            value_grounding=value_grounding,
        )
    # 宽松兜底：真实模型对新注册动态字段偶发误判 OUT_OF_SCOPE 时，
    # 若确定性规则可基于已召回语义字段解析为 READY，则以确定性结果为准。
    if dsl.status == "OUT_OF_SCOPE" and not any(
        keyword in question for keyword in _OUT_OF_SCOPE_KEYWORDS
    ):
        mock_dsl = _parse_dsl_mock(
            question, recalled_pools, domains=domains, grounding=value_grounding
        )
        if mock_dsl.status == "READY":
            return mock_dsl
    if value_grounding is not None and dsl.value_grounding is None:
        dsl.value_grounding = value_grounding
    return dsl


# ---------------------------------------------------------------------------
# Mock 模式：确定性规则解析器
# ---------------------------------------------------------------------------


def _catalog_for_recall(
    recalled_pools: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """基于内存快照构建当前解析可用的语义字段目录（限定在召回集合内并过滤噪声列）。"""
    catalog = {
        pool_id: pool
        for pool_id, pool in recall_service.get_catalog().items()
        if not recall_service.is_noise_pool(pool)
    }
    for pool in recalled_pools or []:
        if not isinstance(pool, dict) or recall_service.is_noise_pool(pool):
            continue
        pool_id = str(pool.get("pool_id") or "")
        if pool_id and pool_id not in catalog:
            catalog[pool_id] = recall_service.normalize_pool(pool)
    if recalled_pools is not None:
        recalled_ids = {
            str(pool.get("pool_id"))
            for pool in recalled_pools
            if isinstance(pool, dict)
            and pool.get("pool_id")
            and not recall_service.is_noise_pool(pool)
        }
        catalog = {
            pool_id: pool
            for pool_id, pool in catalog.items()
            if pool_id in recalled_ids
        }
    return catalog


def _match_terms(
    question: str, catalog: dict[str, dict[str, Any]]
) -> dict[str, tuple[int, str]]:
    """动态匹配问句中出现的语义字段名称/同义词，返回 pool_id -> (位置, 命中词)。"""
    matched: dict[str, tuple[int, str]] = {}
    for pool_id, pool in catalog.items():
        terms: list[str] = []
        if pool.get("pool_name"):
            terms.append(str(pool["pool_name"]))
        terms.extend(str(item) for item in pool.get("synonyms") or [])
        best: tuple[int, str] | None = None
        for term in terms:
            if not term:
                continue
            position = question.find(term)
            if position < 0:
                continue
            if best is None or position < best[0] or (
                position == best[0] and len(term) > len(best[1])
            ):
                best = (position, term)
        if best is not None:
            matched[pool_id] = best
    return matched


def _find_time_pool(catalog: dict[str, dict[str, Any]]) -> str | None:
    for pool_id, pool in catalog.items():
        if pool.get("is_time_axis"):
            return pool_id
    return "pool_trade_date" if "pool_trade_date" in catalog else None


def _extract_explicit_date_range(question: str) -> tuple[str, str] | None:
    """提取问句中的显式日期区间，兼容“2026-12-07号到2026-12-18号”等写法。"""
    match = _EXPLICIT_DATE_RANGE_RE.search(str(question or ""))
    if match is None:
        return None
    try:
        start = date.fromisoformat(match.group(1)).isoformat()
        end = date.fromisoformat(match.group(2)).isoformat()
    except ValueError:
        return None
    if start > end:
        return None
    return start, end


def _is_time_series_question(question: str) -> bool:
    """判断问句是否要求按日/逐日展示变化趋势（排除同比/环比等对比词）。"""
    q = str(question or "")
    if any(cue in q for cue in _TIME_SERIES_CUES):
        return True
    stripped = q
    for cue in _COMPARISON_CHANGE_CUES:
        stripped = stripped.replace(cue, "")
    return "变化" in stripped


def _time_range_is_multi_day(time_range: Any) -> bool:
    """判断时间范围是否覆盖多个自然日/交易日。"""
    if time_range is None:
        return False
    if hasattr(time_range, "model_dump"):
        data = time_range.model_dump(mode="json")
    elif isinstance(time_range, dict):
        data = time_range
    else:
        return False
    range_type = str(data.get("type") or "").upper()
    if range_type == "ABSOLUTE":
        start = str(data.get("start_date") or "")
        end = str(data.get("end_date") or "")
        return bool(start and end and start < end)
    if range_type == "RELATIVE":
        try:
            value = int(data.get("relative_value") or 0)
        except (TypeError, ValueError):
            return False
        unit = str(data.get("relative_unit") or "").upper()
        if unit in {"DAY", "TRADING_DAY"} and value <= 1:
            return False
        return value > 0
    if range_type == "YTD":
        return True
    return False


def _build_time_range(
    question: str, catalog: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    time_pool_id = _find_time_pool(catalog)
    if time_pool_id is None:
        return None

    # 绝对日期区间，例如 2026-12-01 到 2026-12-18 / 2026-12-07号到2026-12-18号
    explicit_range = _extract_explicit_date_range(question)
    if explicit_range is not None:
        start, end = explicit_range
        return {
            "time_pool_id": time_pool_id,
            "type": "ABSOLUTE",
            "relative_unit": None,
            "relative_value": None,
            "start_date": start,
            "end_date": end,
        }

    # 相对时间：近 N 个交易日 / 近 N 天 / 近 N 个月
    rel_trading = re.search(r"近\s*(\d+)\s*个?\s*交易日", question)
    rel_days = re.search(r"近\s*(\d+)\s*天", question)
    rel_months = re.search(r"近\s*(\d+)\s*个?\s*月", question)
    if rel_trading:
        return {
            "time_pool_id": time_pool_id,
            "type": "RELATIVE",
            "relative_unit": "TRADING_DAY",
            "relative_value": int(rel_trading.group(1)),
            "start_date": None,
            "end_date": None,
        }
    if rel_days:
        return {
            "time_pool_id": time_pool_id,
            "type": "RELATIVE",
            "relative_unit": "DAY",
            "relative_value": int(rel_days.group(1)),
            "start_date": None,
            "end_date": None,
        }
    if rel_months:
        return {
            "time_pool_id": time_pool_id,
            "type": "RELATIVE",
            "relative_unit": "MONTH",
            "relative_value": int(rel_months.group(1)),
            "start_date": None,
            "end_date": None,
        }

    # 单个绝对日期，例如 2026-12-19（周六等非交易日查询会返回 0 行供诊断归因）
    single_date = _SINGLE_DATE_RE.search(question)
    if single_date:
        try:
            year, month, day = (int(part) for part in single_date.group(1).split("-"))
            parsed = date(year, month, day)
            return {
                "time_pool_id": time_pool_id,
                "type": "ABSOLUTE",
                "relative_unit": None,
                "relative_value": None,
                "start_date": parsed.isoformat(),
                "end_date": parsed.isoformat(),
            }
        except ValueError:
            pass

    # 默认按“最新/目前”口径取 LATEST
    return {
        "time_pool_id": time_pool_id,
        "type": "LATEST",
        "relative_unit": None,
        "relative_value": None,
        "start_date": None,
        "end_date": None,
    }


def _choose_agg(question: str, pool: dict[str, Any]) -> str:
    """按语义字段元数据选择聚合方式（公式池不再套聚合，可加性指标默认求和）。"""
    if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
        return "NONE"
    if str(pool.get("data_type") or "").upper() != "NUMBER":
        return "NONE"
    if "平均" in question:
        return "AVG"
    if "最高" in question or "最大" in question:
        return "MAX"
    if "最低" in question or "最小" in question:
        return "MIN"
    if str(pool.get("additivity") or "").upper() in _ADDITIVE_VALUES:
        return "SUM"
    return "NONE"


def _apply_time_series_guard(
    dsl: QueryDSL,
    question: str,
    catalog: dict[str, dict[str, Any]] | None,
) -> QueryDSL:
    """确定性纠偏：显式区间回填 + 时间序列问句强制输出逐日时间轴与升序。

    - 修复模型把显式多日区间误收窄为单日的问题；
    - 修复“变化/趋势/每日”类问句缺少时间轴列，导致半可加指标被编译器期末收敛为单值。
    """
    if not isinstance(dsl, QueryDSL) or dsl.status != "READY" or not dsl.select:
        return dsl
    catalog = catalog or {}
    payload = dsl.model_dump(mode="json")
    changed = False

    explicit_range = _extract_explicit_date_range(question)
    if explicit_range is not None:
        start, end = explicit_range
        time_range = payload.get("time_range")
        if isinstance(time_range, dict):
            if (
                str(time_range.get("type") or "") != "ABSOLUTE"
                or str(time_range.get("start_date") or "") != start
                or str(time_range.get("end_date") or "") != end
            ):
                time_range["type"] = "ABSOLUTE"
                time_range["relative_unit"] = None
                time_range["relative_value"] = None
                time_range["start_date"] = start
                time_range["end_date"] = end
                changed = True
        else:
            fallback_time_pool = _find_time_pool(catalog)
            if fallback_time_pool:
                payload["time_range"] = {
                    "time_pool_id": fallback_time_pool,
                    "type": "ABSOLUTE",
                    "relative_unit": None,
                    "relative_value": None,
                    "start_date": start,
                    "end_date": end,
                }
                changed = True

    if not _is_time_series_question(question):
        return QueryDSL.model_validate(payload) if changed else dsl
    if not _time_range_is_multi_day(payload.get("time_range")):
        return QueryDSL.model_validate(payload) if changed else dsl

    time_range = payload.get("time_range") or {}
    time_pool_id = str(time_range.get("time_pool_id") or "") or (
        _find_time_pool(catalog) or ""
    )
    time_pool = catalog.get(time_pool_id) or recall_service.get_catalog().get(time_pool_id)
    if not time_pool_id or not time_pool or not bool(time_pool.get("is_time_axis")):
        return QueryDSL.model_validate(payload) if changed else dsl

    select_items = list(payload.get("select") or [])
    time_index = next(
        (
            idx
            for idx, item in enumerate(select_items)
            if isinstance(item, dict) and str(item.get("pool_id") or "") == time_pool_id
        ),
        None,
    )
    if time_index is None:
        select_items.insert(
            0,
            {
                "pool_id": time_pool_id,
                "agg": "NONE",
                "alias": str(time_pool.get("pool_name") or time_pool_id),
            },
        )
        changed = True
    elif str(select_items[time_index].get("agg") or "NONE").upper() != "NONE":
        select_items[time_index]["agg"] = "NONE"
        changed = True

    # 时间序列中度量列必须保留每日口径聚合（如 SUM），避免退化为非聚合分组键
    for item in select_items:
        if not isinstance(item, dict):
            continue
        item_pool_id = str(item.get("pool_id") or "")
        if item_pool_id == time_pool_id:
            continue
        if str(item.get("agg") or "NONE").upper() != "NONE":
            continue
        item_pool = catalog.get(item_pool_id) or {}
        if not item_pool:
            continue
        if str(item_pool.get("pool_kind") or "BASE").upper() == "FORMULA":
            continue
        if str(item_pool.get("data_type") or "").upper() != "NUMBER":
            continue
        default_agg = _choose_agg(question, item_pool)
        if default_agg and default_agg != "NONE":
            item["agg"] = default_agg
            changed = True
    payload["select"] = select_items

    order_by = [
        item
        for item in (payload.get("order_by") or [])
        if isinstance(item, dict)
    ]
    time_order_index = next(
        (
            idx
            for idx, item in enumerate(order_by)
            if str(item.get("pool_id") or "") == time_pool_id
        ),
        None,
    )
    if time_order_index is None:
        order_by.insert(
            0,
            {"pool_id": time_pool_id, "agg": "NONE", "direction": "ASC"},
        )
        changed = True
    elif str(order_by[time_order_index].get("direction") or "").upper() != "ASC":
        has_desc_cue = any(
            cue in str(question or "")
            for cue in ("降序", "从高到低", "倒序", "逆序")
        )
        if not has_desc_cue:
            order_by[time_order_index]["direction"] = "ASC"
            changed = True
    payload["order_by"] = order_by
    return QueryDSL.model_validate(payload) if changed else dsl


def _parse_numeric_value(raw_number: str, unit: str | None) -> int | float:
    value = float(raw_number)
    if unit == "亿":
        value *= 100_000_000
    elif unit == "万":
        value *= 10_000
    if value.is_integer():
        return int(value)
    return round(value, 4)


def _extract_numeric_conditions(
    question: str,
    matched: dict[str, tuple[int, str]],
    catalog: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """从问句提取通用数值比较条件（如“使用率大于等于80%”），挂到最近的度量语义字段。"""
    events: list[tuple[int, str, str, str | None]] = []
    for op, pattern in _NUMERIC_COMPARATORS:
        regex = re.compile(rf"(?:{pattern})\s*(\d+(?:\.\d+)?)\s*(亿|万)?\s*%?")
        for match in regex.finditer(question):
            events.append((match.start(), op, match.group(1), match.group(2)))
    if not events:
        return []
    events.sort(key=lambda item: item[0])

    metric_pools = [
        (pool_id, matched[pool_id][0])
        for pool_id in matched
        if str(catalog[pool_id].get("data_type") or "").upper() == "NUMBER"
        or str(catalog[pool_id].get("pool_kind") or "BASE").upper() == "FORMULA"
    ]
    if not metric_pools:
        return []

    conditions: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for start, op, raw_number, unit in events:
        preceding = [(pos, pid) for pid, pos in metric_pools if pos < start]
        if preceding:
            _, target = max(preceding, key=lambda item: (item[0], item[1]))
        else:
            following = [(pos, pid) for pid, pos in metric_pools if pos > start]
            if not following:
                continue
            _, target = min(following, key=lambda item: (item[0], item[1]))
        value = _parse_numeric_value(raw_number, unit)
        dedupe_key = (target, op, str(value))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        conditions.append(
            {"pool_id": target, "agg": "NONE", "op": op, "value": [value]}
        )
    return conditions


def _generic_config_terms(catalog: dict[str, dict[str, Any]]) -> list[str]:
    """收集配置中的通用业务词（语义字段名/同义词/枚举标签/业务域名称），用于过滤泛化实体匹配。"""
    terms: list[str] = []
    for pool in catalog.values():
        pool_name = str(pool.get("pool_name") or "").strip()
        if pool_name:
            terms.append(pool_name)
        terms.extend(str(item).strip() for item in pool.get("synonyms") or [] if str(item).strip())
        enum_values = pool.get("enum_values")
        if isinstance(enum_values, dict):
            terms.extend(str(label).strip() for label in enum_values if str(label).strip())
    for domain in recall_service.get_domains():
        for key in ("domain_name", "entity_name"):
            value = str(domain.get(key) or "").strip()
            if value:
                terms.append(value)
    return terms


def _is_generic_term(term: str, generic_terms: list[str]) -> bool:
    if len(term) < 2:
        return True
    lowered = term.lower()
    return any(lowered in generic.lower() for generic in generic_terms)


def _extract_entity_conditions(
    question: str,
    catalog: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """基于快照实体记录识别模糊实体名，挂到绑定实体索引键的语义字段。"""
    generic_terms = _generic_config_terms(catalog)
    conditions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for pool_id, pool in catalog.items():
        entity_key = str(pool.get("entity_index_key") or "").strip()
        if not entity_key:
            continue
        if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
            continue
        if str(pool.get("data_type") or "").upper() in {"NUMBER", "DATE"}:
            continue
        records = recall_service.get_entity_records(entity_key)
        if not records:
            continue
        best: tuple[int, int, str] | None = None  # (length, position, term)
        for record in records:
            sources = [record.get("name"), *(record.get("aliases") or [])]
            for source in sources:
                source_text = str(source or "").strip()
                if len(source_text) < 2:
                    continue
                found_for_source = False
                for length in range(len(source_text), 1, -1):
                    for start_idx in range(0, len(source_text) - length + 1):
                        term = source_text[start_idx : start_idx + length]
                        if term not in question:
                            continue
                        if _is_generic_term(term, generic_terms):
                            continue
                        position = question.find(term)
                        if (
                            best is None
                            or length > best[0]
                            or (length == best[0] and position < best[1])
                        ):
                            best = (length, position, term)
                        found_for_source = True
                        break
                    if found_for_source:
                        break
        if best is None:
            continue
        raw_term = best[2]
        dedupe_key = (pool_id, raw_term)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        conditions.append(
            {"pool_id": pool_id, "agg": "NONE", "op": "EQ", "value": [raw_term]}
        )
    return conditions


def _extract_code_condition(
    question: str,
    catalog: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """识别编码类实体片段，挂到语义为“代码/编码/编号”的维度语义字段。"""
    match = _GENERIC_CODE_PATTERN.search(question)
    if not match:
        return None
    code = match.group(1).upper()
    for pool_id, pool in catalog.items():
        if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
            continue
        if str(pool.get("data_type") or "").upper() in {"NUMBER", "DATE"}:
            continue
        text = " ".join(
            [pool_id, str(pool.get("pool_name") or ""), " ".join(pool.get("synonyms") or [])]
        ).lower()
        if any(hint in text for hint in _GENERIC_CODE_HINTS):
            return {"pool_id": pool_id, "agg": "NONE", "op": "EQ", "value": [code]}
    return None


def _pick_default_dimension_pool(catalog: dict[str, dict[str, Any]]) -> str | None:
    candidates = [
        (pool_id, pool)
        for pool_id, pool in catalog.items()
        if not pool.get("is_time_axis")
        and str(pool.get("pool_kind") or "BASE").upper() != "FORMULA"
        and str(pool.get("data_type") or "").upper() == "STRING"
    ]
    for pool_id, pool in candidates:
        if pool.get("entity_index_key"):
            return pool_id
    for pool_id, pool in candidates:
        text = " ".join(
            [pool_id, str(pool.get("pool_name") or ""), " ".join(pool.get("synonyms") or [])]
        ).lower()
        if "名称" in text or "name" in text:
            return pool_id
    if candidates:
        return candidates[0][0]
    for pool_id, pool in catalog.items():
        if not pool.get("is_time_axis"):
            return pool_id
    return None


def _matched_pool_has_keyword(
    question: str,
    catalog: dict[str, dict[str, Any]],
    matched_ids: list[str],
    keyword: str,
) -> bool:
    for pool_id in matched_ids:
        pool = catalog[pool_id]
        terms = [str(pool.get("pool_name") or "")]
        terms.extend(str(item) for item in pool.get("synonyms") or [])
        for term in terms:
            if keyword in term and term in question:
                return True
    return False


def _detect_comparison_types(question: str) -> list[str]:
    """识别同比/环比/日环比关键词，按问句出现顺序返回类型列表。"""
    q = question
    found: dict[str, int] = {}
    # 日环比优先，避免被“环比”重复命中
    if "日环比" in q:
        found["DOD"] = q.find("日环比")
    for cue in ("较昨日", "较上一交易日", "较前一日"):
        if cue in q:
            pos = q.find(cue)
            found["DOD"] = min(found.get("DOD", pos), pos)
    q_without_dod = q.replace("日环比", "")
    if "环比" in q_without_dod:
        pos = q.find("环比")
        found.setdefault("MOM", pos)
    if "同比" in q:
        found["YOY"] = q.find("同比")
    return [ctype for ctype, _ in sorted(found.items(), key=lambda item: item[1])]


def _detect_group_topn_partition(
    question: str,
    catalog: dict[str, dict[str, Any]],
    matched: dict[str, tuple[int, str]],
) -> tuple[str, int, str] | None:
    """识别“每个/各 <维度> ... 前 N 名”的分组维度、N 与排序方向。"""
    q = question
    limit_match = re.search(r"(?:前|top)\s*(\d+)", q, flags=re.IGNORECASE)
    if not limit_match:
        return None
    if not any(cue in q for cue in ("每个", "每", "各")):
        return None
    top_n = int(limit_match.group(1))
    if top_n <= 0:
        return None
    prefix_iter = list(re.finditer(r"(?:每个|每|各)", q))
    pre_end = limit_match.start()
    for prefix_match in prefix_iter:
        seg_start = prefix_match.end()
        if seg_start >= pre_end:
            continue
        segment = q[seg_start:pre_end]
        if not segment:
            continue
        # 截取分组维度片段：取该片段中最早出现的数值度量词之前的部分
        metric_rel: int | None = None
        for pool_id, (pos, term) in matched.items():
            pool = catalog.get(pool_id) or {}
            is_metric = (
                str(pool.get("data_type") or "").upper() == "NUMBER"
                or str(pool.get("pool_kind") or "BASE").upper() == "FORMULA"
            )
            if not is_metric:
                continue
            rel = segment.find(term)
            if rel >= 0 and (metric_rel is None or rel < metric_rel):
                metric_rel = rel
        dim_segment = segment[:metric_rel] if metric_rel is not None else segment
        if not dim_segment:
            dim_segment = segment

        best: tuple[int, int, str] | None = None
        for pool_id, pool in catalog.items():
            if pool.get("is_time_axis"):
                continue
            if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
                continue
            if str(pool.get("data_type") or "").upper() in {"NUMBER", "DATE"}:
                continue
            terms = [str(pool.get("pool_name") or "")]
            terms.extend(str(item) for item in pool.get("synonyms") or [])
            for term in terms:
                if len(term) < 2:
                    continue
                overlap = 0
                if term in dim_segment:
                    overlap = len(term)
                elif dim_segment in term:
                    overlap = len(dim_segment)
                elif pool_id in matched:
                    matched_term = matched[pool_id][1]
                    if matched_term and (matched_term in dim_segment or dim_segment in matched_term):
                        overlap = len(matched_term)
                if overlap <= 0:
                    continue
                key = (-overlap, dim_segment.find(term) if term in dim_segment else 0, pool_id)
                if best is None or key < best:
                    best = key
        if best is not None:
            direction = (
                "ASC"
                if any(word in q for word in ("升序", "从低到高", "最低", "最少"))
                else "DESC"
            )
            return best[2], min(top_n, 1000), direction
    return None


def _detect_rolling_spec(
    question: str,
    catalog: dict[str, dict[str, Any]],
    select_ids: list[str],
    matched: dict[str, tuple[int, str]],
) -> tuple[str, int] | None:
    """识别“近 N 交易日移动平均/均值/滚动”的指标与窗口大小。"""
    q = question
    if not any(cue in q for cue in ("移动平均", "滚动", "均值", "均线")):
        return None
    if not (
        re.search(r"近\s*\d+\s*(?:个)?\s*交易日", q)
        or "移动平均" in q
        or "滚动" in q
        or "均线" in q
    ):
        return None
    window_match = re.search(r"近\s*(\d+)\s*(?:个)?\s*交易日", q)
    window_size = int(window_match.group(1)) if window_match else 5
    window_size = min(max(window_size, 1), 120)
    cue_positions = [
        q.find(cue) for cue in ("均值", "移动平均", "滚动", "均线") if q.find(cue) >= 0
    ]
    cue_pos = min(cue_positions) if cue_positions else len(q)
    candidates = [
        pid
        for pid in select_ids
        if str((catalog.get(pid) or {}).get("data_type") or "").upper() == "NUMBER"
        or str((catalog.get(pid) or {}).get("pool_kind") or "BASE").upper() == "FORMULA"
    ]
    if not candidates:
        candidates = [
            pid
            for pid, pool in catalog.items()
            if not pool.get("is_time_axis")
            and (
                str(pool.get("data_type") or "").upper() == "NUMBER"
                or str(pool.get("pool_kind") or "BASE").upper() == "FORMULA"
            )
        ]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0], window_size
    candidates.sort(
        key=lambda pid: (
            abs(matched.get(pid, (cue_pos, ""))[0] - cue_pos),
            pid,
        )
    )
    return candidates[0], window_size


def _is_complex_analysis_question(question: str) -> bool:
    q = question
    if not any(cue in q for cue in ("波动率", "标准差", "归因")):
        return False
    if "归因" in q or "标准差" in q:
        return True
    if "波动率" in q and (
        re.search(r"(?:前|top)\s*\d+", q, flags=re.IGNORECASE)
        or "排名" in q
        or "分析" in q
    ):
        return True
    return False


def _parse_dsl_mock_impl(
    question: str,
    recalled_pools: list[dict[str, Any]] | None = None,
    domains: list[dict[str, Any]] | None = None,
    grounding: ValueGroundingResult | None = None,
) -> QueryDSL:
    q = (question or "").strip()
    if not q:
        return QueryDSL(
            status="NEED_CLARIFICATION",
            clarification_msg="请输入您想查询的业务问题。",
        )
    if grounding is None:
        grounding = value_grounding_service.ground_question(q)

    # 0.1 未消歧多角色主体：直接返回角色澄清，禁止瞎猜字段
    clarification = value_grounding_service.get_role_clarification(grounding)
    if clarification is not None:
        return QueryDSL(
            status="NEED_ROLE_CLARIFICATION",
            clarification_msg=str(clarification.get("message") or ""),
            entity_value=str(clarification.get("entity_value") or ""),
            role_options=list(clarification.get("role_options") or []),
            value_grounding=grounding,
        )

    # 0. 强命中已熔断语义字段：无健康替代时返回维护降级提示
    degraded = _build_maintenance_degraded_dsl(q)
    if degraded is not None:
        degraded.value_grounding = grounding
        return degraded

    # 1. 明确超范围领域优先拒答
    if any(keyword in q for keyword in _OUT_OF_SCOPE_KEYWORDS):
        return QueryDSL(
            status="OUT_OF_SCOPE",
            clarification_msg="当前平台仅支持已配置业务域的数据查询，无法回答该领域问题。",
            value_grounding=grounding,
        )

    catalog = _catalog_for_recall(recalled_pools)
    if domains:
        domain_ids = {
            str(domain.get("domain_id"))
            for domain in domains
            if isinstance(domain, dict) and domain.get("domain_id")
        }
        if domain_ids:
            scoped = {
                pool_id: pool
                for pool_id, pool in catalog.items()
                if str(pool.get("domain_id") or "") in domain_ids
            }
            if scoped:
                catalog = scoped

    # 2. 动态匹配语义字段名称/同义词（不写死词表）
    matched = _match_terms(q, catalog)
    # 2.1 多业务域同时命中时（如跨库共存场景下问句同时出现通用词），
    #     以实际命中语义字段所属业务域收敛目录，避免无关业务域的同名时间轴池
    #     （例如 PG 与 ClickHouse 均存在“交易日期”）被误选为 time_pool_id
    if matched:
        matched_domain_ids = {
            str((catalog.get(pool_id) or {}).get("domain_id") or "")
            for pool_id in matched
        }
        matched_domain_ids.discard("")
        catalog_domain_ids = {
            str((pool or {}).get("domain_id") or "") for pool in catalog.values()
        }
        catalog_domain_ids.discard("")
        if matched_domain_ids and not catalog_domain_ids <= matched_domain_ids:
            scoped = {
                pool_id: pool
                for pool_id, pool in catalog.items()
                if str(pool.get("domain_id") or "") in matched_domain_ids
            }
            if scoped:
                catalog = scoped
                # 命中域的时间轴池未被本轮召回时，从全量快照补齐同域时间轴池
                if not any(pool.get("is_time_axis") for pool in catalog.values()):
                    for pool_id, full_pool in recall_service.get_catalog().items():
                        if pool_id in catalog:
                            continue
                        if (
                            full_pool.get("is_time_axis")
                            and str(full_pool.get("domain_id") or "")
                            in matched_domain_ids
                        ):
                            catalog[pool_id] = full_pool
                            break
    matched_ids = list(matched.keys())
    # 2.2 Phase 10B 字段分组主题召回：问句命中分组主题且未命中具体度量时，
    #     自动拉起该分组下核心度量字段（如“风险情况”拉起最大回撤、波动率）
    entity_ids_for_groups = {
        str((pool or {}).get("entity_id") or "").strip()
        for pool in catalog.values()
        if str((pool or {}).get("entity_id") or "").strip()
    }
    matched_groups = recall_service.match_field_groups(
        q, entity_ids=entity_ids_for_groups or None
    )
    has_numeric_match = any(
        str((catalog.get(pool_id) or {}).get("data_type") or "").upper() == "NUMBER"
        or str((catalog.get(pool_id) or {}).get("pool_kind") or "BASE").upper() == "FORMULA"
        for pool_id in matched_ids
    )
    if matched_groups and not has_numeric_match:
        added_by_group = False
        for group in matched_groups:
            for pool_id in group.get("pool_ids") or []:
                pool = catalog.get(pool_id)
                if not isinstance(pool, dict) or pool_id in matched:
                    continue
                if pool.get("is_time_axis") or recall_service.is_noise_pool(pool):
                    continue
                matched[pool_id] = (0, str(group.get("group_name") or group.get("matched_term") or ""))
                added_by_group = True
        if added_by_group:
            matched_ids = list(matched.keys())
    is_complex = _is_complex_analysis_question(q)

    # 3. 模糊问句反问（命中模糊词但未命中任何具体指标语义字段）
    if "收益" in q and not _matched_pool_has_keyword(q, catalog, matched_ids, "收益"):
        return QueryDSL(
            status="NEED_CLARIFICATION",
            clarification_msg="请补充您想查询的具体收益类指标名称，我再为您生成查询。",
            value_grounding=grounding,
        )

    # 4. 过滤条件：枚举值（含剔除极性） -> 数值比较 -> 实体编码 -> 模糊实体名
    filter_conditions: list[dict[str, Any]] = []
    enum_negative_only_pools: set[str] = set()
    for pool_id, pool in catalog.items():
        positives, negatives = _enum_mentions_with_polarity(q, pool)
        if not positives and not negatives:
            continue
        if positives:
            labels = [label for _, label in positives]
            op = "IN" if len(labels) > 1 else "EQ"
            filter_conditions.append(
                {
                    "pool_id": pool_id,
                    "agg": "NONE",
                    "op": op,
                    "value": labels,
                }
            )
        if negatives:
            labels = [label for _, label in negatives]
            filter_conditions.append(
                {
                    "pool_id": pool_id,
                    "agg": "NONE",
                    "op": "NOT_IN",
                    "value": labels,
                }
            )
            if not positives:
                enum_negative_only_pools.add(pool_id)

    filter_conditions.extend(_extract_numeric_conditions(q, matched, catalog))
    code_condition = _extract_code_condition(q, catalog)
    if code_condition is not None:
        filter_conditions.append(code_condition)
    filter_conditions.extend(_extract_entity_conditions(q, catalog))
    # 4.1 值级锚定条件（字典标准逻辑码 / 主数据规范值）：优先落地并避免同池重复
    grounded_conditions = value_grounding_service.build_grounded_conditions(grounding)
    if grounded_conditions:
        conditioned_pools = {
            str(item.get("pool_id") or "")
            for item in filter_conditions
            if isinstance(item, dict)
        }
        for grounded_condition in grounded_conditions:
            condition_pool_id = str(grounded_condition.get("pool_id") or "")
            if not condition_pool_id or condition_pool_id in conditioned_pools:
                continue
            filter_conditions.append(grounded_condition)
            conditioned_pools.add(condition_pool_id)
    # 4.2 Phase 10B 业务口径规则落地：NAMED_FILTER 等结构化过滤条件写入 DSL
    triggered_rules = rule_matcher.match_rules(
        q,
        domains=domains,
        recalled_pools=recalled_pools,
        entity_ids=entity_ids_for_groups or None,
    )
    rule_constraints = rule_matcher.extract_rule_constraints(triggered_rules)
    conditioned_pools = {
        str(item.get("pool_id") or "")
        for item in filter_conditions
        if isinstance(item, dict)
    }
    for rule_condition in rule_constraints.get("conditions") or []:
        condition_pool_id = str(rule_condition.get("pool_id") or "")
        if not condition_pool_id or condition_pool_id not in catalog:
            continue
        if condition_pool_id in conditioned_pools:
            continue
        filter_conditions.append(rule_condition)
        conditioned_pools.add(condition_pool_id)

    # 5. 未命中任何业务字段亦无任何条件 -> 反问或拒答
    if not matched_ids and not filter_conditions:
        vague_words = set(_VAGUE_KEYWORDS)
        for domain in recall_service.get_domains():
            entity_name = str(domain.get("entity_name") or "").strip()
            if entity_name:
                vague_words.add(entity_name)
        if any(keyword in q for keyword in vague_words):
            return QueryDSL(
                status="NEED_CLARIFICATION",
                clarification_msg="请补充您想查询的具体指标、对象或时间范围，我再为您生成查询。",
                value_grounding=grounding,
            )
        return QueryDSL(
            status="OUT_OF_SCOPE",
            clarification_msg="当前平台仅支持已配置业务域的数据查询，无法回答该问题。",
            value_grounding=grounding,
        )

    if not matched_ids:
        # 仅出现过滤条件时，默认展示实体绑定名称或首个名称类维度字段
        default_pool = _pick_default_dimension_pool(catalog)
        if default_pool:
            matched_ids = [default_pool]
            matched[default_pool] = (0, str(catalog[default_pool].get("pool_name") or "维度"))

    # 6. 选择字段排序：维度字段在前，度量字段在后，均保持问句出现顺序
    # 仅作为负向枚举筛选提及的语义字段不进入 SELECT，避免把过滤维度误当输出列
    select_candidate_ids = [
        pool_id for pool_id in matched_ids if pool_id not in enum_negative_only_pools
    ] or matched_ids

    def _select_sort_key(pool_id: str) -> tuple[int, int, str]:
        pool = catalog[pool_id]
        is_measure = 1 if str(pool.get("data_type") or "").upper() == "NUMBER" else 0
        return (is_measure, matched[pool_id][0], pool_id)

    select_ids = sorted(select_candidate_ids, key=_select_sort_key)

    select_items: list[dict[str, Any]] = []
    selected_agg: dict[str, str] = {}
    for pool_id in select_ids:
        pool = catalog[pool_id]
        agg = _choose_agg(q, pool)
        selected_agg[pool_id] = agg
        select_items.append(
            {
                "pool_id": pool_id,
                "agg": agg,
                "alias": pool.get("pool_name") or pool_id,
            }
        )

    # 7. 排序与“前 N / top N”截断（区分全局 TopN 与分组 TopN）
    limit = 1000
    order_by: list[dict[str, Any]] = []
    numeric_ids = [
        pid
        for pid in select_ids
        if str(catalog[pid].get("data_type") or "").upper() == "NUMBER"
        or str(catalog[pid].get("pool_kind") or "BASE").upper() == "FORMULA"
    ]
    time_pool_id = _find_time_pool(catalog)
    group_topn = None
    if not is_complex:
        group_topn = _detect_group_topn_partition(q, catalog, matched)
    limit_match = re.search(r"(?:前|top)\s*(\d+)", q, flags=re.IGNORECASE)
    if group_topn is not None and numeric_ids:
        # 分组 TopN 由 window_rank 承担，不做全局 limit 截断
        rank_pool = next(
            (
                pid
                for pid in numeric_ids
                if str(catalog[pid].get("pool_kind") or "BASE").upper() != "FORMULA"
            ),
            numeric_ids[0],
        )
        partition_pool, top_n, direction = group_topn
        window_rank_payload: dict[str, Any] | None = {
            "partition_by": [partition_pool],
            "order_by_pool_id": rank_pool,
            "agg": selected_agg.get(rank_pool) or "SUM",
            "direction": direction,
            "top_n": top_n,
            "rank_alias": "类内排名",
        }
    else:
        window_rank_payload = None
        if limit_match:
            limit_value = int(limit_match.group(1))
            if limit_value > 0:
                limit = min(limit_value, 1000)
                metric_candidates = numeric_ids or select_ids
                rank_pool = metric_candidates[0]
                direction = "ASC" if ("升序" in q or "从低到高" in q) else "DESC"
                order_by.append(
                    {
                        "pool_id": rank_pool,
                        "agg": selected_agg[rank_pool],
                        "direction": direction,
                    }
                )
        else:
            if any(word in q for word in ("降序", "从高到低", "最高", "最多")) and numeric_ids:
                rank_pool = numeric_ids[0]
                order_by.append(
                    {"pool_id": rank_pool, "agg": selected_agg[rank_pool], "direction": "DESC"}
                )
            elif any(word in q for word in ("升序", "从低到高", "最低", "最少")) and numeric_ids:
                rank_pool = numeric_ids[0]
                order_by.append(
                    {"pool_id": rank_pool, "agg": selected_agg[rank_pool], "direction": "ASC"}
                )

    # 7.1 同比/环比/日环比（未在复杂分析中启用）
    comparison_payload: list[dict[str, Any]] = []
    if not is_complex:
        comparison_types = _detect_comparison_types(q)
        if comparison_types and numeric_ids:
            target_pool = next(
                (
                    pid
                    for pid in numeric_ids
                    if str(catalog[pid].get("pool_kind") or "BASE").upper() != "FORMULA"
                ),
                numeric_ids[0],
            )
            target_agg = selected_agg.get(target_pool) or "SUM"
            prefix = str(catalog[target_pool].get("pool_name") or target_pool)
            for ctype in comparison_types:
                comparison_payload.append(
                    {
                        "type": ctype,
                        "pool_id": target_pool,
                        "agg": target_agg,
                        "output_mode": "RATE_AND_DIFF",
                        "alias_prefix": prefix,
                    }
                )

    # 7.2 近 N 交易日移动平均/滚动窗口
    rolling_payload: list[dict[str, Any]] = []
    if not is_complex:
        rolling_detected = _detect_rolling_spec(q, catalog, select_ids, matched)
        if rolling_detected is not None:
            metric_pool, window_size = rolling_detected
            existing_pool_ids = {item["pool_id"] for item in select_items}
            if time_pool_id and time_pool_id not in existing_pool_ids:
                select_items.append(
                    {
                        "pool_id": time_pool_id,
                        "agg": "NONE",
                        "alias": catalog[time_pool_id].get("pool_name") or time_pool_id,
                    }
                )
                existing_pool_ids.add(time_pool_id)
            if metric_pool not in existing_pool_ids:
                metric_pool_meta = catalog[metric_pool]
                select_items.append(
                    {
                        "pool_id": metric_pool,
                        "agg": _choose_agg(q, metric_pool_meta),
                        "alias": metric_pool_meta.get("pool_name") or metric_pool,
                    }
                )
                existing_pool_ids.add(metric_pool)
            rolling_payload.append(
                {
                    "pool_id": metric_pool,
                    "agg": "AVG",
                    "window_size": window_size,
                    "unit": "TRADING_DAY",
                    "alias": f"近{window_size}交易日均值",
                }
            )

    time_range_payload = _build_time_range(q, catalog)
    rule_time_range = rule_constraints.get("time_range")
    if isinstance(rule_time_range, dict) and rule_time_range.get("time_pool_id"):
        if not time_range_payload or str(time_range_payload.get("type") or "").upper() == "LATEST":
            normalized_rule_time = {
                "time_pool_id": rule_time_range.get("time_pool_id"),
                "type": str(rule_time_range.get("type") or "LATEST").upper(),
                "relative_unit": rule_time_range.get("relative_unit"),
                "relative_value": rule_time_range.get("relative_value"),
                "start_date": rule_time_range.get("start_date"),
                "end_date": rule_time_range.get("end_date"),
            }
            time_range_payload = normalized_rule_time

    # 7.3 复杂波动率归因：包装为 COMPLEX_ANALYSIS + base_fetch_dsl
    if is_complex:
        selected_pool_set = {item["pool_id"] for item in select_items}
        if time_pool_id and time_pool_id not in selected_pool_set:
            time_meta = catalog[time_pool_id]
            select_items.insert(
                0,
                {
                    "pool_id": time_pool_id,
                    "agg": "NONE",
                    "alias": time_meta.get("pool_name") or time_pool_id,
                },
            )
            selected_pool_set.add(time_pool_id)
        has_string_dim = any(
            str(catalog.get(item["pool_id"], {}).get("data_type") or "").upper() == "STRING"
            and not catalog.get(item["pool_id"], {}).get("is_time_axis")
            for item in select_items
        )
        if not has_string_dim:
            default_dim = _pick_default_dimension_pool(catalog)
            if default_dim and default_dim not in selected_pool_set:
                dim_meta = catalog[default_dim]
                select_items.append(
                    {
                        "pool_id": default_dim,
                        "agg": "NONE",
                        "alias": dim_meta.get("pool_name") or default_dim,
                    }
                )
                selected_pool_set.add(default_dim)
        has_numeric_metric = any(
            str(catalog.get(item["pool_id"], {}).get("data_type") or "").upper() == "NUMBER"
            or str(catalog.get(item["pool_id"], {}).get("pool_kind") or "BASE").upper() == "FORMULA"
            for item in select_items
        )
        if not has_numeric_metric:
            for pid, pool in catalog.items():
                if pool.get("is_time_axis"):
                    continue
                if str(pool.get("data_type") or "").upper() == "NUMBER":
                    select_items.append(
                        {
                            "pool_id": pid,
                            "agg": _choose_agg(q, pool),
                            "alias": pool.get("pool_name") or pid,
                        }
                    )
                    selected_pool_set.add(pid)
                    break
        if not time_range_payload or time_range_payload.get("type") == "LATEST":
            if time_pool_id:
                time_range_payload = {
                    "time_pool_id": time_pool_id,
                    "type": "RELATIVE",
                    "relative_unit": "TRADING_DAY",
                    "relative_value": 10,
                    "start_date": None,
                    "end_date": None,
                }
        base_fetch_dsl = QueryDSL(
            status="READY",
            select=select_items,
            time_range=time_range_payload,
            filters={"logic": "AND", "conditions": filter_conditions},
            order_by=[],
            limit=1000,
            value_grounding=grounding,
        )
        return QueryDSL(
            status="COMPLEX_ANALYSIS",
            select=[],
            analysis_plan={"objective": q, "base_fetch_dsl": base_fetch_dsl},
            value_grounding=grounding,
        )

    payload: dict[str, Any] = {
        "status": "READY",
        "clarification_msg": None,
        "select": select_items,
        "time_range": time_range_payload,
        "filters": {"logic": "AND", "conditions": filter_conditions},
        "order_by": order_by,
        "limit": limit,
        "comparisons": comparison_payload,
        "rolling": rolling_payload,
        "value_grounding": grounding,
    }
    if window_rank_payload is not None:
        payload["window_rank"] = window_rank_payload
    return _apply_time_series_guard(QueryDSL(**payload), q, catalog)


# ---------------------------------------------------------------------------
# 多轮对话：意图识别与增量 DSL 修改（Mock 确定性规则 + OpenAI 上下文透传）
# ---------------------------------------------------------------------------

_RESET_CUES = (
    "重新开始",
    "重新查询",
    "重置上下文",
    "重置",
    "清空上下文",
    "清空历史",
    "清空对话",
    "换个话题",
    "换一个话题",
    "新话题",
    "新问题",
    "新对话",
    "从头开始",
    "忘记之前",
    "忽略之前",
)
_REMOVE_CUES = (
    "剔除",
    "去掉",
    "排除",
    "不要",
    "不包含",
    "不含",
    "删除",
    "删掉",
    "去除",
    "移除",
)
_ADD_CUES = (
    "追加",
    "加上",
    "增加",
    "再加",
    "补充",
    "还要",
    "同时显示",
    "并显示",
    "再显示",
    "多显示",
    "添加",
)
_FILTER_CUES = (
    "只看",
    "仅看",
    "筛选",
    "过滤",
    "限定",
    "只保留",
    "只要",
    "其中",
)
_TIME_CUES = (
    "换成",
    "改为",
    "改成",
    "改到",
    "换时间",
    "时间改为",
    "时间换成",
    "调整为",
    "限定时间",
    "时间范围",
)
_LIMIT_CUES = (
    "只看",
    "仅看",
    "只要",
    "只取",
    "限制",
    "保留前",
    "最多显示",
    "改成前",
    "改为前",
    "换成前",
)
_SORT_CUES = ("降序", "升序", "从高到低", "从低到高", "最高", "最低")
_FOLLOWUP_PREFIXES = ("那", "还有", "另外", "顺便", "再看", "再显示")
_TIME_PATTERNS = (
    re.compile(r"\d{4}-\d{1,2}-\d{1,2}\s*(?:到|至|~|—)\s*\d{4}-\d{1,2}-\d{1,2}"),
    re.compile(r"(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d)"),
    re.compile(r"近\s*\d+\s*个?\s*交易日"),
    re.compile(r"近\s*\d+\s*天"),
    re.compile(r"近\s*\d+\s*个月"),
)


def _parse_dsl_mock(
    question: str,
    recalled_pools: list[dict[str, Any]] | None = None,
    domains: list[dict[str, Any]] | None = None,
    grounding: ValueGroundingResult | None = None,
) -> QueryDSL:
    """Mock 解析入口：在确定性 DSL 上附带四件套上下文（命中规则/分组/噪声过滤数）。"""
    dsl = _parse_dsl_mock_impl(
        question, recalled_pools, domains=domains, grounding=grounding
    )
    q = str(question or "").strip()
    context_pools = (
        recalled_pools
        if recalled_pools is not None
        else list(recall_service.get_catalog().values())
    )
    try:
        context = recall_service.resolve_quad_context(q, context_pools, domains)
    except Exception:  # noqa: BLE001 - 四件套上下文失败不影响主解析结果
        context = {
            "triggered_rules": [],
            "matched_field_groups": [],
            "filtered_noise_count": recall_service.noise_count(),
        }
    dsl.triggered_rules = list(context.get("triggered_rules") or [])
    dsl.matched_field_groups = list(context.get("matched_field_groups") or [])
    dsl.filtered_noise_count = int(context.get("filtered_noise_count") or 0)
    return dsl


def _normalize_previous_dsl(previous_dsl: Any) -> dict[str, Any] | None:
    """将传入的上一轮 DSL 规范为 JSON 字典；非法输入按无上下文处理。"""
    if previous_dsl is None:
        return None
    payload = previous_dsl
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if not isinstance(payload, dict):
        return None
    try:
        return QueryDSL.model_validate(payload).model_dump(mode="json")
    except Exception:  # noqa: BLE001 - 非法历史上下文不得污染本轮解析
        return None


def _previous_pool_ids(previous_dsl: dict[str, Any] | None) -> set[str]:
    if not previous_dsl:
        return set()
    try:
        return set(QueryDSL.model_validate(previous_dsl).collect_pool_ids())
    except Exception:  # noqa: BLE001
        return set()


def _catalog_for_turn(
    recalled_pools: list[dict[str, Any]] | None,
    previous_dsl: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """多轮修改使用全量内存目录，并合并本轮召回与上一轮涉及的语义字段。"""
    catalog = recall_service.get_catalog()
    for pool in recalled_pools or []:
        pool_id = str(pool.get("pool_id") or "")
        if pool_id and pool_id not in catalog:
            catalog[pool_id] = recall_service.normalize_pool(pool)
    for pool_id in _previous_pool_ids(previous_dsl):
        if pool_id not in catalog:
            catalog[pool_id] = {
                "pool_id": pool_id,
                "pool_name": pool_id,
                "pool_desc": "",
                "data_type": "STRING",
                "unit": None,
                "lock_level": "SOFT",
                "is_time_axis": False,
                "synonyms": [],
                "enum_values": None,
                "domain_id": "",
                "pool_kind": "BASE",
                "formula_expr": None,
                "formula_deps": [],
                "additivity": "ADDITIVE",
                "entity_index_key": None,
                "status": "ACTIVE",
            }
    return catalog


def _merge_recalled_pools(
    recalled_pools: list[dict[str, Any]] | None,
    previous_dsl: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """为 OpenAI 动态 Schema 合并上一轮语义字段，避免增量修改被当前召回裁剪。"""
    merged = [copy.deepcopy(pool) for pool in (recalled_pools or [])]
    seen = {str(pool.get("pool_id") or "") for pool in merged}
    catalog = _catalog_for_turn(recalled_pools, previous_dsl)
    for pool_id in _previous_pool_ids(previous_dsl):
        if pool_id in seen or pool_id not in catalog:
            continue
        merged.append(copy.deepcopy(catalog[pool_id]))
        seen.add(pool_id)
    return merged


def _merge_pool_lists(
    *groups: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """按 pool_id 去重合并多组召回语义字段（保留先出现顺序）。"""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        for pool in group or []:
            if not isinstance(pool, dict):
                continue
            pool_id = str(pool.get("pool_id") or "")
            if not pool_id or pool_id in seen:
                continue
            seen.add(pool_id)
            merged.append(copy.deepcopy(pool))
    return merged


_GROUP_QUERY_RE = re.compile(
    r"按\s*([^，,。；;\s]{1,20}?)\s*(?:分组|汇总|分类汇总|分类|聚合)"
)


def _resolve_group_pool_id(
    question: str, catalog: dict[str, dict[str, Any]]
) -> tuple[str | None, str]:
    match = _GROUP_QUERY_RE.search(question or "")
    if not match:
        return None, ""
    phrase = match.group(1).strip()
    if not phrase:
        return None, ""
    best: tuple[int, int, str] | None = None
    matched_pool: dict[str, Any] | None = None
    for pool_id, pool in catalog.items():
        if pool.get("is_time_axis"):
            continue
        terms = [str(pool.get("pool_name") or "").strip()]
        terms.extend(str(item).strip() for item in pool.get("synonyms") or [])
        for term in terms:
            if not term:
                continue
            if term == phrase:
                score = (3, len(term))
            elif term in phrase or phrase in term:
                score = (2, min(len(term), len(phrase)))
            else:
                continue
            key = (score[0], score[1], pool_id)
            if best is None or key > best:
                best = key
                matched_pool = pool
    if matched_pool is None:
        return None, phrase
    return str(matched_pool.get("pool_id") or ""), str(
        matched_pool.get("pool_name") or phrase
    )


def _build_alternative_interpretations(
    question: str,
    dsl: QueryDSL,
    catalog: dict[str, dict[str, Any]],
) -> list[AlternativeInterpretation]:
    """软歧义备选口径：分组查询时额外提供“移除明细列按分组汇总”的可切换 DSL。"""
    if not question or str(dsl.status) != "READY":
        return []
    group_pool_id, group_name = _resolve_group_pool_id(question, catalog)
    if not group_pool_id:
        return []
    select_items = list(dsl.select or [])
    group_item = next(
        (item for item in select_items if item.pool_id == group_pool_id), None
    )
    if group_item is None:
        return []

    detail_items: list[Any] = []
    metric_items: list[Any] = []
    for item in select_items:
        if item.pool_id == group_pool_id:
            continue
        pool = catalog.get(item.pool_id) or {}
        data_type = str(pool.get("data_type") or "").upper()
        pool_kind = str(pool.get("pool_kind") or "BASE").upper()
        if data_type == "NUMBER" or pool_kind == "FORMULA":
            metric_items.append(item)
        elif data_type == "STRING" and not pool.get("is_time_axis"):
            detail_items.append(item)
    if not detail_items or not metric_items:
        return []

    def _name(item: Any) -> str:
        pool = catalog.get(item.pool_id) or {}
        return str(pool.get("pool_name") or item.alias or item.pool_id)

    removed_names = [_name(item) for item in detail_items]
    metric_names = [_name(item) for item in metric_items]
    allowed_ids = {group_pool_id} | {item.pool_id for item in metric_items}
    alt_payload = dsl.model_dump(mode="json")
    alt_payload["select"] = [group_item.model_dump(mode="json")] + [
        item.model_dump(mode="json") for item in metric_items
    ]
    alt_payload["order_by"] = [
        item
        for item in alt_payload.get("order_by") or []
        if str(item.get("pool_id") or "") in allowed_ids
    ]
    if isinstance(alt_payload.get("window_rank"), dict):
        window_rank = alt_payload["window_rank"]
        referenced = set(window_rank.get("partition_by") or []) | {
            str(window_rank.get("order_by_pool_id") or "")
        }
        if not referenced <= allowed_ids:
            alt_payload["window_rank"] = None
    alt_payload["rolling"] = [
        spec
        for spec in alt_payload.get("rolling") or []
        if str(spec.get("pool_id") or "") in allowed_ids
    ]
    alt_payload["status"] = "READY"
    alt_payload["alternative_interpretations"] = []
    try:
        alt_dsl = QueryDSL.model_validate(alt_payload)
    except Exception:  # noqa: BLE001 - 备选口径不合法时不影响主口径
        return []

    comparison_types = [
        str(item.get("type") or "").upper()
        for item in alt_payload.get("comparisons") or []
        if isinstance(item, dict)
    ]
    label_suffix = ""
    comparison_text = ""
    if comparison_types:
        labels: list[str] = []
        for ctype in comparison_types:
            text = {"MOM": "环比", "YOY": "同比", "DOD": "日环比"}.get(ctype, ctype)
            if text and text not in labels:
                labels.append(text)
        label_suffix = f"看{'/'.join(labels)}"
        comparison_text = "并计算" + "、".join(f"{label}变化" for label in labels)
    label = f"切换为按{group_name}汇总{label_suffix}"
    description = (
        f"移除{'、'.join(removed_names)}明细列，按{group_name}汇总"
        f"{'、'.join(metric_names)}{comparison_text}"
    )
    return [
        AlternativeInterpretation(
            label=label,
            description=description,
            dsl=alt_dsl,
        )
    ]


def _finalize_turn_result(
    result: ParseDslTurnResult,
    rewritten_question: str,
    recalled_pools: list[dict[str, Any]] | None,
    previous_payload: dict[str, Any] | None,
) -> ParseDslTurnResult:
    """统一挂载 rewritten_question 与软歧义备选口径到结果及 DSL 模型。"""
    rewritten = str(rewritten_question or "").strip() or result.rewritten_question or ""
    catalog = _catalog_for_turn(recalled_pools, previous_payload)
    alternatives = _build_alternative_interpretations(rewritten, result.dsl, catalog)
    result.rewritten_question = rewritten
    result.alternative_interpretations = alternatives
    result.dsl.rewritten_question = rewritten
    result.dsl.alternative_interpretations = list(alternatives)
    return result


_CLAUSE_SEPARATORS = "，,。；;！!？?\n"


def _enum_mentions_with_polarity(
    question: str, pool: dict[str, Any]
) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """按子句极性提取问句中的枚举标签，返回 (正向命中, 负向命中) 列表。

    - 标签取自语义字段 metadata.enum_values 的键（不写死业务词表）；
    - 负向判定：标签所在子句（以标点切分）中，标签之前出现剔除/排除类提示词；
    - 其余一律视为正向命中。
    """
    enum_values = pool.get("enum_values")
    if not isinstance(enum_values, dict):
        return [], []
    positive: list[tuple[int, str]] = []
    negative: list[tuple[int, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_label in enum_values.keys():
        label = str(raw_label).strip()
        if not label:
            continue
        candidates = [label]
        if label.endswith("类") and len(label) > 1:
            candidates.append(label[:-1])
        for candidate in candidates:
            start = 0
            while True:
                position = question.find(candidate, start)
                if position < 0:
                    break
                start = position + len(candidate)
                prefix = question[:position]
                cut = max(prefix.rfind(sep) for sep in _CLAUSE_SEPARATORS)
                clause_prefix = prefix[cut + 1 :]
                polarity = (
                    "neg"
                    if any(cue in clause_prefix for cue in _REMOVE_CUES)
                    else "pos"
                )
                key = (polarity, label)
                if key in seen:
                    continue
                seen.add(key)
                (negative if polarity == "neg" else positive).append((position, label))
    positive.sort(key=lambda item: (item[0], item[1]))
    negative.sort(key=lambda item: (item[0], item[1]))
    return positive, negative


def _enum_labels_in_question(
    question: str, pool: dict[str, Any]
) -> list[str]:
    enum_values = pool.get("enum_values")
    if not isinstance(enum_values, dict):
        return []
    matched: list[tuple[int, str]] = []
    for raw_label in enum_values.keys():
        label = str(raw_label).strip()
        if not label:
            continue
        candidates = [label]
        if label.endswith("类") and len(label) > 1:
            candidates.append(label[:-1])
        positions = [question.find(candidate) for candidate in candidates]
        position = next((pos for pos in positions if pos >= 0), -1)
        if position >= 0:
            matched.append((position, label))
    matched.sort(key=lambda item: (item[0], item[1]))
    return [label for _, label in matched]


def _time_expression_present(question: str) -> bool:
    return any(pattern.search(question) is not None for pattern in _TIME_PATTERNS)


def _first_metric_select(
    payload: dict[str, Any], catalog: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    for item in payload.get("select") or []:
        if not isinstance(item, dict):
            continue
        pool = catalog.get(str(item.get("pool_id") or "")) or {}
        if str(pool.get("data_type") or "").upper() == "NUMBER" or str(
            pool.get("pool_kind") or ""
        ).upper() == "FORMULA":
            return item
    return None


def _find_condition_index(
    conditions: list[dict[str, Any]], pool_id: str
) -> int | None:
    for index, condition in enumerate(conditions):
        if isinstance(condition, dict) and str(condition.get("pool_id") or "") == pool_id:
            return index
    return None


def _apply_enum_followup(
    payload: dict[str, Any],
    question: str,
    catalog: dict[str, dict[str, Any]],
) -> list[str]:
    """根据问句中的枚举值执行剔除/筛选，保留上一轮其余条件。"""
    notes: list[str] = []
    filters = payload.setdefault("filters", {"logic": "AND", "conditions": []})
    conditions = filters.setdefault("conditions", [])
    remove_intent = any(cue in question for cue in _REMOVE_CUES)
    filter_intent = any(cue in question for cue in _FILTER_CUES)
    if not (remove_intent or filter_intent):
        return notes

    for pool_id, pool in catalog.items():
        labels = _enum_labels_in_question(question, pool)
        if not labels:
            continue
        pool_name = str(pool.get("pool_name") or pool_id)
        index = _find_condition_index(conditions, pool_id)
        if remove_intent:
            if index is None:
                conditions.append(
                    {
                        "pool_id": pool_id,
                        "agg": "NONE",
                        "op": "NOT_IN",
                        "value": list(labels),
                    }
                )
            else:
                condition = conditions[index]
                op = str(condition.get("op") or "").upper()
                values = [str(item) for item in (condition.get("value") or [])]
                if op in {"EQ", "IN"}:
                    remaining = [item for item in values if item not in labels]
                    if len(remaining) == len(values):
                        conditions.append(
                            {
                                "pool_id": pool_id,
                                "agg": "NONE",
                                "op": "NOT_IN",
                                "value": list(labels),
                            }
                        )
                    elif remaining:
                        condition["op"] = "EQ" if len(remaining) == 1 else "IN"
                        condition["value"] = remaining
                    else:
                        # 保留原范围并追加排除条件，确保语义为“原范围 - 剔除值”
                        conditions.append(
                            {
                                "pool_id": pool_id,
                                "agg": "NONE",
                                "op": "NOT_IN",
                                "value": list(labels),
                            }
                        )
                else:
                    merged = list(dict.fromkeys(values + labels))
                    condition["op"] = "NOT_IN"
                    condition["value"] = merged
            notes.append(f"剔除条件：{pool_name} 排除 {'、'.join(labels)}")
            continue

        op = "EQ" if len(labels) == 1 else "IN"
        new_condition = {
            "pool_id": pool_id,
            "agg": "NONE",
            "op": op,
            "value": list(labels),
        }
        if index is None:
            conditions.append(new_condition)
        else:
            conditions[index] = new_condition
        notes.append(f"新增筛选条件：{pool_name} {'、'.join(labels)}")
    return notes


def _apply_mock_followup(
    question: str,
    previous_dsl: dict[str, Any],
    recalled_pools: list[dict[str, Any]] | None,
    domains: list[dict[str, Any]] | None,
) -> tuple[QueryDSL, list[str]]:
    """在上一轮 DSL 基础上执行确定性增量修改（保留全部未提及条件）。"""
    payload = copy.deepcopy(previous_dsl)
    catalog = _catalog_for_turn(recalled_pools, previous_dsl)
    notes: list[str] = []
    changed = False

    # 1) 时间范围切换（仅在明确换时间/时间表达式时生效）
    time_intent = any(cue in question for cue in _TIME_CUES) or (
        _time_expression_present(question)
        and any(cue in question for cue in ("只看", "仅看", "只要", "限定", "限制"))
    )
    if time_intent:
        previous_time = payload.get("time_range") or {}
        time_pool_id = str(previous_time.get("time_pool_id") or "") or _find_time_pool(catalog)
        if time_pool_id:
            temp_catalog = dict(catalog)
            temp_catalog.setdefault(
                time_pool_id,
                {"pool_id": time_pool_id, "is_time_axis": True},
            )
            new_time = _build_time_range(question, temp_catalog)
            if new_time is not None:
                new_time["time_pool_id"] = time_pool_id
                if new_time != previous_time:
                    payload["time_range"] = new_time
                    changed = True
                    notes.append(
                        f"更新时间范围为 {new_time.get('type')}"
                        + (
                            f"（{new_time.get('start_date')} ~ {new_time.get('end_date')}）"
                            if new_time.get("start_date") and new_time.get("end_date")
                            else ""
                        )
                    )

    # 2) 枚举筛选 / 剔除
    enum_notes = _apply_enum_followup(payload, question, catalog)
    if enum_notes:
        changed = True
        notes.extend(enum_notes)

    # 3) 追加字段（追加/加上/再显示，或“那…呢”类上下文追问）
    matched = _match_terms(question, catalog)
    add_intent = any(cue in question for cue in _ADD_CUES) or (
        bool(matched)
        and (
            question.startswith(_FOLLOWUP_PREFIXES)
            or question.endswith("呢")
        )
    )
    if add_intent:
        existing_ids = {
            str(item.get("pool_id") or "")
            for item in (payload.get("select") or [])
            if isinstance(item, dict)
        }
        for pool_id, (position, _term) in sorted(
            matched.items(), key=lambda item: (item[1][0], item[0])
        ):
            if pool_id in existing_ids:
                continue
            pool = catalog[pool_id]
            payload.setdefault("select", []).append(
                {
                    "pool_id": pool_id,
                    "agg": _choose_agg(question, pool),
                    "alias": pool.get("pool_name") or pool_id,
                }
            )
            existing_ids.add(pool_id)
            changed = True
            notes.append(f"追加字段：{pool.get('pool_name') or pool_id}")

    # 4) TopN / LIMIT（兼容“前 3 / 前3 / top 3 / top3”写法）
    limit_match = re.search(r"(?:前|top)\s*(\d+)", question, flags=re.IGNORECASE)
    limit_intent = bool(limit_match) and (
        any(cue in question for cue in _LIMIT_CUES)
        or question.strip().lower().startswith(("前", "top"))
        or any(cue in question for cue in ("改成", "改为", "换成"))
    )
    if limit_intent and limit_match:
        limit_value = min(max(int(limit_match.group(1)), 1), 1000)
        payload["limit"] = limit_value
        if not payload.get("order_by"):
            metric = _first_metric_select(payload, catalog)
            if metric is not None:
                payload["order_by"] = [
                    {
                        "pool_id": metric["pool_id"],
                        "agg": metric.get("agg") or "NONE",
                        "direction": "ASC"
                        if any(cue in question for cue in ("升序", "从低到高", "最低"))
                        else "DESC",
                    }
                ]
        changed = True
        notes.append(f"限制结果为前 {limit_value} 条")

    # 5) 排序方向调整
    if any(cue in question for cue in _SORT_CUES):
        metric = _first_metric_select(payload, catalog)
        if metric is not None:
            direction = (
                "ASC"
                if any(cue in question for cue in ("升序", "从低到高", "最低"))
                else "DESC"
            )
            order_by = list(payload.get("order_by") or [])
            updated = False
            for item in order_by:
                if str(item.get("pool_id") or "") == str(metric.get("pool_id") or ""):
                    item["direction"] = direction
                    item["agg"] = metric.get("agg") or item.get("agg") or "NONE"
                    updated = True
                    break
            if not updated:
                order_by.append(
                    {
                        "pool_id": metric["pool_id"],
                        "agg": metric.get("agg") or "NONE",
                        "direction": direction,
                    }
                )
            payload["order_by"] = order_by
            changed = True
            notes.append(f"调整排序方向为 {direction}")

    # 6) 分组与同比/环比变化（上下文改写后的复合追问）
    group_cues = ("分组", "汇总", "分类汇总", "聚合")
    comparison_types = _detect_comparison_types(question)
    if any(cue in question for cue in group_cues) or comparison_types:
        select_list = payload.setdefault("select", [])
        existing_select_ids = {
            str(item.get("pool_id") or "")
            for item in select_list
            if isinstance(item, dict)
        }
        if any(cue in question for cue in group_cues):
            matched_group = _match_terms(question, catalog)
            group_ids: list[str] = []
            for pool_id, (_position, _term) in matched_group.items():
                pool = catalog.get(pool_id) or {}
                if pool.get("is_time_axis"):
                    continue
                if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
                    continue
                if str(pool.get("data_type") or "").upper() in {"NUMBER", "DATE"}:
                    continue
                group_ids.append(pool_id)
            if not group_ids:
                resolved_id, _ = _resolve_group_pool_id(question, catalog)
                if resolved_id:
                    group_ids.append(resolved_id)
            group_ids.sort(
                key=lambda pid: (matched_group.get(pid, (999, ""))[0], pid)
            )
            for pool_id in group_ids:
                if pool_id in existing_select_ids:
                    continue
                pool = catalog.get(pool_id) or {}
                select_list.insert(
                    0,
                    {
                        "pool_id": pool_id,
                        "agg": "NONE",
                        "alias": pool.get("pool_name") or pool_id,
                    },
                )
                existing_select_ids.add(pool_id)
                changed = True
                notes.append(f"按{pool.get('pool_name') or pool_id}分组")
        if comparison_types:
            metric_items: list[dict[str, Any]] = []
            for item in select_list:
                if not isinstance(item, dict):
                    continue
                pool = catalog.get(str(item.get("pool_id") or "")) or {}
                if (
                    str(pool.get("data_type") or "").upper() == "NUMBER"
                    or str(pool.get("pool_kind") or "BASE").upper() == "FORMULA"
                ):
                    metric_items.append(item)
            if metric_items:
                target_item = next(
                    (
                        item
                        for item in metric_items
                        if str(
                            (
                                catalog.get(str(item.get("pool_id") or "")) or {}
                            ).get("pool_kind")
                            or "BASE"
                        ).upper()
                        != "FORMULA"
                    ),
                    metric_items[0],
                )
                target_pool = str(target_item.get("pool_id") or "")
                target_agg = str(target_item.get("agg") or "SUM")
                target_pool_meta = catalog.get(target_pool) or {}
                prefix = str(
                    target_pool_meta.get("pool_name") or target_pool
                )
                comparison_list = [
                    item
                    for item in payload.get("comparisons") or []
                    if isinstance(item, dict)
                ]
                existing_pairs = {
                    (
                        str(item.get("type") or "").upper(),
                        str(item.get("pool_id") or ""),
                    )
                    for item in comparison_list
                }
                label_map = {"YOY": "同比", "MOM": "环比", "DOD": "日环比"}
                for ctype in comparison_types:
                    if (ctype, target_pool) in existing_pairs:
                        continue
                    comparison_list.append(
                        {
                            "type": ctype,
                            "pool_id": target_pool,
                            "agg": target_agg,
                            "output_mode": "RATE_AND_DIFF",
                            "alias_prefix": prefix,
                        }
                    )
                    changed = True
                    notes.append(f"新增{label_map.get(ctype, ctype)}变化")
                payload["comparisons"] = comparison_list

    if not changed:
        raise ValueError("未能从问句识别可执行的增量修改")

    try:
        dsl = QueryDSL.model_validate(payload)
    except Exception as exc:  # noqa: BLE001 - 交由上层回退 NEW_QUERY
        raise ValueError(f"增量 DSL 校验失败：{exc}") from exc
    allowed_ids = set(catalog.keys()) | _previous_pool_ids(previous_dsl)
    unknown = [pool_id for pool_id in dsl.collect_pool_ids() if pool_id not in allowed_ids]
    if unknown:
        raise ValueError(f"增量 DSL 引用了未知语义字段：{unknown}")
    return dsl, notes


def _classify_mock_intent(
    question: str,
    previous_dsl: dict[str, Any] | None,
    recalled_pools: list[dict[str, Any]] | None,
    domains: list[dict[str, Any]] | None,
) -> str:
    """根据问句与上一轮上下文判定 NEW_QUERY / MODIFY_PREVIOUS / RESET_CONTEXT。"""
    q = (question or "").strip()
    if previous_dsl is None:
        return "NEW_QUERY"
    if any(cue in q for cue in _RESET_CUES):
        return "RESET_CONTEXT"
    strong_cues = (
        _REMOVE_CUES
        + _ADD_CUES
        + _FILTER_CUES
        + _TIME_CUES
        + _LIMIT_CUES
        + _SORT_CUES
    )
    if any(cue in q for cue in strong_cues):
        return "MODIFY_PREVIOUS"
    catalog = _catalog_for_turn(recalled_pools, previous_dsl)
    matched = _match_terms(q, catalog)
    if matched and (q.startswith(_FOLLOWUP_PREFIXES) or q.endswith("呢")):
        return "MODIFY_PREVIOUS"
    fresh = _parse_dsl_mock(q, recalled_pools, domains=domains)
    if fresh.status == "READY":
        return "NEW_QUERY"
    if matched or any(_enum_labels_in_question(q, pool) for pool in catalog.values()):
        return "MODIFY_PREVIOUS"
    return "NEW_QUERY"


def _with_grounding(
    result: ParseDslTurnResult,
    grounding: ValueGroundingResult | None,
) -> ParseDslTurnResult:
    """将值级锚定结果与角色澄清选项统一挂载到本轮解析结果。"""
    if grounding is None:
        return result
    result.value_grounding = grounding
    if result.dsl.value_grounding is None:
        result.dsl.value_grounding = grounding
    if not result.role_options and result.dsl.role_options:
        result.role_options = list(result.dsl.role_options)
    if result.entity_value is None:
        result.entity_value = result.dsl.entity_value
    return result


async def _parse_dsl_with_intent_core(
    question: str,
    recalled_pools: list[dict[str, Any]] | None = None,
    domains: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    previous_dsl: Any = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    _route: dict[str, Any] | None = None,
    _prompt_mode: str | None = None,
    _telemetry_out: dict[str, Any] | None = None,
    _rewrite_result: Any = None,
) -> ParseDslTurnResult:
    """多轮语义解析核心逻辑（不含模型/Token 遥测封装）。"""
    q = (question or "").strip()
    if not q:
        return ParseDslTurnResult(
            dsl=QueryDSL(
                status="NEED_CLARIFICATION",
                clarification_msg="请输入您想查询的业务问题。",
            ),
            intent_type="NEW_QUERY",
            change_notes=[],
        )
    previous_payload = _normalize_previous_dsl(previous_dsl)
    grounding = value_grounding_service.ground_question(q)
    grounding = value_grounding_service.apply_history_constraints(
        grounding, previous_payload
    )
    role_clarification = value_grounding_service.get_role_clarification(grounding)
    if role_clarification is not None:
        clarification_dsl = QueryDSL(
            status="NEED_ROLE_CLARIFICATION",
            clarification_msg=str(role_clarification.get("message") or ""),
            entity_value=str(role_clarification.get("entity_value") or ""),
            role_options=list(role_clarification.get("role_options") or []),
            value_grounding=grounding,
        )
        return ParseDslTurnResult(
            dsl=clarification_dsl,
            intent_type="NEW_QUERY",
            change_notes=[
                "识别到多角色主数据主体且问句缺少角色线索，返回角色消歧澄清选项"
            ],
            value_grounding=grounding,
            role_options=list(clarification_dsl.role_options),
            entity_value=clarification_dsl.entity_value,
        )
    rewrite_result = _rewrite_result or await rewrite_service.rewrite_question(
        q,
        previous_dsl=previous_payload,
        previous_question=previous_question,
        history_brief=history_brief,
        recalled_pools=recalled_pools,
    )
    rewritten_q = str(rewrite_result.rewritten_question or "").strip() or q
    intent = str(rewrite_result.intent_type or "NEW_QUERY").strip().upper()
    if intent not in {"NEW_QUERY", "MODIFY_PREVIOUS", "RESET_CONTEXT"}:
        intent = "NEW_QUERY"

    # 将 rewritten_question 送入 recall_service 做完整指标召回，补齐上一轮语义字段
    if intent == "MODIFY_PREVIOUS" and rewritten_q != q:
        rewritten_domains = recall_service.match_domains(rewritten_q)
        if rewritten_domains:
            domains = rewritten_domains
        rewritten_recalled = recall_service.recall_pools(
            rewritten_q, top_k=15, domains=domains
        )
        recalled_pools = _merge_pool_lists(recalled_pools, rewritten_recalled)
        if few_shots is None:
            few_shots = recall_service.recall_few_shots(
                rewritten_q, domains=domains, top_k=3
            )

    degraded_q = rewritten_q if intent == "MODIFY_PREVIOUS" else q
    degraded_dsl = _build_maintenance_degraded_dsl(degraded_q)
    if degraded_dsl is not None:
        return _with_grounding(
            ParseDslTurnResult(
                dsl=degraded_dsl,
                intent_type="NEW_QUERY",
                change_notes=["命中已熔断语义字段，返回 MAINTENANCE_DEGRADED 维护降级提示"],
            ),
            grounding,
        )
    if domains is None:
        domains = recall_service.match_domains(degraded_q)
    if recalled_pools is None:
        recalled_pools = recall_service.recall_pools(
            degraded_q, top_k=15, domains=domains
        )
    if few_shots is None:
        few_shots = recall_service.recall_few_shots(
            degraded_q, domains=domains, top_k=3
        )

    settings = get_settings()
    route_eff = _route or model_router.select_route(
        degraded_q, domains=domains, routing_key=degraded_q
    )
    prompt_mode_eff = str(
        _prompt_mode or route_eff.get("prompt_mode") or "FULL"
    ).upper()

    if settings.LLM_MODE == "openai":
        turn_recalled = _merge_recalled_pools(recalled_pools, previous_payload)
        if intent == "MODIFY_PREVIOUS" and previous_payload is not None:
            # 短指令追问（剔除/追加/筛选/时间/TopN）优先走确定性规则，避免模型输出抖动；
            # 未命中的复杂增量再交由 OpenAI 处理。
            try:
                dsl, notes = _apply_mock_followup(
                    q, previous_payload, recalled_pools, domains
                )
                return _with_grounding(
                    ParseDslTurnResult(
                        dsl=dsl,
                        intent_type="MODIFY_PREVIOUS",
                        change_notes=notes or ["基于上一轮 DSL 增量修改"],
                    ),
                    grounding,
                )
            except Exception as exc:  # noqa: BLE001 - 未命中确定性规则时继续调用模型
                logger.debug("确定性增量解析未命中，转交 OpenAI：%s", exc)
            try:
                dsl = await _parse_dsl_with_openai(
                    q,
                    turn_recalled,
                    domains=domains,
                    few_shots=few_shots,
                    previous_dsl=previous_payload,
                    previous_question=previous_question,
                    history_brief=history_brief,
                    prompt_mode=prompt_mode_eff,
                    route=route_eff,
                    telemetry_out=_telemetry_out,
                    value_grounding=grounding,
                )
                allowed_ids = {
                    str(pool.get("pool_id") or "") for pool in turn_recalled
                } | _previous_pool_ids(previous_payload)
                unknown = [
                    pool_id
                    for pool_id in dsl.collect_pool_ids()
                    if pool_id not in allowed_ids
                ]
                if unknown:
                    raise ValueError(f"增量 DSL 引用了未知语义字段：{unknown}")
                if dsl.status != "READY":
                    raise ValueError(f"模型增量解析未返回 READY 状态：{dsl.status}")
                return _with_grounding(
                    ParseDslTurnResult(
                        dsl=dsl,
                        intent_type="MODIFY_PREVIOUS",
                        change_notes=["基于上一轮 DSL 增量修改"],
                    ),
                    grounding,
                )
            except Exception as exc:  # noqa: BLE001 - 增量失败回退单轮新查询
                logger.warning("OpenAI 增量 DSL 修改失败，回退 NEW_QUERY：%s", exc)
                intent = "NEW_QUERY"
        dsl = await _parse_dsl_with_openai(
            q,
            recalled_pools,
            domains=domains,
            few_shots=few_shots,
            previous_dsl=None,
            previous_question=None,
            history_brief=history_brief,
            prompt_mode=prompt_mode_eff,
            route=route_eff,
            telemetry_out=_telemetry_out,
            value_grounding=grounding,
        )
        return _with_grounding(
            ParseDslTurnResult(
                dsl=dsl,
                intent_type=intent,
                change_notes=["已重置上下文，开启新查询"]
                if intent == "RESET_CONTEXT"
                else [],
            ),
            grounding,
        )

    if intent == "RESET_CONTEXT":
        return _with_grounding(
            ParseDslTurnResult(
                dsl=_parse_dsl_mock(
                    q, recalled_pools, domains=domains, grounding=grounding
                ),
                intent_type="RESET_CONTEXT",
                change_notes=["已重置上下文，开启新查询"],
            ),
            grounding,
        )
    if intent == "MODIFY_PREVIOUS" and previous_payload is not None:
        try:
            dsl, notes = _apply_mock_followup(
                q, previous_payload, recalled_pools, domains
            )
            return _with_grounding(
                ParseDslTurnResult(
                    dsl=dsl,
                    intent_type="MODIFY_PREVIOUS",
                    change_notes=notes or ["基于上一轮 DSL 增量修改"],
                ),
                grounding,
            )
        except Exception as exc:  # noqa: BLE001 - 异常回退单轮 NEW_QUERY
            logger.warning("Mock 增量 DSL 修改失败，回退 NEW_QUERY：%s", exc)
            return _with_grounding(
                ParseDslTurnResult(
                    dsl=_parse_dsl_mock(
                        q, recalled_pools, domains=domains, grounding=grounding
                    ),
                    intent_type="NEW_QUERY",
                    change_notes=["增量修改无法解析，已回退单轮新查询"],
                ),
                grounding,
            )
    return _with_grounding(
        ParseDslTurnResult(
            dsl=_parse_dsl_mock(
                q, recalled_pools, domains=domains, grounding=grounding
            ),
            intent_type="NEW_QUERY",
            change_notes=[],
        ),
        grounding,
    )


def _dsl_payload_key(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _call_parse_dsl_mock(
    question: str,
    recalled_pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None,
    grounding: ValueGroundingResult | None,
) -> QueryDSL:
    kwargs: dict[str, Any] = {}
    try:
        params = inspect.signature(_parse_dsl_mock).parameters
        accepts_var_kw = any(
            item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
        )
        if accepts_var_kw or "domains" in params:
            kwargs["domains"] = domains
        if accepts_var_kw or "grounding" in params:
            kwargs["grounding"] = grounding
    except (TypeError, ValueError):
        kwargs = {"domains": domains, "grounding": grounding}
    return _parse_dsl_mock(question, recalled_pools, **kwargs)


def _dsl_drift_index() -> int | None:
    if MOCK_DSL_DRIFT_VOTE_INDEX is not None:
        return int(MOCK_DSL_DRIFT_VOTE_INDEX)
    raw = str(os.getenv("S2SQL_MOCK_DSL_DRIFT_VOTE_INDEX", "") or "").strip()
    if raw.isdigit():
        return int(raw)
    if str(os.getenv("S2SQL_MOCK_DRIFT", "") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return 1
    return None


def _apply_dsl_drift_hook(
    vote_index: int, payload: dict[str, Any]
) -> dict[str, Any]:
    index = _dsl_drift_index()
    hook = MOCK_DSL_DRIFT_HOOK
    if index is None and hook is None:
        return payload
    target_index = index if index is not None else 1
    if vote_index != target_index:
        return payload
    if hook is not None:
        try:
            mutated = hook(vote_index, copy.deepcopy(payload))
            if isinstance(mutated, dict):
                return mutated
        except Exception as exc:  # noqa: BLE001 - 仿真钩子异常不阻断投票
            logger.warning("Mock DSL 投票漂移钩子执行失败：%s", exc)
    mutated = copy.deepcopy(payload)
    try:
        mutated["limit"] = int(mutated.get("limit") or 1000) + 1
    except (TypeError, ValueError):
        mutated["limit"] = 1001
    return mutated


async def _generate_dsl_vote_payload(
    question: str,
    recalled_pools: list[dict[str, Any]],
    *,
    domains: list[dict[str, Any]] | None,
    few_shots: list[dict[str, Any]] | None,
    previous_payload: dict[str, Any] | None,
    previous_question: str | None,
    history_brief: Any,
    grounding: ValueGroundingResult | None,
    route: dict[str, Any],
    prompt_mode: str,
    vote_index: int,
    telemetry_out: dict[str, Any] | None = None,
    followup_mode: bool = False,
) -> dict[str, Any] | None:
    settings = get_settings()
    try:
        await asyncio.sleep(0)
        if settings.LLM_MODE == "openai":
            dsl = await _parse_dsl_with_openai(
                question,
                recalled_pools,
                domains=domains,
                few_shots=few_shots,
                previous_dsl=previous_payload,
                previous_question=previous_question,
                history_brief=history_brief,
                prompt_mode=prompt_mode,
                route=route,
                telemetry_out=telemetry_out,
                value_grounding=grounding,
            )
        elif followup_mode and previous_payload is not None:
            try:
                dsl, _notes = _apply_mock_followup(
                    question, previous_payload, recalled_pools, domains
                )
            except Exception:  # noqa: BLE001 - 增量规则未命中时回退单轮 Mock 解析
                dsl = _call_parse_dsl_mock(
                    question, recalled_pools, domains, grounding
                )
        else:
            dsl = _call_parse_dsl_mock(question, recalled_pools, domains, grounding)
        payload = dsl.model_dump(mode="json")
        return _apply_dsl_drift_hook(vote_index, payload)
    except Exception as exc:  # noqa: BLE001 - 单路失败计入总票数但不产出有效票
        logger.warning("DSL 第 %s 路投票生成失败：%s", vote_index, exc)
        return None


async def _apply_dsl_consensus(
    result: ParseDslTurnResult,
    question: str,
    recalled_pools: list[dict[str, Any]],
    *,
    domains: list[dict[str, Any]] | None,
    few_shots: list[dict[str, Any]] | None,
    previous_payload: dict[str, Any] | None,
    previous_question: str | None,
    history_brief: Any,
    grounding: ValueGroundingResult | None,
    route: dict[str, Any],
    prompt_mode: str,
    sc_votes: int,
    telemetry_out: dict[str, Any] | None = None,
) -> None:
    """DSL 引擎多路规范化共识投票（A2 对照组）：max_votes / total_votes。"""
    vote_count = max(2, int(sc_votes or 1))
    followup_mode = str(getattr(result, "intent_type", "") or "").upper() == "MODIFY_PREVIOUS"
    payloads: list[dict[str, Any] | None] = [
        _apply_dsl_drift_hook(0, result.dsl.model_dump(mode="json"))
    ]
    if vote_count > 1:
        extra = await asyncio.gather(
            *[
                _generate_dsl_vote_payload(
                    question,
                    recalled_pools,
                    domains=domains,
                    few_shots=few_shots,
                    previous_payload=previous_payload,
                    previous_question=previous_question,
                    history_brief=history_brief,
                    grounding=grounding,
                    route=route,
                    prompt_mode=prompt_mode,
                    vote_index=index,
                    telemetry_out=telemetry_out,
                    followup_mode=followup_mode,
                )
                for index in range(1, vote_count)
            ]
        )
        payloads.extend(extra)
    keyed: list[tuple[str, dict[str, Any]]] = []
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        keyed.append((_dsl_payload_key(payload), payload))
    if not keyed:
        return
    counts = Counter(key for key, _ in keyed)
    max_votes = max(counts.values())
    winner_key = next(
        key for key, _ in keyed if counts[key] == max_votes
    )
    winner_payload = next(payload for key, payload in keyed if key == winner_key)
    result.dsl = QueryDSL.model_validate(winner_payload)
    if result.dsl.value_grounding is None and result.value_grounding is not None:
        result.dsl.value_grounding = result.value_grounding
    if not result.role_options and result.dsl.role_options:
        result.role_options = list(result.dsl.role_options)
    if result.entity_value is None:
        result.entity_value = result.dsl.entity_value
    result.sc_consensus_score = round(max_votes / vote_count, 2)
    result.sc_votes = vote_count


async def _apply_s2sql_strategy(
    result: ParseDslTurnResult,
    question: str,
    recalled_pools: list[dict[str, Any]],
    *,
    few_shots: list[dict[str, Any]] | None,
    domains: list[dict[str, Any]] | None,
    sc_votes: int,
    telemetry_out: dict[str, Any] | None = None,
) -> None:
    """S2SQL 引擎策略：结果 DSL 为 READY 时执行两轮 S2SQL 解析与 OnePassSC 投票。"""
    if result.dsl.status != "READY":
        return
    try:
        s2_result = await s2sql_parser.parse_s2sql(
            question,
            recalled_pools,
            few_shots=few_shots,
            domains=domains,
            value_grounding=result.value_grounding,
            sc_votes=sc_votes,
            engine_mode="S2SQL",
        )
    except Exception as exc:  # noqa: BLE001 - S2SQL 生成失败不阻断已产出的 DSL 兜底
        logger.warning("S2SQL 解析失败，保留 DSL 结果：%s", exc)
        return
    if hasattr(s2_result, "parsed_s2sql"):
        result.parsed_s2sql = s2_result.parsed_s2sql
        result.corrected_s2sql = s2_result.corrected_s2sql
        result.sc_consensus_score = s2_result.sc_consensus_score
        result.rule_corrections = list(s2_result.rule_corrections or [])
        if telemetry_out is not None:
            if int(getattr(s2_result, "prompt_tokens", 0) or 0) > 0:
                telemetry_out["prompt_tokens"] = int(s2_result.prompt_tokens)
            if int(getattr(s2_result, "completion_tokens", 0) or 0) > 0:
                telemetry_out["completion_tokens"] = int(s2_result.completion_tokens)
    elif isinstance(s2_result, dict):
        result.parsed_s2sql = s2_result.get("parsed_s2sql")
        result.corrected_s2sql = s2_result.get("corrected_s2sql")
        result.sc_consensus_score = s2_result.get("sc_consensus_score")
        result.rule_corrections = list(s2_result.get("rule_corrections") or [])


async def parse_dsl_with_intent(
    question: str,
    recalled_pools: list[dict[str, Any]] | None = None,
    domains: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    previous_dsl: Any = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    prompt_mode: str | None = None,
    engine_mode: str | None = None,
    sc_votes: int | None = None,
    _rewrite_result: Any = None,
    triggered_rules: list[dict[str, Any]] | None = None,
    matched_field_groups: list[dict[str, Any]] | None = None,
    filtered_noise_count: int | None = None,
    recall_trace: dict[str, Any] | None = None,
) -> ParseDslTurnResult:
    """多轮语义解析入口：上下文改写 + 召回 + 路由 + DSL/S2SQL 双引擎策略。"""
    q = (question or "").strip()
    if not q:
        empty_engine, empty_votes = _resolve_engine_settings(
            None, engine_mode, sc_votes
        )
        return ParseDslTurnResult(
            dsl=QueryDSL(
                status="NEED_CLARIFICATION",
                clarification_msg="请输入您想查询的业务问题。",
            ),
            intent_type="NEW_QUERY",
            change_notes=[],
            rewritten_question="",
            alternative_interpretations=[],
            model_version="base-27b",
            adapter_model_name="base-27b",
            prompt_mode="FULL",
            prompt_tokens=0,
            completion_tokens=0,
            engine_mode=empty_engine,
            sc_votes=empty_votes,
        )
    previous_payload = _normalize_previous_dsl(previous_dsl)
    rewrite_result = _rewrite_result or await rewrite_service.rewrite_question(
        q,
        previous_dsl=previous_payload,
        previous_question=previous_question,
        history_brief=history_brief,
        recalled_pools=recalled_pools,
    )
    rewritten_q = str(rewrite_result.rewritten_question or "").strip() or q
    effective_q = (
        rewritten_q
        if str(rewrite_result.intent_type or "").upper() == "MODIFY_PREVIOUS"
        else q
    )
    if domains is None:
        domains = recall_service.match_domains(effective_q)
    if recalled_pools is None:
        recalled_pools = recall_service.recall_pools(
            effective_q, top_k=15, domains=domains
        )
    if few_shots is None:
        few_shots = recall_service.recall_few_shots(
            effective_q, domains=domains, top_k=3
        )
    route = model_router.select_route(
        q,
        domains=domains,
        routing_key=routing_key or q,
        force_model_version=force_model_version,
    )
    effective_mode = str(
        prompt_mode or route.get("prompt_mode") or "FULL"
    ).strip().upper()
    if effective_mode not in {"FULL", "COMPACT_LORA"}:
        effective_mode = "FULL"
    effective_engine, effective_votes = _resolve_engine_settings(
        route, engine_mode, sc_votes
    )
    telemetry_override: dict[str, Any] = {}
    result = await _parse_dsl_with_intent_core(
        q,
        recalled_pools,
        domains=domains,
        few_shots=few_shots,
        previous_dsl=previous_payload,
        previous_question=previous_question,
        history_brief=history_brief,
        _route=route,
        _prompt_mode=effective_mode,
        _telemetry_out=telemetry_override,
        _rewrite_result=rewrite_result,
    )
    result.engine_mode = effective_engine
    result.sc_votes = effective_votes
    if effective_engine == "S2SQL":
        await _apply_s2sql_strategy(
            result,
            q,
            recalled_pools,
            few_shots=few_shots,
            domains=domains,
            sc_votes=effective_votes,
            telemetry_out=telemetry_override,
        )
    elif effective_votes > 1:
        await _apply_dsl_consensus(
            result,
            q,
            recalled_pools,
            domains=domains,
            few_shots=few_shots,
            previous_payload=previous_payload,
            previous_question=previous_question,
            history_brief=history_brief,
            grounding=result.value_grounding,
            route=route,
            prompt_mode=effective_mode,
            sc_votes=effective_votes,
            telemetry_out=telemetry_override,
        )
    result.dsl = _apply_time_series_guard(
        result.dsl,
        effective_q,
        _catalog_for_turn(recalled_pools, previous_payload),
    )
    _finalize_turn_result(result, rewritten_q, recalled_pools, previous_payload)
    if (
        triggered_rules is None
        or matched_field_groups is None
        or filtered_noise_count is None
    ):
        quad_context = recall_service.resolve_quad_context(
            effective_q, recalled_pools, domains
        )
    else:
        quad_context = {}
    resolved_triggered_rules = (
        list(triggered_rules)
        if triggered_rules is not None
        else list(quad_context.get("triggered_rules") or [])
    )
    resolved_matched_groups = (
        list(matched_field_groups)
        if matched_field_groups is not None
        else list(quad_context.get("matched_field_groups") or [])
    )
    resolved_noise_count = (
        int(filtered_noise_count)
        if filtered_noise_count is not None
        else int(quad_context.get("filtered_noise_count") or 0)
    )
    result.triggered_rules = resolved_triggered_rules
    result.matched_field_groups = resolved_matched_groups
    result.filtered_noise_count = resolved_noise_count
    if recall_trace is None:
        recall_trace = recall_service.build_recall_trace(
            effective_q,
            recalled_pools,
            domains=domains,
            matched_field_groups=resolved_matched_groups,
            triggered_rules=resolved_triggered_rules,
            grounding=result.value_grounding,
        )
    result.recall_trace = dict(recall_trace or {})
    if result.dsl is not None:
        result.dsl.triggered_rules = resolved_triggered_rules
        result.dsl.matched_field_groups = resolved_matched_groups
        result.dsl.filtered_noise_count = resolved_noise_count
    if effective_engine == "S2SQL" and result.dsl.status == "READY":
        prompt_payload = s2sql_prompt_builder.build_s2sql_prompt(
            q,
            recalled_pools,
            few_shots=few_shots,
            value_grounding=result.value_grounding,
            domains=domains,
            triggered_rules=resolved_triggered_rules,
            matched_field_groups=resolved_matched_groups,
        )
    else:
        prompt_payload = prompt_builder.build_prompt(
            q,
            recalled_pools,
            domains=domains,
            few_shots=few_shots,
            previous_dsl=previous_payload,
            previous_question=previous_question,
            history_brief=history_brief,
            prompt_mode=effective_mode,
            triggered_rules=resolved_triggered_rules,
            matched_field_groups=resolved_matched_groups,
            filtered_noise_count=resolved_noise_count,
        )
    result.model_version = str(route.get("route_id") or "base-27b")
    result.adapter_model_name = str(
        route.get("adapter_model_name") or result.model_version
    )
    result.prompt_mode = effective_mode
    result.prompt_tokens = int(
        telemetry_override.get("prompt_tokens")
        or prompt_payload.get("estimated_tokens")
        or 0
    )
    completion_payload_text = (
        result.corrected_s2sql
        if effective_engine == "S2SQL" and result.corrected_s2sql
        else json.dumps(result.dsl.model_dump(mode="json"), ensure_ascii=False)
    )
    result.completion_tokens = int(
        telemetry_override.get("completion_tokens")
        or prompt_builder.estimate_tokens(completion_payload_text)
    )
    return result


# ---------------------------------------------------------------------------
# 统一入口：parse_dsl
# ---------------------------------------------------------------------------


async def parse_dsl(
    question: str,
    recalled_pools: list[dict[str, Any]] | None = None,
    domains: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    previous_dsl: Any = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    force_model_version: str | None = None,
    routing_key: str | None = None,
    prompt_mode: str | None = None,
    engine_mode: str | None = None,
    sc_votes: int | None = None,
) -> QueryDSL:
    """将自然语言问句解析为严格受控的 QueryDSL（兼容旧调用，仅返回 DSL）。

    - 未传入 recalled_pools / domains / few_shots 时从内存快照召回；
    - LLM_MODE=mock 使用确定性规则引擎，LLM_MODE=openai 调用真实大模型；
    - 传入 previous_dsl 等多轮上下文时执行增量修改。
    """
    result = await parse_dsl_with_intent(
        question,
        recalled_pools,
        domains=domains,
        few_shots=few_shots,
        previous_dsl=previous_dsl,
        previous_question=previous_question,
        history_brief=history_brief,
        force_model_version=force_model_version,
        routing_key=routing_key,
        prompt_mode=prompt_mode,
        engine_mode=engine_mode,
        sc_votes=sc_votes,
    )
    return result.dsl


# ---------------------------------------------------------------------------
# NLG 结果解读
# ---------------------------------------------------------------------------


def _normalize_rows(
    rows: list[Any],
    columns: list[str] | None = None,
    max_rows: int = 20,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for row in rows[:max_rows]:
        if isinstance(row, dict):
            normalized.append(row)
        elif isinstance(row, (list, tuple)):
            if columns:
                normalized.append(
                    {
                        str(columns[idx]) if idx < len(columns) else str(idx): value
                        for idx, value in enumerate(row)
                    }
                )
            else:
                normalized.append({str(idx): value for idx, value in enumerate(row)})
        elif hasattr(row, "keys"):
            normalized.append({key: row[key] for key in row.keys()})
        else:
            normalized.append({"value": row})
    return normalized


def _build_mock_summary(
    rows: list[Any], caliber_card: dict[str, Any] | None
) -> str:
    card = caliber_card or {}
    sources = "、".join(card.get("sources") or []) or "业务数据库"
    effective_date = card.get("effective_date") or "未限定"
    rls_scope = card.get("rls_scope") or "ALL"
    total_rows = len(rows)
    sample_rows = _normalize_rows(rows, max_rows=20)

    sentences: list[str] = []
    if total_rows == 0:
        sentences.append(
            f"本次查询共返回 0 条记录，数据来源为{sources}，口径日期为 {effective_date}。"
        )
        sentences.append(
            f"在当前筛选条件与数据权限范围（{rls_scope}）下未匹配到可用数据，可尝试放宽筛选条件或确认数据是否就绪。"
        )
        return "".join(sentences)

    sentences.append(
        f"本次查询共返回 {total_rows} 条结果，数据来源为{sources}，口径日期为 {effective_date}。"
    )
    if sample_rows:
        first = sample_rows[0]
        preview = "、".join(
            f"{key}={value}" for key, value in list(first.items())[:4]
        )
        sentences.append(f"结果首行为：{preview}。")
    else:
        sentences.append("结果已按指定口径完成汇总。")
    applied_filters = card.get("applied_filters") or []
    if applied_filters:
        filter_desc = "；".join(
            f"{item.get('pool_name', item.get('pool_id'))} {item.get('op')} "
            f"{item.get('original_values')}"
            for item in applied_filters
        )
        sentences.append(f"本次已应用筛选条件：{filter_desc}，并受数据权限范围（{rls_scope}）约束。")
    else:
        sentences.append(f"本次结果已按数据权限范围（{rls_scope}）完成隔离过滤。")
    return "".join(sentences[:3])


def _split_for_stream(text: str, chunk_size: int = 18) -> list[str]:
    """将摘要切分为分段增量，确保至少两段（若文本足够长）。"""
    if not text:
        return []
    segments: list[str] = []
    current = ""
    for char in text:
        current += char
        if char in "。；;!！？?\n" or len(current) >= chunk_size:
            segments.append(current)
            current = ""
    if current:
        segments.append(current)
    if len(segments) == 1 and len(text) >= 2:
        mid = len(text) // 2
        segments = [text[:mid], text[mid:]]
    return segments


async def _generate_summary_with_openai(
    question: str,
    rows: list[Any],
    caliber_card: dict[str, Any] | None,
) -> str:
    settings = get_settings()
    card = caliber_card or {}
    payload = {
        "question": question,
        "caliber_card": card,
        "row_count": len(rows),
        "rows_preview": _normalize_rows(rows, max_rows=20),
    }
    messages = [
        {
            "role": "system",
            "content": (
                "你是金融数据分析师。请基于给出的查询结果与口径胶囊，用 2～3 句简洁的中文总结关键结论，"
                "不要编造未出现的数据，不要输出 SQL。"
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
    ]
    client = AsyncOpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY)
    try:
        response = await client.chat.completions.create(
            model=settings.LLM_MODEL,
            messages=messages,
            temperature=0.0,
        )
        content = response.choices[0].message.content if response.choices else None
    except Exception:  # noqa: BLE001 - 真实端点异常时退回模板摘要，保证链路可用
        content = None
    finally:
        await client.close()
    if content and content.strip():
        return content.strip()
    return _build_mock_summary(rows, caliber_card)


async def generate_nlg_summary(
    question: str,
    rows: list[Any],
    caliber_card: dict[str, Any] | None = None,
) -> str:
    """基于结果前 20 行与白盒口径胶囊生成 2～3 句简洁结论摘要。"""
    settings = get_settings()
    if settings.LLM_MODE == "openai":
        return await _generate_summary_with_openai(question, rows, caliber_card)
    return _build_mock_summary(_normalize_rows(rows), caliber_card)


async def stream_nlg_summary(
    question: str,
    caliber_card: dict[str, Any] | None = None,
    columns: list[str] | None = None,
    rows_preview: list[Any] | None = None,
) -> AsyncIterator[str]:
    """流式 NLG 摘要生成器。

    - openai 模式：调用 vLLM ``stream=True`` 并逐片转发，首包前失败回退模板流；
    - mock 模式：按句/定长切分确定性地分段推送。
    """
    settings = get_settings()
    normalized_rows = _normalize_rows(
        list(rows_preview or []), columns=columns, max_rows=20
    )

    if settings.LLM_MODE == "openai":
        card = caliber_card or {}
        payload = {
            "question": question,
            "caliber_card": card,
            "row_count": len(normalized_rows),
            "rows_preview": normalized_rows,
        }
        messages = [
            {
                "role": "system",
                "content": (
                    "你是金融数据分析师。请基于给出的查询结果与口径胶囊，用 2～3 句简洁的中文总结关键结论，"
                    "不要编造未出现的数据，不要输出 SQL。"
                ),
            },
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
        ]
        client = AsyncOpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY)
        yielded_any = False
        try:
            stream = await client.chat.completions.create(
                model=settings.LLM_MODEL,
                messages=messages,
                temperature=0.0,
                stream=True,
            )
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                content = getattr(delta, "content", None) if delta is not None else None
                if content:
                    yielded_any = True
                    yield content
            if yielded_any:
                return
        except Exception:  # noqa: BLE001 - 真实端点异常时退回模板流
            if yielded_any:
                return
        finally:
            await client.close()

    summary = _build_mock_summary(normalized_rows, caliber_card or {})
    for segment in _split_for_stream(summary):
        yield segment
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Phase 3A：归因分析脚本生成（供 cokesandbox 受限执行）
# ---------------------------------------------------------------------------

_MOCK_ANALYSIS_CODE_TEMPLATE = '''import pandas as pd
import numpy as np

def analyze(df: pd.DataFrame) -> dict:
    if df is None or len(df) == 0:
        return {"columns": [], "rows": [], "insights": ["输入数据为空，无法计算净值波动率"]}
    columns = [str(c) for c in list(df.columns)]
    entity_col = None
    for c in columns:
        if any(k in c for k in ("名称", "产品", "标的", "代码", "发行人", "台桌", "部门")):
            entity_col = c
            break
    if entity_col is None:
        for c in columns:
            converted = pd.to_numeric(df[c], errors="coerce")
            if not converted.notna().any():
                entity_col = c
                break
    value_col = None
    for c in columns:
        if c == entity_col or "日期" in c or "时间" in c:
            continue
        lower_c = c.lower()
        if "净值" in c or "nav" in lower_c:
            converted = pd.to_numeric(df[c], errors="coerce")
            if converted.notna().any():
                value_col = c
                break
    if value_col is None:
        for c in columns:
            if c == entity_col or "日期" in c or "时间" in c:
                continue
            converted = pd.to_numeric(df[c], errors="coerce")
            if converted.notna().any():
                value_col = c
                break
    if entity_col is None or value_col is None:
        return {"columns": [], "rows": [], "insights": ["未识别到可用于波动率分析的实体列或数值列"]}
    work = df[[entity_col, value_col]].copy()
    work[value_col] = pd.to_numeric(work[value_col], errors="coerce")
    work = work.dropna()
    if len(work) == 0:
        return {"columns": [], "rows": [], "insights": ["清洗后无有效净值数据"]}
    grouped = work.groupby(entity_col)[value_col].std().reset_index()
    grouped.columns = ["标的", "波动率"]
    grouped = grouped.dropna(subset=["波动率"])
    grouped = grouped.sort_values("波动率", ascending=False).reset_index(drop=True)
    top_n = __TOP_N__
    if top_n is not None and int(top_n) > 0:
        grouped = grouped.head(int(top_n)).reset_index(drop=True)
    grouped.insert(0, "排名", range(1, len(grouped) + 1))
    grouped.columns = ["排名", entity_col, "净值波动率(标准差)"]
    rows = grouped.to_dict("records")
    insights = []
    for index in range(len(rows)):
        row = rows[index]
        insights.append(
            "第" + str(row["排名"]) + "名：" + str(row[entity_col])
            + "，净值波动率(标准差)=" + str(round(float(row["净值波动率(标准差)"]), 6))
        )
    return {"columns": list(grouped.columns), "rows": rows, "insights": insights}
'''


def _extract_top_n_from_objective(objective: str) -> int | None:
    match = re.search(r"(?:前|top)\s*(\d+)", str(objective or ""), flags=re.IGNORECASE)
    if not match:
        return None
    try:
        value = int(match.group(1))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def build_mock_analysis_code(
    objective: str,
    rows_preview: list[Any] | None = None,
    columns: list[str] | None = None,
) -> str:
    """Mock 模式内置归因脚本：按实体分组计算净值标准差并输出排名表格。"""
    top_n = _extract_top_n_from_objective(objective)
    return _MOCK_ANALYSIS_CODE_TEMPLATE.replace(
        "__TOP_N__", str(top_n) if top_n is not None else "None"
    )


def _strip_code_fences(text: str) -> str:
    content = (text or "").strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    return content


async def _generate_analysis_code_with_openai(
    objective: str,
    rows_preview: list[Any] | None,
    columns: list[str] | None,
) -> str | None:
    settings = get_settings()
    if settings.LLM_MODE != "openai":
        return None
    payload = {
        "objective": objective,
        "columns": list(columns or []),
        "rows_preview": _normalize_rows(rows_preview or [], columns, max_rows=10),
    }
    messages = [
        {
            "role": "system",
            "content": (
                "你是金融数据分析代码生成助手。仅输出一个 Python 函数 def analyze(df: pd.DataFrame) -> dict，"
                "返回 {\"columns\": [...], \"rows\": [...], \"insights\": [...]}；"
                "只允许 import pandas / numpy / math / statistics，禁止 os/subprocess/socket/open/eval/exec 与双下划线属性。"
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
    ]
    client: Any = None
    try:
        client = AsyncOpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY)
        response = await client.chat.completions.create(
            model=settings.LLM_MODEL,
            messages=messages,
            temperature=0.0,
        )
        content = response.choices[0].message.content if response.choices else None
        code = _strip_code_fences(content or "")
        if "def analyze" in code:
            return code
    except Exception:  # noqa: BLE001 - 生成失败静默回退内置确定性脚本
        logger.debug("归因代码生成 LLM 调用失败，回退 Mock 脚本", exc_info=True)
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                pass
    return None


async def generate_analysis_code(
    objective: str,
    rows_preview: list[Any] | None = None,
    columns: list[str] | None = None,
) -> str:
    """基于脱敏 rows_preview 与 objective 生成 def analyze(df: pd.DataFrame) -> dict 脚本。"""
    settings = get_settings()
    if settings.LLM_MODE == "openai":
        generated = await _generate_analysis_code_with_openai(objective, rows_preview, columns)
        if generated:
            return generated
    return build_mock_analysis_code(objective, rows_preview, columns)
