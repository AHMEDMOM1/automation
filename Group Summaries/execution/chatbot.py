"""
execution/chatbot.py

Hybrid RAG chatbot over archived Al-Furat University WhatsApp messages.
Reads a safe snapshot of wa_messages.db, retrieves bilingual (Arabic/Turkish/
English) relevant messages with Q&A neighbor context, maintains short persistent
conversation history per chat, and calls FreeLLMAPI using the shared model
fallback chain and cooldown tracking.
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
CHAT_REQUEST_TIMEOUT_SECONDS = 55
CHAT_WALL_CLOCK_BUDGET_SECONDS = 120.0
CHAT_DEFAULT_MAX_MESSAGES = 32
CHAT_DEFAULT_DAYS_BACK = 60

_HISTORY_LOCK = threading.Lock()
_TURKISH_FOLD_MAP = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
_TOKEN_RE = re.compile(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ\u0621-\u064A]{2,}")

_STOPWORDS = {
    "في", "من", "على", "إلى", "الى", "عن", "مع", "هذا", "هذه", "ذلك", "تلك",
    "التي", "الذي", "كان", "كانت", "يكون", "تكون", "ان", "إن", "أن", "لا", "ما",
    "لم", "لن", "قد", "هو", "هي", "هم", "انا", "أنا", "نحن", "انت", "أنت", "كل",
    "بعد", "قبل", "عند", "او", "أو", "ثم", "بس", "يعني", "والله", "يا", "شو",
    "ايش", "إيش", "كيف", "وين", "ليش", "هلق", "مشان", "عشان", "شي", "صار",
    "ممكن", "قول", "قل", "لي", "هل", "فيه", "فيها", "اللي", "الي", "وش",
    "bir", "ve", "bu", "da", "de", "ne", "var", "yok", "ama", "için", "icin",
    "ile", "mi", "mı", "mu", "mü", "ben", "sen", "biz", "siz", "çok", "cok",
    "gibi", "kadar", "daha", "değil", "degil", "nasıl", "nasil", "zaman",
    "the", "and", "for", "with", "that", "this", "from", "are", "you", "not",
    "have", "can", "what", "when", "where", "who", "how", "is", "was", "were",
    "about", "any", "did", "does", "there", "please",
}

_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    (
        "امتحان", "امتحانات", "اختبار", "مذاكرة", "اسئلة", "اسئله", "دورات",
        "تشيكمش", "جكمش", "فيزا", "فيزة", "فاينال", "ميدتيرم", "تكميلي", "كويز",
        "علامة", "علامات", "درجة", "نتائج", "نتيجة", "داخل", "محذوف",
        "sinav", "sinavlar", "sinavi", "vize", "final", "quiz", "cikmis",
        "butunleme", "but", "not", "notlar", "notu", "sonuc", "sonuclar",
        "soru", "sorular", "sorulari", "sorumlu", "exam", "midterm", "grade",
        "grades", "results",
    ),
    (
        "الغاء", "ملغي", "ملغى", "ملغاة", "تاجيل", "مؤجل", "تاجل", "درس",
        "محاضرة", "تعويض", "اونلاين", "اعتذر", "غياب", "مافي",
        "iptal", "ertelendi", "erteleme", "ertelenmistir", "olmayacak",
        "yapilmayacak", "islenmeyecek", "gelmeyecek", "telafi", "uzaktan",
        "cancelled", "canceled", "postponed", "rescheduled", "makeup",
    ),
    (
        "عطلة", "عطله", "عطل", "اجازة", "تعطيل", "تعليق", "دوام", "ثلج", "عيد",
        "tatil", "resmi", "bayram", "kar", "kapali", "valilik", "holiday",
        "vacation",
    ),
    (
        "واجب", "واجبات", "وظيفة", "مشروع", "مشاريع", "تخرج", "تقرير", "تسليم",
        "تدريب", "ميداني", "موعد",
        "odev", "proje", "teslim", "bitirme", "staj", "isyeri", "rapor", "sunum",
        "github", "homework", "assignment", "project", "deadline", "submission",
        "internship",
    ),
    (
        "ملف", "ملفات", "سلايد", "سلايدات", "ملخص", "ملخصات", "رابط", "كتاب",
        "تطبيق", "pdf", "slayt", "debsis", "drive", "link", "slides", "notes",
        "foy", "dataset", "colab", "syllabus",
    ),
    (
        "حضور", "غياب", "توقيع", "كود", "قاعة", "مدرج", "مختبر", "لاب", "تحضير",
        "yoklama", "imza", "devamsizlik", "kod", "kodu", "katilim", "derslik",
        "amfi", "lab", "laboratuvar", "classroom", "attendance", "room", "code",
    ),
    (
        "استاذ", "دكتور", "معيد", "مدرس",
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
    (
        "فيزيك", "فيزياء", "fizik", "physics",
    ),
    (
        "ذكاء", "اصطناعي", "yapay", "zeka", "ai",
    ),
    (
        "ديفرنسيال", "diferansiyel", "differential",
    ),
    (
        "انقلاب", "انكلاب", "inkilap",
    ),
    (
        "قواعد", "بيانات", "vtys", "veri", "tabani", "sql", "mongodb",
    ),
    (
        "جودة", "kalite",
    ),
    (
        "ميكرو", "مكرو", "mikro", "mikroislemci",
    ),
)

_SYNONYM_INDEX: dict[str, set[str]] = {}
for _group in _SYNONYM_GROUPS:
    _norm_set = {
        fm._normalise_text(w).translate(_TURKISH_FOLD_MAP).replace("\u0307", "").replace("ة", "ه").lower()
        for w in _group
    }
    for _tok in _norm_set:
        _SYNONYM_INDEX.setdefault(_tok, set()).update(_norm_set)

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
) -> None:
    """Persist `last_question` and optionally append a (user, assistant) pair."""
    path = _resolve_history_path(history_path)
    cid = str(chat_id)
    with _HISTORY_LOCK:
        all_data = _read_all_histories_unlocked(path)
        entry = all_data.get(cid)
        if not isinstance(entry, dict):
            entry = {"messages": [], "last_question": ""}
        msgs = list(entry.get("messages") or [])
        if answer is not None and answer.strip():
            msgs.append({"role": "user", "content": question.strip()[:1200]})
            msgs.append({"role": "assistant", "content": answer.strip()[:1800]})
            msgs = msgs[-(CHAT_HISTORY_MAX_TURNS * 2) :]
        entry["messages"] = msgs
        entry["last_question"] = question.strip()[:1200]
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


# ── Text Normalization & Bilingual Retrieval ─────────────────────────


def _fold_text(text: str) -> str:
    """Normalize Arabic/Turkish/English text for robust substring matching."""
    norm = (
        fm._normalise_text(str(text or ""))
        .translate(_TURKISH_FOLD_MAP)
        .replace("\u0307", "")
        .replace("ة", "ه")
        .lower()
    )
    return norm


def _tokenize_query(query: str) -> list[str]:
    """Extract meaningful normalized tokens from a bilingual question."""
    folded = _fold_text(query)
    raw_tokens = _TOKEN_RE.findall(folded)
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if tok in _STOPWORDS:
            continue
        if tok.isdigit() and len(tok) < 2:
            continue
        # Strip common Arabic definite prefix "ال" for stem matching alongside full token
        candidates = [tok]
        if tok.startswith("ال") and len(tok) >= 4:
            candidates.append(tok[2:])
        for cand in candidates:
            if cand in _STOPWORDS or len(cand) < 2 or cand in seen:
                continue
            seen.add(cand)
            out.append(cand)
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
        return bool(re.search(rf"(?<![\w\u0621-\u064A]){re.escape(token)}(?![\w\u0621-\u064A])", folded_text))
    return token in folded_text


def retrieve_relevant_messages(
    question: str,
    scope: str = "selected",
    selected_groups: list[str] | None = None,
    max_messages: int = CHAT_DEFAULT_MAX_MESSAGES,
    days_back: int | None = CHAT_DEFAULT_DAYS_BACK,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Search archived WhatsApp messages for context relevant to `question`.

    Preserves neighbor Q&A messages (within 15 minutes in the same group)
    around strong hits, and falls back to the newest non-trivial messages
    when the query is broad.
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

    # Apply soft recency filter when days_back is set and produces messages
    if days_back is not None and days_back > 0 and latest_epoch > 0:
        cutoff = latest_epoch - int(days_back) * 86400
        windowed = [r for r in all_records if r["ts_epoch"] == 0 or r["ts_epoch"] >= cutoff]
        records = windowed if windowed else all_records
    else:
        records = all_records

    # Group records chronologically so neighbor context stays strictly within same group
    by_group: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_group.setdefault(rec["group_jid"], []).append(rec)

    direct_tokens, syn_tokens = _expand_synonyms(_tokenize_query(question))
    folded_q = _fold_text(question).strip()
    q_cats = set(fm.classify_message_categories(question))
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

            if q_cats:
                msg_cats = set(fm.classify_message_categories(txt, qt))
                overlap = q_cats.intersection(msg_cats)
                if overlap:
                    score += 2.5 * len(overlap)
                    has_hit = True

            if has_hit:
                age_days = max(0.0, (latest_epoch - rec["ts_epoch"]) / 86400.0) if latest_epoch else 0.0
                recency_bonus = max(0.0, 2.5 - (age_days / 14.0))
                score += recency_bonus
                scored_entries.append((score, gid, idx))
                matched_keys.add((gid, idx))

    selected_keys: set[tuple[str, int]] = set()
    if scored_entries:
        scored_entries.sort(key=lambda item: (item[0], by_group[item[1]][item[2]]["ts_epoch"]), reverse=True)
        for _, gid, idx in scored_entries:
            if len(selected_keys) >= max_messages:
                break
            grp_list = by_group[gid]
            base_ep = grp_list[idx]["ts_epoch"]
            selected_keys.add((gid, idx))
            # Pull immediate previous/next neighbor if sent within 15 minutes (Q&A pairing)
            for adj in (idx - 1, idx + 1):
                if 0 <= adj < len(grp_list) and len(selected_keys) < max_messages:
                    adj_ep = grp_list[adj]["ts_epoch"]
                    if base_ep and adj_ep and abs(adj_ep - base_ep) <= 900:
                        selected_keys.add((gid, adj))
    else:
        # Broad question fallback: provide newest non-trivial messages across scoped groups
        recent_cap = min(max_messages, 24)
        recent_candidates.sort(key=lambda item: item[0], reverse=True)
        for _, gid, idx in recent_candidates[:recent_cap]:
            selected_keys.add((gid, idx))

    # Restore chronological order for prompt readability
    picked: list[dict[str, Any]] = []
    for gid, idx in selected_keys:
        picked.append(by_group[gid][idx])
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
    # Catch rare leaked chain-of-thought when the question is purely Arabic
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


def ensure_rtl_lines(text: str) -> str:
    """Scrub phone numbers and prefix every non-empty text line with U+200F for RTL BiDi."""
    scrubbed = tg._scrub_phone_numbers(str(text or "").strip())
    if not scrubbed:
        return ""
    lines_out: list[str] = []
    blank_streak = 0
    for raw_line in scrubbed.splitlines():
        line = raw_line.strip()
        if not line:
            blank_streak += 1
            if blank_streak <= 1:
                lines_out.append("")
            continue
        blank_streak = 0
        if _PURE_SEPARATOR_RE.match(line):
            lines_out.append(line)
            continue
        # Remove redundant leading RLM before re-adding exactly one
        stripped = line.lstrip("\u200f\u200e")
        # Convert stray Markdown bold double-asterisks to Telegram Markdown v1 single asterisk
        stripped = re.sub(r"\*\*([^*]+?)\*\*", r"*\1*", stripped)
        lines_out.append(f"\u200F{stripped}")
    return "\n".join(lines_out).strip()


def _format_latest_archive_note(latest_ts_by_group: dict[str, str]) -> str:
    if not latest_ts_by_group:
        return "لا توجد رسائل مؤرشفة بعد"
    newest_iso = max(latest_ts_by_group.values())
    return _format_ts_display(newest_iso)


def format_chat_answer_for_telegram(
    answer_text: str,
    meta: dict[str, Any] | None = None,
) -> str:
    """Format a chatbot answer with consistent Arabic RTL lines and a compact scope footer."""
    body = ensure_rtl_lines(_strip_reasoning(answer_text))
    if not meta:
        return body

    footer_lines: list[str] = []
    scope = str(meta.get("scope") or "selected")
    scope_lbl = "كل المجموعات المؤرشفة" if scope == "all" else "المجموعات المختارة"
    latest_note = _format_latest_archive_note(meta.get("latest_ts_by_group") or {})
    matched = int(meta.get("matched_count") or 0)

    parts = [f"النطاق: {scope_lbl}"]
    if matched > 0:
        parts.append(f"رسائل مطابقة: {matched}")
    parts.append(f"آخر أرشفة: {latest_note}")
    footer_lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    footer_lines.append(f"\u200Fℹ️ {'  •  '.join(parts)}")

    sync_warn = str(meta.get("sync_warning") or "").strip()
    if sync_warn:
        footer_lines.append(f"\u200F⚠️ {sync_warn}")

    return f"{body}\n\n" + "\n".join(footer_lines)


# ── Prompt Builder & Archive Fallback ────────────────────────────────


def _build_archive_context_block(messages: list[dict[str, Any]]) -> str:
    if not messages:
        return "(لا توجد رسائل مؤرشفة متاحة ضمن هذا النطاق حالياً.)"
    lines: list[str] = []
    for idx, rec in enumerate(messages, 1):
        ts_lbl = _format_ts_display(rec.get("timestamp", ""))
        sender = tg._scrub_phone_numbers(str(rec.get("sender") or "Unknown"))
        txt = tg._scrub_phone_numbers(str(rec.get("text") or "").strip())[:320]
        qt = tg._scrub_phone_numbers(str(rec.get("quoted_text") or "").strip())[:100]
        q_part = f" [اقتباس: {qt}]" if qt else ""
        lines.append(
            f"[{idx}] 📌 {rec['group_name']} | {sender} | {ts_lbl}: {txt}{q_part}"
        )
    return "\n".join(lines)


def _build_system_prompt(scope_label: str, latest_note: str, groups_list: list[str]) -> str:
    groups_summary = "، ".join(groups_list[:6]) if groups_list else "لا توجد مجموعات"
    if len(groups_list) > 6:
        groups_summary += f" (+{len(groups_list) - 6})"
    return (
        "أنت المساعد الذكي لبوت تلخيص مجموعات جامعة الفرات.\n"
        f"النطاق الحالي للبحث: {scope_label} ({groups_summary}). آخر رسالة مؤرشفة: {latest_note}.\n\n"
        "قواعد الإجابة الإلزامية:\n"
        "1. أجب باللغة العربية الواضحة والمنظمة (استخدم قوائم مرقمة أو نقاط قصيرة عند الحاجة).\n"
        "2. عند الإجابة عن أي سؤال يخص أخبار المجموعات أو الامتحانات أو الدروس أو الإلغاءات أو الواجبات أو الأساتذة أو الملفات أو شؤون الطلبة، اعتمد فقط على رسائل الأرشيف المرفقة، واذكر المصدر بصيغة: 📌 اسم المجموعة | المرسل | التاريخ الساعة.\n"
        "3. يُمنع اختراع مواعيد أو قاعات أو قرارات غير مذكورة في الأرشيف.\n"
        "4. إذا لم تجد معلومة مؤكدة داخل الرسائل المرفقة، صرّح بوضوح: لم أجد معلومة مؤكدة عن ذلك في الأرشيف الحالي حتى آخر تحديث، واقترح الضغط على زر «تحديث من واتساب وإعادة الإجابة».\n"
        "5. للأسئلة العامة (دراسة، برمجة، شرح، ترجمة)، أجب بشكل مفيد ومباشر، وميّز بوضوح أنها إجابة عامة وليست من رسائل المجموعات.\n"
        "6. يُمنع ذكر أي أرقام هواتف أو إخراج أي تفكير داخلي مثل <think> أو مقدمات باللغة الإنجليزية."
    )


def _build_archive_fallback_answer(
    question: str,
    retrieved: dict[str, Any],
) -> str:
    """Return a clean Arabic RTL snippet response if all LLM endpoints are unavailable."""
    msgs = list(retrieved.get("messages") or [])
    matched = int(retrieved.get("matched_count") or 0)
    lines = [
        "⚠️ خدمة الذكاء الاصطناعي مشغولة مؤقتاً، لذا هذه أقرب الرسائل المطابقة من أرشيف واتساب:",
        "",
    ]
    if not msgs:
        lines.append("لم أجد رسائل مؤرشفة ضمن النطاق الحالي. جرّب الضغط على زر «تحديث من واتساب وإعادة الإجابة».")
        return "\n".join(lines)

    header = (
        f"أقرب {min(len(msgs), 8)} رسائل مرتبطة بسؤالك:"
        if matched > 0
        else f"لم أجد تطابقاً مباشراً، وهذه أحدث {min(len(msgs), 6)} رسائل في الأرشيف:"
    )
    lines.append(header)
    lines.append("")
    cap = 8 if matched > 0 else 6
    for i, rec in enumerate(msgs[-cap:], 1):
        ts_lbl = _format_ts_display(rec.get("timestamp", ""))
        snippet = tg._scrub_phone_numbers(str(rec.get("text") or "").strip())[:240]
        sender = tg._scrub_phone_numbers(str(rec.get("sender") or "Unknown"))
        lines.append(f"{i}. 📌 {rec['group_name']} | {sender} | {ts_lbl}")
        lines.append(f"   ↳ {snippet}")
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
    try:
        wn.fetch_messages_neonize(
            {"mode": "all"},
            group_scope="all" if scope == "all" else "list",
            group_list=None if scope == "all" else (selected_groups or []),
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
) -> dict[str, Any]:
    """
    Answer a user question using hybrid RAG over wa_messages.db + short chat memory.

    Returns a dict containing `answer`, `formatted_text`, `model_used`,
    `used_fallback`, `scope`, `groups_searched`, `matched_count`,
    `latest_ts_by_group`, `total_archived`, `sync_status`, and `sync_warning`.
    """
    clean_q = str(question or "").strip()
    norm_scope = "all" if str(scope).strip().lower() == "all" else "selected"

    if not clean_q:
        msg = "اكتب سؤالك عن رسائل المجموعات أو أي سؤال دراسي عام وسأجيبك مباشرة."
        return {
            "answer": msg,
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

    retrieved = retrieve_relevant_messages(
        clean_q,
        scope=norm_scope,
        selected_groups=selected_groups,
        data_dir=data_dir,
    )
    history = get_chat_history(chat_id, history_path=history_path)
    scope_label = "كل المجموعات المؤرشفة" if norm_scope == "all" else "المجموعات المختارة"
    latest_note = _format_latest_archive_note(retrieved["latest_ts_by_group"])
    context_block = _build_archive_context_block(retrieved["messages"])
    system_prompt = _build_system_prompt(scope_label, latest_note, retrieved["groups_searched"])

    user_prompt = (
        f"سؤال الطالب:\n{clean_q}\n\n"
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
                "temperature": 0.25,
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
        _save_turn(chat_id, clean_q, llm_answer, history_path=history_path)

    meta = {
        "scope": norm_scope,
        "groups_searched": retrieved["groups_searched"],
        "matched_count": retrieved["matched_count"],
        "latest_ts_by_group": retrieved["latest_ts_by_group"],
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
