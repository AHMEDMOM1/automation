"""
execution/summarize_groups.py

Produces per-group digest objects from filtered university messages
using the FreeLLMAPI gateway (OpenAI-compatible). Summaries are written
in the dominant language of each group's messages.
"""

import json
import logging
import os
import re
import time
from typing import Any

import httpx

from config.settings import (
    FREELLMAPI_API_KEY,
    FREELLMAPI_BASE_URL,
    FREELLMAPI_MODEL,
    MESSAGE_TYPE_DEFS,
    format_message_types_label,
    normalize_message_types,
)

logger = logging.getLogger(__name__)

FREELLMAPI_URL = f"{FREELLMAPI_BASE_URL}/chat/completions"
MAX_RETRIES = 4
RETRY_BACKOFF_BASE = 2
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
RETRYABLE_MODEL_STATUS_CODES = {400, 404, 413, 429, 500, 502, 503, 504}
DEFAULT_MODEL_FALLBACK_CHAIN: tuple[str, ...] = (
    "nemotron-3.5-super-vl",
    "mistral-small-3.2-24b",
    "nemotron-3.5-lightning",
    "qwen2.5-vl-72b",
    "llama-3.3-70b",
    "qwen3.6-27b",
    "qwen3.5-397b",
    "gpt-oss-120b",
    "kilo-auto",
    "free-router",
    "nemotron-3-ultra-550b-a55b",
    "auto",
)
REQUEST_TIMEOUT_SECONDS = 105
GROUP_WALL_CLOCK_BUDGET_SECONDS = 210.0
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_RESET_HINT_RE = re.compile(r"soonest\s+reset\s*~?\s*(\d+)\s*([hms])", re.IGNORECASE)


def _reset_model_cooldowns() -> None:
    """Clear cached per-model rate-limit / upstream cooldowns (primarily for tests)."""
    _MODEL_COOLDOWN_UNTIL.clear()


def _record_model_cooldown(model: str, status_code: int, body: str) -> None:
    """Cache temporary per-model cooldowns so subsequent requests skip exhausted upstream routes."""
    low = (body or "").lower()
    now = time.monotonic()
    if status_code == 404 and any(
        tok in low for tok in ("not found", "removed", "stale", "unknown model")
    ):
        # Skip dead/removed upstream catalog entries for 30 minutes
        _MODEL_COOLDOWN_UNTIL[model] = now + 1800.0
    elif status_code == 429 and any(
        tok in low for tok in ("cooldown", "exhausted", "too many requests", "paused")
    ):
        ttl = 180.0
        match = _RESET_HINT_RE.search(body or "")
        if match:
            val = int(match.group(1))
            unit = match.group(2).lower()
            mult = {"s": 1, "m": 60, "h": 3600}[unit]
            ttl = float(max(60, min(val * mult, 1800)))
        _MODEL_COOLDOWN_UNTIL[model] = now + ttl
    elif status_code in (502, 503, 504) and any(
        tok in low for tok in ("upstream", "empty_completion", "model_not_found")
    ):
        _MODEL_COOLDOWN_UNTIL[model] = now + 120.0


def _filter_cooled_models(chain: list[str]) -> list[str]:
    """Exclude models currently in cooldown; always keep at least 2 soonest-expiring fallbacks."""
    now = time.monotonic()
    for mid, until in list(_MODEL_COOLDOWN_UNTIL.items()):
        if until <= now:
            _MODEL_COOLDOWN_UNTIL.pop(mid, None)

    active = [m for m in chain if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) <= now]
    if active:
        return active
    return sorted(chain, key=lambda m: _MODEL_COOLDOWN_UNTIL.get(m, 0.0))[:2]


def _resolve_model_chain(configured_model: str | None = None) -> list[str]:
    """Build an ordered, deduplicated list of FreeLLMAPI models prioritizing JSON-reliable Instruct models."""
    raw_env = os.getenv("FREELLMAPI_FALLBACK_MODELS", "").strip()
    if raw_env:
        fallback = [m.strip() for m in raw_env.split(",") if m.strip()]
    else:
        fallback = list(DEFAULT_MODEL_FALLBACK_CHAIN)

    primary = (
        configured_model if configured_model is not None else (FREELLMAPI_MODEL or "auto")
    ).strip()

    chain: list[str] = []
    if primary and primary.lower() != "auto":
        chain.append(primary)
    for cand in fallback:
        if cand and cand not in chain:
            chain.append(cand)
    return chain or ["auto"]


# ── Public API ────────────────────────────────────────────────────────


def summarize(
    filtered_groups: list[dict[str, Any]],
    max_items: int | None = None,
    message_types: list[str] | None = None,
    semantic_filter: bool = False,
) -> list[dict[str, Any]]:
    """
    Generate a digest object for each group.

    Parameters
    ----------
    filtered_groups : list[dict]
        Output of filter_university_messages.filter_messages(), select_important_messages(),
        or build_semantic_context_group().
    max_items : int | None
        Optional maximum number of summary bullets / action items per group.
    message_types : list[str] | None
        Selected message-type filter keys guiding focus and prompt priorities.
    semantic_filter : bool
        When True, instructs the LLM to perform contextual/semantic search for `message_types`
        and returns no digest for groups with `has_matching_content=false`.
    """
    if not FREELLMAPI_API_KEY:
        logger.error("FREELLMAPI_API_KEY not set in .env")
        return [
            _error_digest(g, "FREELLMAPI_API_KEY not configured")
            for g in filtered_groups
            if g["messages"]
        ]

    digests: list[dict[str, Any]] = []

    for group in filtered_groups:
        if not group["messages"]:
            continue

        digest = _summarize_single_group(
            group,
            max_items=max_items,
            message_types=message_types,
            semantic_filter=semantic_filter,
        )
        if digest is not None:
            digests.append(digest)

    return digests


# ── Internals ─────────────────────────────────────────────────────────

_LANGUAGE_NAMES = {"ar": "Arabic", "tr": "Turkish", "en": "English", "mixed": "Arabic"}


def _resolve_item_cap(max_items: int | None) -> tuple[int, bool]:
    """Return (effective_cap, is_explicit) for summary bullets/tasks."""
    if max_items is not None and int(max_items) > 0:
        return max(1, min(int(max_items), 30)), True
    return 12, False


def _format_msg_line(
    i: int, m: dict[str, Any], show_stage1: bool = False, max_text_len: int = 320
) -> str:
    raw_ts = str(m.get("timestamp") or "").strip()
    ts_lbl = (
        raw_ts[5:16].replace("T", " ")
        if (len(raw_ts) >= 16 and "T" in raw_ts)
        else raw_ts
    )
    txt = str(m.get("text") or "").strip()[:max_text_len]
    quote = str(m.get("quoted_text") or "").strip()
    q_part = f" [اقتباس: {quote[:90]}]" if quote else ""
    s1_part = " [مطابق]" if (show_stage1 and m.get("stage1_hit")) else ""
    return f"• ({ts_lbl}) {m.get('sender', 'Unknown')}: {txt}{q_part}{s1_part}"


def _compact_semantic_messages(messages: list[dict[str, Any]], max_keep: int = 18) -> list[dict[str, Any]]:
    """Trim Stage-2 message list in compact retry mode to Stage-1 hits and immediate neighbors."""
    if len(messages) <= max_keep:
        return messages
    keep_idx: set[int] = set()
    for idx, msg in enumerate(messages):
        if msg.get("stage1_hit"):
            for adj in (idx - 1, idx, idx + 1):
                if 0 <= adj < len(messages):
                    keep_idx.add(adj)
    if not keep_idx:
        return messages[-max_keep:]
    core = [idx for idx, msg in enumerate(messages) if msg.get("stage1_hit")]
    extra = [idx for idx in sorted(keep_idx) if idx not in set(core)]
    chosen = sorted((core + extra)[:max_keep])
    return [messages[idx] for idx in chosen]


def _build_prompt(
    group: dict[str, Any],
    max_items: int | None = None,
    message_types: list[str] | None = None,
    semantic_filter: bool = False,
    compact: bool = False,
) -> str:
    """Build a compact Arabic summarisation prompt — proper nouns preserved."""
    cap, is_explicit = _resolve_item_cap(max_items)
    active_types = normalize_message_types(
        message_types or group.get("selected_message_types")
    )
    use_semantic = semantic_filter and active_types != ["all_important"]
    raw_messages = list(group["messages"])
    if (use_semantic and compact and len(raw_messages) > 16) or (compact and len(raw_messages) > 28):
        raw_messages = _compact_semantic_messages(raw_messages, max_keep=18 if use_semantic else 25)
    msg_count = len(raw_messages)
    min_bullets = 1 if use_semantic else max(1, min(msg_count, min(cap, 6)))
    per_msg_len = 170 if (compact or msg_count > 35) else 220

    messages_text = "\n".join(
        _format_msg_line(i, m, show_stage1=use_semantic, max_text_len=per_msg_len)
        for i, m in enumerate(raw_messages)
    )

    explicit_cap_rule = (
        f"\n- التزم بألا يتجاوز عدد النقاط التلخيصية {cap} نقطة، وألا يتجاوز عدد المهام المطلوبة (action_items) {cap} مهام مرتّبة حسب الأولوية."
        if is_explicit
        else ""
    )

    total_in_window = int(group.get("total_in_window") or msg_count)
    selection_note = (
        f"\n- هذه الـ {msg_count} رسائل هي أهم الرسائل المختارة من أصل {total_in_window} رسالة خلال الفترة."
        if (not use_semantic and total_in_window > msg_count)
        else ""
    )

    if compact:
        clarity_rules = (
            "- اكتب بعربية فصحى سلسة دون أرقام مرجعية أو عناوين إنجليزية أو حروف صينية.\n"
            "- ترجم (Lab ← المختبر، hoca ← الأستاذ، Mikro ← المعالجات الدقيقة، Güz ← الخريف، Şubesi ← الشعبة).\n"
            "- صِغ كل عنصر كـ «عنوان عربي: ملخص قصير» ولا تكتب نقاطاً سلبية فارغة."
        )
    else:
        clarity_rules = (
            "- اكتب بعربية فصحى سلسة ومباشرة دون ركاكة أو عبارات مبهمة.\n"
            "- ترجم المصطلحات للعربية (Lab ← المختبر، hoca ← الأستاذ، Mikro ← المعالجات الدقيقة، Güz ← الخريف، Şubesi ← الشعبة، Kalite ← الجودة، İş yeri ← التدريب الميداني، devamsızlık ← الغياب، föy ← ملف التطبيق، dataset ← مجموعة البيانات) وأبقِ أسماء الأساتذة والملفات باللاتينية.\n"
            "- يُمنع كتابة أرقام مرجعية للرسائل أو دمج حروف عربية مع لاتينية أو كلمات إنجليزية (whether) أو حروف صينية.\n"
            "- اذكر المادة والأستاذ والموعد والنتيجة بوضوح، وافصل بين أرقام الواجبات والتواريخ.\n"
            "- صِغ summary_bullets كـ «عنوان عربي قصير: ملخص واضح» دون عناوين إنجليزية أو نقاط سلبية حشوية («لم يتم ذكر أي عطل»)، وامنع التكرار بين الأقسام."
        )

    if use_semantic:
        if len(active_types) == 1 and not compact:
            c = active_types[0]
            cat_block = f"- {MESSAGE_TYPE_DEFS[c]['label']}: {MESSAGE_TYPE_DEFS[c].get('semantic_hint', '')}"
        else:
            cat_block = (
                f"- الفئات المطلوبة فقط: {format_message_types_label(active_types)}\n"
                "- يشمل السؤال والجواب الضمني مثل الاستفسار عن وجود درس والرد بـ لا/Yok."
            )
        return f"""لخّص الرسائل المطابقة دلالياً وسياقياً للفئات التالية من مجموعة {group['group_name']} ({msg_count} من أصل {total_in_window} رسالة) بالعربية الفصحى السلسة:
{cat_block}

المحادثة:
{messages_text}

القواعد:
{clarity_rules}
- ركّز حصراً على الرسائل التي تمس الفئات المطلوبة (وخاصةً الموسومة بـ [مطابق]) وتجاهل الدردشة الجانبية أو المواضيع خارج هذه الفئات.
- ممنوع ذكر أرقام الهواتف أو عبارات قالب؛ لخّص فقط ما يخص الفئات المطلوبة من 1 إلى {cap} نقطة، وإذا لم يوجد شيء مطابق لا صراحةً ولا ضمناً أعد "has_matching_content": false ومصفوفات فارغة.{explicit_cap_rule}
أعد كائن JSON واحداً فقط يبدأ بـ {{ وينتهي بـ }} بالمفاتيح:
"has_matching_content" (bool), "matched_count" (int), "summary_bullets" (array[str]), "announcements" (array[{{"title","date","details"}}]), "action_items" (array[str]).
"""

    if active_types != ["all_important"]:
        type_focus_rule = (
            f"\n- نوع الرسائل المطلوب حصراً: {format_message_types_label(active_types)}"
        )
    else:
        type_focus_rule = (
            "\n- أولويات التلخيص: إلغاء/تأجيل الدروس، العطل، تنويهات الأساتذة، الامتحانات والواجبات وأكواد الحضور والملفات."
        )

    return f"""لخّص جميع الرسائل التالية من مجموعة جامعة الفرات بالعربية الفصحى السلسة والواضحة.{selection_note}{type_focus_rule}

المجموعة: {group['group_name']} ({msg_count} رسالة خلال الفترة)
الرسائل:
{messages_text}

القواعد:
- الحد الأدنى للنقاط التلخيصية: {min_bullets} نقطة على الأقل، والمطلوب من {min_bullets} إلى {cap} نقطة تلخيصية تغطي المواضيع المهمة.{explicit_cap_rule}
{clarity_rules}
- ممنوع كتابة عبارات قالب أو أمثلة عامة أو أرقام هواتف أو حشو متكرر.
أعد كائن JSON واحداً فقط يبدأ بـ {{ وينتهي بـ }} بالمفاتيح:
"summary_bullets" (array[str]), "announcements" (array[{{"title","date","details"}}]), "action_items" (array[str]).
"""


_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thought)>.*?</(?:think|thought)>", re.IGNORECASE | re.DOTALL
)
_UNCLOSED_THINK_RE = re.compile(r"<(?:think|thought)>.*\Z", re.IGNORECASE | re.DOTALL)
_PROMPT_LEAK_MARKERS = (
    "the user wants",
    "constraints:",
    "output only valid json",
    "keep english json keys",
    "keep personal names",
    "must reflect all",
    "let's analyze",
    "let me summarize",
    "summary_bullets",
    "action_items",
    "<think>",
    "</think>",
    "نقطة بالعربية",
    "عنوان بالعربية",
    "تفاصيل بالعربية",
    "مطلوب بالعربية",
    "تاريخ اختياري",
    "تاريخ اختياري أو null",
    "مصفوفة جمل عربية",
    "مصفوفة مهام فعلية",
    "عنوان الإعلان",
    "تفاصيل الإعلان",
    "اكتب الملخص هنا",
    "placeholder",
    "example bullet",
)
_EMPTY_DATE_VALUES = {
    "",
    "null",
    "none",
    "n/a",
    "اختياري",
    "غير محدد",
    "تاريخ اختياري أو null",
}


_INTERNAL_MSG_REF_RE = re.compile(r"\bMSG\s*#\s*\d+", re.IGNORECASE)
_FOREIGN_SCRIPT_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\u3040-\u30FF\u0400-\u04FF]")
_NEGATIVE_FILLER_RE = re.compile(
    r"^(?:[^:\n]{2,40}:\s*)?(?:لم يتم (?:ذكر|الإبلاغ عن|العثور على)\s+أي\s+[^\n]+|لا (?:توجد|يوجد)\s+(?:أي\s+)?(?:عطل|إلغاء|ملفات|رسائل|تغييرات|تأجيل|إعلانات)(?:\s+(?:مذكور|مذكورة|معلن|معلنة))?(?:\s+في الرسائل|\s+خلال الفترة)?)\.?$",
    re.IGNORECASE,
)
_ENGLISH_TOPIC_ALIASES: dict[str, str] = {
    "material": "المواد والملفات",
    "materials": "المواد والملفات",
    "files/slides": "الملفات والسلايدات",
    "files & slides": "الملفات والسلايدات",
    "slides": "الملفات والسلايدات",
    "cancellation/postponement": "إلغاء أو تأجيل",
    "cancellations": "إلغاء أو تأجيل",
    "break/holiday": "العطل والإجازات",
    "holidays": "العطل والإجازات",
    "holiday": "العطل والإجازات",
    "implicit q&a": "استفسارات وردود",
    "q&a": "استفسارات وردود",
    "attendance/codes": "الحضور والأكواد",
    "attendance": "الحضور والأكواد",
    "exams/questions": "الامتحانات والأسئلة",
    "exams": "الامتحانات والأسئلة",
    "assignments/projects": "الواجبات والمشاريع",
    "assignments": "الواجبات والمشاريع",
    "professors": "تنويهات الأساتذة",
    "summary": "ملخص",
    "note": "ملاحظة",
}


def _strip_markdown_fences(raw_text: str) -> str:
    """Remove optional ```json ... ``` wrappers around an LLM response."""
    text = raw_text.strip()
    if text.startswith("```"):
        parts = text.split("\n", 1)
        text = parts[1] if len(parts) > 1 else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    return text


def _strip_reasoning_blocks(raw_text: str) -> str:
    """Strip <think>/<thought> reasoning blocks and optional markdown fences."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    return _strip_markdown_fences(cleaned)


def _bullets_look_invalid(bullets: list[str]) -> bool:
    """Detect empty bullets, MSG# ref leaks, CJK leaks, negative-only filler, or English monologues."""
    cleaned_bullets = [str(b).strip() for b in bullets if str(b).strip()]
    if not cleaned_bullets:
        return True
    if all(not any(ch.isalnum() for ch in b) for b in cleaned_bullets):
        return True
    if all(_NEGATIVE_FILLER_RE.match(b) for b in cleaned_bullets):
        return True
    joined = "\n".join(cleaned_bullets)
    low = joined.lower()
    if any(marker in low for marker in _PROMPT_LEAK_MARKERS):
        return True
    if _INTERNAL_MSG_REF_RE.search(joined) or _FOREIGN_SCRIPT_RE.search(joined):
        return True
    arabic = sum(1 for ch in joined if "\u0600" <= ch <= "\u06FF")
    latin = sum(1 for ch in joined if ch.isascii() and ch.isalpha())
    if latin >= 80 and (arabic + latin) > 0 and (arabic / (arabic + latin)) < 0.25:
        return True
    return False


def _result_looks_invalid(candidate: dict[str, Any]) -> bool:
    """Reject summary payloads with MSG# refs, CJK script leaks, or placeholder echoes."""
    bullets = [str(b) for b in (candidate.get("summary_bullets") or [])]
    if _bullets_look_invalid(bullets):
        return True

    extra_parts: list[str] = [str(a) for a in (candidate.get("action_items") or [])]
    for ann in candidate.get("announcements") or []:
        if isinstance(ann, dict):
            extra_parts.extend(
                str(ann.get(k) or "") for k in ("title", "date", "details")
            )
        else:
            extra_parts.append(str(ann))

    extra_joined = "\n".join(extra_parts)
    if _INTERNAL_MSG_REF_RE.search(extra_joined) or _FOREIGN_SCRIPT_RE.search(extra_joined):
        return True
    extra_low = extra_joined.lower()
    return any(marker in extra_low for marker in _PROMPT_LEAK_MARKERS)


def _dedupe_text_items(items: list[Any]) -> list[str]:
    """Preserve order while dropping exact or punctuation-only duplicate text items."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        txt = str(raw).strip()
        if not txt:
            continue
        key = re.sub(r"[\s.،,:؛!؟\-–—]+", " ", txt).strip().casefold()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(txt)
    return out


def _strip_md_wrappers(text: str) -> str:
    """Remove redundant Markdown bold/underline markers emitted inside LLM JSON values."""
    cleaned = re.sub(r"\*{1,2}([^*]+?)\*{1,2}", r"\1", text).replace("*", "")
    cleaned = re.sub(r"__([^_]+?)__", r"\1", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _clean_summary_text(text: str) -> str:
    """Strip markdown clutter, translate leaked English category labels, and fix joined words."""
    cleaned = _strip_md_wrappers(text)
    if not cleaned:
        return ""
    if ":" in cleaned:
        head, tail = cleaned.split(":", 1)
        alias = _ENGLISH_TOPIC_ALIASES.get(head.strip().lower())
        if alias:
            cleaned = f"{alias}: {tail.strip()}"
    # Separate glued English words and translate common academic English/mixed leaks
    cleaned = re.sub(r"([\u0600-\u06FF])([A-Za-zçğıöşüÇĞİÖŞÜ])", r"\1 \2", cleaned)
    cleaned = re.sub(r"([A-Za-zçğıöşüÇĞİÖŞÜ])([\u0600-\u06FF])", r"\1 \2", cleaned)
    cleaned = re.sub(r"\blaboratory\b", "المختبر", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bwhether\b", "ما إذا كان", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("غ üz", "الخريف").replace("غüz", "الخريف")
    cleaned = cleaned.replace("شوب ası", "الشعبة").replace("شوبası", "الشعبة")
    cleaned = cleaned.replace("هوقا", "الأستاذ")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _sanitize_llm_result(candidate: dict[str, Any]) -> dict[str, Any]:
    """Normalize validated LLM summary fields, strip noise/negative filler, and deduplicate items."""
    raw_bullets = _dedupe_text_items(
        [_clean_summary_text(str(b)) for b in (candidate.get("summary_bullets") or [])]
    )
    substantive_bullets = [b for b in raw_bullets if not _NEGATIVE_FILLER_RE.match(b)]
    clean_bullets = substantive_bullets or raw_bullets
    clean_actions = _dedupe_text_items(
        [_clean_summary_text(str(a)) for a in (candidate.get("action_items") or [])]
    )
    clean_announcements: list[dict[str, Any]] = []
    seen_anns: set[str] = set()
    for ann in candidate.get("announcements") or []:
        if not isinstance(ann, dict):
            continue
        title = _clean_summary_text(str(ann.get("title") or ""))
        details = _clean_summary_text(str(ann.get("details") or ""))
        if not title and not details:
            continue
        ann_key = re.sub(r"[\s.،,:؛!؟\-–—]+", " ", f"{title}|{details}").strip().casefold()
        if ann_key in seen_anns:
            continue
        seen_anns.add(ann_key)
        raw_date = ann.get("date")
        if raw_date is None:
            norm_date = None
        else:
            date_str = _strip_md_wrappers(str(raw_date))
            norm_date = None if date_str.lower() in _EMPTY_DATE_VALUES else date_str
        clean_announcements.append(
            {"title": title, "date": norm_date, "details": details}
        )

    out: dict[str, Any] = {
        "summary_bullets": clean_bullets,
        "announcements": clean_announcements,
        "action_items": clean_actions,
    }
    if "has_matching_content" in candidate:
        out["has_matching_content"] = bool(candidate.get("has_matching_content"))
    if isinstance(candidate.get("matched_msg_numbers"), list):
        out["matched_msg_numbers"] = list(candidate["matched_msg_numbers"])
    if isinstance(candidate.get("matched_count"), int):
        out["matched_count"] = int(candidate["matched_count"])
    return out


def _normalize_llm_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Normalize alternate JSON field aliases emitted by open-weights models."""
    out = dict(candidate)
    if not out.get("summary_bullets"):
        alt_summary = out.get("summary")
        if isinstance(alt_summary, list):
            out["summary_bullets"] = alt_summary
        elif isinstance(alt_summary, str) and alt_summary.strip():
            out["summary_bullets"] = [alt_summary.strip()]
    if not out.get("action_items") and isinstance(out.get("tasks"), list):
        out["action_items"] = out["tasks"]
    return out


_EXPECTED_JSON_KEYS = (
    "summary_bullets",
    "summary",
    "has_matching_content",
    "announcements",
    "action_items",
    "tasks",
)


def _parse_llm_json(raw_text: str) -> dict[str, Any]:
    """Parse JSON from LLM output, recovering valid summary objects embedded in prose."""
    cleaned = _strip_reasoning_blocks(raw_text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return _normalize_llm_candidate(parsed)
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while True:
        idx = cleaned.find("{", idx)
        if idx == -1:
            break
        try:
            obj, end_pos = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict):
                candidates.append(obj)
                idx = max(end_pos, idx + 1)
                continue
        except json.JSONDecodeError:
            pass
        idx += 1

    for obj in reversed(candidates):
        if any(k in obj for k in _EXPECTED_JSON_KEYS):
            return _normalize_llm_candidate(obj)
    if candidates:
        return _normalize_llm_candidate(candidates[-1])
    raise json.JSONDecodeError("Expected valid JSON object", cleaned, 0)


def _fallback_lines_result(raw_text: str, limit: int = 12) -> dict[str, Any]:
    """Convert non-empty readable LLM text into summary bullets if JSON failed."""
    lines = [
        ln.lstrip("-•* ").strip()
        for ln in _strip_reasoning_blocks(raw_text).splitlines()
        if ln.strip()
    ]
    return {
        "summary_bullets": lines[:limit],
        "announcements": [],
        "action_items": [],
    }


def _summarize_single_group(
    group: dict[str, Any],
    max_items: int | None = None,
    message_types: list[str] | None = None,
    semantic_filter: bool = False,
) -> dict[str, Any] | None:
    """Call FreeLLMAPI across a prioritized model chain with cooldown tracking and adaptive prompt compaction."""
    cap, is_explicit = _resolve_item_cap(max_items)
    use_compact = False
    prompt = _build_prompt(
        group,
        max_items=max_items,
        message_types=message_types,
        semantic_filter=semantic_filter,
        compact=use_compact,
    )

    headers = {
        "Authorization": f"Bearer {FREELLMAPI_API_KEY}",
        "Content-Type": "application/json",
    }

    system_msg = {
        "role": "system",
        "content": (
            "Output ONLY a single valid JSON object in Arabic starting with { and ending with }. "
            "Never output thinking, explanations, analysis, markdown fences, or English reasoning. "
            "Keep proper nouns and course/professor names in their original script."
        ),
    }

    error_msgs = {
        401: "Invalid API key. Check FREELLMAPI_API_KEY in .env",
        402: "FreeLLMAPI quota/credits issue. Check your provider keys",
        429: "Rate limit exceeded. Try again in a few minutes",
        500: "FreeLLMAPI server error. Try again later",
        502: "FreeLLMAPI upstream gateway error (502). Try again later",
        503: "FreeLLMAPI service temporarily unavailable (503). Try again later",
        504: "FreeLLMAPI upstream timeout (504). Try again later",
    }

    model_chain = _filter_cooled_models(_resolve_model_chain())
    total_attempts = len(model_chain)
    deadline = time.monotonic() + GROUP_WALL_CLOCK_BUDGET_SECONDS
    llm_result: dict[str, Any] | None = None
    used_model = model_chain[0] if model_chain else "auto"

    for attempt, target_model in enumerate(model_chain, 1):
        if attempt > 1 and time.monotonic() >= deadline:
            logger.warning(
                "Wall-clock budget (%.0fs) exhausted for group %s before attempt %d/%d",
                GROUP_WALL_CLOCK_BUDGET_SECONDS,
                group["group_name"],
                attempt,
                total_attempts,
            )
            return _error_digest(
                group,
                "FreeLLMAPI request timed out or dropped (WallBudgetExceeded).",
            )

        is_nemotron = "nemotron" in target_model.lower()
        effective_prompt = (
            _build_prompt(
                group,
                max_items=max_items,
                message_types=message_types,
                semantic_filter=semantic_filter,
                compact=True,
            )
            if (is_nemotron and not use_compact and len(group["messages"]) > 25)
            else prompt
        )
        req_payload: dict[str, Any] = {
            "model": target_model,
            "messages": [system_msg, {"role": "user", "content": effective_prompt}],
            "temperature": 0.1,
            "max_tokens": 4096 if is_nemotron else 8000,
        }
        if is_nemotron:
            req_payload["reasoning_effort"] = "none"
            req_payload["reasoning"] = {"effort": "none"}
            req_payload["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            with httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) as client:
                resp = client.post(FREELLMAPI_URL, headers=headers, json=req_payload)

            if not resp.is_success:
                _record_model_cooldown(target_model, resp.status_code, resp.text)
                logger.warning(
                    "FreeLLMAPI HTTP %d for model=%s group=%s (attempt %d/%d): %s",
                    resp.status_code,
                    target_model,
                    group["group_name"],
                    attempt,
                    total_attempts,
                    resp.text[:300],
                )
                if resp.status_code in RETRYABLE_MODEL_STATUS_CODES and attempt < total_attempts:
                    continue
                msg = error_msgs.get(
                    resp.status_code, f"API error (HTTP {resp.status_code})"
                )
                return _error_digest(group, msg)

            data = resp.json()
            used_model = str(data.get("model") or target_model)
            choice0 = (data.get("choices") or [{}])[0]
            finish_reason = str(choice0.get("finish_reason") or "").lower()
            raw_text = ((choice0.get("message") or {}).get("content") or "").strip()

            if not raw_text:
                logger.warning(
                    "FreeLLMAPI model=%s (requested=%s) returned empty content for %s (attempt %d/%d)",
                    used_model,
                    target_model,
                    group["group_name"],
                    attempt,
                    total_attempts,
                )
                if attempt < total_attempts:
                    if not use_compact:
                        use_compact = True
                        prompt = _build_prompt(
                            group,
                            max_items=max_items,
                            message_types=message_types,
                            semantic_filter=semantic_filter,
                            compact=True,
                        )
                    continue
                return _error_digest(group, "FreeLLMAPI returned an empty response")

            try:
                candidate = _parse_llm_json(raw_text)
                parsed_bullets = list(candidate.get("summary_bullets") or [])
                if (
                    semantic_filter
                    and candidate.get("has_matching_content") is False
                    and not parsed_bullets
                ):
                    return None
                if _result_looks_invalid(candidate):
                    logger.warning(
                        "FreeLLMAPI model=%s (requested=%s) returned invalid/placeholder/leaked JSON for %s (attempt %d/%d)",
                        used_model,
                        target_model,
                        group["group_name"],
                        attempt,
                        total_attempts,
                    )
                    if attempt < total_attempts:
                        if not use_compact:
                            use_compact = True
                            prompt = _build_prompt(
                                group,
                                max_items=max_items,
                                message_types=message_types,
                                semantic_filter=semantic_filter,
                                compact=True,
                            )
                        continue
                    return _error_digest(
                        group,
                        "Summary response was rejected due to invalid formatting/reasoning leak.",
                    )
                logger.info(
                    "✅ FreeLLMAPI summary succeeded for %s via model=%s (requested=%s, attempt %d/%d, finish=%s)",
                    group["group_name"],
                    used_model,
                    target_model,
                    attempt,
                    total_attempts,
                    finish_reason or "ok",
                )
                llm_result = _sanitize_llm_result(candidate)
                break
            except json.JSONDecodeError:
                logger.warning(
                    "FreeLLMAPI model=%s (requested=%s, finish=%s) returned non-JSON for %s (attempt %d/%d)",
                    used_model,
                    target_model,
                    finish_reason or "unknown",
                    group["group_name"],
                    attempt,
                    total_attempts,
                )
                if attempt < total_attempts:
                    if not use_compact:
                        use_compact = True
                        prompt = _build_prompt(
                            group,
                            max_items=max_items,
                            message_types=message_types,
                            semantic_filter=semantic_filter,
                            compact=True,
                        )
                    continue
                fb = _fallback_lines_result(raw_text, limit=cap)
                if _result_looks_invalid(fb):
                    return _error_digest(
                        group,
                        "Summary generation returned reasoning text instead of a valid Arabic summary.",
                    )
                llm_result = _sanitize_llm_result(fb)
                break

        except httpx.ConnectError:
            logger.error(
                "Cannot connect to FreeLLMAPI Desktop at %s for group %s",
                FREELLMAPI_URL,
                group["group_name"],
            )
            return _error_digest(
                group,
                f"Cannot connect to FreeLLMAPI Desktop ({FREELLMAPI_BASE_URL}). Make sure it is running.",
            )
        except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            logger.warning(
                "Transient FreeLLMAPI error for model=%s group=%s (attempt %d/%d): %s",
                target_model,
                group["group_name"],
                attempt,
                total_attempts,
                exc,
            )
            if attempt < total_attempts:
                if not use_compact:
                    use_compact = True
                    prompt = _build_prompt(
                        group,
                        max_items=max_items,
                        message_types=message_types,
                        semantic_filter=semantic_filter,
                        compact=True,
                    )
                continue
            return _error_digest(
                group, f"FreeLLMAPI request timed out or dropped ({type(exc).__name__})."
            )
        except Exception as exc:
            logger.error(
                "FreeLLMAPI API error for group %s: %s", group["group_name"], exc
            )
            return _error_digest(group, f"Summary unavailable: {exc}")

    if llm_result is None:
        return _error_digest(group, "Summary unavailable after retries.")

    # Derive time window from message timestamps
    timestamps = [m.get("timestamp", "") for m in group["messages"] if m.get("timestamp")]
    time_start = min(timestamps) if timestamps else ""
    time_end = max(timestamps) if timestamps else ""

    bullets = list(llm_result.get("summary_bullets") or [])
    announcements = list(llm_result.get("announcements") or [])
    actions = list(llm_result.get("action_items") or [])
    if is_explicit:
        bullets = bullets[:cap]
        actions = actions[:cap]

    stats: dict[str, Any] = {
        "relevant_msgs": group["relevant_count"],
        "senders": group["unique_senders"],
    }
    matched_nums = llm_result.get("matched_msg_numbers")
    matched_cnt = llm_result.get("matched_count")
    if semantic_filter and isinstance(matched_nums, list) and matched_nums:
        stats["relevant_msgs"] = min(len(matched_nums), len(group["messages"]))
    elif semantic_filter and isinstance(matched_cnt, int) and matched_cnt > 0:
        stats["relevant_msgs"] = min(matched_cnt, len(group["messages"]))
    if "total_in_window" in group:
        stats["total_in_window"] = group["total_in_window"]
    if "important_found" in group:
        stats["important_found"] = group["important_found"]
    if group.get("message_limit"):
        stats["message_limit"] = group["message_limit"]
    if group.get("category_counts"):
        stats["category_counts"] = dict(group["category_counts"])

    return {
        "group_id": group["group_id"],
        "group_name": group["group_name"],
        "language": group["dominant_language"],
        "generation_mode": "ai",
        "model_used": used_model,
        "time_window": {"start": time_start, "end": time_end},
        "stats": stats,
        "summary_bullets": bullets,
        "announcements": announcements,
        "action_items": actions,
    }


_URL_EXTRACT_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_FILE_EXTRACT_RE = re.compile(r"\[(?:ملف|Belge|File):\s*([^\]]+)\]", re.IGNORECASE)


def build_extractive_fallback_digest(
    group: dict[str, Any],
    max_items: int | None = None,
    message_types: list[str] | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """
    Build a clean, structured Arabic extractive digest directly from matched messages
    so users never receive raw LLM error strings when upstream free models are exhausted.
    """
    msgs = list(group.get("messages") or [])
    cap, is_explicit = _resolve_item_cap(max_items)
    effective_cap = cap if is_explicit else min(cap, 10)
    active_types = normalize_message_types(
        message_types or group.get("selected_message_types")
    )

    hits = [m for m in msgs if m.get("stage1_hit")]
    pool = hits if hits else msgs

    bullets: list[str] = []
    announcements: list[dict[str, Any]] = []
    seen_ann_keys: set[str] = set()

    for m in pool:
        txt = re.sub(r"\s+", " ", str(m.get("text") or "").strip())
        if not txt:
            continue
        raw_ts = str(m.get("timestamp") or "").strip()
        ts_lbl = (
            raw_ts[5:16].replace("T", " ")
            if (len(raw_ts) >= 16 and "T" in raw_ts)
            else raw_ts
        )
        sender = str(m.get("sender") or "عضو").strip()
        cats = [
            MESSAGE_TYPE_DEFS[c]["short_label"]
            for c in (m.get("categories") or [])
            if c in MESSAGE_TYPE_DEFS and (active_types == ["all_important"] or c in active_types)
        ]
        cat_lbl = f" ({'، '.join(cats[:2])})" if cats else ""
        snippet = txt[:175] + ("…" if len(txt) > 175 else "")
        bullets.append(f"[{ts_lbl}] {sender}{cat_lbl}: {snippet}")

        fmatch = _FILE_EXTRACT_RE.search(txt)
        umatch = _URL_EXTRACT_RE.search(txt)
        if fmatch or umatch:
            ref = fmatch.group(1).strip() if fmatch else umatch.group(0).strip()
            ref_key = ref.lower()
            if ref_key not in seen_ann_keys and len(announcements) < 5:
                seen_ann_keys.add(ref_key)
                announcements.append({
                    "title": f"مرفق/رابط: {ref[:90]}",
                    "date": raw_ts[:10] if len(raw_ts) >= 10 else None,
                    "details": f"أرسله {sender}: {txt[:140]}",
                })

    bullets = _dedupe_text_items(bullets)
    note_line = (
        "ℹ️ ملاحظة: تم إعداد هذا الملخص التلقائي مباشرةً من أهم الرسائل المطابقة بسبب ضغط مؤقت على مزوّد الذكاء الاصطناعي."
    )
    if is_explicit:
        bullets = bullets[:effective_cap]
    else:
        bullets = bullets[: max(1, effective_cap - 1)]
        if bullets and len(bullets) < effective_cap:
            bullets.append(note_line)
    if not bullets:
        bullets = [note_line]

    timestamps = [m.get("timestamp", "") for m in msgs if m.get("timestamp")]
    stats: dict[str, Any] = {
        "relevant_msgs": len(pool),
        "senders": group.get("unique_senders", len({m.get("sender", "") for m in pool})),
    }
    if "total_in_window" in group:
        stats["total_in_window"] = group["total_in_window"]
    if "important_found" in group:
        stats["important_found"] = group["important_found"]
    if group.get("message_limit"):
        stats["message_limit"] = group["message_limit"]
    if group.get("category_counts"):
        stats["category_counts"] = dict(group["category_counts"])

    return {
        "group_id": group["group_id"],
        "group_name": group["group_name"],
        "language": group.get("dominant_language", "ar"),
        "generation_mode": "extractive_fallback",
        "fallback_reason": reason,
        "time_window": {
            "start": min(timestamps) if timestamps else "",
            "end": max(timestamps) if timestamps else "",
        },
        "stats": stats,
        "summary_bullets": bullets,
        "announcements": announcements,
        "action_items": [],
    }


def _error_digest(group: dict[str, Any], error_msg: str) -> dict[str, Any]:
    """Create an error digest object when summarisation fails."""
    timestamps = [m.get("timestamp", "") for m in group["messages"] if m.get("timestamp")]
    return {
        "group_id": group["group_id"],
        "group_name": group["group_name"],
        "language": group.get("dominant_language", "en"),
        "time_window": {
            "start": min(timestamps) if timestamps else "",
            "end": max(timestamps) if timestamps else "",
        },
        "stats": {
            "relevant_msgs": group.get("relevant_count", len(group["messages"])),
            "senders": group.get("unique_senders", 0),
        },
        "summary_bullets": [f"⚠️ {error_msg}"],
        "announcements": [],
        "action_items": [],
    }
