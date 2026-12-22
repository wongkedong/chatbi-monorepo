"""Phase 9 Task 3：中文分句缓冲、逐句数值核验器与确定性模板降级。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

SENTENCE_DELIMITERS = "。；！\n"
ROUNDING_TOLERANCE = Decimal("0.01")
RLS_BANNED_WORDS = (
    "全公司",
    "全市场",
    "全部客户",
    "所有客户",
    "全体客户",
    "全行业",
)

_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(万亿|亿|万|千|%)?"
)
_DATE_RE = re.compile(
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?"
)
_PURE_NUMBER_RE = re.compile(r"^-?[0-9][0-9,]*(?:\.[0-9]+)?$")


@dataclass
class VerificationResult:
    """单句核验结果；支持布尔判断与 `ok, reason = result` 解包。"""

    verified: bool
    reason: str = ""
    invalid_numbers: list[str] = field(default_factory=list)
    banned_words: list[str] = field(default_factory=list)
    correction_feedback: str = ""

    def __bool__(self) -> bool:
        return self.verified

    def __iter__(self):
        yield self.verified
        yield self.reason


class SentenceBuffer:
    """消费流式文本片段并按 `。`、`；`、`！`、`\\n` 切分完整中文句子。"""

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, chunk: str) -> list[str]:
        if chunk:
            self._buffer += str(chunk)
        sentences: list[str] = []
        while self._buffer:
            index = -1
            for pos, char in enumerate(self._buffer):
                if char in SENTENCE_DELIMITERS:
                    index = pos
                    break
            if index < 0:
                break
            raw = self._buffer[: index + 1]
            self._buffer = self._buffer[index + 1 :]
            sentence = raw.strip()
            if sentence:
                sentences.append(sentence)
        return sentences

    def flush(self) -> list[str]:
        remainder = self._buffer.strip()
        self._buffer = ""
        return [remainder] if remainder else []

    @property
    def pending(self) -> str:
        return self._buffer


def split_summary_sentences(text: str) -> list[str]:
    """将完整总结文本按中文句末/分句标点切分为句子列表。"""
    buffer = SentenceBuffer()
    sentences = buffer.feed(str(text or ""))
    sentences.extend(buffer.flush())
    return [sentence for sentence in sentences if sentence.strip()]


def _normalize_fact_pack(fact_pack: Any) -> dict[str, Any]:
    if isinstance(fact_pack, dict):
        return fact_pack
    if hasattr(fact_pack, "model_dump"):
        try:
            payload = fact_pack.model_dump(mode="json")
            if isinstance(payload, dict):
                return payload
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        try:
            dec = Decimal(str(value))
        except InvalidOperation:
            return None
        return dec if dec.is_finite() else None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _iter_number_tokens(text: str) -> list[tuple[str, Decimal, list[Decimal]]]:
    tokens: list[tuple[str, Decimal, list[Decimal]]] = []
    for match in _NUMBER_TOKEN_RE.finditer(str(text or "")):
        raw_text = match.group(1)
        suffix = match.group(2) or ""
        raw = _to_decimal(raw_text)
        if raw is None:
            continue
        candidates = [raw]
        if suffix == "万":
            candidates.append(raw * Decimal("10000"))
        elif suffix == "亿":
            candidates.append(raw * Decimal("100000000"))
        elif suffix == "万亿":
            candidates.append(raw * Decimal("1000000000000"))
        elif suffix == "千":
            candidates.append(raw * Decimal("1000"))
        elif suffix == "%":
            candidates.append(raw / Decimal("100"))
        display = f"{raw_text}{suffix}"
        tokens.append((display, raw, candidates))
    return tokens


def _build_allowed_numbers(fact_pack: dict[str, Any]) -> list[Decimal]:
    allowed: list[Decimal] = []

    def _add(value: Decimal | None) -> None:
        if value is not None:
            allowed.append(value)

    def _add_from_text(text: Any) -> None:
        if text is None:
            return
        for _display, _raw, candidates in _iter_number_tokens(str(text)):
            for candidate in candidates:
                _add(candidate)

    for item in fact_pack.get("valid_number_pool") or []:
        _add_from_text(item)

    for profile in fact_pack.get("metrics_profile") or []:
        if not isinstance(profile, dict):
            continue
        for key in (
            "sum_display",
            "avg_display",
            "min_display",
            "max_display",
            "top3_concentration_display",
        ):
            value = profile.get(key)
            if value is not None:
                _add_from_text(value)
        for key in ("positive_count", "negative_count", "over_limit_count"):
            _add(_to_decimal(profile.get(key)))
        for item_key in ("max_item", "min_item"):
            item = profile.get(item_key)
            if isinstance(item, dict):
                _add_from_text(item.get("value_display"))

    for sample in fact_pack.get("sample_rows") or []:
        if not isinstance(sample, dict):
            continue
        for value in sample.values():
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, (int, float, Decimal)):
                _add(_to_decimal(value))
            elif isinstance(value, str):
                _add_from_text(value)

    for key in ("total_rows", "displayed_rows"):
        _add(_to_decimal(fact_pack.get(key)))

    base = list(allowed)
    for value in base:
        _add(value * Decimal("10000"))
        _add(value * Decimal("100000000"))
    return allowed


def _match_allowed(value: Decimal, allowed: list[Decimal]) -> bool:
    for candidate in allowed:
        if abs(value - candidate) <= ROUNDING_TOLERANCE:
            return True
    return False


def _is_rls_restricted(fact_pack: dict[str, Any]) -> bool:
    if bool(fact_pack.get("has_row_level_rls")):
        return True
    rls_text = str(fact_pack.get("rls_scope_text") or "").strip()
    return bool(rls_text) and "全量授权口径" not in rls_text


def _mask_known_phrases(sentence: str, fact_pack: dict[str, Any]) -> str:
    """遮蔽已知标签/实体/日期文本，避免把字段名或实体名中的数字误判为计算数值。"""
    text = str(sentence or "")
    phrases: set[str] = set()
    for key in ("rls_scope_text", "time_basis"):
        value = str(fact_pack.get(key) or "").strip()
        if value:
            phrases.add(value)

    for profile in fact_pack.get("metrics_profile") or []:
        if not isinstance(profile, dict):
            continue
        field_name = str(profile.get("field_name") or "").strip()
        if field_name:
            phrases.add(field_name)
        for item_key in ("max_item", "min_item"):
            item = profile.get(item_key)
            if isinstance(item, dict):
                entity = str(item.get("entity") or "").strip()
                if entity:
                    phrases.add(entity)

    for sample in fact_pack.get("sample_rows") or []:
        if not isinstance(sample, dict):
            continue
        for value in sample.values():
            if not isinstance(value, str):
                continue
            text_value = value.strip()
            if text_value and not _PURE_NUMBER_RE.match(text_value):
                phrases.add(text_value)

    for phrase in sorted(phrases, key=len, reverse=True):
        if phrase and phrase in text:
            text = text.replace(phrase, " ")

    text = _DATE_RE.sub(" ", text)
    return text


def verify_sentence(
    sentence: str,
    fact_pack: Any,
) -> VerificationResult:
    """核验单句：全部数字必须落在 Fact Pack 合法数字池内，且不得出现 RLS 越界词。"""
    text = str(sentence or "")
    if not text.strip():
        return VerificationResult(True)
    pack = _normalize_fact_pack(fact_pack)
    allowed = _build_allowed_numbers(pack)
    masked = _mask_known_phrases(text, pack)

    invalid_numbers: list[str] = []
    for display, _raw, candidates in _iter_number_tokens(masked):
        if not any(_match_allowed(candidate, allowed) for candidate in candidates):
            if display not in invalid_numbers:
                invalid_numbers.append(display)

    banned_words: list[str] = []
    if _is_rls_restricted(pack):
        for word in RLS_BANNED_WORDS:
            if word in text:
                banned_words.append(word)

    if not invalid_numbers and not banned_words:
        return VerificationResult(True)

    reasons: list[str] = []
    if invalid_numbers:
        reasons.append(
            "检测到 Fact Pack 之外的数字：" + "、".join(invalid_numbers[:6])
        )
    if banned_words:
        reasons.append("检测到权限范围越界表述：" + "、".join(banned_words))
    reason = "；".join(reasons)
    correction_feedback = (
        f"{reason}。请只原样引用 Fact Pack 的预格式化字段、valid_number_pool 与 "
        "rls_scope_text，严禁自行计算、单位换算或使用越界权限表述。"
    )
    return VerificationResult(
        verified=False,
        reason=reason,
        invalid_numbers=invalid_numbers,
        banned_words=banned_words,
        correction_feedback=correction_feedback,
    )


def _format_count(value: Any) -> str:
    dec = _to_decimal(value)
    if dec is None:
        return str(value if value is not None else 0)
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    return str(value)


def _scope_clause(pack: dict[str, Any]) -> str:
    scope = str(pack.get("aggregation_scope") or "FULL_MEMORY").strip().upper()
    total_rows = pack.get("total_rows")
    displayed_rows = pack.get("displayed_rows")
    if displayed_rows is None:
        displayed_rows = total_rows
    if total_rows is None:
        total_rows = displayed_rows
    if scope == "FULL_COMPANION_AGG":
        return (
            f"本次统计范围为全量 {_format_count(total_rows)} 条记录，"
            "已执行同源伴随全局聚合精确汇总"
        )
    if scope == "SAMPLE_TOP_N" or (
        bool(pack.get("is_truncated")) and scope not in {"FULL_MEMORY"}
    ):
        return f"本次统计范围仅基于前 {_format_count(displayed_rows)} 条样本"
    rows_text = _format_count(total_rows)
    return (
        f"本次统计范围为全量 {rows_text} 条记录，"
        f"本次查询共返回 {rows_text} 条结果"
    )


def _metric_clause(profile: dict[str, Any]) -> str:
    name = str(profile.get("field_name") or "").strip()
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
        pieces.append(f"最高为{entity + '的 ' if entity else ' '}{value_text}")
    elif max_display:
        pieces.append(f"最高为 {max_display}")
    if min_item and str(min_item.get("value_display") or "").strip():
        entity = str(min_item.get("entity") or "").strip()
        value_text = str(min_item.get("value_display") or "").strip()
        pieces.append(f"最低为{entity + '的 ' if entity else ' '}{value_text}")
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


def render_deterministic_template(fact_pack: Any) -> str:
    """100% 确定性模板摘要：不依赖任何 LLM，所有数值均来自 Fact Pack 预格式化字段。"""
    pack = _normalize_fact_pack(fact_pack)
    rls_text = str(pack.get("rls_scope_text") or "").strip()
    if not rls_text:
        rls_text = "当前为全量授权口径（受本次筛选条件约束）"
    scope_clause = _scope_clause(pack)
    if rls_text.endswith(("。", "；", "！", "!")):
        first_sentence = f"{rls_text}{scope_clause}。"
    else:
        first_sentence = f"{rls_text}，{scope_clause}。"

    sentences = [first_sentence]
    descriptions: list[str] = []
    for profile in pack.get("metrics_profile") or []:
        if not isinstance(profile, dict):
            continue
        description = _metric_clause(profile)
        if description:
            descriptions.append(description)

    if descriptions:
        cursor = 0
        emitted = 0
        while cursor < len(descriptions) and emitted < 3:
            group = descriptions[cursor : cursor + 2]
            sentences.append(f"{'，'.join(group)}。")
            cursor += len(group)
            emitted += 1
        if cursor < len(descriptions) and len(sentences) < 4:
            sentences.append("其余指标明细请以结果表格为准。")
    else:
        sentences.append("本次结果未包含可汇总的数值指标，请以结果表格为准。")
    return "".join(sentences[:4])


__all__ = [
    "RLS_BANNED_WORDS",
    "ROUNDING_TOLERANCE",
    "SENTENCE_DELIMITERS",
    "SentenceBuffer",
    "VerificationResult",
    "render_deterministic_template",
    "split_summary_sentences",
    "verify_sentence",
]
