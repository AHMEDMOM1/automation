"""
execution/filter_university_messages.py

Filters fetched WhatsApp messages per group, keeping only those relevant
to Al-Furat University based on keyword matching, thread context, and
deduplication rules defined in the directive.
"""

import hashlib
import logging
import re
import unicodedata
from collections import Counter
from datetime import datetime
from typing import Any

from config.settings import (
    LOCAL_TZ,
    MESSAGE_TYPE_DEFS,
    get_effective_keywords,
    normalize_message_types,
)

logger = logging.getLogger(__name__)

_SHORT_LATIN_RE = re.compile(r"^[A-Za-zçğıöşüÇĞİÖŞÜ]{1,4}$")
_EXACT_BOUNDARY_TOKENS = {"lab", "obs"}
_ARABIC_EXACT_BOUNDARY_TOKENS = {"لاب", "عيد", "عطل"}
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670]")
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_FILE_REF_RE = re.compile(r"\.(?:pdf|docx?|pptx?|xlsx?|zip|rar)\b", re.IGNORECASE)
_AT_ALL_OR_CODE_RE = re.compile(r"@all|\b(?:kod[u]?|code|كود)\b", re.IGNORECASE)
_SCHEDULE_OR_Q_RE = re.compile(
    r"[?؟]|\b\d{1,2}:\d{2}\b|\b(?:غدا|غداً|اليوم|بكرة|yarın|bugün|saat)\b",
    re.IGNORECASE,
)
_PROF_TITLE_RE = re.compile(
    r"(?:\bdr\.|\bprof\.|\bdoç\.|\b[A-Za-zçğıöşüÇĞİÖŞÜ]{2,20}\s+hoca(?:m|nın|ya|dan)?\b|(?:^|\s)د\.\s*[\u0621-\u064A]{2,})",
    re.IGNORECASE,
)
_QUESTION_CUE_RE = re.compile(
    r"[?؟]|\b(?:var\s+mı|yok\s+mu|olacak\s+mı|yapılacak\s+mı|işlenecek\s+mi|"
    r"alacak\s+mı|alıyor\s+mu|geldi\s+mi|geliyor\s+mu|giriyor\s+mu|açık\s+mı|"
    r"kapalı\s+mı|tatil\s+mi|iptal\s+mi|mı|mi|mu|mü)\b|"
    r"(?:^|\s)(?:هل|في\s+(?:درس|محاضرة|مختبر|لاب|دوام|عطلة|امتحان|حضور)|"
    r"شو|وين|ايمتى|متى|حد\s+عنده|حدا\s+عنده|مين\s+عنده)\b",
    re.IGNORECASE,
)
_NEGATIVE_ANSWER_RE = re.compile(
    r"\b(?:yok|hayır|hayir|olmayacak|olmayacaktır|yapılmayacak|işlenmeyecek|"
    r"gelmedi|gelmeyecek|gelmiyor|almayacak|almıyor|almıyo|girmeyecek|kapalı|"
    r"iptal|ertelendi|no|nope|none)\b|"
    r"(?:^|\s)(?:لا|لا\s+يوجد|مافي|ما\s+في|ماكو|مفيش|ملغى|ملغاة|تأجل|مؤجل)(?:\s|$|[.!؟،])",
    re.IGNORECASE,
)
_AFFIRMATIVE_ANSWER_RE = re.compile(
    r"\b(?:evet|var|olacak|yapılacak|tatil|kapalı|aynen|yes)\b|"
    r"(?:^|\s)(?:نعم|اي|ايوا|ايوة|ايه|أكيد|موجود|عطلة)(?:\s|$|[.!؟،])",
    re.IGNORECASE,
)
_SHORT_ANSWER_KEEP_RE = re.compile(
    f"{_NEGATIVE_ANSWER_RE.pattern}|{_AFFIRMATIVE_ANSWER_RE.pattern}",
    re.IGNORECASE,
)
_CLASS_ACTIVITY_RE = re.compile(
    r"\b(?:ders|dersi|dersimiz|lab|laboratuvar|lecture|class)\b|"
    r"(?<!\w)(?:ال)?لاب(?!\w)|محاضرة|درس|مختبر|جلسة",
    re.IGNORECASE,
)
_HOLIDAY_CONTEXT_RE = re.compile(
    r"\b(?:okul|okullar|üniversite|kampüs|kar|bayram|tatil|holiday|vacation)\b|"
    r"دوام|جامعة|ثلج|عطل|عطلة|إجازة|اجازة",
    re.IGNORECASE,
)
_CATEGORY_PATTERNS: dict[str, re.Pattern] | None = None
_TRIVIAL_EXACT_SET = {
    "تمام", "اي تمام", "تمام شكرا", "تمام يسلمو", "اوك", "اوكي", "اووك", "ماشي",
    "شكرا", "شكراً", "شكرا جزيلا", "يسلمو", "يسلموا", "تسلم", "تسلم يدك", "تسلم يغالي",
    "الله يسلمك", "يعطيك العافية", "يعطيك العافيه", "الله يعطيك العافية", "الله يعافيك",
    "يا هلا", "هلا", "اهلين", "السلام عليكم", "سلام عليكم", "وعليكم السلام",
    "وعليكم السلام ورحمة الله", "وعليكم السلام ورحمة الله وبركاته",
    "صباح الخير", "مساء الخير", "جزاك الله خيرا", "بارك الله فيك",
    "امين", "آمين", "نعم", "اي", "ايوا", "ايوة", "لا", "تمام التمام",
    "ok", "okay", "kk", "thx", "thanks", "thank you", "yes", "no", "lol", "haha", "hahaha",
    "evet", "hayır", "hayir", "tamam", "aynen", "aynen öyle", "aynen oyle",
    "teşekkürler", "tesekkurler", "teşekkür ederim", "tesekkur ederim",
    "rica ederim", "sağol", "sagol", "sağ ol", "eyvallah", "selam",
    "aleyküm selam", "aleykum selam", "merhaba", "görüşürüz", "gorusuruz",
    "günaydın", "gunaydin", "iyi akşamlar", "iyi aksamlar", "iyi geceler",
}


def _is_trivial_noise(text: str) -> bool:
    """Return True if message is purely punctuation/emojis or short filler greetings."""
    if not text:
        return True
    stripped = re.sub(r"[\W_]+", " ", _normalise_text(text)).strip().lower()
    if not stripped:
        return True
    if stripped in {_normalise_text(w).lower() for w in _TRIVIAL_EXACT_SET}:
        return True
    return False


def _get_category_patterns() -> dict[str, re.Pattern]:
    """Lazily compile and cache per-category keyword regexes."""
    global _CATEGORY_PATTERNS
    if _CATEGORY_PATTERNS is None:
        compiled: dict[str, re.Pattern] = {}
        for code, cfg in MESSAGE_TYPE_DEFS.items():
            if code == "all_important":
                continue
            pat = _build_keyword_regex(cfg.get("keywords", []))
            if pat is not None:
                compiled[code] = pat
        _CATEGORY_PATTERNS = compiled
    return _CATEGORY_PATTERNS


def _effective_msg_text(msg: dict[str, Any]) -> str:
    """Include quoted announcement text when the reply itself is a short bump/marker."""
    text = str(msg.get("text") or "").strip()
    quoted = str(msg.get("quoted_text") or "").strip()
    if quoted and (_is_trivial_noise(text) or len(text) < 20):
        return f"{text} {quoted}".strip()
    return text


def _append_category(cats: list[str], code: str) -> None:
    if code in MESSAGE_TYPE_DEFS and code not in cats:
        ordered = [k for k in MESSAGE_TYPE_DEFS if k != "all_important" and (k in cats or k == code)]
        cats[:] = ordered


def classify_message_categories(text: str, quoted_text: str = "") -> list[str]:
    """Return ordered list of message-type keys matched by `text` (and short quoted bumps)."""
    base = str(text or "").strip()
    qt = str(quoted_text or "").strip()
    effective = f"{base} {qt}".strip() if (qt and (_is_trivial_noise(base) or len(base) < 20)) else base
    if not effective or _is_trivial_noise(effective):
        return []
    norm = _normalise_text(effective)
    patterns = _get_category_patterns()
    matched: list[str] = []
    for code in MESSAGE_TYPE_DEFS:
        if code == "all_important":
            continue
        pat = patterns.get(code)
        hit = bool(pat is not None and pat.search(norm))
        if not hit and code == "professors":
            hit = bool(_PROF_TITLE_RE.search(effective))
        if not hit and code == "files_slides":
            hit = bool(_URL_RE.search(effective) or _FILE_REF_RE.search(effective))
        if hit:
            matched.append(code)
    return matched


def _infer_conversational_context(
    raw: list[dict[str, Any]],
    msg_categories: dict[str, list[str]],
) -> dict[str, set[str]]:
    """
    Infer implied categories from multi-turn Q&A pairs (e.g. 'Mikro lab var mı' -> 'Yok')
    and build bidirectional conversation links for reply_to and short-window Q&A pairs.
    """
    qa_neighbors: dict[str, set[str]] = {}
    id_to_idx = {m["msg_id"]: idx for idx, m in enumerate(raw)}

    def _link(a: str, b: str) -> None:
        if not a or not b or a == b:
            return
        qa_neighbors.setdefault(a, set()).add(b)
        qa_neighbors.setdefault(b, set()).add(a)

    for msg in raw:
        rep = msg.get("reply_to")
        if rep and rep in id_to_idx:
            _link(msg["msg_id"], rep)

    dts = [_parse_iso_dt(m.get("timestamp")) for m in raw]

    for i, m_i in enumerate(raw):
        mid_i = m_i["msg_id"]
        txt_i = _effective_msg_text(m_i)
        txt_i_norm = _normalise_text(txt_i)
        cats_i = msg_categories.setdefault(mid_i, [])
        is_q = bool(_QUESTION_CUE_RE.search(txt_i_norm))

        candidate_indices: list[int] = []
        for j in range(i + 1, len(raw)):
            m_j = raw[j]
            if m_j.get("reply_to") == mid_i:
                candidate_indices.append(j)
                continue
            if not is_q or (j - i) > 3:
                if (j - i) > 3 and m_j.get("reply_to") != mid_i:
                    break
                continue
            if m_j.get("sender") == m_i.get("sender"):
                continue
            if dts[i] is not None and dts[j] is not None:
                delta_sec = (dts[j] - dts[i]).total_seconds()
                if delta_sec < 0 or delta_sec > 300:
                    continue
            txt_j_probe = _normalise_text(str(m_j.get("text") or ""))
            if (
                _QUESTION_CUE_RE.search(txt_j_probe)
                and not _NEGATIVE_ANSWER_RE.search(txt_j_probe)
                and not _AFFIRMATIVE_ANSWER_RE.search(txt_j_probe)
            ):
                continue
            candidate_indices.append(j)

        for j in candidate_indices:
            m_j = raw[j]
            mid_j = m_j["msg_id"]
            txt_j_raw = str(m_j.get("text") or "").strip()
            txt_j_norm = _normalise_text(txt_j_raw)
            cats_j = msg_categories.setdefault(mid_j, [])
            is_neg = bool(_NEGATIVE_ANSWER_RE.search(txt_j_norm))
            is_aff = bool(_AFFIRMATIVE_ANSWER_RE.search(txt_j_norm))

            # Implied class/lab cancellation: "Mikro lab var mı" / "هل في محاضرة" -> "Yok" / "لا"
            has_class_or_prof_presence = bool(_CLASS_ACTIVITY_RE.search(txt_i_norm)) or (
                "professors" in cats_i
                and bool(
                    re.search(
                        r"\b(?:geldi|geliyor|gelecek|giriyor|girecek)\b|حضر|يحضر|اجى|إجا",
                        txt_i_norm,
                        re.IGNORECASE,
                    )
                )
            )
            if is_neg and has_class_or_prof_presence:
                _append_category(cats_i, "cancellations")
                _append_category(cats_j, "cancellations")
                _link(mid_i, mid_j)

            # Implied holiday confirmation: "Yarın okul var mı kar yağıyor" -> "Hayır tatil"
            if _HOLIDAY_CONTEXT_RE.search(txt_i_norm) and (
                (is_aff and ("holidays" in cats_i or bool(re.search(r"tatil|kapalı|عطل|اجازة", txt_i_norm, re.I))))
                or (is_neg and bool(re.search(r"\bokul\b|\büniversite\b|دوام", txt_i_norm, re.I)))
            ):
                _append_category(cats_i, "holidays")
                _append_category(cats_j, "holidays")
                _link(mid_i, mid_j)

            # General Q&A reply coupling for all 9 categories
            if is_q and cats_i and (j - i) <= 3 and (
                not _is_trivial_noise(txt_j_raw) or is_neg or is_aff
            ):
                _link(mid_i, mid_j)

    return qa_neighbors


def _score_message(
    text: str,
    msg_id: str,
    keyword_hits: dict[str, int],
    thread_ids: set[str],
    categories: list[str] | None = None,
) -> int:
    """Compute heuristic importance score for ranking messages across a time window."""
    if msg_id not in thread_ids and _is_trivial_noise(text):
        return 0
    score = 0
    hits = keyword_hits.get(msg_id, 0)
    if hits > 0:
        score += 10 + min(6, 2 * (hits - 1))
    elif msg_id in thread_ids:
        score += 6

    if categories:
        cat_bonus = max(
            int(MESSAGE_TYPE_DEFS[c].get("priority_bonus", 0))
            for c in categories
            if c in MESSAGE_TYPE_DEFS
        )
        score += cat_bonus + min(4, 2 * max(0, len(categories) - 1))

    if _URL_RE.search(text) or _FILE_REF_RE.search(text) or _AT_ALL_OR_CODE_RE.search(text):
        score += 7
    if _SCHEDULE_OR_Q_RE.search(text):
        score += 4

    cleaned = re.sub(r"\s+", " ", text.strip())
    if len(cleaned) >= 25 and len(cleaned.split()) >= 5 and not _is_trivial_noise(cleaned):
        score += 3
    return score

# ── Public API ────────────────────────────────────────────────────────


def _parse_iso_dt(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LOCAL_TZ)
    return dt


def filter_by_time_window(
    groups_messages: list[dict[str, Any]],
    time_window: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """
    Filter each group's messages to fall within the resolved time window.
    Supports per-group start timestamps via time_window['per_group_start'],
    and bypasses filtering when time_window['mode'] == 'all'.
    """
    if not time_window or time_window.get("mode") == "all":
        return groups_messages

    default_start = _parse_iso_dt(time_window.get("start"))
    end_dt = _parse_iso_dt(time_window.get("end"))
    per_group_start: dict[str, str] = time_window.get("per_group_start") or {}

    if not default_start and not end_dt and not per_group_start:
        return groups_messages

    filtered_groups: list[dict[str, Any]] = []
    for group in groups_messages:
        gid = group.get("group_id") or group.get("group_name", "")
        group_start = _parse_iso_dt(per_group_start.get(gid)) or default_start
        msgs = group.get("messages", [])
        kept: list[dict[str, Any]] = []

        for msg in msgs:
            msg_dt = _parse_iso_dt(msg.get("timestamp"))
            if msg_dt is None:
                # Preserve messages with unparseable timestamps rather than dropping silently
                kept.append(msg)
                continue
            if group_start and msg_dt < group_start:
                continue
            if end_dt and msg_dt > end_dt:
                continue
            kept.append(msg)

        logger.info(
            "Group %s: %d/%d messages inside time window",
            group.get("group_name", gid),
            len(kept),
            len(msgs),
        )
        filtered_groups.append({**group, "messages": kept})

    return filtered_groups


def filter_messages(
    groups_messages: list[dict[str, Any]],
    keywords_config: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """
    Filter each group's messages for university relevance.

    Parameters
    ----------
    groups_messages : list[dict]
        Output of whatsapp_fetch_messages.fetch_messages().
    keywords_config : dict | None
        Override keyword config; defaults to effective keywords (built-in + FILTER_KEYWORDS).

    Returns
    -------
    list[dict]
        Per-group result:
        {
          "group_id", "group_name",
          "messages": [filtered],
          "total_raw": int,
          "relevant_count": int,
          "unique_senders": int,
          "dominant_language": "ar" | "tr" | "en" | "mixed"
        }
    """
    kw = keywords_config if keywords_config is not None else get_effective_keywords()
    flat_keywords = _flatten_keywords(kw)
    keyword_pattern = _build_keyword_regex(flat_keywords)

    results: list[dict[str, Any]] = []

    for group in groups_messages:
        raw = group["messages"]
        relevant_ids: set[str] = set()
        seen_hashes: set[str] = set()
        filtered: list[dict[str, Any]] = []

        # Pass 1 — direct keyword matching
        for msg in raw:
            text = msg.get("text", "")
            normalised_text = _normalise_text(text)
            if keyword_pattern is not None and keyword_pattern.search(normalised_text):
                relevant_ids.add(msg["msg_id"])

        # Pass 2 — thread-context rule (replies to relevant messages)
        changed = True
        while changed:
            changed = False
            for msg in raw:
                if msg["msg_id"] in relevant_ids:
                    continue
                if msg.get("reply_to") and msg["reply_to"] in relevant_ids:
                    relevant_ids.add(msg["msg_id"])
                    changed = True

        # Pass 3 — collect, deduplicate
        for msg in raw:
            if msg["msg_id"] not in relevant_ids:
                continue
            content_hash = _content_hash(msg.get("text", ""))
            if content_hash in seen_hashes:
                continue
            seen_hashes.add(content_hash)
            filtered.append(msg)

        # Language detection
        dominant_lang = _detect_dominant_language(filtered)

        unique_senders = len({m.get("sender", "") for m in filtered})

        results.append({
            "group_id": group["group_id"],
            "group_name": group["group_name"],
            "messages": filtered,
            "total_raw": len(raw),
            "relevant_count": len(filtered),
            "unique_senders": unique_senders,
            "dominant_language": dominant_lang,
        })

        logger.info(
            "Group %s: %d/%d relevant, lang=%s",
            group["group_name"], len(filtered), len(raw), dominant_lang,
        )

    return results


def select_important_messages(
    groups_messages: list[dict[str, Any]],
    keywords_config: dict[str, list[str]] | None = None,
    message_limit: int | None = None,
    message_types: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Score all messages inside each group's time window, optionally restrict to
    selected message-type categories (plus connected reply threads), drop trivial
    filler, pick up to top `message_limit` important messages, and restore chronology.
    """
    kw = keywords_config if keywords_config is not None else get_effective_keywords()
    flat_keywords = _flatten_keywords(kw)
    keyword_pattern = _build_keyword_regex(flat_keywords)
    limit_cap = int(message_limit) if (message_limit is not None and int(message_limit) > 0) else None
    active_types = normalize_message_types(message_types)
    specific_mode = active_types != ["all_important"]
    wanted_set = set(active_types)

    results: list[dict[str, Any]] = []

    for group in groups_messages:
        raw = group.get("messages", [])
        total_in_window = len(raw)

        # Pass 1: classify categories (including bumped quotes) & keyword matches
        msg_categories: dict[str, list[str]] = {}
        keyword_hits: dict[str, int] = {}
        eff_texts: dict[str, str] = {}
        for msg in raw:
            mid = msg["msg_id"]
            eff = _effective_msg_text(msg)
            eff_texts[mid] = eff
            msg_categories[mid] = classify_message_categories(
                msg.get("text", ""), quoted_text=msg.get("quoted_text", "")
            )
            if keyword_pattern is not None:
                matches = keyword_pattern.findall(_normalise_text(eff))
                if matches:
                    keyword_hits[mid] = len({m.lower() for m in matches})

        # Pass 1b: infer conversational Q&A categories and thread links
        qa_neighbors = _infer_conversational_context(raw, msg_categories)

        # Pass 2: propagate threads bidirectionally across reply_to & Q&A links
        if specific_mode:
            thread_ids: set[str] = {
                msg["msg_id"]
                for msg in raw
                if wanted_set.intersection(msg_categories.get(msg["msg_id"], []))
            }
        else:
            thread_ids = set(keyword_hits.keys()) | {
                mid for mid, cats in msg_categories.items() if cats
            }

        changed = True
        while changed:
            changed = False
            for seed_id in list(thread_ids):
                for nb_id in qa_neighbors.get(seed_id, ()):
                    if nb_id not in thread_ids:
                        thread_ids.add(nb_id)
                        changed = True

        # Pass 3: deduplicate & score candidate messages
        seen_hashes: set[str] = set()
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for idx, msg in enumerate(raw):
            mid = msg["msg_id"]
            if specific_mode and mid not in thread_ids:
                continue
            eff = eff_texts[mid]
            c_hash = _content_hash(eff)
            if c_hash in seen_hashes:
                continue
            seen_hashes.add(c_hash)
            score = _score_message(
                eff,
                mid,
                keyword_hits,
                thread_ids,
                categories=msg_categories.get(mid),
            )
            if score >= 3:
                candidates.append((score, idx, msg))

        important_found = len(candidates)

        # Pick top-N by importance (ties broken toward newer messages), then restore chronology
        if limit_cap is not None and len(candidates) > limit_cap:
            top = sorted(candidates, key=lambda item: (item[0], item[1]), reverse=True)[:limit_cap]
            selected_raw = [item[2] for item in sorted(top, key=lambda item: item[1])]
        else:
            selected_raw = [item[2] for item in candidates]

        selected = [
            {**m, "categories": list(msg_categories.get(m["msg_id"], []))}
            for m in selected_raw
        ]
        cat_counter: Counter[str] = Counter()
        for m in selected:
            cat_counter.update(m["categories"])
        category_counts = dict(cat_counter.most_common())

        dominant_lang = _detect_dominant_language(selected)
        unique_senders = len({m.get("sender", "") for m in selected})

        results.append({
            "group_id": group["group_id"],
            "group_name": group["group_name"],
            "messages": selected,
            "total_raw": total_in_window,
            "total_in_window": total_in_window,
            "important_found": important_found,
            "relevant_count": len(selected),
            "message_limit": limit_cap,
            "selected_message_types": active_types,
            "category_counts": category_counts,
            "unique_senders": unique_senders,
            "dominant_language": dominant_lang,
        })

        logger.info(
            "Group %s: window=%d -> important=%d -> selected=%d (limit=%s, types=%s, lang=%s)",
            group["group_name"],
            total_in_window,
            important_found,
            len(selected),
            limit_cap,
            active_types,
            dominant_lang,
        )

    return results


def build_semantic_context_group(
    raw_group: dict[str, Any],
    stage1_group: dict[str, Any],
    message_limit: int | None = None,
) -> dict[str, Any]:
    """
    Build a bounded chronological conversation context for Stage-2 LLM semantic filtering,
    prioritizing Stage-1 hits + adjacent ±1 turns while preserving short Q&A answers.
    """
    raw = raw_group.get("messages", [])
    stage1_msgs = stage1_group.get("messages", [])
    stage1_by_id = {m["msg_id"]: m for m in stage1_msgs}
    stage1_ids = set(stage1_by_id.keys())

    priority_indices: set[int] = set()
    for idx, msg in enumerate(raw):
        if msg["msg_id"] in stage1_ids:
            for adj in (idx - 1, idx, idx + 1):
                if 0 <= adj < len(raw):
                    priority_indices.add(adj)

    selected_indices: list[int] = sorted(priority_indices)
    if priority_indices:
        max_ctx = min(max(int(message_limit or 35), 25), 40)
        if len(selected_indices) > max_ctx:
            # Keep exact Stage-1 hits first, then nearest neighbors up to budget
            core = [idx for idx, m in enumerate(raw) if m["msg_id"] in stage1_ids]
            extra = [idx for idx in selected_indices if idx not in set(core)]
            selected_indices = sorted((core + extra)[:max_ctx])
        elif len(selected_indices) < max_ctx:
            chosen = set(selected_indices)
            extra_candidates: list[int] = []
            for idx, msg in enumerate(raw):
                if idx in chosen:
                    continue
                txt = str(msg.get("text") or "").strip()
                eff = _effective_msg_text(msg)
                has_quote = bool(str(msg.get("quoted_text") or "").strip())
                is_short_ans = (
                    bool(_SHORT_ANSWER_KEEP_RE.search(_normalise_text(txt)))
                    and idx > 0
                    and not _is_trivial_noise(_effective_msg_text(raw[idx - 1]))
                )
                if not _is_trivial_noise(eff) or is_short_ans or has_quote:
                    extra_candidates.append(idx)
            remaining_budget = min(8, max_ctx - len(selected_indices))
            picked_extra = (
                extra_candidates[-remaining_budget:] if remaining_budget > 0 else []
            )
            selected_indices = sorted(set(selected_indices) | set(picked_extra))
    else:
        max_ctx = min(max(int(message_limit or 30), 20), 30)
        extra_candidates = []
        for idx, msg in enumerate(raw):
            txt = str(msg.get("text") or "").strip()
            eff = _effective_msg_text(msg)
            has_quote = bool(str(msg.get("quoted_text") or "").strip())
            is_short_ans = (
                bool(_SHORT_ANSWER_KEEP_RE.search(_normalise_text(txt)))
                and idx > 0
                and not _is_trivial_noise(_effective_msg_text(raw[idx - 1]))
            )
            if not _is_trivial_noise(eff) or is_short_ans or has_quote:
                extra_candidates.append(idx)
        selected_indices = extra_candidates[-max_ctx:] if max_ctx > 0 else []

    ctx_messages: list[dict[str, Any]] = []
    for idx in selected_indices:
        msg = raw[idx]
        mid = msg["msg_id"]
        cats = (
            list(stage1_by_id[mid].get("categories", []))
            if mid in stage1_by_id
            else classify_message_categories(
                msg.get("text", ""), quoted_text=msg.get("quoted_text", "")
            )
        )
        ctx_messages.append({
            **msg,
            "categories": cats,
            "stage1_hit": mid in stage1_ids,
        })

    return {
        "group_id": raw_group.get("group_id", stage1_group.get("group_id", "")),
        "group_name": raw_group.get("group_name", stage1_group.get("group_name", "")),
        "messages": ctx_messages,
        "total_raw": len(raw),
        "total_in_window": stage1_group.get("total_in_window", len(raw)),
        "stage1_matched_count": len(stage1_ids),
        "relevant_count": len(ctx_messages),
        "unique_senders": len({m.get("sender", "") for m in ctx_messages}),
        "dominant_language": _detect_dominant_language(ctx_messages),
        "selected_message_types": stage1_group.get(
            "selected_message_types", list(["all_important"])
        ),
        "category_counts": dict(stage1_group.get("category_counts", {})),
        "message_limit": stage1_group.get("message_limit"),
    }


# ── Internals ─────────────────────────────────────────────────────────


def _flatten_keywords(kw: dict[str, list[str]]) -> list[str]:
    """Flatten multi-language keyword dict to a single list."""
    flat: list[str] = []
    for keywords in kw.values():
        flat.extend(keywords)
    return flat


def _build_keyword_regex(keywords: list[str]) -> re.Pattern | None:
    """
    Build a compiled regex matching any normalised keyword (case-insensitive).
    Short Latin tokens (<=4 chars) use word boundaries to prevent substring noise.
    """
    parts: list[str] = []
    seen: set[str] = set()
    for raw_kw in keywords:
        kw = _normalise_text(raw_kw).strip()
        if not kw:
            continue
        low = kw.lower()
        if low in seen:
            continue
        seen.add(low)
        escaped = re.escape(kw)
        if low in _EXACT_BOUNDARY_TOKENS:
            parts.append(rf"(?<!\w){escaped}(?!\w)")
        elif low in _ARABIC_EXACT_BOUNDARY_TOKENS:
            parts.append(rf"(?<!\w)(?:ال)?{escaped}(?!\w)")
        elif _SHORT_LATIN_RE.match(kw):
            # Leading letter boundary allows Turkish suffixes (ders->dersinin) & underscores (_Vize_)
            parts.append(rf"(?<![A-Za-zçğıöşüÇĞİÖŞÜ]){escaped}")
        else:
            parts.append(escaped)

    if not parts:
        return None
    pattern = "|".join(parts)
    return re.compile(pattern, re.IGNORECASE | re.UNICODE)


def _normalise_text(text: str) -> str:
    """Unicode-normalise and strip Arabic diacritics/tatweel/hamza variants."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u0640", "")
    text = _ARABIC_DIACRITICS_RE.sub("", text)
    text = (
        text.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ى", "ي")
    )
    return text


def _content_hash(text: str) -> str:
    """
    Produce a normalised hash for deduplication of forwarded messages.
    Strips whitespace and normalises punctuation before hashing.
    """
    cleaned = re.sub(r"\s+", " ", text.strip())
    cleaned = unicodedata.normalize("NFKC", cleaned)
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def _detect_dominant_language(messages: list[dict[str, Any]]) -> str:
    """
    Determine dominant language by Unicode code-point ratio.

    Returns "ar", "tr", "en", or "mixed".
    """
    if not messages:
        return "en"

    arabic_chars = 0
    latin_chars = 0

    for msg in messages:
        text = msg.get("text", "")
        for ch in text:
            if "\u0600" <= ch <= "\u06FF" or "\u0750" <= ch <= "\u077F":
                arabic_chars += 1
            elif ch.isalpha():
                latin_chars += 1

    total = arabic_chars + latin_chars
    if total == 0:
        return "en"

    arabic_ratio = arabic_chars / total

    if arabic_ratio > 0.6:
        return "ar"
    elif arabic_ratio < 0.2:
        # Could be Turkish or English — simple heuristic: check for Turkish chars
        all_text = " ".join(m.get("text", "") for m in messages)
        turkish_chars = set("çğıöşüÇĞİÖŞÜ")
        if any(ch in turkish_chars for ch in all_text):
            return "tr"
        return "en"
    else:
        return "mixed"
