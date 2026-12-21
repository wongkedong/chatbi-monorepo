"""多轮前置上下文独立改写（Contextual Query Rewrite）。

- 首轮（``previous_dsl`` 为空）直接跳过改写，原样返回本轮问句，零额外延迟；
- 第 2 轮及以上结合上一轮问题、上一轮 DSL 摘要与本轮追问，输出
  ``{intent_type, rewritten_question}``，供召回与语义解析使用；
- Mock 模式提供确定性规则改写（追加分组/同比环比、追加筛选、剔除、TopN、
  换时间、切换新话题等），OpenAI/vLLM 模式调用轻量模型（``REWRITE_MODEL_NAME``，
  未配置时复用主模型），异常时自动回退确定性规则。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from openai import AsyncOpenAI

from app.config import get_settings
from app.models.dsl import QueryDSL
from app.services import recall_service

logger = logging.getLogger(__name__)


@dataclass
class RewriteResult:
    """上下文改写产物。"""

    intent_type: str = "NEW_QUERY"
    rewritten_question: str = ""
    rewritten: bool = False
    change_notes: list[str] = field(default_factory=list)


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
_STRUCTURAL_CUES = (
    "分组",
    "汇总",
    "分类汇总",
    "聚合",
    "同比",
    "环比",
    "日环比",
    "较昨日",
    "较上一交易日",
    "较前一日",
    "排名",
)
_FOLLOWUP_PREFIXES = ("那", "还有", "另外", "顺便", "再看", "再显示")
_SUBJECT_PREFIX_RE = re.compile(
    r"((?:目前|当前|现在|最新)?(?:所有|全部)?各[^，,。；;？?]{1,8}?的)"
)
_GROUP_RE = re.compile(r"按\s*([^，,。；;\s]{1,20}?)\s*(?:分组|汇总|分类汇总|分类|聚合)")
_NUMERIC_COMPARATORS: dict[str, str] = {
    "GTE": "大于等于",
    "LTE": "小于等于",
    "GT": "大于",
    "LT": "小于",
}
_COMPARISON_LABELS: dict[str, str] = {
    "MOM": "环比变化",
    "YOY": "同比变化",
    "DOD": "日环比变化",
}


def _normalize_previous_dsl(previous_dsl: Any) -> dict[str, Any] | None:
    """将上一轮 DSL 规范为 JSON 字典；非法输入按无上下文处理。"""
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


def _catalog_for_rewrite(
    recalled_pools: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    catalog = recall_service.get_catalog()
    for pool in recalled_pools or []:
        if not isinstance(pool, dict):
            continue
        pool_id = str(pool.get("pool_id") or "")
        if pool_id and pool_id not in catalog:
            catalog[pool_id] = recall_service.normalize_pool(pool)
    return catalog


def _pool_name(pool_id: str, item: dict[str, Any], catalog: dict[str, dict[str, Any]]) -> str:
    pool = catalog.get(pool_id) or {}
    return str(pool.get("pool_name") or item.get("alias") or pool_id)


def _find_pool_for_phrase(
    phrase: str, catalog: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    text = str(phrase or "").strip()
    if not text:
        return None
    best: tuple[int, int, str] | None = None
    for pool_id, pool in catalog.items():
        if pool.get("is_time_axis"):
            continue
        terms = [str(pool.get("pool_name") or "").strip()]
        terms.extend(str(item).strip() for item in pool.get("synonyms") or [])
        for term in terms:
            if not term:
                continue
            if term == text:
                score = (3, len(term))
            elif term in text or text in term:
                score = (2, min(len(term), len(text)))
            else:
                continue
            key = (score[0], score[1], pool_id)
            if best is None or key > best:
                best = key
                matched = pool
    return matched if best is not None else None


def _extract_subject_prefix(previous_question: str | None) -> str:
    match = _SUBJECT_PREFIX_RE.search(str(previous_question or ""))
    return match.group(1) if match else ""


def _detect_comparison_phrase(question: str) -> str:
    q = str(question or "")
    phrases: list[str] = []
    if "日环比" in q or any(
        cue in q for cue in ("较昨日", "较上一交易日", "较前一日")
    ):
        phrases.append("日环比变化")
    q_without_dod = q.replace("日环比", "")
    if "环比" in q_without_dod:
        phrases.append("环比变化")
    if "同比" in q:
        phrases.append("同比变化")
    return "、".join(dict.fromkeys(phrases))


def _is_comparison_only_followup(question: str) -> bool:
    """判断是否为仅追加/查看同比环比变化的短追问（如“环比变化呢？”）。"""
    q = str(question or "").strip()
    if not q or not _detect_comparison_phrase(q):
        return False
    if any(
        cue in q
        for cue in (
            "分组",
            "汇总",
            "分类汇总",
            "聚合",
            "只看",
            "仅看",
            "剔除",
            "去掉",
            "排除",
            "筛选",
            "过滤",
            "前",
            "近",
        )
    ):
        return False
    if re.search(r"(?:top|前)\s*\d+", q, flags=re.IGNORECASE):
        return False
    cleaned = q
    for token in (
        "日环比变化",
        "环比变化",
        "同比变化",
        "日环比",
        "环比",
        "同比",
        "较昨日",
        "较上一交易日",
        "较前一日",
        "变化",
        "查看",
        "看一下",
        "显示",
        "再显示",
        "计算",
        "算一下",
        "算",
        "那",
        "还有",
        "另外",
        "添加",
        "追加",
        "加上",
        "增加",
        "呢",
        "的",
        "看",
        "？",
        "?",
        "，",
        ",",
        "。",
        ".",
        " ",
        "\u3000",
    ):
        cleaned = cleaned.replace(token, "")
    return cleaned == ""


def _comparison_phrase_from_types(types: list[str]) -> str:
    labels: list[str] = []
    for ctype in types:
        label = _COMPARISON_LABELS.get(str(ctype or "").upper())
        if label and label not in labels:
            labels.append(label)
    return "、".join(labels)


def _reconstruct_previous_clauses(
    previous_dsl: dict[str, Any], catalog: dict[str, dict[str, Any]]
) -> list[str]:
    clauses: list[str] = []
    filters = previous_dsl.get("filters") or {}
    for condition in filters.get("conditions") or []:
        if not isinstance(condition, dict):
            continue
        pool_id = str(condition.get("pool_id") or "")
        pool = catalog.get(pool_id) or {}
        pool_name = str(pool.get("pool_name") or pool_id)
        op = str(condition.get("op") or "").upper()
        values = list(condition.get("value") or [])
        if not values:
            continue
        if op in {"EQ", "IN"}:
            clauses.append("只看" + "、".join(str(value) for value in values))
        elif op == "NOT_IN":
            clauses.append("剔除" + "、".join(str(value) for value in values))
        elif op in _NUMERIC_COMPARATORS:
            unit = "%" if str(pool.get("unit") or "") == "%" else ""
            clauses.append(
                f"{pool_name}{_NUMERIC_COMPARATORS[op]}{values[0]}{unit}"
            )
        else:
            clauses.append(" ".join(str(value) for value in values))

    time_range = previous_dsl.get("time_range") or {}
    range_type = str(time_range.get("type") or "").upper()
    if range_type == "RELATIVE":
        unit = str(time_range.get("relative_unit") or "").upper()
        value = time_range.get("relative_value")
        unit_label = {"TRADING_DAY": "个交易日", "DAY": "天", "MONTH": "个月"}.get(unit)
        if value and unit_label:
            clauses.append(f"近{value}{unit_label}")
    elif range_type == "ABSOLUTE":
        start = time_range.get("start_date")
        end = time_range.get("end_date")
        if start and end:
            clauses.append(str(start) if start == end else f"{start}到{end}")

    limit = previous_dsl.get("limit")
    if isinstance(limit, int) and 0 < limit < 1000:
        ascending = any(
            str(item.get("direction") or "").upper() == "ASC"
            for item in previous_dsl.get("order_by") or []
            if isinstance(item, dict)
        )
        clauses.append(f"只看前{limit}" + ("升序" if ascending else ""))
    return clauses


def _has_extra_modification(
    question: str, catalog: dict[str, dict[str, Any]]
) -> bool:
    q = str(question or "")
    if any(
        cue in q
        for cue in (
            _REMOVE_CUES
            + _ADD_CUES
            + _FILTER_CUES
            + _TIME_CUES
            + _LIMIT_CUES
            + _SORT_CUES
            + ("前", "top", "近", "只显示", "显示", "排名")
        )
    ):
        if "分组" not in q or any(
            cue in q
            for cue in (
                _REMOVE_CUES
                + _ADD_CUES
                + _FILTER_CUES
                + _TIME_CUES
                + ("前", "top", "近")
            )
        ):
            return True
    if re.search(r"\d{4}-\d{1,2}-\d{1,2}", q):
        return True
    if re.search(r"近\s*\d+\s*(?:个)?\s*(?:交易日|天|月)", q):
        return True
    for pool in catalog.values():
        enum_values = pool.get("enum_values")
        if not isinstance(enum_values, dict):
            continue
        for raw_label in enum_values.keys():
            label = str(raw_label).strip()
            if not label:
                continue
            candidates = [label]
            if label.endswith("类") and len(label) > 1:
                candidates.append(label[:-1])
            if any(candidate in q for candidate in candidates):
                return True
    return False


def _compose_followup_question(
    question: str,
    previous_dsl: dict[str, Any],
    previous_question: str | None,
    catalog: dict[str, dict[str, Any]],
) -> str:
    q = str(question or "").strip()
    select_names: list[str] = []
    for item in previous_dsl.get("select") or []:
        if not isinstance(item, dict):
            continue
        pool_id = str(item.get("pool_id") or "")
        if pool_id:
            select_names.append(_pool_name(pool_id, item, catalog))
    subject_prefix = _extract_subject_prefix(previous_question)
    previous_comparisons = [
        str(item.get("type") or "").upper()
        for item in previous_dsl.get("comparisons") or []
        if isinstance(item, dict)
    ]
    previous_cmp_phrase = _comparison_phrase_from_types(previous_comparisons)
    current_cmp_phrase = _detect_comparison_phrase(q)

    group_match = _GROUP_RE.search(q)
    group_name = ""
    if group_match:
        raw_group = group_match.group(1).strip()
        group_pool = _find_pool_for_phrase(raw_group, catalog)
        group_name = (
            str(group_pool.get("pool_name") or raw_group)
            if group_pool is not None
            else raw_group
        )

    # 纯同比/环比短追问：在原问句上自然追加“的环比变化？”，完整保留原限定词
    if current_cmp_phrase and not group_name and _is_comparison_only_followup(q):
        base_question = re.sub(
            r"[？?。；;，,\s]+$", "", str(previous_question or "").strip()
        )
        has_prior_columns = bool(base_question) and (
            not select_names
            or any(name and name in base_question for name in select_names)
        )
        if base_question and has_prior_columns:
            extra_clauses = [
                clause
                for clause in _reconstruct_previous_clauses(previous_dsl, catalog)
                if clause and clause not in base_question
            ]
            if extra_clauses:
                return (
                    f"{base_question}的{current_cmp_phrase}，"
                    f"{'，'.join(extra_clauses)}？"
                )
            return f"{base_question}的{current_cmp_phrase}？"

    columns_text = "、".join(select_names)
    cmp_phrase = current_cmp_phrase or previous_cmp_phrase
    if cmp_phrase and columns_text:
        columns_text = f"{columns_text}及其{cmp_phrase}"

    prefix = f"按{group_name}分组，" if group_name else ""
    base_sentence = f"{prefix}查询{subject_prefix}{columns_text}"
    parts: list[str] = [base_sentence]

    structural = bool(group_name or current_cmp_phrase)
    if structural:
        parts.extend(_reconstruct_previous_clauses(previous_dsl, catalog))
        if _has_extra_modification(q, catalog):
            parts.append(q)
    else:
        parts.extend(_reconstruct_previous_clauses(previous_dsl, catalog))
        if q:
            parts.append(q)

    cleaned: list[str] = []
    for part in parts:
        text = str(part or "").strip().strip("，,。；;？? ")
        if text:
            cleaned.append(text)
    rewritten = "，".join(cleaned)
    return rewritten or q


def _classify_intent(
    question: str,
    catalog: dict[str, dict[str, Any]],
) -> str:
    q = str(question or "").strip()
    if any(cue in q for cue in _RESET_CUES):
        return "RESET_CONTEXT"
    strong_cues = (
        _REMOVE_CUES
        + _ADD_CUES
        + _FILTER_CUES
        + _TIME_CUES
        + _LIMIT_CUES
        + _SORT_CUES
        + _STRUCTURAL_CUES
    )
    if any(cue in q for cue in strong_cues):
        return "MODIFY_PREVIOUS"
    if q.startswith(_FOLLOWUP_PREFIXES) or q.endswith("呢"):
        return "MODIFY_PREVIOUS"
    # 未命中任何追问提示词时，带明确查询起手式的新问句按 NEW_QUERY 处理，
    # 避免把“查一下昨天的成交滑点”等新话题误继承上一轮产品持仓条件。
    if q.startswith(("查", "帮我查", "查询", "查看", "看看", "统计", "列出", "显示")):
        return "NEW_QUERY"
    _ = catalog
    return "NEW_QUERY"


def rewrite_question_mock(
    question: str,
    previous_dsl: Any = None,
    previous_question: str | None = None,
    recalled_pools: list[dict[str, Any]] | None = None,
) -> RewriteResult:
    """确定性规则改写器（Mock 模式）。"""
    q = str(question or "").strip()
    payload = _normalize_previous_dsl(previous_dsl)
    if payload is None or str(payload.get("status") or "").upper() != "READY":
        return RewriteResult(
            intent_type="NEW_QUERY",
            rewritten_question=q,
            rewritten=False,
        )

    catalog = _catalog_for_rewrite(recalled_pools)
    intent = _classify_intent(q, catalog)
    if intent == "RESET_CONTEXT":
        return RewriteResult(
            intent_type="RESET_CONTEXT",
            rewritten_question=q,
            rewritten=False,
            change_notes=["已重置上下文，开启新查询"],
        )
    if intent == "NEW_QUERY":
        return RewriteResult(
            intent_type="NEW_QUERY",
            rewritten_question=q,
            rewritten=False,
        )
    rewritten = _compose_followup_question(q, payload, previous_question, catalog)
    return RewriteResult(
        intent_type="MODIFY_PREVIOUS",
        rewritten_question=rewritten,
        rewritten=rewritten != q,
        change_notes=[f"上下文改写：{rewritten}"] if rewritten != q else [],
    )


def _extract_json_text(content: str) -> str:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return text


def _previous_dsl_brief(previous_dsl: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": previous_dsl.get("status"),
        "select": previous_dsl.get("select") or [],
        "time_range": previous_dsl.get("time_range"),
        "filters": previous_dsl.get("filters") or {},
        "order_by": previous_dsl.get("order_by") or [],
        "limit": previous_dsl.get("limit"),
        "comparisons": previous_dsl.get("comparisons") or [],
        "window_rank": previous_dsl.get("window_rank"),
        "rolling": previous_dsl.get("rolling") or [],
    }


async def _rewrite_with_openai(
    question: str,
    previous_dsl: dict[str, Any],
    previous_question: str | None,
    history_brief: Any,
) -> RewriteResult | None:
    settings = get_settings()
    if settings.LLM_MODE != "openai":
        return None
    model_name = str(getattr(settings, "REWRITE_MODEL_NAME", "") or settings.LLM_MODEL)
    messages = [
        {
            "role": "system",
            "content": (
                "你是金融智能问数平台的多轮上下文改写器。请结合上一轮问题、上一轮 DSL 摘要、"
                "历史摘要与本轮追问，将追问改写为可独立理解、完整保留上一轮字段与筛选/时间/排序条件"
                "的中文问句，并输出严格 JSON："
                "{\"intent_type\":\"MODIFY_PREVIOUS|NEW_QUERY|RESET_CONTEXT\","
                "\"rewritten_question\":\"...\"}。"
                "若本轮是全新话题或明确重置上下文，intent_type 分别取 NEW_QUERY / RESET_CONTEXT，"
                "rewritten_question 使用原始问句；严禁输出 SQL 或任何解释文字。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "previous_question": previous_question or "",
                    "previous_dsl": _previous_dsl_brief(previous_dsl),
                    "history_brief": history_brief or [],
                    "current_question": question,
                },
                ensure_ascii=False,
                default=str,
            ),
        },
    ]
    client = AsyncOpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY)
    try:
        response = await client.chat.completions.create(
            model=model_name,
            messages=messages,
            temperature=0.0,
        )
        content = response.choices[0].message.content if response.choices else None
    except Exception as exc:  # noqa: BLE001 - 改写服务异常回退确定性规则
        logger.warning("上下文改写模型调用失败，回退确定性规则改写：%s", exc)
        return None
    finally:
        await client.close()
    if not content:
        return None
    try:
        payload = json.loads(_extract_json_text(content))
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    intent = str(payload.get("intent_type") or "").strip().upper()
    if intent not in {"MODIFY_PREVIOUS", "NEW_QUERY", "RESET_CONTEXT"}:
        return None
    rewritten = str(payload.get("rewritten_question") or "").strip()
    if not rewritten:
        return None
    if intent != "MODIFY_PREVIOUS":
        rewritten = str(question or "").strip()
    return RewriteResult(
        intent_type=intent,
        rewritten_question=rewritten,
        rewritten=rewritten != str(question or "").strip(),
        change_notes=(
            [f"上下文改写：{rewritten}"]
            if intent == "MODIFY_PREVIOUS" and rewritten != str(question or "").strip()
            else []
        ),
    )


async def rewrite_question(
    question: str,
    previous_dsl: Any = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    recalled_pools: list[dict[str, Any]] | None = None,
) -> RewriteResult:
    """多轮前置改写统一入口：首轮直接跳过，后续优先轻量 LLM 并回退规则改写。"""
    q = str(question or "").strip()
    payload = _normalize_previous_dsl(previous_dsl)
    if payload is None or str(payload.get("status") or "").upper() != "READY":
        return RewriteResult(
            intent_type="NEW_QUERY",
            rewritten_question=q,
            rewritten=False,
        )
    mock_candidate = rewrite_question_mock(
        q,
        previous_dsl=payload,
        previous_question=previous_question,
        recalled_pools=recalled_pools,
    )
    # 明确的新问句起手式 / 重置指令 / 纯环比或分组结构化追问走确定性规则，
    # 避免真实 LLM 输出漂移导致改写句丢失字段或误继承上下文。
    if mock_candidate.intent_type == "RESET_CONTEXT":
        return mock_candidate
    if mock_candidate.intent_type == "NEW_QUERY" and q.startswith(
        ("查", "帮我查", "查询", "查看", "看看", "统计", "列出", "显示")
    ):
        return mock_candidate
    if _is_comparison_only_followup(q):
        return mock_candidate
    if _GROUP_RE.search(q) and not q.startswith(
        ("查", "帮我查", "查询", "查看", "看看", "统计", "列出", "显示")
    ):
        return mock_candidate
    llm_result = await _rewrite_with_openai(
        q, payload, previous_question, history_brief
    )
    if llm_result is not None:
        return llm_result
    return mock_candidate


__all__ = [
    "RewriteResult",
    "rewrite_question",
    "rewrite_question_mock",
]
