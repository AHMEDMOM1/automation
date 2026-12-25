"""
execution/telegram_send_digest.py

Formats and sends per-group digest messages to a Telegram chat using clean
HTML card blocks (`<blockquote>`, `<b>`, RTL U+200F marks) and numbered lists.
Handles HTML-safe message chunking for Telegram's 4096-char limit and
retries with exponential backoff on transient failures.
"""

import html
import logging
import re
import time
from datetime import datetime
from typing import Any

import httpx

from config.settings import (
    LOCAL_TZ,
    MESSAGE_TYPE_DEFS,
    TELEGRAM_BOT_TOKEN,
    format_message_types_label,
)

logger = logging.getLogger(__name__)

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
MAX_MESSAGE_LENGTH = 4096
MAX_RETRIES = 3
BACKOFF_BASE = 2  # seconds

# ── Phone-number safety net ───────────────────────────────────────────


_PHONE_CANDIDATE_RE = re.compile(r"\+?\d[\d\s\-\(\)]{7,}\d")
_CALENDAR_DATE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}|\d{2}-\d{2}-\d{4})(?:[\sT]\d{1,2})?$"
)
_ARABIC_WEEKDAYS = (
    "الإثنين",
    "الثلاثاء",
    "الأربعاء",
    "الخميس",
    "الجمعة",
    "السبت",
    "الأحد",
)


def _format_arabic_date_time(dt: datetime) -> str:
    """Format a datetime as 'الجمعة، YYYY-MM-DD  •  HH:MM' for clean RTL headers."""
    day_name = _ARABIC_WEEKDAYS[dt.weekday()]
    return f"{day_name}، {dt.strftime('%Y-%m-%d')}  •  {dt.strftime('%H:%M')}"


def _is_phone_number_match(raw: str, full_text: str = "", end_pos: int = -1) -> bool:
    """Return True if candidate looks like a real phone number rather than a calendar date/timestamp."""
    s = raw.strip()
    if _CALENDAR_DATE_RE.match(s):
        if re.match(r"^(?:\d{4}-\d{2}-\d{2}|\d{2}-\d{2}-\d{4})$", s):
            return False
        if end_pos >= 0 and full_text[end_pos : end_pos + 3] and re.match(r"^:\d{2}", full_text[end_pos : end_pos + 3]):
            return False
        if re.match(r"^(?:\d{4}-\d{2}-\d{2}|\d{2}-\d{2}-\d{4})[\sT](?:[01]?\d|2[0-3])$", s):
            return False
    digits = re.sub(r"\D", "", s)
    return (s.startswith("+") and len(digits) >= 8) or len(digits) >= 10


def _scrub_phone_numbers(text: str) -> str:
    """
    Remove phone numbers from text before sending to Telegram while preserving dates.
    This is a last-resort safety net — upstream code should already
    filter phone-heavy content, but this ensures zero leakage.
    """
    if not text:
        return text

    replacements = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal replacements
        cand = match.group(0)
        if _is_phone_number_match(cand, text, match.end()):
            replacements += 1
            return "[redacted]"
        return cand

    scrubbed = _PHONE_CANDIDATE_RE.sub(_replace, text)
    if replacements > 0 and len(scrubbed.replace("[redacted]", "").strip()) < len(text) * 0.4:
        return "[phone numbers redacted]"
    return scrubbed


def _escape_html(text: str) -> str:
    """Escape text for Telegram HTML parse_mode without encoding quotes needlessly."""
    return html.escape(str(text or ""), quote=False)


def _strip_html_tags(text: str) -> str:
    """Convert Telegram HTML formatting cleanly to plain text for fallback/inspection."""
    plain = re.sub(r"</?(?:blockquote|b|strong|i|em|u|s|code|pre|a(?:\s+[^>]*)?)>", "", str(text or ""))
    return html.unescape(plain)


# ── Public API ────────────────────────────────────────────────────────


def send_digest(
    telegram_chat_id: str,
    digests: list[dict[str, Any]],
    meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Send HTML card digest messages to a Telegram chat."""
    results: list[dict[str, Any]] = []

    header = _format_header(digests, meta=meta)
    _send_message(telegram_chat_id, header)

    for digest in digests:
        formatted = _format_digest(digest)
        chunks = _chunk_text(formatted, MAX_MESSAGE_LENGTH)
        msg_ids: list[int] = []
        status = "sent"

        for chunk in chunks:
            msg_id = _send_message(telegram_chat_id, chunk)
            if msg_id:
                msg_ids.append(msg_id)
            else:
                status = "failed"

        results.append({
            "group_id": digest["group_id"],
            "message_ids": msg_ids,
            "status": status,
        })

    return results


# ── Formatting ────────────────────────────────────────────────────────


_TIME_WINDOW_LABELS = {
    "6h": "آخر 6 ساعات",
    "12h": "آخر 12 ساعة",
    "24h": "آخر 24 ساعة",
    "48h": "آخر 48 ساعة",
    "168h": "آخر 7 أيام",
    "since_last": "منذ آخر ملخص",
    "all": "الكل (بدون قيد)",
    "custom": "فترة مخصصة",
}


def _format_window_label(tw: str) -> str:
    if tw in _TIME_WINDOW_LABELS:
        return _TIME_WINDOW_LABELS[tw]
    if tw.endswith("h") and tw[:-1].isdigit():
        return f"آخر {tw[:-1]} ساعة"
    return tw


def _single_line(text: str) -> str:
    """Collapse embedded newlines so RTL-prefixed Telegram lines never break."""
    return re.sub(r"\s*\n+\s*", " — ", text.strip()) if text else ""


def _clean_md_text(text: str) -> str:
    """Normalize plain text (scrub phones, collapse stray markdown bold/newlines) for HTML cards."""
    cleaned = _single_line(_scrub_phone_numbers(text)).replace("*", "")
    if not cleaned:
        return ""
    no_urls = re.sub(r"https?://\S+", "", cleaned)
    if no_urls.count("_") % 2 != 0:
        parts = re.split(r"(https?://\S+)", cleaned)
        cleaned = "".join(
            p if p.lower().startswith(("http://", "https://")) else p.replace("_", " ")
            for p in parts
        )
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _pick_topic_icon(topic: str) -> str:
    """Pick a subtle semantic icon for Arabic topic headers."""
    low = topic.lower()
    if any(w in low for w in ("إلغاء", "الغاء", "تأجيل", "تاجيل", "مختبر", "غياب")):
        return "🚫"
    if any(w in low for w in ("عطل", "إجازة", "اجازة", "دوام")):
        return "🏖️"
    if any(w in low for w in ("امتحان", "اختبار", "علام", "نتائ", "مذاكر", "أسئلة", "اسئلة")):
        return "📝"
    if any(w in low for w in ("ملف", "سلايد", "مواد", "مادة", "رابط", "شرائح", "مقرر")):
        return "📎"
    if any(w in low for w in ("واجب", "مشروع", "تسليم", "تدريب", "تخرج", "عرض")):
        return "💻"
    if any(w in low for w in ("أستاذ", "استاذ", "دكتور", "محاضر", "معيد")):
        return "👨‍🏫"
    if any(w in low for w in ("حضور", "كود", "توقيع", "قاعة")):
        return "✅"
    if any(w in low for w in ("استفسار", "رد", "سؤال", "مناقش")):
        return "💬"
    return "🔹"


def _wrap_blockquote(lines: list[str]) -> list[str]:
    """Wrap a non-empty list of RTL lines cleanly inside a Telegram HTML <blockquote> box."""
    trimmed = list(lines)
    while trimmed and trimmed[0] == "":
        trimmed.pop(0)
    while trimmed and trimmed[-1] == "":
        trimmed.pop()
    if not trimmed:
        return []
    out = list(trimmed)
    out[0] = f"<blockquote>{out[0]}"
    out[-1] = f"{out[-1]}</blockquote>"
    return out


def _format_bullet_lines(raw_bullet: str, index: int | None = None) -> list[str]:
    """Render titled Arabic bullets as a numbered bold HTML headline + indented body."""
    cleaned = _clean_md_text(str(raw_bullet))
    if not cleaned:
        return []
    prefix = f"{index}." if index is not None else "🔹"
    if ":" in cleaned and not cleaned.startswith("["):
        topic, rest = cleaned.split(":", 1)
        topic = topic.strip()
        rest = rest.strip()
        has_arabic = any("\u0600" <= ch <= "\u06FF" for ch in topic)
        if (
            2 <= len(topic) <= 48
            and has_arabic
            and not topic.lower().startswith(("http", "https"))
            and len(rest) >= 8
        ):
            icon = _pick_topic_icon(topic)
            return [
                f"\u200F{prefix} {icon} <b>{_escape_html(topic)}:</b>",
                f"\u200F   {_escape_html(rest)}",
            ]
    return [f"\u200F{prefix} {_escape_html(cleaned)}"]


def _format_header(
    digests: list[dict[str, Any]],
    meta: dict[str, Any] | None = None,
) -> str:
    """Create the framed Arabic RTL summary header card."""
    groups_count = len(digests)
    total_msgs = sum(d["stats"]["relevant_msgs"] for d in digests)

    now = datetime.now(LOCAL_TZ)
    ts = _format_arabic_date_time(now)

    box_lines = [
        "\u200F📋 <b>ملخص مجموعات جامعة الفرات</b>",
        f"\u200F📅 {_escape_html(ts)}",
        f"\u200F👥 المجموعات: {groups_count}  •  💬 الرسائل المطابقة: {total_msgs}",
    ]
    if meta:
        parts: list[str] = []
        tw = str(meta.get("time_window") or "").strip()
        if tw:
            parts.append(f"الفترة: {_format_window_label(tw)}")
        msg_limit = meta.get("message_limit")
        if msg_limit:
            parts.append(f"الحد: أهم {msg_limit} رسالة/مجموعة")
        max_tasks = meta.get("max_tasks")
        if max_tasks is not None:
            tasks_label = f"حتى {max_tasks}" if int(max_tasks) > 0 else "تلقائي"
            parts.append(f"حد المهام: {tasks_label}")
        if meta.get("message_types"):
            parts.append(f"النوع: {format_message_types_label(meta['message_types'], short=True)}")
        if parts:
            box_lines.append(f"\u200F⚙️ {_escape_html('  •  '.join(parts))}")
    return "\n".join(_wrap_blockquote(box_lines))


def _format_digest(digest: dict[str, Any]) -> str:
    """Format a single group digest as framed RTL HTML cards inspired by the dashboard mockup."""
    lines: list[str] = []
    stats = digest.get("stats", {})
    rel = stats.get("relevant_msgs", 0)
    senders = stats.get("senders", 0)

    lines.append(f"\u200F📌 <b>{_escape_html(_clean_md_text(digest['group_name']))}</b>")

    meta_lines: list[str] = []
    if "total_in_window" in stats:
        total_in_win = stats["total_in_window"]
        msg_limit = stats.get("message_limit")
        limit_suffix = f" / {msg_limit}" if msg_limit else ""
        meta_lines.append(
            f"\u200F📊 رسائل الفترة: {total_in_win}  •  "
            f"⭐ الأهم المختارة: {rel}{limit_suffix}  •  👥 المرسلون: {senders}"
        )
    else:
        meta_lines.append(
            f"\u200F📊 الرسائل: {rel}  •  👥 المرسلون: {senders}"
        )

    cat_counts = stats.get("category_counts")
    if isinstance(cat_counts, dict) and cat_counts:
        top_cats = [
            f"{MESSAGE_TYPE_DEFS[k]['short_label']} ({v})"
            for k, v in list(cat_counts.items())[:4]
            if k in MESSAGE_TYPE_DEFS and int(v) > 0
        ]
        if top_cats:
            meta_lines.append(f"\u200F🏷 أبرز الفئات: {_escape_html('  •  '.join(top_cats))}")
    lines.extend(_wrap_blockquote(meta_lines))

    # Summary card
    if digest.get("summary_bullets"):
        summary_box: list[str] = []
        b_idx = 0
        for bullet in digest["summary_bullets"]:
            bullet_lines = _format_bullet_lines(str(bullet), index=b_idx + 1)
            if bullet_lines:
                if b_idx > 0:
                    summary_box.append("")
                b_idx += 1
                summary_box.extend(bullet_lines)
        if summary_box:
            lines.append("")
            lines.append("\u200F📝 <b>الملخص:</b>")
            lines.extend(_wrap_blockquote(summary_box))

    # Announcements card
    if digest.get("announcements"):
        ann_box: list[str] = []
        a_idx = 0
        for ann in digest["announcements"]:
            date_val = _clean_md_text(str(ann.get("date") or ""))
            title = _clean_md_text(str(ann.get("title", "")))
            details = _clean_md_text(str(ann.get("details", "")))
            if not title and not details:
                continue
            if a_idx > 0:
                ann_box.append("")
            a_idx += 1
            ann_box.append(f"\u200F{a_idx}. 🔔 <b>{_escape_html(title or 'تنويه مهم')}</b>")
            if date_val:
                ann_box.append(f"\u200F   🗓 الموعد: {_escape_html(date_val)}")
            if details:
                ann_box.append(f"\u200F   ↳ {_escape_html(details)}")
        if ann_box:
            lines.append("")
            lines.append("\u200F📢 <b>الإعلانات والمواعيد:</b>")
            lines.extend(_wrap_blockquote(ann_box))

    # Action items card
    if digest.get("action_items"):
        act_box: list[str] = []
        t_idx = 0
        for item in digest["action_items"]:
            cleaned_item = _clean_md_text(str(item))
            if cleaned_item:
                t_idx += 1
                act_box.append(f"\u200F{t_idx}. ✅ {_escape_html(cleaned_item)}")
        if act_box:
            lines.append("")
            lines.append("\u200F⚡ <b>المطلوب منك:</b>")
            lines.extend(_wrap_blockquote(act_box))

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


# ── Sending & HTML-Safe Chunking ──────────────────────────────────────


def _chunk_text(text: str, max_len: int) -> list[str]:
    """Split text into chunks within `max_len`, preserving HTML <blockquote> balance when present."""
    if len(text) <= max_len:
        return [text]

    if "<blockquote>" not in text and "</blockquote>" not in text:
        chunks: list[str] = []
        rem = text
        while rem:
            if len(rem) <= max_len:
                chunks.append(rem)
                break
            split_at = rem.rfind("\n\n", int(max_len * 0.35), max_len)
            if split_at == -1:
                split_at = rem.rfind("\n", 0, max_len)
            if split_at == -1:
                split_at = max_len
            chunks.append(rem[:split_at].rstrip("\n"))
            rem = rem[split_at:].lstrip("\n")
        return chunks

    # HTML blockquote-aware line packer
    margin = 16  # room for closing </blockquote> if split mid-block
    safe_limit = max(64, max_len - margin)
    chunks = []
    cur_lines: list[str] = []
    cur_len = 0
    in_quote = False

    for raw_line in text.splitlines():
        line = raw_line
        # Split an anomalously huge single line safely outside tags
        while len(line) > safe_limit:
            piece = line[:safe_limit]
            # Avoid cutting inside an HTML entity like &amp; or tag <...>
            if "<" in piece and ">" not in piece.rsplit("<", 1)[-1]:
                cut = piece.rfind("<")
                if cut > 0:
                    piece = line[:cut]
            cur_lines.append(piece)
            if in_quote and "</blockquote>" not in piece:
                cur_lines[-1] += "</blockquote>"
            chunks.append("\n".join(cur_lines).strip("\n"))
            cur_lines = []
            cur_len = 0
            line = line[len(piece) :].lstrip("\n")
            if in_quote and line and not line.startswith("<blockquote>"):
                trimmed_part = line.lstrip("\u200f")
                line = f"<blockquote>\u200F{trimmed_part}"

        add_len = len(line) + (1 if cur_lines else 0)
        if cur_lines and cur_len + add_len > safe_limit:
            if in_quote:
                cur_lines[-1] = cur_lines[-1].rstrip() + "</blockquote>"
            chunks.append("\n".join(cur_lines).strip("\n"))
            cur_lines = []
            cur_len = 0
            if in_quote and line and not line.lstrip().startswith("<blockquote>"):
                stripped_ln = line.lstrip("\u200f")
                line = f"<blockquote>\u200F{stripped_ln}" if stripped_ln else "<blockquote>\u200F"

        if not cur_lines and line == "":
            continue
        cur_lines.append(line)
        cur_len += len(line) + (1 if len(cur_lines) > 1 else 0)

        # Track whether <blockquote> remains open after this line
        opens = line.count("<blockquote>")
        closes = line.count("</blockquote>")
        if opens > closes:
            in_quote = True
        elif closes > opens:
            in_quote = False

    if cur_lines:
        chunks.append("\n".join(cur_lines).strip("\n"))

    return [c for c in chunks if c.strip()]


def _send_message(
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> int | None:
    """
    Send a single Telegram message with retries and exponential backoff.
    Uses HTML parse_mode and falls back cleanly to unescaped plain text if rejected.
    """
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with httpx.Client(timeout=15) as client:
                resp = client.post(f"{TELEGRAM_API}/sendMessage", json=payload)

            if resp.status_code == 429:
                retry_after = resp.json().get("parameters", {}).get("retry_after", BACKOFF_BASE)
                logger.warning("Rate limited, retrying in %ds", retry_after)
                time.sleep(retry_after)
                continue

            # Fallback to stripped plain text if Telegram rejects HTML entities
            if resp.status_code == 400 and "parse_mode" in payload:
                logger.warning(
                    "Telegram rejected HTML formatting (%s) — falling back to plain text",
                    resp.text,
                )
                payload.pop("parse_mode", None)
                payload["text"] = _strip_html_tags(str(payload["text"]))
                continue

            resp.raise_for_status()
            return resp.json().get("result", {}).get("message_id")

        except Exception as exc:
            wait = BACKOFF_BASE ** attempt
            logger.error(
                "Send failed (attempt %d/%d): %s — retrying in %ds",
                attempt, MAX_RETRIES, exc, wait,
            )
            time.sleep(wait)

    logger.error("All retries exhausted for chat %s", chat_id)
    return None


def send_photo(chat_id: str, image_bytes: bytes, caption: str = "") -> int | None:
    """
    Send a PNG image (e.g. WhatsApp QR screenshot) to a Telegram chat.

    Returns the message_id on success, None on failure.
    """
    data = {"chat_id": chat_id, "caption": caption}
    files = {"photo": ("whatsapp_qr.png", image_bytes, "image/png")}

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with httpx.Client(timeout=30) as client:
                resp = client.post(
                    f"{TELEGRAM_API}/sendPhoto", data=data, files=files
                )

            if resp.status_code == 429:
                retry_after = resp.json().get("parameters", {}).get("retry_after", BACKOFF_BASE)
                logger.warning("Rate limited on sendPhoto, retrying in %ds", retry_after)
                time.sleep(retry_after)
                continue

            resp.raise_for_status()
            return resp.json().get("result", {}).get("message_id")

        except Exception as exc:
            wait = BACKOFF_BASE ** attempt
            logger.error(
                "sendPhoto failed (attempt %d/%d): %s — retrying in %ds",
                attempt, MAX_RETRIES, exc, wait,
            )
            time.sleep(wait)

    logger.error("All sendPhoto retries exhausted for chat %s", chat_id)
    return None
