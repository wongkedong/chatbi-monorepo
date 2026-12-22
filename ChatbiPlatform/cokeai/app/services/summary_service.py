"""Phase 9 Task 2：cokeai 受控 NLG 流式总结服务。

严格边界：
- 仅基于 ``Fact Pack`` 做受控中文播报，不连接任何业务数据库或 Redis；
- System Prompt 强制要求先声明 ``rls_scope_text`` 与统计范围，所有数字/单位/实体原样引用
  Fact Pack，禁止自算、单位换算、外部归因与投资建议；
- 支持 OpenAI/vLLM 流式与 Mock 确定性流式双轨；Mock 模式预留测试钩子注入幻觉数字，
  供 Task 3 核验器测试拦截与重写。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from typing import Any

from openai import AsyncOpenAI

from app.config import get_settings

logger = logging.getLogger(__name__)

# 测试钩子：允许 Task 3 在 Mock 模式下注入幻觉数字或改写文本
MOCK_SUMMARY_HALLUCINATION_HOOK: Any = None


def configure_summary_mock_simulation(
    *,
    hallucination_hook: Any = None,
) -> None:
    """配置 Mock 流式总结的测试钩子（callable(summary_text, fact_pack) -> str）。"""
    global MOCK_SUMMARY_HALLUCINATION_HOOK
    MOCK_SUMMARY_HALLUCINATION_HOOK = hallucination_hook


def reset_summary_mock_simulation() -> None:
    """复位 Mock 总结测试钩子（单测/请求隔离使用）。"""
    configure_summary_mock_simulation()


SUMMARY_SYSTEM_PROMPT = """你是金融问数平台的受控数据总结播音员。你只能依据用户提供的 Fact Pack JSON 播报事实，严禁自行计算。

【强制规则】
1. 第一句必须原样完整点明 Fact Pack 中的 rls_scope_text（权限口径），并明确统计范围（全量 N 条记录，或仅基于前 N 条样本）。严禁出现“全公司”“全市场”“全部客户”等越界表述。
2. 文中出现的每一个数字、百分比、金额、单位与实体名称，必须逐字原样引用自 Fact Pack 的预格式化字段（如 sum_display、avg_display、max_item、min_item、top3_concentration_display）或 sample_rows，严禁自行做加减乘除、四舍五入、万/亿单位换算或重新格式化。
3. 仅做表内事实总结与极值对比，严禁脑补未出现在数据中的市场/外部归因，严禁输出投资或操作建议，严禁输出 SQL。
4. 语言简练专业，总长度严格控制在 2～4 句话以内。
5. 语义可加性红线：additive_type 为 SEMI_ADDITIVE 且 sum_display 为空或跨多日时，严禁给出合计/汇总；additive_type 为 RATIO 或 FORMULA 时，严禁求和或简单平均，只能描述极值与分布计数。
6. 统计口径声明：aggregation_scope 为 FULL_COMPANION_AGG 时才可称为“全量精确汇总”；为 SAMPLE_TOP_N 时必须明确说明“仅基于前 N 条样本”，不得暗示全量；为 FULL_MEMORY 时说明全量结果集。
7. 若用户消息中包含 correction_feedback，说明上一次输出存在核验错误，你必须逐条修正后重新输出完整总结，且不得再次出现错误数字或越界词。"""


def _normalize_fact_pack(fact_pack: Any) -> dict[str, Any]:
    if isinstance(fact_pack, dict):
        return fact_pack
    if hasattr(fact_pack, "model_dump"):
        try:
            data = fact_pack.model_dump(mode="json")
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _normalize_feedback(correction_feedback: Any) -> str:
    if correction_feedback is None:
        return ""
    if isinstance(correction_feedback, (list, tuple, set)):
        return "；".join(str(item).strip() for item in correction_feedback if str(item).strip())
    return str(correction_feedback).strip()


def build_summary_messages(
    fact_pack: Any,
    *,
    correction_feedback: Any = None,
    model_version: str | None = None,
) -> list[dict[str, str]]:
    """构造强约束 System/User 消息；User 载荷仅包含 Fact Pack 与可选纠错反馈。"""
    payload: dict[str, Any] = {"fact_pack": _normalize_fact_pack(fact_pack)}
    feedback = _normalize_feedback(correction_feedback)
    if feedback:
        payload["correction_feedback"] = feedback
    if model_version:
        payload["model_version"] = str(model_version)
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False, default=str),
        },
    ]


def _format_count(value: Any) -> str:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return str(value if value is not None else 0)
    return f"{number:,}"


def _metric_descriptions(profile: dict[str, Any]) -> str:
    name = str(profile.get("field_name") or profile.get("name") or "").strip()
    if not name:
        return ""
    additive_type = str(profile.get("additive_type") or "").upper()
    pieces: list[str] = []

    sum_display = str(profile.get("sum_display") or "").strip()
    avg_display = str(profile.get("avg_display") or "").strip()
    min_display = str(profile.get("min_display") or "").strip()
    max_display = str(profile.get("max_display") or "").strip()
    top3 = str(profile.get("top3_concentration_display") or "").strip()
    max_item = profile.get("max_item") if isinstance(profile.get("max_item"), dict) else {}
    min_item = profile.get("min_item") if isinstance(profile.get("min_item"), dict) else {}

    if sum_display:
        pieces.append(f"合计为 {sum_display}")
    if avg_display:
        pieces.append(f"均值为 {avg_display}")
    if max_item and str(max_item.get("value_display") or "").strip():
        entity = str(max_item.get("entity") or "").strip()
        value_text = str(max_item.get("value_display") or "").strip()
        pieces.append(
            f"最高为{entity + '的 ' if entity else ' '}{value_text}"
        )
    elif max_display:
        pieces.append(f"最高为 {max_display}")
    if min_item and str(min_item.get("value_display") or "").strip():
        entity = str(min_item.get("entity") or "").strip()
        value_text = str(min_item.get("value_display") or "").strip()
        pieces.append(
            f"最低为{entity + '的 ' if entity else ' '}{value_text}"
        )
    elif min_display:
        pieces.append(f"最低为 {min_display}")
    if top3:
        pieces.append(f"前三大集中度为 {top3}")
    if additive_type == "SEMI_ADDITIVE" and not sum_display:
        pieces.append("该指标为半可加时点指标，未做跨日合计")
    if additive_type in {"RATIO", "FORMULA"}:
        pieces.append("该指标为比率或公式指标，未做求和与简单平均")
    if not pieces:
        return ""
    return f"{name}{'，'.join(pieces)}"


def _scope_sentence(fact_pack: dict[str, Any]) -> str:
    rls_text = str(fact_pack.get("rls_scope_text") or "").strip()
    if not rls_text:
        rls_text = "当前为全量授权口径（受本次筛选条件约束）"
    scope = str(fact_pack.get("aggregation_scope") or "FULL_MEMORY").strip().upper()
    total_rows = fact_pack.get("total_rows")
    displayed_rows = fact_pack.get("displayed_rows")
    if displayed_rows is None:
        displayed_rows = total_rows
    if total_rows is None:
        total_rows = displayed_rows

    if scope == "FULL_COMPANION_AGG":
        scope_text = (
            f"本次统计范围为全量 {_format_count(total_rows)} 条记录，"
            "已执行同源伴随全局聚合精确汇总"
        )
    elif scope == "SAMPLE_TOP_N" or (
        bool(fact_pack.get("is_truncated")) and scope not in {"FULL_MEMORY"}
    ):
        scope_text = (
            f"本次统计范围仅基于前 {_format_count(displayed_rows)} 条样本"
        )
    else:
        rows_text = _format_count(total_rows)
        scope_text = (
            f"本次统计范围为全量 {rows_text} 条记录，"
            f"本次查询共返回 {rows_text} 条结果"
        )

    if rls_text.endswith(("。", "；", "！", "!")):
        return f"{rls_text}{scope_text}。"
    return f"{rls_text}，{scope_text}。"


def _split_sentences(text: str) -> list[str]:
    segments: list[str] = []
    current = ""
    for char in str(text or ""):
        current += char
        if char in "。！？!?\n":
            if current.strip():
                segments.append(current)
            current = ""
    if current.strip():
        segments.append(current)
    return segments


def build_mock_summary(
    fact_pack: Any,
    *,
    correction_feedback: Any = None,
) -> str:
    """依据 Fact Pack 确定性生成 2～4 句规范中文总结（零自算、零单位换算）。"""
    pack = _normalize_fact_pack(fact_pack)
    sentences: list[str] = [_scope_sentence(pack)]

    profiles_raw = pack.get("metrics_profile") or pack.get("metrics") or []
    metric_descriptions: list[str] = []
    for profile in profiles_raw:
        if not isinstance(profile, dict):
            continue
        description = _metric_descriptions(profile)
        if description:
            metric_descriptions.append(description)

    if metric_descriptions:
        # 每条总结句最多承载 2 个指标，最多 3 条指标句，总句数不超过 4
        cursor = 0
        emitted = 0
        while cursor < len(metric_descriptions) and emitted < 3:
            group = metric_descriptions[cursor : cursor + 2]
            sentences.append(f"{'；'.join(group)}。")
            cursor += len(group)
            emitted += 1
        if cursor < len(metric_descriptions) and len(sentences) < 4:
            sentences.append("其余指标明细请以结果表格为准。")
    else:
        sentences.append("本次结果未包含可汇总的数值指标，请以结果表格为准。")

    summary = "".join(sentences[:4])
    feedback = _normalize_feedback(correction_feedback)
    # 纠错重写请求跳过 Mock 幻觉注入，模拟模型按反馈修正后的正确输出
    if not feedback and callable(MOCK_SUMMARY_HALLUCINATION_HOOK):
        try:
            replaced = MOCK_SUMMARY_HALLUCINATION_HOOK(summary, pack)
            if isinstance(replaced, str) and replaced.strip():
                summary = replaced
        except Exception:  # noqa: BLE001 - 测试钩子异常不得影响正常流式总结
            logger.warning("Mock 总结测试钩子执行失败，已忽略", exc_info=True)

    # E2E 环境变量测试钩子：可按需强制注入幻觉数值（支持在纠错重写时持续注入）
    hallucination = str(os.getenv("SUMMARY_MOCK_HALLUCINATION", "") or "").strip()
    always_hallucinate = str(
        os.getenv("SUMMARY_MOCK_HALLUCINATION_ALWAYS", "") or ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    if hallucination and (not feedback or always_hallucinate):
        if "合计为" in summary:
            summary = re.sub(
                r"合计为\s*[^，。]+",
                f"合计为 {hallucination}",
                summary,
                count=1,
            )
        else:
            summary = f"{summary.rstrip('。')}。补充数值：{hallucination}。"
    return summary


def stream_summary_sentences(text: str) -> list[str]:
    """按中文句末标点切分总结文本，保证首句完整包含权限口径与统计范围。"""
    return _split_sentences(text)


def _resolve_model_name(model_version: str | None, settings: Any) -> str:
    explicit = str(model_version or "").strip()
    if explicit:
        return explicit
    return str(getattr(settings, "LLM_MODEL", "") or "qwen4-35b-a3b")


async def stream_summary(
    fact_pack: Any,
    *,
    model_version: str | None = None,
    correction_feedback: Any = None,
) -> AsyncIterator[str]:
    """受控 NLG 流式总结生成器（OpenAI/vLLM 流式 + Mock 确定性流式）。"""
    feedback = _normalize_feedback(correction_feedback)
    settings = get_settings()
    mode = str(getattr(settings, "LLM_MODE", "mock") or "mock").strip().lower()

    if mode == "openai":
        messages = build_summary_messages(
            fact_pack,
            correction_feedback=feedback,
            model_version=model_version,
        )
        model_name = _resolve_model_name(model_version, settings)
        client = AsyncOpenAI(
            base_url=settings.LLM_BASE_URL,
            api_key=settings.LLM_API_KEY,
        )
        yielded_any = False
        try:
            stream = await client.chat.completions.create(
                model=model_name,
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
        except Exception:  # noqa: BLE001 - 首包前失败回退确定性 Mock 流
            if yielded_any:
                return
            logger.warning("受控总结 OpenAI 流式调用失败，回退确定性 Mock 总结", exc_info=True)
        finally:
            await client.close()

    summary = build_mock_summary(
        fact_pack,
        correction_feedback=feedback,
    )
    for sentence in stream_summary_sentences(summary):
        if sentence:
            yield sentence
            await asyncio.sleep(0)


__all__ = [
    "MOCK_SUMMARY_HALLUCINATION_HOOK",
    "SUMMARY_SYSTEM_PROMPT",
    "build_mock_summary",
    "build_summary_messages",
    "configure_summary_mock_simulation",
    "reset_summary_mock_simulation",
    "stream_summary",
    "stream_summary_sentences",
]
