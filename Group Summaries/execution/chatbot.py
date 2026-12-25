"""
execution/chatbot.py

Hybrid RAG chatbot over archived Al-Furat University WhatsApp messages.
Reads a safe snapshot of wa_messages.db, retrieves bilingual (Arabic/Turkish/
English) relevant messages with Q&A neighbor context, temporal awareness,
and follow-up carryover, maintains short persistent conversation history per
chat, and calls FreeLLMAPI using the shared model fallback chain and cooldown
tracking. Formats all replies in clean hierarchical RTL numbered lists.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx

import config.settings as settings
from execution import filter_university_messages as fm
from execution import summarize_groups as sg
from execution import telegram_send_digest as tg
from execution import whatsapp_neonize as wn
from execution.whatsapp_errors import FetchError, SessionExpiredError

logger = logging.getLogger(__name__)

CHAT_HISTORY_MAX_TURNS = 8
CHAT_REQUEST_TIMEOUT_SECONDS = 50
CHAT_WALL_CLOCK_BUDGET_SECONDS = 110.0
CHAT_DEFAULT_MAX_MESSAGES = 34
CHAT_DEFAULT_DAYS_BACK = 60

_HISTORY_LOCK = threading.Lock()
_TURKISH_FOLD_MAP = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
_TOKEN_RE = re.compile(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ\u0621-\u064A]{2,}")

_STOPWORDS = {
    "في", "من", "على", "إلى", "الى", "عن", "مع", "هذا", "هذه", "ذلك", "تلك",
    "التي", "الذي", "كان", "كانت", "يكون", "تكون", "ان", "إن", "أن", "لا", "ما",
    "لم", "لن", "قد", "هو", "هي", "هم", "انا", "أنا", "نحن", "انت", "أنت", "كل",
    "بعد", "قبل", "عند", "او", "أو", "ثم", "بس", "يعني", "والله", "يا", "شو",
    "اشو", "ايش", "إيش", "كيف", "وين", "ليش", "هلق", "هني", "مشان", "عشان",
    "شي", "صار", "ممكن", "قول", "قل", "لي", "هل", "فيه", "فيها", "اللي", "الي",
    "وش", "شوف", "اذا", "إذا", "لايه", "لأية", "اي", "أي", "ايه", "أية",
    "bir", "ve", "bu", "da", "de", "ne", "var", "yok", "ama", "için", "icin",
    "ile", "mi", "mı", "mu", "mü", "ben", "sen", "biz", "siz", "çok", "cok",
    "gibi", "kadar", "daha", "değil", "degil", "nasıl", "nasil", "zaman",
    "the", "and", "for", "with", "that", "this", "from", "are", "you", "not",
    "have", "can", "what", "when", "where", "who", "how", "is", "was", "were",
    "about", "any", "did", "does", "there", "please",
}

_GREETING_EXACT = {
    "مرحبا", "مرحباا", "اهلا", "أهلا", "اهلين", "هلا", "السلام عليكم",
    "سلام عليكم", "سلام", "هلو", "هاي", "صباح الخير", "مساء الخير",
    "كيفك", "شلونك", "يعطيك العافيه", "يسعد مساك", "يسعد صباحك",
    "hi", "hello", "hey", "merhaba", "selam", "gunaydin", "iyi aksamlar",
}

_ARABIC_PREFIXES = ("وال", "فال", "بال", "كال", "لل", "ال", "و", "ف", "ب", "ل", "ك")

_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    (
        "امتحان", "امتحانات", "اختبار", "مذاكرة", "اسئلة", "اسئله", "دورات",
        "تشيكمش", "جكمش", "فيزا", "فيزة", "فاينال", "ميدتيرم", "تكميلي", "كويز",
        "علامة", "علامات", "درجة", "نتائج", "نتيجة", "داخل", "محذوف", "برنامج",
        "جدول", "نهائية", "نهائيه", "عذر", "معذرة",
        "sinav", "sinavlar", "sinavi", "vize", "final", "quiz", "cikmis",
        "butunleme", "but", "not", "notlar", "notu", "sonuc", "sonuclar",
        "soru", "sorular", "sorulari", "sorumlu", "programi", "mazeret", "guz",
        "exam", "midterm", "grade", "grades", "results",
    ),
    (
        "الغاء", "ابطال", "إبطال", "تبطيل", "تبطل", "ملغي", "ملغى", "ملغاة",
        "ملغيه", "تلتغي", "انلغى", "انلغت", "الغوا", "تاجيل", "تأجيل", "مؤجل",
        "مؤجله", "تاجل", "تأجل", "تاجلت", "تأجلت", "تعطيل", "درس", "محاضرة",
        "تعويض", "اونلاين", "اعتذر", "غياب", "مافي", "ماكو",
        "iptal", "ertelendi", "erteleme", "ertelenmistir", "olmayacak",
        "olmayacaktir", "olmayacakmis", "yapilmayacak", "yapilmiyor",
        "islenmeyecek", "gelmeyecek", "telafi", "uzaktan", "ders", "dersler",
        "cancelled", "canceled", "postponed", "rescheduled", "makeup",
    ),
    (
        "عطلة", "عطله", "عطل", "اجازة", "تعطيل", "تعليق", "دوام", "ثلج", "عيد",
        "tatil", "resmi", "bayram", "kar", "kapali", "valilik", "holiday",
        "vacation",
    ),
    (
        "واجب", "واجبات", "وظيفة", "وظائف", "وظايف", "تكليف", "تكاليف", "تاسك",
        "مشروع", "مشاريع", "تخرج", "تقرير", "تسليم", "تدريب", "ميداني", "موعد",
        "تمديد", "مراقبة", "فحص", "مناقشة", "عرض", "مطلوب",
        "odev", "proje", "teslim", "bitirme", "staj", "isyeri", "rapor", "sunum",
        "github", "uzat", "uzatalim", "uzatsa", "kontrol",
        "homework", "assignment", "project", "deadline", "submission", "internship",
    ),
    (
        "ملف", "ملفات", "سلايد", "سلايدات", "ملخص", "ملخصات", "رابط", "كتاب",
        "تطبيق", "pdf", "html", "slayt", "debsis", "drive", "link", "slides",
        "notes", "foy", "dataset", "colab", "syllabus",
    ),
    (
        "حضور", "غياب", "توقيع", "كود", "قاعة", "مدرج", "مختبر", "لاب", "تحضير",
        "خبرية", "خبريه", "مخبرية", "مخبريه", "مختبرية", "مختبريه", "عملي",
        "عملية", "تطبيقية",
        "yoklama", "imza", "devamsizlik", "kod", "kodu", "katilim", "derslik",
        "amfi", "lab", "laboratuvar", "laboratuvari", "classroom", "attendance",
        "room", "code",
    ),
    (
        "استاذ", "دكتور", "معيد", "مدرس", "محاضر",
        "hoca", "hocam", "hocanin", "hocaya", "hocadan", "prof", "doc",
        "asistan", "professor", "lecturer", "instructor",
    ),
    (
        "تسجيل", "تثبيت", "منحة", "سكن", "كشف", "مرشد", "عريضة", "سكورتا",
        "تامين", "مشفى", "كملك", "تومر", "مستوصف",
        "obs", "kayit", "transkript", "danisman", "kredi", "alttan", "dilekce",
        "burs", "yurt", "kyk", "sigorta", "kimlik", "tomer", "erasmus",
        "registration", "transcript", "scholarship",
    ),
    ("فيزيك", "فيزياء", "fizik", "physics"),
    ("ذكاء", "اصطناعي", "yapay", "zeka", "ai"),
    ("ديفرنسيال", "diferansiyel", "differential"),
    ("انقلاب", "انكلاب", "inkilap"),
    ("قواعد", "بيانات", "vtys", "veri", "tabani", "sql", "mongodb"),
    ("جودة", "kalite"),
    ("ميكرو", "مكرو", "mikro", "mikroislemci", "معالجات", "دقيقة"),
    ("تشغيل", "نظم", "isletim", "sistemleri", "os", "fcfs", "sjf"),
    ("معالجة", "صور", "goruntu", "isleme"),
)


def _fold_text(text: str) -> str:
    """Normalize Arabic/Turkish/English text for robust cross-language matching."""
    return (
        fm._normalise_text(str(text or ""))
        .translate(_TURKISH_FOLD_MAP)
        .replace("\u0307", "")
        .replace("ة", "ه")
        .lower()
    )


_SYNONYM_INDEX: dict[str, set[str]] = {}
for _group in _SYNONYM_GROUPS:
    _norm_set = {_fold_text(w) for w in _group}
    for _tok in _norm_set:
        _SYNONYM_INDEX.setdefault(_tok, set()).update(_norm_set)

_CANCEL_SUBJECT_RE = re.compile(
    r"\b(?:lab|laboratuvar|laboratuvari|ders|dersler|dersi|dersimiz|okul|lecture|class)\b|"
    r"(?:مختبر|لاب|درس|محاضرة|محاضره|دوام|جلسة|جلسه)",
    re.IGNORECASE,
)
_CANCEL_PRED_RE = re.compile(
    r"\b(?:yok|yokmus|degil|olmayacak|olmayacaktir|olmayacakmis|yapilmayacak|"
    r"yapilmiyor|islenmeyecek|iptal|ertelendi|erteleme|tatil|kapali|cancel|"
    r"cancelled|canceled|postponed)\b|"
    r"(?:مافي|ما في|ماكو|لا يوجد|ملغي|ملغى|ملغاه|تاجل|مؤجل|عطله|تعطيل|ابطال|الغاء)",
    re.IGNORECASE,
)
_CANCELLATION_QUERY_RE = re.compile(
    r"(?:تعطيل|ابطال|إبطال|الغاء|إلغاء|ملغي|ملغى|تاجيل|تأجيل|مؤجل|عطله|عطلة|"
    r"اجازة|إجازة|iptal|ertele|tatil|olmayacak|ders yok|lab yok|cancel|postpone|holiday)",
    re.IGNORECASE,
)
_FOLLOWUP_CUE_RE = re.compile(
    r"(?:موعده|موعدها|مكانه|مكانها|وقته|وقتها|تفاصيله|تفاصيلها|تفاصيل|اكثر|أكثر|"
    r"ساعه|ساعة|متى|ايمتى|وين|مين|ليش|كم|"
    r"هاذ|هذا|هذه|هيك|نفسه|نفسها|طيب|وبعدين|وغيره|وغيرها|شو صار فيها|اي درس|أي درس|"
    r"لاي درس|لأي درس|منه|منها|عنه|عنها|فيه|فيها)",
    re.IGNORECASE,
)
_RECENT_CUE_RE = re.compile(
    r"(?:اليوم|هلق|الآن|الان|اخر|آخر|جديد|مؤخرا|مؤخراً|مستجدات|اخبار|أخبار|"
    r"bugun|today|latest|recent)",
    re.IGNORECASE,
)
_YESTERDAY_CUE_RE = re.compile(r"(?:امس|أمس|البارحه|البارحة|امبارح|dun|yesterday)", re.IGNORECASE)
_WEEK_CUE_RE = re.compile(r"(?:اسبوع|أسبوع|الاسبوع|الأسبوع|hafta|week)", re.IGNORECASE)
_TOMORROW_CUE_RE = re.compile(r"(?:بكره|بكرة|غدا|غداً|yarin|tomorrow)", re.IGNORECASE)

_REASONING_START_RE = re.compile(
    r"^\s*(?:the user (?:wants|asks|is asking)|let'?s (?:analyze|check|look|review|answer)|"
    r"thinking process|okay,?\s*let'?s|first,?\s*let'?s|we need to answer|"
    r"here is my thought|step 1:)",
    re.IGNORECASE,
)
_PROMPT_ECHO_MARKERS = (
    "<think>",
    "</think>",
    "<thought>",
    "</thought>",
    "the user wants me to",
    "system prompt:",
    "assistant instructions:",
)
_PURE_SEPARATOR_RE = re.compile(r"^[\s━─═\-_]+$")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_UNORDERED_ITEM_RE = re.compile(r"^(?:[-•▪▫●◦▸▹🔹]+|\*(?!\*))\s+(.+?)\s*$")
_NUMBERED_ITEM_RE = re.compile(r"^(\d+)[\.\)]\s+(.+?)\s*$")
_BOLD_HEADING_LINE_RE = re.compile(r"^\*[^*\n]{2,64}\*\s*:?$")


# ── History Storage ──────────────────────────────────────────────────


def _resolve_history_path(history_path: Path | None = None) -> Path:
    if history_path is not None:
        return Path(history_path)
    env_override = os.getenv("CHAT_HISTORY_STORE", "").strip()
    if env_override:
        p = Path(env_override)
        return p if p.is_absolute() else settings._PROJECT_ROOT / p
    return Path(settings.USER_PREFS_STORE).parent / "chat_history.json"


def _read_all_histories_unlocked(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read chat history store (%s): %s", path, exc)
        return {}


def _write_all_histories_unlocked(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


def get_chat_history(
    chat_id: str, history_path: Path | None = None
) -> list[dict[str, str]]:
    """Return persisted conversation turns [{'role', 'content'}, ...] for `chat_id`."""
    path = _resolve_history_path(history_path)
    cid = str(chat_id)
    with _HISTORY_LOCK:
        entry = _read_all_histories_unlocked(path).get(cid)
    if not isinstance(entry, dict):
        return []
    raw_msgs = entry.get("messages")
    if not isinstance(raw_msgs, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw_msgs:
        if (
            isinstance(item, dict)
            and item.get("role") in ("user", "assistant")
            and str(item.get("content") or "").strip()
        ):
            cleaned.append({
                "role": str(item["role"]),
                "content": str(item["content"]).strip(),
            })
    return cleaned[-(CHAT_HISTORY_MAX_TURNS * 2) :]


def get_last_question(chat_id: str, history_path: Path | None = None) -> str:
    """Return the most recent question asked by `chat_id` (or empty string)."""
    path = _resolve_history_path(history_path)
    cid = str(chat_id)
    with _HISTORY_LOCK:
        entry = _read_all_histories_unlocked(path).get(cid)
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("last_question") or "").strip()


def _save_turn(
    chat_id: str,
    question: str,
    answer: str | None,
    history_path: Path | None = None,
    replace_last_if_same: bool = False,
) -> None:
    """Persist `last_question` and optionally append/replace a (user, assistant) pair."""
    path = _resolve_history_path(history_path)
    cid = str(chat_id)
    clean_q = question.strip()[:1200]
    with _HISTORY_LOCK:
        all_data = _read_all_histories_unlocked(path)
        entry = all_data.get(cid)
        if not isinstance(entry, dict):
            entry = {"messages": [], "last_question": ""}
        msgs = list(entry.get("messages") or [])
        if answer is not None and answer.strip():
            clean_a = answer.strip()[:2200]
            if (
                replace_last_if_same
                and len(msgs) >= 2
                and msgs[-2].get("role") == "user"
                and msgs[-1].get("role") == "assistant"
                and str(msgs[-2].get("content") or "").strip() == clean_q
            ):
                msgs[-1] = {"role": "assistant", "content": clean_a}
            else:
                msgs.append({"role": "user", "content": clean_q})
                msgs.append({"role": "assistant", "content": clean_a})
            msgs = msgs[-(CHAT_HISTORY_MAX_TURNS * 2) :]
        entry["messages"] = msgs
        entry["last_question"] = clean_q
        entry["updated_at"] = datetime.now(settings.LOCAL_TZ).isoformat()
        all_data[cid] = entry
        _write_all_histories_unlocked(path, all_data)


def clear_chat_history(chat_id: str, history_path: Path | None = None) -> None:
    """Erase persisted conversation memory and last question for `chat_id`."""
    path = _resolve_history_path(history_path)
    cid = str(chat_id)
    with _HISTORY_LOCK:
        all_data = _read_all_histories_unlocked(path)
        if cid in all_data:
            all_data.pop(cid, None)
            _write_all_histories_unlocked(path, all_data)


# ── Intent Detection & Text Normalization ────────────────────────────


def _is_pure_greeting(question: str) -> bool:
    """Return True if input is solely a short greeting with no university question."""
    cleaned = re.sub(r"[^\w\s\u0621-\u064A]", " ", _fold_text(question))
    collapsed = " ".join(cleaned.split())
    if not collapsed or len(collapsed.split()) > 4:
        return False
    if collapsed in {_fold_text(g) for g in _GREETING_EXACT}:
        return True
    words = collapsed.split()
    return all(w in {_fold_text(g) for g in _GREETING_EXACT} or w in {"يا", "اخي", "صديقي", "بوت"} for w in words)


def _detect_temporal_mode(question: str) -> str:
    """Classify temporal intent so recent/cancellation checks never drown in old messages."""
    folded = _fold_text(question)
    if _YESTERDAY_CUE_RE.search(folded):
        return "yesterday"
    if _TOMORROW_CUE_RE.search(folded):
        return "tomorrow"
    if _WEEK_CUE_RE.search(folded):
        return "week"
    if _RECENT_CUE_RE.search(folded) or _CANCELLATION_QUERY_RE.search(folded):
        return "recent"
    return "normal"


def _tokenize_query(query: str) -> list[str]:
    """Extract normalized tokens plus Arabic preposition/article-stripped stems."""
    folded = _fold_text(query)
    raw_tokens = _TOKEN_RE.findall(folded)
    out: list[str] = []
    seen: set[str] = set()

    def _add(cand: str) -> None:
        if len(cand) < 2 or cand in _STOPWORDS or cand in seen:
            return
        if cand.isdigit() and len(cand) < 2:
            return
        seen.add(cand)
        out.append(cand)

    for tok in raw_tokens:
        if tok in _STOPWORDS:
            continue
        _add(tok)
        # Strip attached Arabic prefixes (e.g. لدرس -> درس، والامتحان -> امتحان، بالمختبر -> مختبر)
        if any("\u0621" <= ch <= "\u064A" for ch in tok):
            for pref in _ARABIC_PREFIXES:
                if tok.startswith(pref) and len(tok) - len(pref) >= 3:
                    stem = tok[len(pref) :]
                    _add(stem)
                    break
    return out


def _expand_synonyms(tokens: list[str]) -> tuple[set[str], set[str]]:
    """Return (direct_tokens, expanded_synonyms_excluding_direct)."""
    direct = set(tokens)
    expanded: set[str] = set()
    for tok in tokens:
        if tok in _SYNONYM_INDEX:
            expanded.update(_SYNONYM_INDEX[tok])
    expanded.difference_update(direct)
    return direct, expanded


def _extract_followup_prior_question(
    question: str, history: list[dict[str, str]]
) -> str:
    """Return previous user question ONLY when current input is clearly an anaphoric follow-up."""
    if not history or _is_pure_greeting(question):
        return ""
    folded = _fold_text(question)
    tokens = _tokenize_query(question)
    has_followup_cue = bool(_FOLLOWUP_CUE_RE.search(folded))
    # Standalone topic queries like "في عطلة اليوم؟" must NOT inherit prior cancellation topics
    is_standalone_topic = bool(
        re.search(
            r"(?:عطله|عطلة|اجازة|إجازة|امتحان|اختبار|واجب|مشروع|ملف|سلايد|برنامج|جدول|كود|حضور|مختبر|باص|سكن|منحه|منحة|holiday|exam|homework)",
            folded,
            re.IGNORECASE,
        )
    )
    if is_standalone_topic and not re.search(
        r"(?:موعده|موعدها|مكانه|مكانها|وقته|وقتها|تفاصيله|تفاصيلها|نفسه|نفسها|طيب|وبعدين)",
        folded,
        re.IGNORECASE,
    ):
        return ""
    is_followup = has_followup_cue or len(tokens) <= 1
    if not is_followup:
        return ""
    for item in reversed(history):
        if item.get("role") == "user":
            prev = str(item.get("content") or "").strip()
            if prev and prev != question.strip() and not _is_pure_greeting(prev):
                return prev
            break
    return ""


def _open_archive_snapshot(
    data_dir: Path | None = None,
) -> tuple[sqlite3.Connection | None, Path | None]:
    """Open a safe read-only SQLite snapshot of wa_messages.db (SMB-safe on Azure)."""
    persistent = wn._persistent_dir(data_dir)
    msgs_db = persistent / wn._MESSAGES_DB_NAME
    if not msgs_db.exists():
        return None, None
    work = wn._work_dir(persistent)
    cleanup_path: Path | None = None
    target_path = msgs_db
    if work != persistent:
        work.mkdir(parents=True, exist_ok=True)
        target_path = work / f"chatbot_ro_{os.getpid()}_{threading.get_ident()}.db"
        shutil.copy2(msgs_db, target_path)
        cleanup_path = target_path
    try:
        conn = sqlite3.connect(f"file:{target_path}?mode=ro", uri=True, timeout=5)
        return conn, cleanup_path
    except Exception as exc:
        logger.warning("Could not open wa_messages.db snapshot: %s", exc)
        if cleanup_path is not None:
            cleanup_path.unlink(missing_ok=True)
        return None, None


def _format_ts_display(iso_ts: str) -> str:
    """Format an ISO timestamp into readable local 'YYYY-MM-DD HH:MM'."""
    raw = str(iso_ts or "").strip()
    if not raw:
        return "تاريخ غير معروف"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=settings.LOCAL_TZ)
        else:
            dt = dt.astimezone(settings.LOCAL_TZ)
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw[:16].replace("T", " ")


def _resolve_target_groups(
    groups_by_jid: dict[str, str],
    scope: str,
    selected_groups: list[str] | None,
) -> tuple[dict[str, str], list[str]]:
    """Return ({jid: display_name}, [display_names]) scoped to selected or all archived groups."""
    if scope == "all":
        sorted_items = sorted(groups_by_jid.items(), key=lambda kv: kv[1].casefold())
        return dict(sorted_items), [name for _, name in sorted_items]

    wanted = (
        list(selected_groups)
        if selected_groups is not None
        else list(settings.WHATSAPP_GROUP_NAMES)
    )
    resolved: dict[str, str] = {}
    names: list[str] = []
    for target_name in wanted:
        jid = wn._match_group_jid(target_name, groups_by_jid)
        if jid and jid not in resolved:
            resolved[jid] = target_name
            names.append(target_name)
    return resolved, names


def _token_in_text(token: str, folded_text: str) -> bool:
    """Check token match with tighter boundaries for short tokens."""
    if not token or not folded_text:
        return False
    if len(token) <= 3:
        return bool(
            re.search(
                rf"(?<![\w\u0621-\u064A]){re.escape(token)}(?![\w\u0621-\u064A])",
                folded_text,
            )
        )
    return token in folded_text


def _is_cancellation_combo(folded_text: str, folded_qt: str) -> bool:
    """Detect implicit/explicit class or lab cancellations (e.g. 'VTYS lab yok', 'haftaya laboratuvar olmayacak')."""
    combined = f"{folded_text} {folded_qt}".strip()
    return bool(_CANCEL_SUBJECT_RE.search(combined) and _CANCEL_PRED_RE.search(combined))


def retrieve_relevant_messages(
    question: str,
    scope: str = "selected",
    selected_groups: list[str] | None = None,
    max_messages: int = CHAT_DEFAULT_MAX_MESSAGES,
    days_back: int | None = CHAT_DEFAULT_DAYS_BACK,
    data_dir: Path | None = None,
    prior_question: str = "",
) -> dict[str, Any]:
    """
    Search archived WhatsApp messages for context relevant to `question`.

    Applies bilingual Arabic/Turkish/English normalization, Arabic prefix
    stripping, implicit cancellation combo scoring, temporal recency weighting,
    optional follow-up carryover, and Q&A neighbor expansion (within 15 min).
    """
    conn, cleanup_path = _open_archive_snapshot(data_dir=data_dir)
    if conn is None:
        return {
            "messages": [],
            "groups_searched": [],
            "latest_ts_by_group": {},
            "total_archived": 0,
            "matched_count": 0,
        }

    try:
        groups_by_jid = {
            str(jid): str(name)
            for jid, name in conn.execute("SELECT jid, name FROM groups").fetchall()
        }
        scoped_jids, groups_searched = _resolve_target_groups(
            groups_by_jid, scope=scope, selected_groups=selected_groups
        )
        if not scoped_jids:
            return {
                "messages": [],
                "groups_searched": [],
                "latest_ts_by_group": {},
                "total_archived": 0,
                "matched_count": 0,
            }

        jids = list(scoped_jids.keys())
        placeholders = ",".join("?" for _ in jids)
        rows = conn.execute(
            f"""
            SELECT group_jid, msg_id, sender, text, timestamp, ts_epoch, quoted_text
            FROM messages
            WHERE group_jid IN ({placeholders})
            ORDER BY group_jid ASC, ts_epoch ASC, rowid ASC
            """,
            jids,
        ).fetchall()
    except Exception as exc:
        logger.warning("Failed querying wa_messages.db for chatbot: %s", exc)
        return {
            "messages": [],
            "groups_searched": [],
            "latest_ts_by_group": {},
            "total_archived": 0,
            "matched_count": 0,
        }
    finally:
        conn.close()
        if cleanup_path is not None:
            cleanup_path.unlink(missing_ok=True)

    if not rows:
        return {
            "messages": [],
            "groups_searched": groups_searched,
            "latest_ts_by_group": {},
            "total_archived": 0,
            "matched_count": 0,
        }

    latest_epoch = max(int(r[5] or 0) for r in rows)
    latest_ts_by_group: dict[str, str] = {}
    all_records: list[dict[str, Any]] = []
    for gid, mid, sender, text, ts, ts_epoch, quoted_text in rows:
        gname = scoped_jids.get(str(gid), str(gid))
        ts_str = str(ts or "")
        ep = int(ts_epoch or 0)
        prev_ts = latest_ts_by_group.get(gname, "")
        if ts_str and (not prev_ts or ts_str > prev_ts):
            latest_ts_by_group[gname] = ts_str
        all_records.append({
            "group_jid": str(gid),
            "group_name": gname,
            "msg_id": str(mid),
            "sender": str(sender or "Unknown"),
            "text": str(text or "").strip(),
            "timestamp": ts_str,
            "ts_epoch": ep,
            "quoted_text": str(quoted_text or "").strip(),
        })

    if days_back is not None and days_back > 0 and latest_epoch > 0:
        cutoff = latest_epoch - int(days_back) * 86400
        windowed = [r for r in all_records if r["ts_epoch"] == 0 or r["ts_epoch"] >= cutoff]
        records = windowed if windowed else all_records
    else:
        records = all_records

    by_group: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_group.setdefault(rec["group_jid"], []).append(rec)

    temporal_mode = _detect_temporal_mode(question)
    wants_cancel = bool(_CANCELLATION_QUERY_RE.search(_fold_text(question)))
    direct_tokens, syn_tokens = _expand_synonyms(_tokenize_query(question))
    prior_direct, prior_syn = (
        _expand_synonyms(_tokenize_query(prior_question))
        if prior_question
        else (set(), set())
    )
    folded_q = _fold_text(question).strip()
    q_cats = set(fm.classify_message_categories(question))
    if wants_cancel:
        q_cats.add("cancellations")
    use_phrase_bonus = len(folded_q) >= 8 and len(folded_q.split()) >= 2

    scored_entries: list[tuple[float, str, int]] = []
    matched_keys: set[tuple[str, int]] = set()
    recent_candidates: list[tuple[int, str, int]] = []

    for gid, grp_list in by_group.items():
        for idx, rec in enumerate(grp_list):
            txt = rec["text"]
            qt = rec["quoted_text"]
            if fm._is_trivial_noise(txt) and not qt:
                continue
            recent_candidates.append((rec["ts_epoch"], gid, idx))

            folded_txt = _fold_text(txt)
            folded_qt = _fold_text(qt)
            folded_sender = _fold_text(rec["sender"])
            folded_group = _fold_text(rec["group_name"])

            score = 0.0
            has_hit = False

            if use_phrase_bonus and (folded_q in folded_txt or folded_q in folded_qt):
                score += 10.0
                has_hit = True

            for tok in direct_tokens:
                if _token_in_text(tok, folded_txt):
                    score += 6.0
                    has_hit = True
                elif _token_in_text(tok, folded_qt):
                    score += 4.0
                    has_hit = True
                elif _token_in_text(tok, folded_sender):
                    score += 3.0
                    has_hit = True
                elif _token_in_text(tok, folded_group):
                    score += 1.5

            for stok in syn_tokens:
                if _token_in_text(stok, folded_txt):
                    score += 3.0
                    has_hit = True
                elif _token_in_text(stok, folded_qt):
                    score += 2.0
                    has_hit = True

            if prior_direct or prior_syn:
                for ptok in prior_direct:
                    if _token_in_text(ptok, folded_txt) or _token_in_text(ptok, folded_qt):
                        score += 2.5
                        has_hit = True
                for pstok in prior_syn:
                    if _token_in_text(pstok, folded_txt):
                        score += 1.2
                        has_hit = True

            if wants_cancel and _is_cancellation_combo(folded_txt, folded_qt):
                score += 9.0
                has_hit = True

            if q_cats:
                msg_cats = set(fm.classify_message_categories(txt, qt))
                overlap = q_cats.intersection(msg_cats)
                if overlap:
                    score += 2.5 * len(overlap)
                    has_hit = True

            if has_hit:
                age_days = max(0.0, (latest_epoch - rec["ts_epoch"]) / 86400.0) if latest_epoch else 0.0
                if temporal_mode == "recent":
                    score += max(0.0, 10.0 - (age_days * 1.4))
                elif temporal_mode == "week":
                    score += max(0.0, 6.0 - (age_days * 0.7))
                elif temporal_mode == "yesterday":
                    if 0.0 <= age_days <= 2.5:
                        score += 7.0
                elif temporal_mode == "tomorrow":
                    score += max(0.0, 6.0 - (age_days * 1.0))
                else:
                    score += max(0.0, 3.0 - (age_days / 12.0))
                scored_entries.append((score, gid, idx))
                matched_keys.add((gid, idx))

    selected_keys: set[tuple[str, int]] = set()
    if scored_entries:
        scored_entries.sort(
            key=lambda item: (item[0], by_group[item[1]][item[2]]["ts_epoch"]),
            reverse=True,
        )
        # Reserve up to 6 slots for newest 72h messages on recent/cancellation/holiday queries
        if temporal_mode in ("recent", "tomorrow") and latest_epoch > 0:
            recent_cut = latest_epoch - 3 * 86400
            recent_matches = [
                it for it in scored_entries if by_group[it[1]][it[2]]["ts_epoch"] >= recent_cut
            ]
            for _, gid, idx in recent_matches[:6]:
                if len(selected_keys) >= max_messages:
                    break
                selected_keys.add((gid, idx))

        for _, gid, idx in scored_entries:
            if len(selected_keys) >= max_messages:
                break
            grp_list = by_group[gid]
            base_ep = grp_list[idx]["ts_epoch"]
            selected_keys.add((gid, idx))
            for adj in (idx - 1, idx + 1):
                if 0 <= adj < len(grp_list) and len(selected_keys) < max_messages:
                    adj_ep = grp_list[adj]["ts_epoch"]
                    if base_ep and adj_ep and abs(adj_ep - base_ep) <= 900:
                        selected_keys.add((gid, adj))
    else:
        recent_cap = min(max_messages, 24)
        recent_candidates.sort(key=lambda item: item[0], reverse=True)
        for _, gid, idx in recent_candidates[:recent_cap]:
            selected_keys.add((gid, idx))

    picked = [by_group[gid][idx] for gid, idx in selected_keys]
    picked.sort(key=lambda r: (r["ts_epoch"], r["group_name"], r["msg_id"]))

    return {
        "messages": picked,
        "groups_searched": groups_searched,
        "latest_ts_by_group": latest_ts_by_group,
        "total_archived": len(all_records),
        "matched_count": len(matched_keys),
    }


# ── Formatting & Validation ──────────────────────────────────────────


def _strip_reasoning(raw_text: str) -> str:
    return sg._strip_reasoning_blocks(str(raw_text or "")).strip()


def _answer_looks_invalid(text: str, question: str) -> bool:
    """Reject empty replies, prompt leaks, or obvious English reasoning monologues."""
    cleaned = text.strip()
    if not cleaned:
        return True
    if all(not ch.isalnum() for ch in cleaned):
        return True
    low = cleaned.lower()
    if any(marker in low for marker in _PROMPT_ECHO_MARKERS):
        return True
    if _REASONING_START_RE.match(cleaned):
        return True
    q_has_arabic = any("\u0600" <= ch <= "\u06FF" for ch in question)
    q_asks_latin = any(
        kw in question.lower()
        for kw in ("ترجم", "انجليزي", "إنجليزي", "english", "turkish", "تركي", "كود", "code", "python", "java", "sql")
    )
    if q_has_arabic and not q_asks_latin:
        arabic_chars = sum(1 for ch in cleaned if "\u0600" <= ch <= "\u06FF")
        latin_chars = sum(1 for ch in cleaned if ch.isascii() and ch.isalpha())
        if latin_chars >= 180 and (arabic_chars + latin_chars) > 0 and (arabic_chars / (arabic_chars + latin_chars)) < 0.2:
            return True
    return False


def _balance_md_v1_line(line: str) -> str:
    """Keep Markdown safe, clean corrupted mixed Arabic/Turkish tokens, and fix stray underscores."""
    out = re.sub(r"\*\*([^*]+?)\*\*", r"*\1*", line)
    out = (
        out.replace("غüz", "الخريف")
        .replace("غ üz", "الخريف")
        .replace("شوبası", "الشعبة")
        .replace("شوب ası", "الشعبة")
        .replace("هوقا", "الأستاذ")
    )
    out = re.sub(r"\bwhether\b", "ما إذا كان", out, flags=re.IGNORECASE)
    # Balance stray asterisks on the single line
    no_code = re.sub(r"`[^`]*`", "", out)
    if no_code.count("*") % 2 != 0:
        out = out.replace("*", "")
    # Balance stray underscores outside URLs and inline code spans
    parts = re.split(r"(https?://\S+|`[^`]*`)", out)
    non_protected = "".join(
        p for p in parts if not (p.lower().startswith(("http://", "https://")) or (p.startswith("`") and p.endswith("`")))
    )
    if non_protected.count("_") % 2 != 0:
        out = "".join(
            p if (p.lower().startswith(("http://", "https://")) or (p.startswith("`") and p.endswith("`"))) else p.replace("_", " ")
            for p in parts
        )
    return out


def ensure_rtl_lines(text: str) -> str:
    """
    Normalize Markdown into clean hierarchical Arabic RTL numbered lists,
    scrub phone numbers, keep Telegram Markdown v1 balanced, and prefix every
    non-empty text line with U+200F.
    """
    scrubbed = tg._scrub_phone_numbers(str(text or "").strip())
    if not scrubbed:
        return ""
    lines_out: list[str] = []
    blank_streak = 0
    list_counter = 0

    for raw_line in scrubbed.splitlines():
        line = raw_line.strip()
        if not line:
            blank_streak += 1
            if blank_streak <= 1 and lines_out:
                lines_out.append("")
            continue
        blank_streak = 0
        if _PURE_SEPARATOR_RE.match(line):
            lines_out.append(line)
            list_counter = 0
            continue

        stripped = line.lstrip("\u200f\u200e").strip()
        # Normalize Markdown headings (# Title) into clean bold section headers
        hm = _MD_HEADING_RE.match(stripped)
        if hm:
            heading_txt = hm.group(1).strip().strip("*")
            if lines_out and lines_out[-1] != "":
                lines_out.append("")
            lines_out.append(f"\u200F*{_balance_md_v1_line(heading_txt)}*")
            list_counter = 0
            continue

        stripped = _balance_md_v1_line(stripped)

        # Standalone bold section title resets list numbering and adds breathing space
        if _BOLD_HEADING_LINE_RE.match(stripped):
            if lines_out and lines_out[-1] != "":
                lines_out.append("")
            lines_out.append(f"\u200F{stripped}")
            list_counter = 0
            continue

        # Convert unordered bullets (- / • / 🔹 / *) to clean numbered items (1., 2., 3.)
        um = _UNORDERED_ITEM_RE.match(stripped)
        if um:
            list_counter += 1
            lines_out.append(f"\u200F{list_counter}. {um.group(1).strip()}")
            continue

        nm = _NUMBERED_ITEM_RE.match(stripped)
        if nm:
            list_counter = int(nm.group(1))
            lines_out.append(f"\u200F{list_counter}. {nm.group(2).strip()}")
            continue

        # Indented source/detail lines keep clear hierarchy under their numbered item
        if stripped.startswith(("📌", "↳", "🗓")):
            lines_out.append(f"\u200F   {stripped}")
            continue

        lines_out.append(f"\u200F{stripped}")

    return "\n".join(lines_out).strip()


def _format_latest_archive_note(latest_ts_by_group: dict[str, str]) -> str:
    if not latest_ts_by_group:
        return "لا توجد رسائل مؤرشفة بعد"
    return _format_ts_display(max(latest_ts_by_group.values()))


def _infer_status_badge(
    answer_text: str,
    model_used: str,
    used_fallback: bool,
) -> str:
    """Choose an accurate status pill inspired by the UI mockup (never fabricates facts)."""
    if model_used == "greeting_fast_path":
        return "🟢 المساعد جاهز"
    if used_fallback or model_used == "archive_fallback":
        return "🟡 عرض احتياطي من الأرشيف"
    low = answer_text.lower()
    if any(w in low for w in ("إجابة عامة", "معلومة عامة")):
        return "📘 إجابة عامة"
    if any(w in low for w in ("لم أجد معلومة مؤكدة", "لم أجد رسالة", "لا توجد أي رسالة")):
        return "⚪ لا توجد مستجدات مؤكدة"
    if any(w in low for w in ("تم إلغاء", "ملغى", "مؤجل", "تأجيل", "عطلة رسمية", "تمت مشاركة برنامج")):
        return "🟠 تنبيه وتحديثات"
    if any(w in low for w in ("لا توجد عطلة", "لا يوجد أي إعلان عن عطلة", "لا يوجد تعطيل")):
        return "🟢 لا توجد عطلة رسمية"
    return "🔵 إجابة الأرشيف"


def _section_title_html(heading: str) -> str:
    """Normalize a bold heading line into a crisp sectioned HTML header with emoji."""
    clean = heading.strip().strip("*").strip()
    if clean.startswith("أولاً"):
        icon = "💬"
    elif clean.startswith("ثانياً"):
        icon = "🗂"
    elif clean.startswith("ثالثاً"):
        icon = "💡"
    else:
        icon = "📌"
    return f"\u200F{icon} <b>{tg._escape_html(clean)}</b>"


def format_chat_answer_for_telegram(
    answer_text: str,
    meta: dict[str, Any] | None = None,
) -> str:
    """Format a chatbot answer into sleek RTL HTML cards inspired by Image 2's structured UI."""
    body_rtl = ensure_rtl_lines(_strip_reasoning(answer_text))

    # Parse sections (bold titles `*أولاً: ...*`) and items cleanly
    blocks: list[tuple[str | None, list[str]]] = []
    cur_heading: str | None = None
    cur_lines: list[str] = []

    for raw_ln in body_rtl.splitlines():
        s = raw_ln.strip()
        if not s:
            if cur_lines and cur_lines[-1] != "":
                cur_lines.append("")
            continue
        if _PURE_SEPARATOR_RE.match(s):
            continue
        stripped = s.lstrip("\u200f").strip()
        if re.match(r"^\*[^*\n]{2,72}\*\s*:?$", stripped):
            if cur_heading is not None or any(x for x in cur_lines):
                blocks.append((cur_heading, cur_lines))
            cur_heading = stripped
            cur_lines = []
            continue
        cur_lines.append(stripped)

    if cur_heading is not None or any(x for x in cur_lines):
        blocks.append((cur_heading, cur_lines))

    out_sections: list[str] = []

    # Top card: title + Arabic weekday/date + 3-metric status strip (Image 2 header)
    if meta:
        now_dt = datetime.now(settings.LOCAL_TZ)
        date_str = tg._format_arabic_date_time(now_dt)
        latest_ts = _format_latest_archive_note(meta.get("latest_ts_by_group") or {})
        latest_time = latest_ts[-5:] if len(latest_ts) >= 5 and ":" in latest_ts else latest_ts
        matched = int(meta.get("matched_count") or 0)
        status_lbl = _infer_status_badge(
            body_rtl,
            str(meta.get("model_used") or ""),
            bool(meta.get("used_fallback")),
        )
        hdr_box = tg._wrap_blockquote([
            "\u200F🗓 <b>المساعد الذكي  •  ملخص الأرشيف والمتابعة</b>",
            f"\u200F📅 {tg._escape_html(date_str)}",
            f"\u200F{tg._escape_html(status_lbl)}  •  🕒 آخر أرشفة: {tg._escape_html(latest_time)}  •  🔎 المطابقة: {matched}",
        ])
        out_sections.append("\n".join(hdr_box))

    for heading, lines_list in blocks:
        rendered_items: list[str] = []
        for item in lines_list:
            if not item:
                if rendered_items and rendered_items[-1] != "":
                    rendered_items.append("")
                continue
            esc = tg._escape_html(item)
            # Bold inline *phrases* safely inside HTML
            esc = re.sub(r"\*([^*\n]+?)\*", r"<b>\1</b>", esc)
            if item.startswith(("📌", "↳", "🗓")):
                rendered_items.append(f"\u200F   <i>{esc}</i>")
            else:
                rendered_items.append(f"\u200F{esc}")

        quoted = tg._wrap_blockquote(rendered_items)
        if not quoted:
            continue
        if heading:
            out_sections.append(f"{_section_title_html(heading)}\n" + "\n".join(quoted))
        else:
            out_sections.append("\n".join(quoted))

    if meta:
        scope = str(meta.get("scope") or "selected")
        scope_lbl = "كل المجموعات المؤرشفة" if scope == "all" else "المجموعات المختارة"
        latest_note = _format_latest_archive_note(meta.get("latest_ts_by_group") or {})
        matched = int(meta.get("matched_count") or 0)
        footer_parts = [f"النطاق: {scope_lbl}"]
        if matched > 0:
            footer_parts.append(f"مطابق: {matched}")
        footer_parts.append(f"آخر أرشفة: {latest_note}")
        footer_box_lines = [f"\u200Fℹ️ {tg._escape_html('  •  '.join(footer_parts))}"]
        sync_warn = str(meta.get("sync_warning") or "").strip()
        if sync_warn:
            footer_box_lines.append(f"\u200F⚠️ {tg._escape_html(sync_warn)}")
        out_sections.append("\n".join(tg._wrap_blockquote(footer_box_lines)))

    return "\n\n".join(out_sections).strip()


def _build_greeting_reply(
    scope: str,
    groups_searched: list[str],
    latest_ts_by_group: dict[str, str],
) -> str:
    """Instant friendly RTL numbered-list reply for pure greetings (zero LLM spend)."""
    scope_lbl = "كل المجموعات المؤرشفة" if scope == "all" else "المجموعات المختارة"
    latest_note = _format_latest_archive_note(latest_ts_by_group)
    return "\n".join([
        "*أولاً: أهلاً بك في المساعد الذكي*",
        "1. أنا جاهز للإجابة من أرشيف مجموعات جامعة الفرات أو مساعدتك بالدراسة والترجمة.",
        f"2. النطاق الحالي: {scope_lbl} ({len(groups_searched)} مجموعة).",
        f"3. آخر رسالة مؤرشفة: {latest_note}.",
        "",
        "*ثانياً: أمثلة سريعة يمكنك إرسالها*",
        "1. هل يوجد إلغاء أو تأجيل درس أو مختبر؟",
        "2. ما هي آخر الواجبات والمواعيد والملفات المرسلة؟",
        "3. متى مواعيد الامتحانات أو فحص مشاريع التخرج؟",
    ])


# ── Prompt Builder & Archive Fallback ────────────────────────────────


def _format_relative_age(iso_ts: str, now_dt: datetime | None = None) -> str:
    """Return concise Arabic relative age label ('اليوم' / 'أمس' / 'منذ N أيام') vs `now_dt`."""
    raw = str(iso_ts or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=settings.LOCAL_TZ)
        else:
            dt = dt.astimezone(settings.LOCAL_TZ)
    except ValueError:
        return ""
    ref = now_dt if now_dt is not None else datetime.now(settings.LOCAL_TZ)
    day_diff = (ref.date() - dt.date()).days
    if day_diff == 0:
        return "اليوم"
    if day_diff == 1:
        return "أمس"
    if day_diff == 2:
        return "منذ يومين"
    if 3 <= day_diff <= 10:
        return f"منذ {day_diff} أيام"
    if day_diff > 10:
        return f"منذ {day_diff} يوماً"
    return ""


def _build_archive_context_block(
    messages: list[dict[str, Any]], now_dt: datetime | None = None
) -> str:
    if not messages:
        return "(لا توجد رسائل مؤرشفة متاحة ضمن هذا النطاق حالياً.)"
    ref = now_dt if now_dt is not None else datetime.now(settings.LOCAL_TZ)
    lines: list[str] = []
    for idx, rec in enumerate(messages, 1):
        raw_ts = rec.get("timestamp", "")
        ts_lbl = _format_ts_display(raw_ts)
        age_lbl = _format_relative_age(raw_ts, now_dt=ref)
        age_part = f" ({age_lbl})" if age_lbl else ""
        sender = tg._scrub_phone_numbers(str(rec.get("sender") or "Unknown"))
        txt = tg._scrub_phone_numbers(str(rec.get("text") or "").strip())[:320]
        qt = tg._scrub_phone_numbers(str(rec.get("quoted_text") or "").strip())[:100]
        q_part = f" [اقتباس: {qt}]" if qt else ""
        lines.append(
            f"[{idx}] 📌 {rec['group_name']} | {sender} | {ts_lbl}{age_part}: {txt}{q_part}"
        )
    return "\n".join(lines)


def _build_system_prompt(
    scope_label: str,
    latest_note: str,
    groups_list: list[str],
    now_dt: datetime | None = None,
) -> str:
    ref = now_dt if now_dt is not None else datetime.now(settings.LOCAL_TZ)
    now_lbl = ref.strftime("%Y-%m-%d %H:%M")
    next_year_hint = (
        f"تنبيه السنة القادمة: بما أننا في {ref.strftime('%Y-%m')}، فإن أي موعد يُذكر في شهور Ocak/Şubat/Mart (يناير/فبراير/مارس) دون سنة صريحة يقع في سنة {ref.year + 1} وليس {ref.year}.\n"
        if ref.month >= 11
        else ""
    )
    groups_summary = "، ".join(groups_list[:6]) if groups_list else "لا توجد مجموعات"
    if len(groups_list) > 6:
        groups_summary += f" (+{len(groups_list) - 6})"
    return (
        "أنت المساعد الذكي لبوت تلخيص مجموعات جامعة الفرات.\n"
        f"التاريخ والوقت الحالي: {now_lbl}.\n"
        f"{next_year_hint}"
        f"النطاق الحالي للبحث: {scope_label} ({groups_summary}). آخر رسالة مؤرشفة: {latest_note}.\n\n"
        "قواعد التنسيق الإلزامية (نظام القوائم):\n"
        "1. نظّم كل إجابة على شكل عناوين وأقسام واضحة مثل: *أولاً: الإجابة المباشرة* ثم *ثانياً: التفاصيل والمصادر* (استخدم نجمة واحدة * للعنوان ولا تستخدم # أو **).\n"
        "2. تحت كل عنوان استخدم قائمة مرقمة فقط (1. / 2. / 3.) بحيث تحمل كل نقطة فكرة واحدة واضحة وقصيرة، وتجنّب الفقرات الطويلة أو علامات الشرطة (-).\n"
        "3. ضع مصدر كل معلومة في السطر التالي مباشرة بهذا الشكل: 📌 اسم المجموعة | المرسل | التاريخ الساعة.\n"
        "4. اترك سطراً فارغاً بين كل قسم وآخر.\n\n"
        "قواعد الدقة والمنطق:\n"
        "1. لأي سؤال عن الدروس أو المختبرات أو الإلغاءات أو العطل أو الامتحانات أو الواجبات أو الملفات، اعتمد فقط على رسائل الأرشيف المرفقة ولا تخترع مواعيد أو قاعات.\n"
        "2. التزم بوسم عمر الرسالة مثل (أمس) أو (منذ 25 يوماً): يُمنع نسخ كلمة «اليوم» أو «غداً» من رسالة قديمة؛ حوّلها دائماً إلى تاريخها الفعلي (مثلاً رسالة بتاريخ 2026-12-24 تقول bugün تعني 2026-12-24 وليس تاريخ اليوم).\n"
        "3. انتبه لسياق الرسائل المتجاورة ولا تعمّم: عبارة «Final haftası oluyor» جواباً عن عروض التدريب (staj) تعني أن العروض تقع في أسبوع الفاينال، ولا تعني أن اليوم هو يوم امتحانات ما لم يرد إعلان امتحان بتاريخ اليوم تحديداً.\n"
        "4. راجع إجابتك قبل إرسالها لتمنع أي تناقض بين النقاط (لا تنفِ وجود فحص في نقطة ثم تؤكده في نقطة أخرى).\n"
        "5. إذا سأل المستخدم عن عطلة اليوم، أجب أولاً بوضوح هل أُعلنت عطلة رسمية لتاريخ اليوم أم لا.\n"
        "6. ترجم المصطلحات التركية بدقة بالعربية الخالصة دون خلط حروف عربية ولاتينية داخل نفس الكلمة (لا تكتب غüz أو شوبası): hoca ← الأستاذ، lab ← المختبر، Mikro/Mikroişlemci ← المعالجات الدقيقة (وليست ميكروفون)، Güz ← الفصل الأول (الخريف)، Şubesi ← الشعبة، 2. Öğretim / İÖ ← التعليم المسائي، iptal/yok/olmayacak مع درس أو مختبر ← إلغاء أو عدم وجود درس.\n"
        "7. إذا لم تجد معلومة مؤكدة داخل الأرشيف المرفق، اذكر ذلك بوضوح واقترح الضغط على زر «تحديث من واتساب وإعادة الإجابة».\n"
        "8. للأسئلة العامة (دراسة، برمجة، شرح، ترجمة)، أجب بشكل مرتب بقائمة مرقمة وميّز بوضوح أنها إجابة عامة وليست من رسائل المجموعات.\n"
        "9. يُمنع ذكر أرقام الهواتف أو إخراج أي تفكير داخلي مثل <think> أو مقدمات باللغة الإنجليزية."
    )


def _build_archive_fallback_answer(
    question: str,
    retrieved: dict[str, Any],
) -> str:
    """Return a clean numbered-list RTL response if all LLM endpoints are unavailable."""
    msgs = list(retrieved.get("messages") or [])
    matched = int(retrieved.get("matched_count") or 0)
    lines = [
        "*أولاً: تنويه مؤقت*",
        "1. خدمة الذكاء الاصطناعي مشغولة مؤقتاً الآن.",
        "2. تم عرض أقرب الرسائل المطابقة مباشرة من أرشيف واتساب.",
        "",
    ]
    if not msgs:
        lines.extend([
            "*ثانياً: نتيجة البحث*",
            "1. لم أجد رسائل مؤرشفة ضمن النطاق الحالي.",
            "2. جرّب التبديل إلى كل المجموعات المؤرشفة أو الضغط على زر «تحديث من واتساب وإعادة الإجابة».",
        ])
        return "\n".join(lines)

    cap = 8 if matched > 0 else 6
    title = (
        f"*ثانياً: أقرب {min(len(msgs), cap)} رسائل مرتبطة بسؤالك*"
        if matched > 0
        else f"*ثانياً: أحدث {min(len(msgs), cap)} رسائل في الأرشيف*"
    )
    lines.append(title)
    for i, rec in enumerate(msgs[-cap:], 1):
        ts_lbl = _format_ts_display(rec.get("timestamp", ""))
        snippet = tg._scrub_phone_numbers(str(rec.get("text") or "").strip())[:240]
        sender = tg._scrub_phone_numbers(str(rec.get("sender") or "Unknown"))
        lines.append(f"{i}. {snippet}")
        lines.append(f"   📌 {rec['group_name']} | {sender} | {ts_lbl}")
    return "\n".join(lines)


# ── Optional WhatsApp Sync Hook ──────────────────────────────────────


def _maybe_sync_whatsapp(
    scope: str,
    selected_groups: list[str] | None,
    qr_callback: Callable[[bytes], None] | None,
    data_dir: Path | None,
) -> tuple[str, str]:
    """Refresh local WhatsApp archive via Neonize; return (status, warning_text)."""
    if settings.WHATSAPP_SOURCE.lower() != "neonize":
        return "skipped", ""
    if scope != "all" and selected_groups is not None and len(selected_groups) == 0:
        return (
            "skipped",
            "لم تختر أي مجموعة للمزامنة — بدّل النطاق إلى كل المجموعات المؤرشفة أو اختر مجموعة من لوحة التلخيص.",
        )
    try:
        wn.fetch_messages_neonize(
            {"mode": "all"},
            group_scope="all" if scope == "all" else "list",
            group_list=None if scope == "all" else selected_groups,
            qr_callback=qr_callback,
            data_dir=data_dir,
        )
        state = wn.get_last_sync_state() or {}
        if state.get("incomplete_backlog") or state.get("backlog_pending"):
            rem = state.get("remaining_estimate")
            rem_txt = f" (متبقٍ تقريباً {rem} رسالة)" if rem else ""
            return "partial", f"المزامنة جزئية ولم يكتمل تفريغ كل الرسائل المتراكمة بعد{rem_txt}."
        return "ok", ""
    except SessionExpiredError:
        return "session_expired", "انتهت جلسة واتساب — أرسل /login_wa لإعادة الربط. تمت الإجابة من الأرشيف السابق."
    except FetchError as exc:
        logger.warning("Chatbot WhatsApp sync failed: %s", exc)
        return "failed", "تعذّر تحديث واتساب الآن، لذلك تمت الإجابة من الأرشيف المحفوظ مسبقاً."
    except Exception as exc:
        logger.warning("Unexpected chatbot WhatsApp sync error: %s", exc)
        return "failed", "حدث خطأ أثناء تحديث واتساب، لذلك تمت الإجابة من الأرشيف المحفوظ مسبقاً."


# ── Main Public API ──────────────────────────────────────────────────


def ask_chatbot(
    chat_id: str,
    question: str,
    scope: str = "selected",
    selected_groups: list[str] | None = None,
    sync_first: bool = False,
    qr_callback: Callable[[bytes], None] | None = None,
    data_dir: Path | None = None,
    history_path: Path | None = None,
    is_refresh: bool = False,
) -> dict[str, Any]:
    """
    Answer a user question using hybrid RAG over wa_messages.db + short chat memory.
    """
    clean_q = str(question or "").strip()
    norm_scope = "all" if str(scope).strip().lower() == "all" else "selected"

    if not clean_q:
        msg = (
            "*أولاً: كيف تبدأ*\n"
            "1. اكتب سؤالك عن رسائل المجموعات أو أي سؤال دراسي عام.\n"
            "2. سأجيبك مباشرة بشكل قائمة مرتبة مع ذكر المصدر والتاريخ."
        )
        return {
            "answer": ensure_rtl_lines(msg),
            "formatted_text": ensure_rtl_lines(msg),
            "model_used": "none",
            "used_fallback": False,
            "scope": norm_scope,
            "groups_searched": [],
            "matched_count": 0,
            "latest_ts_by_group": {},
            "total_archived": 0,
            "sync_status": "skipped",
            "sync_warning": "",
        }

    sync_status = "skipped"
    sync_warning = ""
    if sync_first:
        sync_status, sync_warning = _maybe_sync_whatsapp(
            norm_scope, selected_groups, qr_callback, data_dir
        )

    history = get_chat_history(chat_id, history_path=history_path)
    prior_q = _extract_followup_prior_question(clean_q, history)
    retrieved = retrieve_relevant_messages(
        clean_q,
        scope=norm_scope,
        selected_groups=selected_groups,
        data_dir=data_dir,
        prior_question=prior_q,
    )

    # Fast-path for pure greetings so we don't burn LLM quota or dump unsolicited walls of text
    if _is_pure_greeting(clean_q) and not sync_first:
        greet_raw = _build_greeting_reply(
            norm_scope, retrieved["groups_searched"], retrieved["latest_ts_by_group"]
        )
        meta = {
            "scope": norm_scope,
            "groups_searched": retrieved["groups_searched"],
            "matched_count": 0,
            "latest_ts_by_group": retrieved["latest_ts_by_group"],
            "model_used": "greeting_fast_path",
            "used_fallback": False,
            "sync_status": sync_status,
            "sync_warning": sync_warning,
        }
        return {
            "answer": ensure_rtl_lines(greet_raw),
            "formatted_text": format_chat_answer_for_telegram(greet_raw, meta=meta),
            "model_used": "greeting_fast_path",
            "used_fallback": False,
            "scope": norm_scope,
            "groups_searched": retrieved["groups_searched"],
            "matched_count": 0,
            "latest_ts_by_group": retrieved["latest_ts_by_group"],
            "total_archived": retrieved["total_archived"],
            "sync_status": sync_status,
            "sync_warning": sync_warning,
        }

    now_dt = datetime.now(settings.LOCAL_TZ)
    scope_label = "كل المجموعات المؤرشفة" if norm_scope == "all" else "المجموعات المختارة"
    latest_note = _format_latest_archive_note(retrieved["latest_ts_by_group"])
    context_block = _build_archive_context_block(retrieved["messages"], now_dt=now_dt)
    system_prompt = _build_system_prompt(
        scope_label, latest_note, retrieved["groups_searched"], now_dt=now_dt
    )

    prior_note = f"\nسؤال المستخدم السابق (للسياق إن كان السؤال الحالي متابعة): {prior_q}" if prior_q else ""
    user_prompt = (
        f"سؤال الطالب:\n{clean_q}{prior_note}\n\n"
        f"رسائل الأرشيف ذات الصلة (مرتبة زمنياً، عددها {len(retrieved['messages'])} "
        f"من أصل {retrieved['total_archived']} رسالة مؤرشفة، تطابق مباشر: {retrieved['matched_count']}):\n"
        f"{context_block}"
    )

    api_key = settings.FREELLMAPI_API_KEY
    llm_answer = ""
    used_model = "archive_fallback"
    used_fallback = False

    if api_key:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        messages_payload: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            *history,
            {"role": "user", "content": user_prompt},
        ]
        model_chain = sg._filter_cooled_models(
            sg._resolve_model_chain(settings.FREELLMAPI_MODEL)
        )
        deadline = time.monotonic() + CHAT_WALL_CLOCK_BUDGET_SECONDS
        api_url = f"{settings.FREELLMAPI_BASE_URL}/chat/completions"

        for attempt, target_model in enumerate(model_chain, 1):
            if attempt > 1 and time.monotonic() >= deadline:
                logger.warning("Chatbot wall-clock budget exhausted before attempt %d", attempt)
                break
            is_nemotron = "nemotron" in target_model.lower()
            payload: dict[str, Any] = {
                "model": target_model,
                "messages": messages_payload,
                "temperature": 0.2,
                "max_tokens": 2048 if is_nemotron else 2500,
            }
            if is_nemotron:
                payload["reasoning_effort"] = "none"
                payload["reasoning"] = {"effort": "none"}
                payload["chat_template_kwargs"] = {"enable_thinking": False}

            try:
                with httpx.Client(timeout=CHAT_REQUEST_TIMEOUT_SECONDS) as client:
                    resp = client.post(api_url, headers=headers, json=payload)

                if not resp.is_success:
                    sg._record_model_cooldown(target_model, resp.status_code, resp.text)
                    logger.warning(
                        "Chatbot HTTP %d for model=%s (attempt %d/%d): %s",
                        resp.status_code,
                        target_model,
                        attempt,
                        len(model_chain),
                        resp.text[:240],
                    )
                    if resp.status_code in sg.RETRYABLE_MODEL_STATUS_CODES:
                        continue
                    break

                data = resp.json()
                used_model = str(data.get("model") or target_model)
                choice0 = (data.get("choices") or [{}])[0]
                raw_text = str(((choice0.get("message") or {}).get("content") or "")).strip()
                cleaned_text = _strip_reasoning(raw_text)

                if _answer_looks_invalid(cleaned_text, clean_q):
                    logger.warning(
                        "Chatbot rejected invalid/reasoning reply from model=%s (attempt %d/%d)",
                        used_model,
                        attempt,
                        len(model_chain),
                    )
                    continue

                llm_answer = cleaned_text
                break
            except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPError) as exc:
                logger.warning(
                    "Chatbot network error for model=%s (attempt %d/%d): %s",
                    target_model,
                    attempt,
                    len(model_chain),
                    type(exc).__name__,
                )
                continue
            except Exception as exc:
                logger.warning(
                    "Chatbot unexpected error for model=%s: %s", target_model, exc
                )
                continue

    if not llm_answer:
        used_fallback = True
        used_model = "archive_fallback"
        llm_answer = _build_archive_fallback_answer(clean_q, retrieved)
        _save_turn(chat_id, clean_q, None, history_path=history_path)
    else:
        _save_turn(
            chat_id,
            clean_q,
            llm_answer,
            history_path=history_path,
            replace_last_if_same=is_refresh,
        )

    meta = {
        "scope": norm_scope,
        "groups_searched": retrieved["groups_searched"],
        "matched_count": retrieved["matched_count"],
        "latest_ts_by_group": retrieved["latest_ts_by_group"],
        "model_used": used_model,
        "used_fallback": used_fallback,
        "sync_status": sync_status,
        "sync_warning": sync_warning,
    }
    formatted_text = format_chat_answer_for_telegram(llm_answer, meta=meta)

    return {
        "answer": ensure_rtl_lines(llm_answer),
        "formatted_text": formatted_text,
        "model_used": used_model,
        "used_fallback": used_fallback,
        "scope": norm_scope,
        "groups_searched": retrieved["groups_searched"],
        "matched_count": retrieved["matched_count"],
        "latest_ts_by_group": retrieved["latest_ts_by_group"],
        "total_archived": retrieved["total_archived"],
        "sync_status": sync_status,
        "sync_warning": sync_warning,
    }
