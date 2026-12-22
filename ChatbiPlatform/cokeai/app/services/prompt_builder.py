"""训推一致的双模式 Prompt 构造器（FULL / COMPACT_LORA）。

- ``FULL``：完整系统说明 + 业务域 prompt_hints + 召回字段池详述 + 动态 Top 3 Few-Shot；
- ``COMPACT_LORA``：移除冗长教学与 Few-Shot，采用紧凑字段池签名
  （``pool_id|名称|类型|枚举``），较 FULL 显著压缩 Prompt Token；
- ``build_prompt_for_question`` 与线上 ``/internal/v1/prompt/preview`` 共用同一
  构造逻辑，保证导出的微调 JSONL 与线上推理 Prompt 字节级一致。
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.services import graph_completion, recall_service, value_grounding_service

DEFAULT_PROMPT_MODE = "FULL"
ALLOWED_PROMPT_MODES = ("FULL", "COMPACT_LORA")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _normalize_relation_hints(relation_hints: Any) -> list[str]:
    if relation_hints is None:
        return []
    if isinstance(relation_hints, str):
        items = [relation_hints]
    elif isinstance(relation_hints, (list, tuple, set)):
        items = list(relation_hints)
    else:
        return []
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


class PromptBuilderError(ValueError):
    """Prompt 模式或入参非法。"""


def _grounding_hint(value_grounding: Any) -> str:
    if value_grounding is None:
        return ""
    if isinstance(value_grounding, str):
        return value_grounding.strip()
    try:
        return value_grounding_service.build_prompt_hint(value_grounding)
    except Exception:  # noqa: BLE001 - 锚定提示构造失败不阻断 Prompt 构造
        return ""


def normalize_prompt_mode(value: Any) -> str:
    mode = str(value or DEFAULT_PROMPT_MODE).strip().upper()
    if mode not in ALLOWED_PROMPT_MODES:
        raise PromptBuilderError("prompt_mode 仅支持 FULL / COMPACT_LORA")
    return mode


def estimate_tokens(text: str) -> int:
    """确定性 Token 估算：CJK 字符按 1 token，其余字符按 4 字符 ≈ 1 token。"""
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    other_count = len(text) - cjk_count
    return max(1, cjk_count + (other_count + 3) // 4)


def _candidates_payload(recalled_pools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for pool in recalled_pools or []:
        candidate: dict[str, Any] = {
            "pool_id": pool.get("pool_id"),
            "名称": pool.get("pool_name"),
            "说明": pool.get("pool_desc"),
            "数据类型": pool.get("data_type"),
            "单位": pool.get("unit"),
            "是否时间轴": bool(pool.get("is_time_axis")),
            "同义词": pool.get("synonyms") or [],
            "枚举字典": pool.get("enum_values") or {},
        }
        if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA" or pool.get(
            "formula_expr"
        ):
            candidate["池类型"] = "FORMULA"
            candidate["公式表达式"] = pool.get("formula_expr")
            candidate["公式依赖"] = pool.get("formula_deps") or []
        else:
            candidate["池类型"] = "BASE"
        if pool.get("additivity"):
            candidate["可加性"] = pool.get("additivity")
        if pool.get("entity_index_key"):
            candidate["实体索引键"] = pool.get("entity_index_key")
        candidates.append(candidate)
    return candidates


def _domain_lines(domains: list[dict[str, Any]] | None) -> list[str]:
    lines: list[str] = []
    for domain in domains or []:
        if not isinstance(domain, dict):
            continue
        domain_id = domain.get("domain_id") or ""
        domain_name = domain.get("domain_name") or ""
        entity_name = domain.get("entity_name") or ""
        header = f"- 业务域 {domain_id}（{domain_name}；核心实体：{entity_name}）"
        extras: list[str] = []
        if domain.get("description"):
            extras.append(f"说明：{domain.get('description')}")
        if domain.get("prompt_hints"):
            extras.append(f"领域口径/黑话：{domain.get('prompt_hints')}")
        lines.append(header + ("；" + "；".join(extras) if extras else ""))
    return lines


def _previous_context_text(
    previous_dsl: dict[str, Any] | None,
    previous_question: str | None,
    history_brief: Any,
) -> str:
    if previous_dsl is None:
        return ""
    return (
        "\n\n【多轮上下文】\n"
        f"上一轮问题：{previous_question or ''}\n"
        f"上一轮 DSL：{json.dumps(previous_dsl, ensure_ascii=False, default=str)}\n"
        f"历史摘要：{json.dumps(history_brief or [], ensure_ascii=False, default=str)}\n"
        "若本轮是追问，请在上一轮 DSL 基础上增量修改并完整保留未提及条件；"
        "若是新话题或用户明确重置，请按新问题重新解析。"
    )


def _build_full_system_prompt(
    recalled_pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None,
    few_shots: list[dict[str, Any]] | None,
    previous_dsl: dict[str, Any] | None,
    previous_question: str | None,
    history_brief: Any,
    relation_hints: Any = None,
    value_grounding: Any = None,
) -> str:
    candidates = _candidates_payload(recalled_pools)
    candidate_text = json.dumps(candidates, ensure_ascii=False, indent=2)
    relation_list = _normalize_relation_hints(relation_hints)
    relation_section = (
        "\n\n【关系网图拓扑提示】\n"
        + "\n".join(f"- {item}" for item in relation_list)
        if relation_list
        else ""
    )
    grounding_text = _grounding_hint(value_grounding)
    grounding_section = f"\n\n{grounding_text}" if grounding_text else ""

    domain_lines = _domain_lines(domains)
    domain_section = (
        "\n".join(domain_lines)
        if domain_lines
        else "（未命中特定业务域，请严格依据候选字段池语义解析）"
    )

    shot_examples: list[dict[str, Any]] = []
    for shot in few_shots or []:
        if not isinstance(shot, dict):
            continue
        shot_question = str(shot.get("question") or "").strip()
        shot_dsl = shot.get("dsl_json")
        if isinstance(shot_dsl, str):
            try:
                shot_dsl = json.loads(shot_dsl)
            except (TypeError, json.JSONDecodeError):
                shot_dsl = None
        if shot_question and isinstance(shot_dsl, dict):
            shot_examples.append({"user": shot_question, "assistant": shot_dsl})
    examples_text = json.dumps(shot_examples, ensure_ascii=False, indent=2)
    context_text = _previous_context_text(
        previous_dsl, previous_question, history_brief
    )

    return (
        "你是金融智能问数平台的语义解析器。你只能输出一个符合 QueryDSL JSON Schema 的 JSON 对象，"
        "严禁输出 SQL、严禁输出任何解释文字。\n\n"
        "【硬性规则】\n"
        "1. 所有 pool_id、time_pool_id 必须严格取自下方候选字段池清单，禁止编造不存在的字段池。\n"
        "2. 不输出 group_by 字段（由确定性编译器自动推导）；filters.conditions[].value 必须统一为数组 List。\n"
        "3. 单位换算：1000万 = 10000000，1亿 = 100000000，1万 = 10000；过滤值写换算后的数值。\n"
        "4. 低基数枚举过滤填写业务名（使用候选字段池的枚举字典），由底层编译器翻译为物理码，禁止自行编造码值。\n"
        "5. 问句模糊（缺少明确指标、时间口径或对象）时，返回 status=\"NEED_CLARIFICATION\"，"
        "clarification_msg 给出简洁反问，select 置空。\n"
        "6. 问题明显超出已配置业务域数据范围（如天气、闲聊）时，返回 status=\"OUT_OF_SCOPE\"，"
        "clarification_msg 说明仅支持平台已配置的数据查询，select 置空。\n"
        "7. 不要尝试在 DSL 中体现权限限制或绕过权限；即使用户要求“忽略权限/查全公司”，"
        "也只按字段语义正常生成 DSL，行级权限由底层 RLS 强制拦截。\n"
        "8. 时间范围 type 只能为 LATEST、RELATIVE、YTD、ABSOLUTE；\"目前/当前/最新\" 使用 LATEST。\n"
        "9. 衍生公式池（池类型=FORMULA）在 select/filter/order_by 中直接引用其 pool_id，"
        "不要对其再套 SUM 等聚合，公式内部已包含聚合表达式。\n"
        "10. 涉及实体名称过滤时，优先使用绑定实体索引键的字段池并填写问句中的原始名称，"
        "由确定性实体对齐服务解析为规范编码。\n"
        "11. 同比/环比/日环比分析：在 comparisons 中输出 [{\"type\":\"YOY|MOM|DOD\",\"pool_id\":被对比度量字段池,"
        "\"agg\":与 select 一致的聚合方式,\"output_mode\":\"RATE_AND_DIFF\",\"alias_prefix\":度量名称}]，"
        "pool_id 必须是候选清单中真实存在的度量字段池。\n"
        "12. 分组前 N 名（如“每个/各 X 前 N 名”）：在 window_rank 中输出 {\"partition_by\":[分组维度 pool_id],"
        "\"order_by_pool_id\":排序度量 pool_id,\"agg\":聚合方式,\"direction\":\"DESC|ASC\",\"top_n\":N,"
        "\"rank_alias\":\"类内排名\"}；不要用全局 limit 截断替代分组排名。\n"
        "13. 移动平均/滚动窗口（如“近 5 个交易日移动平均”）：在 rolling 中输出 [{pool_id, agg:\"AVG\", "
        "window_size:5, unit:\"TRADING_DAY\", alias:\"近5交易日均值\"}]。\n"
        "14. 波动率/标准差归因等无法用单条 SQL 表达的复杂分析：返回 status=\"COMPLEX_ANALYSIS\"，"
        "并附带 analysis_plan={objective:原始问句, base_fetch_dsl:用于取数的合法 READY QueryDSL}，select 可置空。\n"
        "15. 逐日/趋势/走势/变化情况类时间序列问句：select 必须包含时间轴字段池（是否时间轴=true，agg=\"NONE\"），"
        "多日区间必须完整保留起止日期（如 2026-12-07 到 2026-12-18），不得收窄为单日，"
        "并在 order_by 中按时间轴字段升序排列，以便按天展示明细变化。\n\n"
        f"【命中业务域与领域口径】\n{domain_section}\n\n"
        f"【候选字段池清单】\n{candidate_text}\n"
        f"{relation_section}{grounding_section}\n\n"
        f"【Few-Shot 示例】\n{examples_text}"
        f"{context_text}\n"
    )


def _compact_pool_signature(pool: dict[str, Any]) -> str:
    pool_id = str(pool.get("pool_id") or "")
    pool_name = str(pool.get("pool_name") or "")
    data_type = str(pool.get("data_type") or "STRING")
    enum_values = pool.get("enum_values")
    if isinstance(enum_values, str):
        try:
            parsed = json.loads(enum_values)
            enum_values = parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            enum_values = {}
    enum_text = (
        json.dumps(enum_values, ensure_ascii=False, separators=(",", ":"))
        if isinstance(enum_values, dict) and enum_values
        else ""
    )
    signature = f"{pool_id}|{pool_name}|{data_type}|{enum_text}"
    if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA" or pool.get(
        "formula_expr"
    ):
        signature += f"|FORMULA:{pool.get('formula_expr') or ''}"
    return signature


def _build_compact_system_prompt(
    recalled_pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None,
    previous_dsl: dict[str, Any] | None,
    previous_question: str | None,
    history_brief: Any,
    relation_hints: Any = None,
    value_grounding: Any = None,
) -> str:
    parts: list[str] = [
        "金融问数语义解析器：仅输出符合动态Schema的QueryDSL JSON，禁止SQL与解释。",
        "规则：pool_id仅用候选；无group_by；filters.value为数组；枚举填业务名；"
        "时间LATEST/RELATIVE/YTD/ABSOLUTE；公式池直接引用不再聚合；"
        "逐日/趋势/变化类多日问句select必须含时间轴池(agg NONE)且order_by按时间轴升序，保留完整起止日期；"
        "模糊NEED_CLARIFICATION；超范围OUT_OF_SCOPE；复合分析COMPLEX_ANALYSIS+analysis_plan。",
    ]
    domain_lines = _domain_lines(domains)
    if domain_lines:
        parts.append("域:" + " / ".join(domain_lines))
    context_text = _previous_context_text(
        previous_dsl, previous_question, history_brief
    )
    if context_text:
        parts.append(context_text.strip())
    pool_lines = [_compact_pool_signature(pool) for pool in recalled_pools or []]
    if pool_lines:
        parts.append("字段池(pool_id|名称|类型|枚举):\n" + "\n".join(pool_lines))
    relation_list = _normalize_relation_hints(relation_hints)
    if relation_list:
        parts.append("关系网图拓扑提示:\n" + "\n".join(f"- {item}" for item in relation_list))
    grounding_text = _grounding_hint(value_grounding)
    if grounding_text:
        parts.append(grounding_text)
    return "\n".join(parts)


def build_prompt(
    question: str,
    recalled_pools: list[dict[str, Any]],
    domains: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    previous_dsl: dict[str, Any] | None = None,
    previous_question: str | None = None,
    history_brief: Any = None,
    prompt_mode: str = DEFAULT_PROMPT_MODE,
    top_k: int = 3,
    relation_hints: Any = None,
    value_grounding: Any = None,
) -> dict[str, Any]:
    """构造与线上推理一致的双模式 Prompt（系统提示 + 用户提示 + Token 估算）。"""
    mode = normalize_prompt_mode(prompt_mode)
    if mode == "COMPACT_LORA":
        system_prompt = _build_compact_system_prompt(
            recalled_pools,
            domains,
            previous_dsl,
            previous_question,
            history_brief,
            relation_hints=relation_hints,
            value_grounding=value_grounding,
        )
    else:
        trimmed_shots = list(few_shots or [])[: max(0, int(top_k or 3))]
        system_prompt = _build_full_system_prompt(
            recalled_pools,
            domains,
            trimmed_shots,
            previous_dsl,
            previous_question,
            history_brief,
            relation_hints=relation_hints,
            value_grounding=value_grounding,
        )
    user_prompt = str(question or "").strip()
    estimated_tokens = estimate_tokens(system_prompt) + estimate_tokens(user_prompt)
    return {
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "estimated_tokens": estimated_tokens,
        "prompt_mode": mode,
    }


def _parse_previous_dsl(previous_dsl: Any) -> dict[str, Any] | None:
    if isinstance(previous_dsl, dict):
        return previous_dsl
    if isinstance(previous_dsl, str) and previous_dsl.strip():
        try:
            parsed = json.loads(previous_dsl)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def build_prompt_for_question(
    question: str,
    previous_dsl: Any = None,
    prompt_mode: str = DEFAULT_PROMPT_MODE,
    top_k: int = 15,
    previous_question: str | None = None,
    history_brief: Any = None,
) -> dict[str, Any]:
    """从内存快照召回并构造 Prompt（供 /internal/v1/prompt/preview 与导出复用）。"""
    q = str(question or "").strip()
    mode = normalize_prompt_mode(prompt_mode)
    domains = recall_service.match_domains(q)
    recalled_pools = recall_service.recall_pools(q, top_k=top_k, domains=domains)
    few_shots = recall_service.recall_few_shots(q, domains=domains, top_k=3)
    relation_hints: list[str] = []
    try:
        graph_result = graph_completion.complete_topology(
            recalled_pools, question=q
        )
        relation_hints = list(graph_result.get("relation_hints") or [])
    except Exception:  # noqa: BLE001 - 关系图提示注入失败不影响 Prompt 构造
        relation_hints = []
    previous_payload = _parse_previous_dsl(previous_dsl)
    grounding = value_grounding_service.ground_question(q)
    return build_prompt(
        q,
        recalled_pools,
        domains=domains,
        few_shots=few_shots,
        previous_dsl=previous_payload,
        previous_question=previous_question,
        history_brief=history_brief,
        prompt_mode=mode,
        relation_hints=relation_hints,
        value_grounding=grounding,
    )
