"""
execution/telegram_send_digest.py

Formats and sends per-group digest messages to a Telegram chat.
Handles message chunking for Telegram's 4096-char limit and
retries with exponential backoff on transient failures.
"""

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


def _is_phone_number_match(raw: str, full_text: str = "", end_pos: int = -1) -> bool:
    """Return True if candidate looks like a real phone number rather than a calendar date/timestamp."""
    s = raw.strip()
    if _CALENDAR_DATE_RE.match(s):
        # Protect YYYY-MM-DD, DD-MM-YYYY, and YYYY-MM-DD HH(:MM) timestamps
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


# ── Public API ────────────────────────────────────────────────────────


def send_digest(
    telegram_chat_id: str,
    digests: list[dict[str, Any]],
    meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Send digest messages to a Telegram chat.

    Parameters
    ----------
    telegram_chat_id : str
        Target Telegram chat.
    digests : list[dict]
        Per-group digest objects from summarize_groups.summarize().
    meta : dict | None
        Optional digest metadata (e.g., message_limit, max_tasks, time_window).

    Returns
    -------
    list[dict]
        [{group_id, message_ids: [...], status: "sent"|"failed"}]
    """
    results: list[dict[str, Any]] = []

    # Header message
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
    """Strip stray asterisks and balance underscores outside URLs for Telegram Markdown v1."""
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


def _format_bullet_lines(raw_bullet: str, index: int | None = None) -> list[str]:
    """Render titled Arabic bullets as a bold numbered item + indented body for clean scannability."""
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
            return [
                f"\u200F{prefix} *{topic}:*",
                f"\u200F   {rest}",
            ]
    return [f"\u200F{prefix} {cleaned}"]


def _format_header(
    digests: list[dict[str, Any]],
    meta: dict[str, Any] | None = None,
) -> str:
    """Create the Arabic RTL header message with clean local timestamp."""
    groups_count = len(digests)
    total_msgs = sum(d["stats"]["relevant_msgs"] for d in digests)

    now = datetime.now(LOCAL_TZ)
    ts = now.strftime("%Y-%m-%d | %H:%M")

    lines = [
        "\u200F📋 *ملخص مجموعات جامعة الفرات*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"\u200F📅 {ts}",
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
            lines.append(f"\u200F⚙️ {'  •  '.join(parts)}")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


def _format_digest(digest: dict[str, Any]) -> str:
    """Format a single group digest in breathable Arabic RTL card layout."""
    lines: list[str] = []
    stats = digest.get("stats", {})
    rel = stats.get("relevant_msgs", 0)
    senders = stats.get("senders", 0)

    lines.append(f"\u200F📌 *{_clean_md_text(digest['group_name'])}*")
    if "total_in_window" in stats:
        total_in_win = stats["total_in_window"]
        msg_limit = stats.get("message_limit")
        limit_suffix = f" / {msg_limit}" if msg_limit else ""
        lines.append(
            f"\u200F📊 رسائل الفترة: {total_in_win}  •  "
            f"الأهم المختارة: {rel}{limit_suffix}  •  المرسلون: {senders}"
        )
    else:
        lines.append(
            f"\u200F📊 الرسائل: {rel}  •  المرسلون: {senders}"
        )
    cat_counts = stats.get("category_counts")
    if isinstance(cat_counts, dict) and cat_counts:
        top_cats = [
            f"{MESSAGE_TYPE_DEFS[k]['short_label']} ({v})"
            for k, v in list(cat_counts.items())[:4]
            if k in MESSAGE_TYPE_DEFS and int(v) > 0
        ]
        if top_cats:
            lines.append(f"\u200F🏷 أبرز الفئات: {'  •  '.join(top_cats)}")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    lines.append("")

    # Summary (numbered list layout)
    if digest.get("summary_bullets"):
        lines.append("\u200F📝 *الملخص:*")
        lines.append("")
        b_idx = 0
        for bullet in digest["summary_bullets"]:
            bullet_lines = _format_bullet_lines(str(bullet), index=b_idx + 1)
            if bullet_lines:
                b_idx += 1
                lines.extend(bullet_lines)
                lines.append("")

    # Announcements (numbered list; date on its own dedicated RTL line to avoid BiDi scrambling)
    if digest.get("announcements"):
        lines.append("\u200F📢 *الإعلانات والمواعيد:*")
        lines.append("")
        a_idx = 0
        for ann in digest["announcements"]:
            date_val = _clean_md_text(str(ann.get("date") or ""))
            title = _clean_md_text(str(ann.get("title", "")))
            details = _clean_md_text(str(ann.get("details", "")))
            if not title and not details:
                continue
            a_idx += 1
            lines.append(f"\u200F{a_idx}. *{title or 'تنويه مهم'}*")
            if date_val:
                lines.append(f"\u200F   🗓 الموعد: {date_val}")
            if details:
                lines.append(f"\u200F   ↳ {details}")
            lines.append("")

    # Action items (numbered list)
    if digest.get("action_items"):
        lines.append("\u200F⚡ *المطلوب منك:*")
        lines.append("")
        t_idx = 0
        for item in digest["action_items"]:
            cleaned_item = _clean_md_text(str(item))
            if cleaned_item:
                t_idx += 1
                lines.append(f"\u200F{t_idx}. ✅ {cleaned_item}")
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


# ── Sending ───────────────────────────────────────────────────────────


def _chunk_text(text: str, max_len: int) -> list[str]:
    """Split text into chunks within Telegram's limit, preferring paragraph/list boundaries."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        # Prefer splitting between sections/list items (blank line) before mid-item line break
        split_at = text.rfind("\n\n", int(max_len * 0.35), max_len)
        if split_at == -1:
            split_at = text.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(text[:split_at].rstrip("\n"))
        text = text[split_at:].lstrip("\n")
    return chunks


def _send_message(
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> int | None:
    """
    Send a single Telegram message with retries and exponential backoff.

    Returns the message_id on success, None on failure.
    """
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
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

            # Fallback to plain text if Telegram rejects Markdown formatting
            if resp.status_code == 400 and "parse_mode" in payload:
                logger.warning(
                    "Telegram rejected Markdown formatting (%s) — falling back to plain text",
                    resp.text,
                )
                payload.pop("parse_mode", None)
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
