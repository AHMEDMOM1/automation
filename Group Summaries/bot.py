"""
bot.py — Telegram Bot Entry Point

Registers the /furat_digest command with an interactive checkbox UI
for selecting which WhatsApp groups to summarize.
"""

import asyncio
import hmac
import json
import logging
import re
import signal
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import tornado.web
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config.settings import (
    AUTO_DIGEST_ENABLED,
    AUTO_DIGEST_TIME,
    AUTO_DIGEST_WINDOW,
    DIGEST_ARTIFACTS_DIR,
    DIGEST_STATE_STORE,
    FREELLMAPI_API_KEY,
    FREELLMAPI_BASE_URL,
    LOCAL_TZ,
    MESSAGE_TYPE_DEFS,
    PORT,
    REQUIRE_ALLOWED_CHAT_IDS,
    SELENIUM_PROFILE_DIR,
    TELEGRAM_ALLOWED_CHAT_IDS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_WEBHOOK_SECRET,
    TELEGRAM_WEBHOOK_URL,
    WHATSAPP_GROUP_NAMES,
    WHATSAPP_SOURCE,
    format_message_types_label,
    normalize_message_types,
)
from execution.chatbot import (
    ask_chatbot,
    clear_chat_history,
    get_last_question,
)
from execution.telegram_send_digest import (
    MAX_MESSAGE_LENGTH,
    _chunk_text,
    _escape_html,
    _scrub_phone_numbers,
    _strip_html_tags,
    _wrap_blockquote,
    send_photo,
)
from execution.user_prefs import (
    MAX_MAX_TASKS,
    MAX_MESSAGE_LIMIT,
    MIN_MESSAGE_LIMIT,
    clamp_max_tasks,
    clamp_message_limit,
    get_user_prefs,
    parse_arabic_int,
    reset_user_prefs,
    update_user_prefs,
)
from execution.whatsapp_errors import SessionExpiredError
from orchestration.digest_pipeline import run_digest

# ── Logging ───────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(name)-35s │ %(levelname)-7s │ %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("bot")
logging.getLogger("httpx").setLevel(logging.WARNING)  # suppress polling noise

# ── In-memory session state (chat_id → set of selected group names) ──

_pending_args: dict[str, dict] = {}  # chat_id → one-off time/limit override from command
_digest_lock = asyncio.Lock()

# ── Command parsing ───────────────────────────────────────────────────

_CUSTOM_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*->\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})"
)

_BTN_NEW_DIGEST = "📋 تلخيص جديد"
_BTN_LAST_DIGEST = "🗂 آخر ملخص"
_BTN_SETTINGS = "⚙️ إعدادات التلخيص"
_BTN_STATUS = "📊 حالة البوت"
_BTN_CHAT = "💬 اسأل المساعد"
_BTN_LOGIN_WA = "📱 ربط واتساب"

_TIME_LABELS = {
    "6h": "آخر 6 ساعات",
    "12h": "آخر 12 ساعة",
    "24h": "آخر 24 ساعة",
    "48h": "آخر 48 ساعة",
    "168h": "آخر 7 أيام",
    "since_last": "منذ آخر ملخص",
    "all": "الكل (بدون قيد)",
    "custom": "فترة مخصصة",
}


def _parse_args(args: list[str]) -> dict:
    """Parse /furat_digest arguments into a partial command payload."""
    raw = " ".join(args).strip()

    if not raw:
        return {"time_window": "24h"}

    m = _CUSTOM_RANGE_RE.search(raw)
    if m:
        result: dict[str, object] = {
            "time_window": "custom",
            "start_time": m.group(1).replace(" ", "T") + ":00",
            "end_time": m.group(2).replace(" ", "T") + ":00",
        }
        remainder = (raw[: m.start()] + " " + raw[m.end() :]).strip()
        for tok in remainder.split():
            num = parse_arabic_int(tok)
            if num is not None:
                result["message_limit"] = clamp_message_limit(num)
                break
        return result

    time_window = "24h"
    msg_limit: int | None = None
    for tok in raw.split():
        low = tok.lower()
        if low == "all":
            time_window = "all"
        elif low == "since_last":
            time_window = "since_last"
        elif low.endswith("h") and parse_arabic_int(low[:-1]) is not None:
            hours = parse_arabic_int(low[:-1])
            if hours is not None and hours >= 1:
                time_window = f"{hours}h"
        else:
            num = parse_arabic_int(tok)
            if num is not None:
                msg_limit = clamp_message_limit(num)

    payload: dict[str, object] = {"time_window": time_window}
    if msg_limit is not None:
        payload["message_limit"] = msg_limit
    return payload


# ── UI & Dashboard Helpers ───────────────────────────────────────────


def _format_time_window_label(tw: str) -> str:
    if tw in _TIME_LABELS:
        return _TIME_LABELS[tw]
    if tw.endswith("h") and tw[:-1].isdigit():
        return f"آخر {tw[:-1]} ساعة"
    return tw


def _format_tasks_label(max_tasks: int) -> str:
    if int(max_tasks) <= 0:
        return "تلقائي (ذكي)"
    return f"حتى {int(max_tasks)} نقطة/مهمة"


def _build_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Persistent quick-access reply keyboard below chat input."""
    return ReplyKeyboardMarkup(
        [
            [_BTN_NEW_DIGEST, _BTN_LAST_DIGEST],
            [_BTN_SETTINGS, _BTN_STATUS],
            [_BTN_CHAT, _BTN_LOGIN_WA],
        ],
        resize_keyboard=True,
    )


def _format_chat_scope_label(scope: str, short: bool = False) -> str:
    if str(scope).strip().lower() == "all":
        return "الكل" if short else "كل المجموعات المؤرشفة"
    return "المختارة" if short else "المجموعات المختارة"


def _render_chat_welcome_text(chat_id: str) -> str:
    """Build the sleek HTML card welcome layout for interactive chatbot mode."""
    prefs = get_user_prefs(chat_id)
    scope_lbl = _format_chat_scope_label(prefs.get("chat_scope", "selected"))
    selected_count = len(prefs["selected_groups"])
    total_count = len(WHATSAPP_GROUP_NAMES)
    header_card = "\n".join(_wrap_blockquote([
        "\u200F💬 <b>وضع المساعد الذكي (Chatbot)</b>",
        f"\u200F📂 النطاق: {_escape_html(scope_lbl)} ({selected_count} / {total_count})  •  🟢 متاح",
    ]))
    sec1_card = "\n".join(_wrap_blockquote([
        "\u200F1. يجيب من أرشيف واتساب مع ذكر المجموعة والمرسل والوقت.",
        "\u200F2. يدعم أيضاً أسئلة الدراسة والبرمجة والترجمة العامة.",
    ]))
    sec2_card = "\n".join(_wrap_blockquote([
        "\u200F1. هل يوجد إلغاء أو تأجيل درس أو مختبر؟",
        "\u200F2. ما هي آخر الواجبات والمواعيد والملفات؟",
        "\u200F3. في برنامج امتحانات نهائية أو فحص مشاريع تخرج؟",
    ]))
    return "\n\n".join([
        header_card,
        "\u200F⚡ <b>أولاً: المزايا</b>\n" + sec1_card,
        "\u200F💡 <b>ثانياً: أمثلة للأسئلة</b>\n" + sec2_card,
        "\u200Fأرسل سؤالك الآن مباشرة، أو اكتب <b>خروج</b> للعودة إلى لوحة التلخيص:",
    ])


def _build_chat_keyboard(
    chat_id: str, include_refresh: bool = False
) -> InlineKeyboardMarkup:
    """Compact inline button grid matching the proposed dark-card mockup."""
    prefs = get_user_prefs(chat_id)
    scope_short = _format_chat_scope_label(prefs.get("chat_scope", "selected"), short=True)
    rows: list[list[InlineKeyboardButton]] = []
    if include_refresh or get_last_question(chat_id):
        rows.append([
            InlineKeyboardButton(
                "🔄 تحديث من واتساب وإعادة الإجابة",
                callback_data="chat_refresh",
            )
        ])
    rows.append([
        InlineKeyboardButton(f"📂 النطاق: {scope_short}", callback_data="chat_scope:toggle"),
        InlineKeyboardButton("🧹 مسح الذاكرة", callback_data="chat_clear"),
    ])
    rows.append([
        InlineKeyboardButton("🔙 خروج للوحة التلخيص", callback_data="chat_exit"),
    ])
    return InlineKeyboardMarkup(rows)


def _render_dashboard_text(
    chat_id: str, pending_time: dict | None = None
) -> str:
    """Build the clean Arabic RTL status summary card for the dashboard."""
    prefs = get_user_prefs(chat_id)
    eff_tw = (pending_time or {}).get("time_window") or prefs["time_window"]
    msg_limit = (pending_time or {}).get("message_limit") or prefs["message_limit"]
    max_tasks = prefs["max_tasks"]
    selected_count = len(prefs["selected_groups"])
    total_count = len(WHATSAPP_GROUP_NAMES)

    return "\n".join([
        "\u200F🎛 *لوحة التحكم بالتلخيص*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "",
        "\u200F*أولاً: الإعدادات النشطة*",
        f"\u200F1. المجموعات: {selected_count} / {total_count}",
        f"\u200F2. الفترة: {_format_time_window_label(eff_tw)} (قراءة كامل الفترة)",
        f"\u200F3. أهم الرسائل الملخّصة: حتى {msg_limit} رسالة من الفترة",
        f"\u200F4. حد النقاط والمهام: {_format_tasks_label(max_tasks)}",
        f"\u200F5. نوع الرسائل: {format_message_types_label(prefs['message_types'])}",
        "",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "\u200Fاضغط على أي مجموعة للتبديل أو عدّل الإعدادات ثم اضغط بدء التلخيص:",
    ])


def _render_settings_text(chat_id: str) -> str:
    prefs = get_user_prefs(chat_id)
    return "\n".join([
        "\u200F⚙️ *إعدادات التلخيص المحفوظة*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "",
        "\u200F*أولاً: القيم الحالية*",
        f"\u200F1. أهم الرسائل الملخّصة: حتى {prefs['message_limit']} رسالة/مجموعة",
        f"\u200F2. حد النقاط والمهام: {_format_tasks_label(prefs['max_tasks'])}",
        f"\u200F3. الفترة الافتراضية: {_format_time_window_label(prefs['time_window'])}",
        f"\u200F4. نوع الرسائل الافتراضي: {format_message_types_label(prefs['message_types'])}",
        f"\u200F5. المجموعات المختارة: {len(prefs['selected_groups'])} / {len(WHATSAPP_GROUP_NAMES)}",
        "",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "\u200Fاختر ما تريد تعديله وسيتم حفظه تلقائياً:",
    ])


def _render_types_text(chat_id: str) -> str:
    prefs = get_user_prefs(chat_id)
    return "\n".join([
        "\u200F🏷 *اختيار نوع الرسائل المطلوب تلخيصها*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"\u200F📌 *الوضع الحالي:* {format_message_types_label(prefs['message_types'])}",
        f"\u200F💬 *الحد المختار:* أهم {prefs['message_limit']} رسالة/مجموعة",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "\u200Fيمكنك اختيار فئة واحدة أو دمج أكثر من فئة، أو اختيار الوضع الشامل لترتيب جميع الرسائل المهمة حسب الأولوية:",
    ])


def _build_keyboard(chat_id: str, view: str = "main") -> InlineKeyboardMarkup:
    """Build the multi-view Arabic inline keyboard for dashboard & settings."""
    prefs = get_user_prefs(chat_id)
    pending = _pending_args.get(chat_id) or {}
    active_limit = int(pending.get("message_limit") or prefs["message_limit"])
    active_tw = str(pending.get("time_window") or prefs["time_window"])
    active_tasks = int(prefs["max_tasks"])
    buttons: list[list[InlineKeyboardButton]] = []

    if view == "limit":
        for row_vals in ((20, 30, 50, 60), (100, 150, 200, 300)):
            buttons.append([
                InlineKeyboardButton(
                    f"✅ {v}" if v == active_limit else f"{v} رسالة",
                    callback_data=f"lim:{v}",
                )
                for v in row_vals
            ])
        buttons.append([
            InlineKeyboardButton(
                f"✏️ إدخال رقم مخصص ({MIN_MESSAGE_LIMIT}–{MAX_MESSAGE_LIMIT})",
                callback_data="lim_custom",
            )
        ])
        buttons.append([InlineKeyboardButton("🔙 رجوع للوحة التلخيص", callback_data="back_main")])
        return InlineKeyboardMarkup(buttons)

    if view == "tasks":
        buttons.append([
            InlineKeyboardButton(
                "✅ تلقائي" if active_tasks == 0 else "✨ تلقائي",
                callback_data="tsk:0",
            ),
            *[
                InlineKeyboardButton(
                    f"✅ {v}" if v == active_tasks else str(v),
                    callback_data=f"tsk:{v}",
                )
                for v in (3, 5, 8)
            ],
        ])
        buttons.append([
            InlineKeyboardButton(
                f"✅ {v}" if v == active_tasks else str(v),
                callback_data=f"tsk:{v}",
            )
            for v in (10, 15, 20, 25)
        ])
        buttons.append([
            InlineKeyboardButton(
                f"✏️ إدخال رقم مخصص (1–{MAX_MAX_TASKS})",
                callback_data="tsk_custom",
            )
        ])
        buttons.append([InlineKeyboardButton("🔙 رجوع للوحة التلخيص", callback_data="back_main")])
        return InlineKeyboardMarkup(buttons)

    if view == "time":
        for row_pairs in (
            (("6h", "آخر 6 ساعات"), ("12h", "آخر 12 ساعة")),
            (("24h", "آخر 24 ساعة"), ("48h", "آخر 48 ساعة")),
            (("168h", "آخر 7 أيام"), ("since_last", "منذ آخر ملخص")),
        ):
            buttons.append([
                InlineKeyboardButton(
                    f"✅ {lbl}" if code == active_tw else lbl,
                    callback_data=f"tw:{code}",
                )
                for code, lbl in row_pairs
            ])
        all_lbl = "الكل (بدون قيد)"
        buttons.append([
            InlineKeyboardButton(
                f"✅ {all_lbl}" if active_tw == "all" else f"📦 {all_lbl}",
                callback_data="tw:all",
            )
        ])
        buttons.append([InlineKeyboardButton("🔙 رجوع للوحة التلخيص", callback_data="back_main")])
        return InlineKeyboardMarkup(buttons)

    if view == "types":
        active_types = set(prefs["message_types"])
        all_mark = "✅" if "all_important" in active_types else "⬜"
        buttons.append([
            InlineKeyboardButton(
                f"{all_mark} 🌟 الكل — أهم {active_limit} رسالة (شامل)",
                callback_data="mt:all_important",
            )
        ])
        cat_keys = [k for k in MESSAGE_TYPE_DEFS if k != "all_important"]
        for i in range(0, len(cat_keys), 2):
            row_btns = []
            for code in cat_keys[i : i + 2]:
                mark = "✅" if code in active_types else "⬜"
                lbl = MESSAGE_TYPE_DEFS[code]["label"]
                row_btns.append(
                    InlineKeyboardButton(f"{mark} {lbl}", callback_data=f"mt:{code}")
                )
            buttons.append(row_btns)
        buttons.append([
            InlineKeyboardButton("🚀 بدء التلخيص الآن", callback_data="ok"),
            InlineKeyboardButton("🔙 رجوع للوحة التلخيص", callback_data="back_main"),
        ])
        return InlineKeyboardMarkup(buttons)

    if view == "settings":
        buttons.extend([
            [InlineKeyboardButton(f"💬 عدد الرسائل: {active_limit} رسالة", callback_data="menu_limit")],
            [InlineKeyboardButton(f"🎯 حد المهام والنقاط: {_format_tasks_label(active_tasks)}", callback_data="menu_tasks")],
            [InlineKeyboardButton(f"⏱ الفترة الافتراضية: {_format_time_window_label(active_tw)}", callback_data="menu_time")],
            [InlineKeyboardButton(f"🏷 نوع الرسائل: {format_message_types_label(prefs['message_types'], short=True)}", callback_data="menu_types")],
            [InlineKeyboardButton("🔄 إعادة الضبط للافتراضي", callback_data="reset_prefs")],
            [InlineKeyboardButton("📋 فتح لوحة التلخيص", callback_data="back_main")],
        ])
        return InlineKeyboardMarkup(buttons)

    # Default: "main" dashboard
    selected = set(prefs["selected_groups"])
    for idx, group_name in enumerate(WHATSAPP_GROUP_NAMES):
        mark = "✅" if group_name in selected else "⬜"
        buttons.append([
            InlineKeyboardButton(f"{mark} {group_name}", callback_data=f"g{idx}")
        ])

    buttons.append([
        InlineKeyboardButton("☑️ تحديد الكل", callback_data="sa"),
        InlineKeyboardButton("⬜ إلغاء التحديد", callback_data="da"),
    ])
    buttons.append([
        InlineKeyboardButton(f"⏱ {_format_time_window_label(active_tw)}", callback_data="menu_time"),
        InlineKeyboardButton(f"💬 {active_limit} رسالة", callback_data="menu_limit"),
    ])
    tasks_short = "تلقائي" if active_tasks == 0 else f"{active_tasks} مهام"
    buttons.append([
        InlineKeyboardButton(f"🎯 المهام: {tasks_short}", callback_data="menu_tasks"),
        InlineKeyboardButton("🗂 آخر ملخص", callback_data="quick_last"),
    ])
    buttons.append([
        InlineKeyboardButton(
            f"🏷 النوع: {format_message_types_label(prefs['message_types'], short=True)}",
            callback_data="menu_types",
        )
    ])
    buttons.append([
        InlineKeyboardButton("💬 اسأل المساعد", callback_data="open_chat"),
    ])
    buttons.append([
        InlineKeyboardButton("🚀 بدء التلخيص الآن", callback_data="ok"),
        InlineKeyboardButton("❌ إلغاء", callback_data="no"),
    ])
    return InlineKeyboardMarkup(buttons)


async def _safe_edit(
    query: Any,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "Markdown",
) -> None:
    """Safely edit a callback message, falling back to plain text or a new reply."""
    try:
        await query.edit_message_text(
            text, reply_markup=reply_markup, parse_mode=parse_mode
        )
        return
    except BadRequest as exc:
        msg = str(exc).lower()
        if "message is not modified" in msg:
            return
        if parse_mode:
            try:
                await query.edit_message_text(text, reply_markup=reply_markup)
                return
            except BadRequest as plain_exc:
                msg = str(plain_exc).lower()
                if "message is not modified" in msg:
                    return
        if query.message and (
            any(
                marker in msg
                for marker in (
                    "can't be edited",
                    "to edit not found",
                    "message_id_invalid",
                )
            )
            or parse_mode is not None
        ):
            logger.warning("Falling back to reply_text after edit failure: %s", msg)
            plain = _strip_html_tags(text) if parse_mode == "HTML" else text
            await query.message.reply_text(plain, reply_markup=reply_markup)
            return
        raise


# ── Handlers ──────────────────────────────────────────────────────────


def _is_authorized(chat_id: str) -> bool:
    """Restrict access to allowed chat IDs when configured or required."""
    if TELEGRAM_ALLOWED_CHAT_IDS:
        return chat_id in TELEGRAM_ALLOWED_CHAT_IDS
    if REQUIRE_ALLOWED_CHAT_IDS:
        return False
    return True


def _unauthorized_message() -> str:
    """Return an Arabic message explaining personal-only restriction."""
    if REQUIRE_ALLOWED_CHAT_IDS and not TELEGRAM_ALLOWED_CHAT_IDS:
        return (
            "🔒 البوت في وضع الاستخدام الشخصي ولم يتم تعيين TELEGRAM_ALLOWED_CHAT_IDS بعد.\n"
            "أرسل /myid لمعرفة معرّفك ثم أضفه في ملف .env أو متغيرات الخادم."
        )
    return "⛔ هذا البوت خاص ومغلق للاستخدام الشخصي فقط."


async def _send_dashboard(message: Any, chat_id: str, view: str = "main") -> None:
    if view == "settings":
        text = _render_settings_text(chat_id)
    elif view == "types":
        text = _render_types_text(chat_id)
    else:
        text = _render_dashboard_text(chat_id, _pending_args.get(chat_id))
    keyboard = _build_keyboard(chat_id, view=view)
    try:
        await message.reply_text(text, reply_markup=keyboard, parse_mode="Markdown")
    except BadRequest:
        await message.reply_text(text, reply_markup=keyboard)


async def furat_digest_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /furat_digest — show interactive dashboard UI."""
    if not update.message or not update.effective_chat:
        return

    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    update_user_prefs(chat_id, {"awaiting_input": ""})
    if context.args:
        parsed = _parse_args(context.args)
        _pending_args[chat_id] = parsed
    else:
        _pending_args.pop(chat_id, None)

    try:
        await _send_dashboard(update.message, chat_id, view="main")
    except Exception as exc:
        logger.error("Failed to send dashboard: %s", exc)
        await update.message.reply_text(f"❌ تعذّر إنشاء لوحة التلخيص: {exc}")


async def settings_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /settings — display and adjust saved digest preferences."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return
    update_user_prefs(chat_id, {"awaiting_input": ""})
    await _send_dashboard(update.message, chat_id, view="settings")


async def limit_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /limit <N> — quickly set messages-per-group count."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    raw = " ".join(context.args or []).strip()
    if not raw:
        prefs = get_user_prefs(chat_id)
        await update.message.reply_text(
            f"\u200F💬 العدد الحالي للرسائل لكل مجموعة: `{prefs['message_limit']}`\n"
            f"\u200Fلتغييره مباشرة أرسل مثلاً: `/limit 60` (من {MIN_MESSAGE_LIMIT} إلى {MAX_MESSAGE_LIMIT})",
            parse_mode="Markdown",
        )
        return

    num = parse_arabic_int(raw)
    if num is None or num < MIN_MESSAGE_LIMIT or num > MAX_MESSAGE_LIMIT:
        await update.message.reply_text(
            f"⚠️ يرجى إدخال رقم صحيح بين {MIN_MESSAGE_LIMIT} و{MAX_MESSAGE_LIMIT} (مثلاً: `/limit 60`).",
            parse_mode="Markdown",
        )
        return

    update_user_prefs(chat_id, {"message_limit": num, "awaiting_input": ""})
    _pending_args.pop(chat_id, None)
    await update.message.reply_text(
        f"\u200F✅ تم حفظ حد التلخيص لكل مجموعة: أهم {num} رسالة من الفترة."
    )
    await _send_dashboard(update.message, chat_id, view="main")


async def tasks_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /tasks <N|auto> — set max summary bullets / action items."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    raw = " ".join(context.args or []).strip()
    if not raw:
        prefs = get_user_prefs(chat_id)
        await update.message.reply_text(
            f"\u200F🎯 حد النقاط والمهام الحالي: *{_format_tasks_label(prefs['max_tasks'])}*\n"
            f"\u200Fلتغييره أرسل مثلاً: `/tasks 8` (من 1 إلى {MAX_MAX_TASKS}) أو `/tasks auto`.",
            parse_mode="Markdown",
        )
        return

    if raw.lower() in ("auto", "تلقائي", "0", "٠"):
        num = 0
    else:
        num = parse_arabic_int(raw)
        if num is None or num < 1 or num > MAX_MAX_TASKS:
            await update.message.reply_text(
                f"⚠️ يرجى إدخال رقم بين 1 و{MAX_MAX_TASKS} أو كتابة `auto` (تلقائي).",
                parse_mode="Markdown",
            )
            return

    update_user_prefs(chat_id, {"max_tasks": num, "awaiting_input": ""})
    await update.message.reply_text(f"✅ تم حفظ حد النقاط والمهام: {_format_tasks_label(num)}.")
    await _send_dashboard(update.message, chat_id, view="main")


async def _send_chunked_reply(
    message: Any,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str = "HTML",
) -> None:
    """Send long Arabic text safely split under Telegram's 4096-char limit with clean fallback."""
    chunks = _chunk_text(text, MAX_MESSAGE_LENGTH)
    for idx, chunk in enumerate(chunks):
        kb = reply_markup if idx == len(chunks) - 1 else None
        try:
            await message.reply_text(chunk, reply_markup=kb, parse_mode=parse_mode)
        except BadRequest:
            plain = _strip_html_tags(chunk) if parse_mode == "HTML" else chunk
            await message.reply_text(plain, reply_markup=kb)


async def _run_chat_question(
    message: Any,
    chat_id: str,
    question: str,
    sync_first: bool = False,
) -> None:
    """Invoke chatbot off the event loop and reply with clean RTL chunks and controls."""
    if sync_first:
        status_text = (
            "\u200F🔄 جاري تحديث رسائل واتساب ثم إعادة الإجابة عن سؤالك…\n"
            "\u200F(قد يستغرق ذلك دقيقة إلى ثلاث دقائق إذا كان هناك تراكم)"
        )
        timeout_sec = 450.0
    else:
        status_text = "\u200F⏳ جاري البحث في أرشيف الرسائل وصياغة الإجابة…"
        timeout_sec = 180.0

    status_msg = await message.reply_text(status_text)
    prefs = get_user_prefs(chat_id)
    scope = str(prefs.get("chat_scope", "selected"))
    selected = list(prefs["selected_groups"])

    try:
        if sync_first:
            if _digest_lock.locked():
                try:
                    await status_msg.edit_text(
                        "\u200F⏳ يوجد طلب تلخيص أو تحديث قيد التنفيذ حالياً، يرجى الانتظار ثم المحاولة مجدداً."
                    )
                except BadRequest:
                    await message.reply_text(
                        "\u200F⏳ يوجد طلب تلخيص أو تحديث قيد التنفيذ حالياً، يرجى الانتظار ثم المحاولة مجدداً."
                    )
                return
            async with _digest_lock:
                res = await asyncio.wait_for(
                    asyncio.to_thread(
                        ask_chatbot,
                        chat_id,
                        question,
                        scope,
                        selected,
                        True,
                        None,
                        None,
                        None,
                        True,
                    ),
                    timeout=timeout_sec,
                )
        else:
            res = await asyncio.wait_for(
                asyncio.to_thread(
                    ask_chatbot,
                    chat_id,
                    question,
                    scope,
                    selected,
                    False,
                ),
                timeout=timeout_sec,
            )
    except asyncio.TimeoutError:
        logger.error("Chatbot request timed out after %.0fs (sync_first=%s)", timeout_sec, sync_first)
        try:
            await status_msg.edit_text(
                "\u200F⏱️ انتهت مهلة الإجابة قبل وصول الرد. يرجى إعادة المحاولة أو تقليص النطاق.",
                reply_markup=_build_chat_keyboard(chat_id, include_refresh=True),
            )
        except BadRequest:
            await message.reply_text(
                "\u200F⏱️ انتهت مهلة الإجابة قبل وصول الرد. يرجى إعادة المحاولة أو تقليص النطاق.",
                reply_markup=_build_chat_keyboard(chat_id, include_refresh=True),
            )
        return
    except Exception as exc:
        logger.exception("Unexpected chatbot error: %s", exc)
        try:
            await status_msg.edit_text(
                "\u200F❌ تعذّر إكمال الإجابة بسبب خطأ غير متوقع. حاول مرة أخرى بعد لحظات.",
                reply_markup=_build_chat_keyboard(chat_id, include_refresh=True),
            )
        except BadRequest:
            await message.reply_text(
                "\u200F❌ تعذّر إكمال الإجابة بسبب خطأ غير متوقع. حاول مرة أخرى بعد لحظات.",
                reply_markup=_build_chat_keyboard(chat_id, include_refresh=True),
            )
        return

    try:
        await status_msg.delete()
    except Exception:
        pass

    formatted = str(res.get("formatted_text") or "").strip()
    if not formatted:
        formatted = "\u200Fلم أتمكن من صياغة إجابة الآن، يرجى المحاولة مجدداً."
    await _send_chunked_reply(
        message,
        formatted,
        reply_markup=_build_chat_keyboard(chat_id, include_refresh=True),
    )


async def chat_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /chat and /ask — enter interactive chatbot mode or answer a one-shot query."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    update_user_prefs(chat_id, {"awaiting_input": "chat"})
    inline_q = " ".join(context.args or []).strip()
    if inline_q:
        await _run_chat_question(update.message, chat_id, inline_q, sync_first=False)
        return

    text = _render_chat_welcome_text(chat_id)
    kb = _build_chat_keyboard(chat_id)
    try:
        await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")
    except BadRequest:
        await update.message.reply_text(_strip_html_tags(text), reply_markup=kb)


async def types_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /types — show multi-select message types dashboard."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return
    update_user_prefs(chat_id, {"awaiting_input": ""})
    await _send_dashboard(update.message, chat_id, view="types")


async def callback_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle inline dashboard, submenus, and group toggles."""
    query = update.callback_query
    try:
        await query.answer()
    except BadRequest as exc:
        logger.warning("Ignoring stale/expired callback answer error: %s", exc)
    except Exception as exc:
        logger.warning("Unexpected error answering callback query: %s", exc)

    if not query.message:
        return

    chat_id = str(query.message.chat_id)
    if not _is_authorized(chat_id):
        await _safe_edit(query, _unauthorized_message(), parse_mode=None)
        return
    data = query.data or ""
    prefs = get_user_prefs(chat_id)

    # ── Toggle a single group ─────────────────────────────────────
    if data.startswith("g") and data[1:].isdigit():
        idx = int(data[1:])
        if 0 <= idx < len(WHATSAPP_GROUP_NAMES):
            group_name = WHATSAPP_GROUP_NAMES[idx]
            selected = set(prefs["selected_groups"])
            if group_name in selected:
                selected.discard(group_name)
            else:
                selected.add(group_name)
            ordered = [g for g in WHATSAPP_GROUP_NAMES if g in selected]
            update_user_prefs(chat_id, {"selected_groups": ordered})

        await _safe_edit(
            query,
            _render_dashboard_text(chat_id, _pending_args.get(chat_id)),
            reply_markup=_build_keyboard(chat_id, view="main"),
        )
        return

    # ── Select All / Deselect All ─────────────────────────────────
    if data in ("sa", "da"):
        new_sel = list(WHATSAPP_GROUP_NAMES) if data == "sa" else []
        update_user_prefs(chat_id, {"selected_groups": new_sel})
        await _safe_edit(
            query,
            _render_dashboard_text(chat_id, _pending_args.get(chat_id)),
            reply_markup=_build_keyboard(chat_id, view="main"),
        )
        return

    # ── Submenu Navigation ────────────────────────────────────────
    if data == "menu_limit":
        await _safe_edit(
            query,
            f"\u200F💬 *اختر الحد الأقصى لأهم الرسائل المختارة من كل مجموعة:*\n\n"
            f"\u200Fالوضع الحالي: *{prefs['message_limit']} رسالة*\n"
            "\u200Fعند اختيار (آخر 24 ساعة) و(50 رسالة)، يقرأ البوت كامل رسائل آخر 24 ساعة ثم يختار أهم 50 رسالة منها لتلخيصها.",
            reply_markup=_build_keyboard(chat_id, view="limit"),
        )
        return

    if data == "menu_tasks":
        await _safe_edit(
            query,
            f"\u200F🎯 *اختر الحد الأقصى للنقاط التلخيصية والمهام لكل مجموعة:*\n\n"
            f"\u200Fالوضع الحالي: *{_format_tasks_label(prefs['max_tasks'])}*\n"
            "\u200F• `تلقائي`: يكيّف عدد النقاط حسب حجم النقاش.\n"
            "\u200F• رقم محدد: يقيّد الملخص والمهام بعدد معيّن.",
            reply_markup=_build_keyboard(chat_id, view="tasks"),
        )
        return

    if data == "menu_time":
        await _safe_edit(
            query,
            f"\u200F⏱ *اختر الفترة الزمنية الافتراضية:*\n\n"
            f"\u200Fالوضع الحالي: *{_format_time_window_label(prefs['time_window'])}*",
            reply_markup=_build_keyboard(chat_id, view="time"),
        )
        return

    if data == "menu_types":
        await _safe_edit(
            query,
            _render_types_text(chat_id),
            reply_markup=_build_keyboard(chat_id, view="types"),
        )
        return

    if data in ("back_main", "cancel_input", "chat_exit"):
        update_user_prefs(chat_id, {"awaiting_input": ""})
        await _safe_edit(
            query,
            _render_dashboard_text(chat_id, _pending_args.get(chat_id)),
            reply_markup=_build_keyboard(chat_id, view="main"),
        )
        return

    # ── Interactive Chatbot Controls ──────────────────────────────
    if data == "open_chat":
        update_user_prefs(chat_id, {"awaiting_input": "chat"})
        await _safe_edit(
            query,
            _render_chat_welcome_text(chat_id),
            reply_markup=_build_chat_keyboard(chat_id),
            parse_mode="HTML",
        )
        return

    if data == "chat_scope:toggle":
        cur_scope = str(prefs.get("chat_scope", "selected")).lower()
        new_scope = "all" if cur_scope != "all" else "selected"
        update_user_prefs(chat_id, {"chat_scope": new_scope, "awaiting_input": "chat"})
        scope_desc = _format_chat_scope_label(new_scope)
        msg_text = str(getattr(query.message, "text", "") or "")
        if "وضع المساعد الذكي" in msg_text:
            await _safe_edit(
                query,
                _render_chat_welcome_text(chat_id),
                reply_markup=_build_chat_keyboard(chat_id),
                parse_mode="HTML",
            )
        else:
            try:
                await query.edit_message_reply_markup(
                    reply_markup=_build_chat_keyboard(chat_id, include_refresh=True)
                )
            except BadRequest:
                pass
            await query.message.reply_text(
                f"\u200F📂 تم تبديل نطاق البحث إلى: <b>{_escape_html(scope_desc)}</b>.",
                parse_mode="HTML",
            )
        return

    if data == "chat_clear":
        clear_chat_history(chat_id)
        update_user_prefs(chat_id, {"awaiting_input": "chat"})
        await _safe_edit(
            query,
            "\u200F🧹 تم مسح ذاكرة المحادثة السابقة.\n"
            "\u200Fأرسل سؤالك الجديد مباشرة:",
            reply_markup=_build_chat_keyboard(chat_id, include_refresh=False),
            parse_mode=None,
        )
        return

    if data == "chat_refresh":
        last_q = get_last_question(chat_id)
        if not last_q:
            await query.message.reply_text(
                "\u200Fℹ️ لا يوجد سؤال سابق لإعادة الإجابة عنه. أرسل سؤالك أولاً.",
                reply_markup=_build_chat_keyboard(chat_id, include_refresh=False),
            )
            return
        update_user_prefs(chat_id, {"awaiting_input": "chat"})
        await _run_chat_question(query.message, chat_id, last_q, sync_first=True)
        return

    # ── Apply Presets ─────────────────────────────────────────────
    if data.startswith("lim:") and data[4:].isdigit():
        limit_val = clamp_message_limit(int(data[4:]))
        update_user_prefs(chat_id, {"message_limit": limit_val, "awaiting_input": ""})
        if chat_id in _pending_args:
            _pending_args[chat_id].pop("message_limit", None)
        await _safe_edit(
            query,
            _render_dashboard_text(chat_id, _pending_args.get(chat_id)),
            reply_markup=_build_keyboard(chat_id, view="main"),
        )
        return

    if data.startswith("tsk:") and data[4:].isdigit():
        tasks_val = clamp_max_tasks(int(data[4:]))
        update_user_prefs(chat_id, {"max_tasks": tasks_val, "awaiting_input": ""})
        await _safe_edit(
            query,
            _render_dashboard_text(chat_id, _pending_args.get(chat_id)),
            reply_markup=_build_keyboard(chat_id, view="main"),
        )
        return

    if data.startswith("tw:"):
        tw_val = data[3:].strip() or "24h"
        update_user_prefs(chat_id, {"time_window": tw_val, "awaiting_input": ""})
        if chat_id in _pending_args:
            _pending_args[chat_id]["time_window"] = tw_val
        await _safe_edit(
            query,
            _render_dashboard_text(chat_id, _pending_args.get(chat_id)),
            reply_markup=_build_keyboard(chat_id, view="main"),
        )
        return

    if data.startswith("mt:"):
        code = data[3:].strip()
        if code in MESSAGE_TYPE_DEFS:
            if code == "all_important":
                new_types = ["all_important"]
            else:
                current = [c for c in prefs["message_types"] if c != "all_important"]
                if code in current:
                    current.remove(code)
                else:
                    current.append(code)
                new_types = normalize_message_types(current)
            update_user_prefs(chat_id, {"message_types": new_types, "awaiting_input": ""})
        await _safe_edit(
            query,
            _render_types_text(chat_id),
            reply_markup=_build_keyboard(chat_id, view="types"),
        )
        return

    if data == "reset_prefs":
        reset_user_prefs(chat_id)
        _pending_args.pop(chat_id, None)
        await _safe_edit(
            query,
            _render_settings_text(chat_id),
            reply_markup=_build_keyboard(chat_id, view="settings"),
        )
        return

    # ── Custom Numeric Prompts ────────────────────────────────────
    if data in ("lim_custom", "tsk_custom"):
        field = "message_limit" if data == "lim_custom" else "max_tasks"
        update_user_prefs(chat_id, {"awaiting_input": field})
        cancel_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء والرجوع", callback_data="cancel_input")]
        ])
        if field == "message_limit":
            prompt = (
                f"\u200F✏️ *أرسل الآن عدد الرسائل المطلوب لكل مجموعة* "
                f"(رقم بين {MIN_MESSAGE_LIMIT} و{MAX_MESSAGE_LIMIT}، مثلاً: `60` أو `80`):"
            )
        else:
            prompt = (
                f"\u200F✏️ *أرسل الآن الحد الأقصى للمهام والنقاط* "
                f"(رقم بين 1 و{MAX_MAX_TASKS}، أو `0` / `تلقائي` للوضع الذكي):"
            )
        await _safe_edit(query, prompt, reply_markup=cancel_kb)
        return

    # ── Quick Last Digest ─────────────────────────────────────────
    if data == "quick_last":
        text, err = _format_last_digest_text()
        await _safe_edit(
            query,
            text or err,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 رجوع للوحة التلخيص", callback_data="back_main")]
            ]),
            parse_mode="HTML" if text else None,
        )
        return

    # ── Cancel ────────────────────────────────────────────────────
    if data == "no":
        _pending_args.pop(chat_id, None)
        update_user_prefs(chat_id, {"awaiting_input": ""})
        reopen_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📋 فتح لوحة التلخيص", callback_data="back_main")]]
        )
        await _safe_edit(
            query,
            "\u200F❌ تم إلغاء التلخيص.\n"
            "\u200Fيمكنك إعادة فتح لوحة التلخيص في أي وقت من الزر أدناه:",
            reply_markup=reopen_kb,
            parse_mode=None,
        )
        return

    # ── Quick Expand & Re-run From Empty Digest Notice ────────────
    if data.startswith("run_tw:"):
        tw_val = data[7:].strip() or "24h"
        update_user_prefs(chat_id, {"time_window": tw_val, "awaiting_input": ""})
        _pending_args.pop(chat_id, None)
        data = "ok"

    # ── Confirm & Run Digest ──────────────────────────────────────
    if data == "ok":
        pending = _pending_args.pop(chat_id, {})
        prefs = update_user_prefs(chat_id, {"awaiting_input": ""})
        selected_list = list(prefs["selected_groups"])
        msg_limit = int(pending.get("message_limit") or prefs["message_limit"])
        max_tasks = int(prefs["max_tasks"])
        eff_tw = dict(pending) if pending else {"time_window": prefs["time_window"]}

        if not selected_list:
            await _safe_edit(
                query,
                "⚠️ لم تختر أي مجموعة. حدّد مجموعة واحدة على الأقل ثم ابدأ مجدداً.",
                reply_markup=_build_keyboard(chat_id, view="main"),
                parse_mode=None,
            )
            return

        if _digest_lock.locked():
            await _safe_edit(
                query,
                "⏳ يوجد طلب تلخيص قيد التنفيذ حالياً، يرجى الانتظار حتى ينتهي ثم المحاولة مجدداً.",
                parse_mode=None,
            )
            return

        group_names = "\n".join(f"\u200F📌 المجموعة: {g}" for g in selected_list)
        tw_label = _format_time_window_label(str(eff_tw.get("time_window", prefs["time_window"])))
        msg_types = list(prefs["message_types"])
        await _safe_edit(
            query,
            f"\u200F⏳ *جاري قراءة كامل رسائل الفترة ({tw_label}) واختيار أهم {msg_limit} رسالة من {len(selected_list)} مجموعة…*\n"
            f"\u200F🎯 حد المهام: {_format_tasks_label(max_tasks)}\n"
            f"\u200F🏷 نوع الرسائل: {format_message_types_label(msg_types)}\n\n"
            f"{group_names}",
        )

        command_payload = {
            "request_id": str(uuid.uuid4()),
            "telegram_chat_id": chat_id,
            "command": "/furat_digest",
            "groups_scope": "list",
            "groups_list": selected_list,
            "message_limit": msg_limit,
            "max_tasks": max_tasks,
            "message_types": msg_types,
            **eff_tw,
        }

        logger.info(
            "Digest request %s — %d groups, limit=%d, max_tasks=%d: %s",
            command_payload["request_id"],
            len(selected_list),
            msg_limit,
            max_tasks,
            selected_list,
        )

        try:
            async with _digest_lock:
                result = await asyncio.wait_for(
                    asyncio.to_thread(run_digest, command_payload),
                    timeout=450.0,
                )
        except asyncio.TimeoutError:
            logger.error("Digest %s timed out after 450s", command_payload["request_id"])
            await query.message.reply_text(
                "\u200F⏱️ انتهت مهلة قراءة الرسائل أو التلخيص قبل وصول الرد.\n"
                "\u200Fيرجى المحاولة مجدداً من الزر أدناه:",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📋 فتح لوحة التلخيص", callback_data="back_main")]]
                ),
            )
            return
        except Exception as exc:
            logger.exception(
                "Unexpected error running digest %s: %s", command_payload["request_id"], exc
            )
            await query.message.reply_text(
                f"\u200F❌ تعذر إكمال التلخيص بسبب خطأ غير متوقع: {exc}\n"
                "\u200Fيمكنك إعادة فتح لوحة التلخيص من الزر أدناه:",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📋 فتح لوحة التلخيص", callback_data="back_main")]]
                ),
            )
            return

        if result["status"] == "success":
            logger.info("Digest %s completed", command_payload["request_id"])
        else:
            logger.error("Digest %s failed: %s", command_payload["request_id"], result["details"])

        return


async def myid_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /myid — return the sender's Telegram chat ID."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    await update.message.reply_text(
        f"🆔 معرّف المحادثة الخاص بك (Chat ID):\n`{chat_id}`",
        parse_mode="Markdown",
    )


async def login_wa_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /login_wa — authenticate WhatsApp session and send QR PNG if needed."""
    if not update.message or not update.effective_chat:
        return

    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    if _digest_lock.locked():
        await update.message.reply_text(
            "⏳ يوجد طلب قيد التنفيذ حالياً، يرجى الانتظار حتى ينتهي ثم المحاولة مجدداً."
        )
        return

    if WHATSAPP_SOURCE.lower() == "neonize":
        await update.message.reply_text(
            "🔄 جاري الاتصال بخوادم واتساب والتحقق من الجلسة… إذا لزم مسح رمز QR سأرسله لك هنا كصورة."
        )
    else:
        await update.message.reply_text(
            "🔄 جاري فتح واتساب ويب والتحقق من الجلسة… إذا لزم مسح رمز QR سأرسله لك هنا كصورة."
        )

    def _qr_callback(png_bytes: bytes) -> None:
        send_photo(
            chat_id,
            png_bytes,
            "📱 امسح رمز QR من واتساب على هاتفك (الأجهزة المرتبطة) خلال 90 ثانية:",
        )

    def _run_login() -> str:
        if WHATSAPP_SOURCE.lower() == "neonize":
            from execution.whatsapp_neonize import login_whatsapp_neonize

            return login_whatsapp_neonize(_qr_callback)
        from execution.whatsapp_fetch_messages import login_whatsapp

        return login_whatsapp(_qr_callback)

    try:
        async with _digest_lock:
            status = await asyncio.to_thread(_run_login)

        if status == "already_logged_in":
            await update.message.reply_text("✅ جلسة واتساب مسجّلة بالفعل وجاهزة!")
        else:
            await update.message.reply_text("✅ تم تسجيل الدخول بنجاح وحفظ جلسة واتساب!")
    except SessionExpiredError:
        await update.message.reply_text(
            "⚠️ انتهت مهلة انتظار مسح رمز QR. أرسل /login_wa للمحاولة مجدداً."
        )
    except Exception as exc:
        logger.error("WhatsApp login failed: %s", exc)
        await update.message.reply_text(f"❌ تعذّر تسجيل الدخول إلى واتساب: {exc}")


async def status_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /status — report FreeLLMAPI, WhatsApp profile, state, and scheduler."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    llm_status = "❌ غير متصل"
    try:
        headers = (
            {"Authorization": f"Bearer {FREELLMAPI_API_KEY}"}
            if FREELLMAPI_API_KEY
            else {}
        )
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.get(f"{FREELLMAPI_BASE_URL}/models", headers=headers)
        if resp.is_success:
            models_data = resp.json().get("data", [])
            avail_count = sum(1 for m in models_data if m.get("available", True))
            llm_status = f"✅ متصل ({avail_count} نموذج متاح)"
        else:
            llm_status = f"⚠️ استجاب بخطأ HTTP {resp.status_code}"
    except Exception as exc:
        llm_status = f"❌ تعذر الاتصال ({type(exc).__name__})"

    if WHATSAPP_SOURCE.lower() == "neonize":
        from execution.whatsapp_neonize import (
            get_synced_groups_count,
            is_neonize_logged_in,
        )

        backend_label = "WhatsMeow (بدون متصفح)"
        if is_neonize_logged_in():
            groups_count = get_synced_groups_count()
            wa_profile_status = f"✅ مسجّلة ({groups_count} مجموعة متزامنة)"
        else:
            wa_profile_status = "⚠️ غير مسجّلة بعد (أرسل /login_wa)"
    else:
        backend_label = "Selenium (WhatsApp Web)"
        profile_dir = Path(SELENIUM_PROFILE_DIR)
        wa_profile_status = (
            "✅ محفوظ" if profile_dir.exists() and any(profile_dir.iterdir()) else "⚠️ غير مسجل بعد"
        )

    state_lines: list[str] = []
    state_path = Path(DIGEST_STATE_STORE)
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            for gid, info in state.items():
                ts = str(info.get("last_processed", ""))[:16].replace("T", " ")
                state_lines.append(f"\u200F  • {gid}: {ts or '—'}")
        except Exception:
            pass

    auto_status = (
        f"✅ مفعّلة يومياً الساعة {AUTO_DIGEST_TIME}"
        if AUTO_DIGEST_ENABLED
        else "⏸ معطّلة"
    )

    prefs = get_user_prefs(chat_id)
    sec1_box = "\n".join(_wrap_blockquote([
        f"\u200F1. خادم FreeLLMAPI: {_escape_html(llm_status)}",
        f"\u200F2. محرّك واتساب: {_escape_html(backend_label)}",
        f"\u200F3. جلسة واتساب: {_escape_html(wa_profile_status)}",
        f"\u200F4. الجدولة اليومية: {_escape_html(auto_status)}",
    ]))
    sec2_box = "\n".join(_wrap_blockquote([
        f"\u200F1. المجموعات المراقبة: {len(WHATSAPP_GROUP_NAMES)}",
        f"\u200F2. حد الرسائل لكل مجموعة: أهم {prefs['message_limit']} رسالة",
        f"\u200F3. حد النقاط والمهام: {_escape_html(_format_tasks_label(prefs['max_tasks']))}",
        f"\u200F4. نوع الرسائل: {_escape_html(format_message_types_label(prefs['message_types']))}",
        f"\u200F5. نطاق المساعد الذكي: {_escape_html(_format_chat_scope_label(prefs.get('chat_scope', 'selected')))}",
    ]))
    sections = [
        "\u200F📊 <b>حالة البوت والخدمات</b>",
        "\u200F⚙️ <b>أولاً: حالة الخدمات</b>\n" + sec1_box,
        "\u200F🎛 <b>ثانياً: إعداداتك الحالية</b>\n" + sec2_box,
    ]
    if state_lines:
        sec3_items = []
        for idx, sl in enumerate(state_lines, 1):
            clean_sl = _escape_html(sl.lstrip("\u200f• ").strip())
            sec3_items.append(f"\u200F{idx}. {clean_sl}")
        sections.append("\u200F🕒 <b>ثالثاً: آخر تحديث للمجموعات</b>\n" + "\n".join(_wrap_blockquote(sec3_items)))

    status_html = "\n\n".join(sections)
    try:
        await update.message.reply_text(status_html, parse_mode="HTML")
    except BadRequest:
        await update.message.reply_text(_strip_html_tags(status_html))


def _format_last_digest_text() -> tuple[str | None, str]:
    """Return (formatted_html, fallback_notice) from latest digest JSON in framed RTL numbered lists."""
    digests_dir = DIGEST_ARTIFACTS_DIR
    files = (
        sorted(digests_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if digests_dir.exists()
        else []
    )
    if not files:
        return None, "ℹ️ لا يوجد أي ملخص محفوظ سابقاً بعد."

    try:
        data = json.loads(files[0].read_text(encoding="utf-8"))
        digests = data.get("digests", [])
    except Exception as exc:
        return None, f"❌ تعذّر قراءة آخر ملخص محفوظ: {exc}"

    if not digests:
        return None, "ℹ️ آخر تشغيل مسجّل لم يحتوِ على ملخصات."

    sections = ["\u200F🗂 <b>آخر ملخص محفوظ</b>"]
    for d in digests:
        gname = _escape_html(_scrub_phone_numbers(d.get("group_name", "")))
        bullets = [
            f"\u200F{idx}. {_escape_html(_scrub_phone_numbers(str(b)))}"
            for idx, b in enumerate((d.get("summary_bullets") or [])[:5], 1)
            if str(b).strip()
        ]
        card = "\n".join(_wrap_blockquote(bullets)) if bullets else "\u200F(لا توجد نقاط ملخصة)"
        sections.append(f"\u200F📌 <b>{gname}</b>\n{card}")

    return "\n\n".join(sections).strip(), ""


async def last_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /last — quickly display the latest saved digest without scraping."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    text, notice = _format_last_digest_text()
    if not text:
        await update.message.reply_text(notice)
        return
    await _send_chunked_reply(update.message, text)


async def start_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /start command."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        await update.message.reply_text(_unauthorized_message())
        return

    update_user_prefs(chat_id, {"awaiting_input": ""})
    await update.message.reply_text(
        "\u200F👋 *مرحبًا بك في بوت تلخيص جامعة الفرات!*\n\n"
        "\u200Fيمكنك استخدام الأزرار السريعة بالأسفل أو ضبط عدد الرسائل والمهام من لوحة التحكم مباشرة:",
        reply_markup=_build_main_reply_keyboard(),
        parse_mode="Markdown",
    )
    await furat_digest_handler(update, context)


async def _text_router_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Route quick-reply keyboard buttons, pending numeric inputs, or show help."""
    if not update.message or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not _is_authorized(chat_id):
        return

    raw_text = (update.message.text or "").strip()

    button_dispatch = {
        _BTN_NEW_DIGEST: furat_digest_handler,
        _BTN_LAST_DIGEST: last_handler,
        _BTN_SETTINGS: settings_handler,
        _BTN_STATUS: status_handler,
        _BTN_CHAT: chat_handler,
        _BTN_LOGIN_WA: login_wa_handler,
    }
    if raw_text in button_dispatch:
        update_user_prefs(chat_id, {"awaiting_input": ""})
        await button_dispatch[raw_text](update, context)
        return

    normalized_text = " ".join(raw_text.rstrip("؟?!.،").split()).lower()
    if normalized_text in {
        "القائمة",
        "قائمة",
        "القائمه",
        "قائمه",
        "لوحة التلخيص",
        "افتح القائمة",
        "اعرض القائمة",
        "تلخيص",
        "ملخص",
        "طلب تلخيص",
        "طلب خدمة",
        "خدمة",
        "خدمات",
        "ابدأ",
        "ابدا",
        "menu",
        "start",
    }:
        update_user_prefs(chat_id, {"awaiting_input": ""})
        await furat_digest_handler(update, context)
        return

    prefs = get_user_prefs(chat_id)
    awaiting = prefs.get("awaiting_input", "")
    if awaiting == "chat":
        if normalized_text in {
            "خروج",
            "إلغاء",
            "الغاء",
            "رجوع",
            "إنهاء",
            "انهاء",
            "exit",
            "cancel",
            "quit",
            "back",
        }:
            update_user_prefs(chat_id, {"awaiting_input": ""})
            await update.message.reply_text(
                "\u200F✅ تم الخروج من وضع المساعد الذكي.",
                reply_markup=_build_main_reply_keyboard(),
            )
            await _send_dashboard(update.message, chat_id, view="main")
            return
        await _run_chat_question(update.message, chat_id, raw_text, sync_first=False)
        return

    if awaiting == "message_limit":
        num = parse_arabic_int(raw_text)
        if num is None or num < MIN_MESSAGE_LIMIT or num > MAX_MESSAGE_LIMIT:
            await update.message.reply_text(
                f"⚠️ أدخل رقماً صحيحاً بين {MIN_MESSAGE_LIMIT} و{MAX_MESSAGE_LIMIT} (مثلاً: `60`).",
                parse_mode="Markdown",
            )
            return
        update_user_prefs(chat_id, {"message_limit": num, "awaiting_input": ""})
        if chat_id in _pending_args:
            _pending_args[chat_id].pop("message_limit", None)
        await update.message.reply_text(
            f"\u200F✅ تم ضبط حد التلخيص لكل مجموعة على: أهم {num} رسالة من الفترة."
        )
        await _send_dashboard(update.message, chat_id, view="main")
        return

    if awaiting == "max_tasks":
        if raw_text.lower() in ("auto", "تلقائي", "0", "٠"):
            num = 0
        else:
            num = parse_arabic_int(raw_text)
            if num is None or num < 1 or num > MAX_MAX_TASKS:
                await update.message.reply_text(
                    f"⚠️ أدخل رقماً بين 1 و{MAX_MAX_TASKS} أو اكتب `تلقائي`.",
                    parse_mode="Markdown",
                )
                return
        update_user_prefs(chat_id, {"max_tasks": num, "awaiting_input": ""})
        await update.message.reply_text(
            f"✅ تم ضبط حد النقاط والمهام على: {_format_tasks_label(num)}."
        )
        await _send_dashboard(update.message, chat_id, view="main")
        return

    await update.message.reply_text(
        "\u200Fℹ️ *الأوامر والأزرار المتاحة*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "\u200F*أولاً: التلخيص والإعدادات*\n"
        "\u200F1. /start — القائمة الرئيسية والأزرار السريعة\n"
        "\u200F2. /furat_digest — لوحة اختيار المجموعات والتلخيص\n"
        "\u200F3. /settings — ضبط الإعدادات المحفوظة\n"
        "\u200F4. /limit 60 — تعيين عدد الرسائل لكل مجموعة\n"
        "\u200F5. /tasks 8 — تحديد عدد النقاط والمهام (أو `auto`)\n"
        "\u200F6. /types — اختيار نوع الرسائل المطلوب تلخيصها\n"
        "\u200F7. /last — عرض آخر ملخص محفوظ فوراً\n\n"
        "\u200F*ثانياً: المساعد الذكي*\n"
        "\u200F1. /chat — فتح وضع المحادثة عن رسائل المجموعات\n"
        "\u200F2. /ask سؤالك — طرح سؤال مباشر للمساعد\n\n"
        "\u200F*ثالثاً: الحساب والحالة*\n"
        "\u200F1. /status — حالة الخادم والجلسة والإعدادات\n"
        "\u200F2. /login_wa — تسجيل دخول واتساب عبر QR\n"
        "\u200F3. /myid — عرض معرّف محادثتك",
        reply_markup=_build_main_reply_keyboard(),
        parse_mode="Markdown",
    )


async def error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Log unexpected Telegram polling or handler errors without crashing."""
    logger.error("Unhandled Telegram bot error: %s", context.error, exc_info=context.error)


def _seconds_until_next_run(time_str: str) -> float:
    """Calculate seconds until the next occurrence of HH:MM in LOCAL_TZ."""
    try:
        hour_s, min_s = time_str.strip().split(":", 1)
        hour, minute = int(hour_s), int(min_s)
    except ValueError:
        hour, minute = 21, 0

    now = datetime.now(LOCAL_TZ)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def _auto_digest_loop() -> None:
    """Run an automatic daily digest for the primary allowed chat ID."""
    target_chat = TELEGRAM_ALLOWED_CHAT_IDS[0]
    logger.info(
        "⏰ Auto-digest scheduler active: daily at %s (window=%s, chat=%s)",
        AUTO_DIGEST_TIME,
        AUTO_DIGEST_WINDOW,
        target_chat,
    )
    while True:
        wait_sec = _seconds_until_next_run(AUTO_DIGEST_TIME)
        await asyncio.sleep(wait_sec)
        payload = {
            "request_id": str(uuid.uuid4()),
            "telegram_chat_id": target_chat,
            "command": "/auto_digest",
            "groups_scope": "all",
            "time_window": AUTO_DIGEST_WINDOW,
        }
        try:
            async with _digest_lock:
                await asyncio.to_thread(run_digest, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Auto-digest failed: %s", exc)


async def post_init(app: Application) -> None:
    """Register Telegram slash-command menu and optional daily auto-digest task."""
    commands = [
        BotCommand("start", "اللوحة الرئيسية والأزرار السريعة"),
        BotCommand("furat_digest", "لوحة اختيار المجموعات والتلخيص"),
        BotCommand("settings", "إعدادات عدد الرسائل والمهام"),
        BotCommand("limit", "تحديد عدد الرسائل لكل مجموعة"),
        BotCommand("tasks", "تحديد حد النقاط والمهام"),
        BotCommand("types", "تحديد نوع الرسائل المطلوب تلخيصها"),
        BotCommand("chat", "اسأل المساعد عن رسائل المجموعات"),
        BotCommand("ask", "طرح سؤال مباشر للمساعد"),
        BotCommand("last", "عرض آخر ملخص محفوظ"),
        BotCommand("status", "حالة الخادم وجلسة واتساب"),
        BotCommand("login_wa", "تسجيل دخول واتساب عبر QR"),
        BotCommand("myid", "عرض معرّف المحادثة الخاص بك"),
    ]
    try:
        await app.bot.set_my_commands(commands)
    except Exception as exc:
        logger.warning("Could not set bot command menu: %s", exc)

    if AUTO_DIGEST_ENABLED and TELEGRAM_ALLOWED_CHAT_IDS:
        app.bot_data["auto_digest_task"] = asyncio.create_task(_auto_digest_loop())


# ── Tornado Webhook Server ────────────────────────────────────────────


class _HealthHandler(tornado.web.RequestHandler):
    """Health check endpoint for Azure App Service probes."""

    def get(self) -> None:
        self.set_header("Content-Type", "application/json")
        payload: dict[str, object] = {
            "status": "ok",
            "mode": "webhook" if TELEGRAM_WEBHOOK_URL else "polling",
            "backend": WHATSAPP_SOURCE,
        }
        if (
            self.get_query_argument("check", "") == "neonize"
            and WHATSAPP_SOURCE.lower() == "neonize"
        ):
            from execution.whatsapp_neonize import check_neonize_ready

            ok, detail = check_neonize_ready()
            payload["neonize_ready"] = ok
            if not ok:
                payload["neonize_error"] = detail
                self.set_status(500)
        self.finish(json.dumps(payload))


class _RobotsHandler(tornado.web.RequestHandler):
    """Respond 200 OK to Azure App Service warmup probes (/robots933456.txt)."""

    def get(self) -> None:
        self.set_status(200)
        self.set_header("Content-Type", "text/plain; charset=utf-8")
        self.finish("User-agent: *\nDisallow: /\n")


class _TelegramWebhookHandler(tornado.web.RequestHandler):
    """Verify Telegram secret header, wait for bot readiness, and enqueue updates."""

    def initialize(
        self,
        bot_app: Application,
        secret_token: str,
        ready_event: asyncio.Event | None = None,
    ) -> None:
        self.bot_app = bot_app
        self.secret_token = secret_token
        self.ready_event = ready_event

    async def post(self) -> None:
        if self.secret_token:
            received = self.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(received, self.secret_token):
                self.set_status(403)
                self.set_header("Content-Type", "application/json")
                self.finish(json.dumps({"error": "forbidden"}))
                return

        try:
            payload = json.loads(self.request.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self.set_status(400)
            self.set_header("Content-Type", "application/json")
            self.finish(json.dumps({"error": "invalid_json"}))
            return

        if self.ready_event is not None and not self.ready_event.is_set():
            try:
                await asyncio.wait_for(self.ready_event.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                self.set_status(503)
                self.set_header("Content-Type", "application/json")
                self.finish(json.dumps({"error": "bot_initializing"}))
                return

        update = Update.de_json(payload, self.bot_app.bot)
        if update is not None:
            await self.bot_app.update_queue.put(update)

        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps({"ok": True}))


def _make_tornado_app(
    bot_app: Application,
    secret_token: str,
    ready_event: asyncio.Event | None = None,
) -> tornado.web.Application:
    """Build the Tornado HTTP application serving health, warmup, and webhook routes."""
    return tornado.web.Application(
        [
            (r"/", _HealthHandler),
            (r"/health", _HealthHandler),
            (r"/robots933456\.txt", _RobotsHandler),
            (
                r"/telegram-webhook",
                _TelegramWebhookHandler,
                {
                    "bot_app": bot_app,
                    "secret_token": secret_token,
                    "ready_event": ready_event,
                },
            ),
        ]
    )


async def _post_startup_sync(app: Application) -> None:
    """Sync bot commands/scheduler and refresh Telegram webhook without blocking readiness."""
    try:
        await post_init(app)
    except Exception as exc:
        logger.warning("Background post_init sync failed: %s", exc)

    webhook_target = f"{TELEGRAM_WEBHOOK_URL}/telegram-webhook"
    for attempt in range(1, 4):
        try:
            await app.bot.set_webhook(
                url=webhook_target,
                secret_token=TELEGRAM_WEBHOOK_SECRET or None,
                drop_pending_updates=False,
            )
            logger.info("✅ Telegram webhook registered: %s", webhook_target)
            break
        except Exception as exc:
            logger.warning(
                "Attempt %d/3 failed setting Telegram webhook: %s", attempt, exc
            )
            if attempt < 3:
                await asyncio.sleep(2 * attempt)


async def _run_webhook(app: Application) -> None:
    """Start Tornado HTTP server immediately, initialize bot, and serve updates."""
    ready_event = asyncio.Event()
    tornado_app = _make_tornado_app(app, TELEGRAM_WEBHOOK_SECRET, ready_event=ready_event)
    server = tornado_app.listen(PORT, address="0.0.0.0")
    logger.info("🌐 Tornado webhook server listening on 0.0.0.0:%d", PORT)

    await app.initialize()
    await app.start()
    ready_event.set()

    startup_sync_task = asyncio.create_task(_post_startup_sync(app))

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    await stop_event.wait()

    logger.info("Shutting down webhook bot…")
    server.stop()
    startup_sync_task.cancel()
    try:
        await startup_sync_task
    except asyncio.CancelledError:
        pass
    auto_task = app.bot_data.get("auto_digest_task")
    if auto_task:
        auto_task.cancel()
        try:
            await auto_task
        except asyncio.CancelledError:
            pass
    await app.stop()
    await app.shutdown()


# ── Main ──────────────────────────────────────────────────────────────


def main() -> None:
    """Start the Telegram bot (webhook mode on cloud or long-polling locally)."""
    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN not set. Copy .env.example to .env and configure it.")
        return

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("furat_digest", furat_digest_handler))
    app.add_handler(CommandHandler("settings", settings_handler))
    app.add_handler(CommandHandler("limit", limit_handler))
    app.add_handler(CommandHandler("tasks", tasks_handler))
    app.add_handler(CommandHandler("types", types_handler))
    app.add_handler(CommandHandler("chat", chat_handler))
    app.add_handler(CommandHandler("ask", chat_handler))
    app.add_handler(CommandHandler("login_wa", login_wa_handler))
    app.add_handler(CommandHandler("status", status_handler))
    app.add_handler(CommandHandler("last", last_handler))
    app.add_handler(CommandHandler("myid", myid_handler))
    app.add_handler(CallbackQueryHandler(callback_handler))

    # Catch-all: quick-reply keyboard buttons, pending numeric input, or help
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _text_router_handler))
    app.add_error_handler(error_handler)

    if TELEGRAM_WEBHOOK_URL:
        logger.info("🤖 Starting bot in Webhook mode (backend=%s)…", WHATSAPP_SOURCE)
        asyncio.run(_run_webhook(app))
    else:
        logger.info("🤖 Bot started in polling mode (backend=%s)…", WHATSAPP_SOURCE)
        app.run_polling()


if __name__ == "__main__":
    main()
