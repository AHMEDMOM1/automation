"""
execution/chatbot.py — Interactive WhatsApp-to-Telegram Chatbot for Al-Furat University
"""

from __future__ import annotations

import json
import logging
import re
import time
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from config.settings import (
    FREELLMAPI_API_KEY,
    FREELLMAPI_BASE_URL,
    FREELLMAPI_MODEL,
)
from execution.user_prefs import get_user_prefs

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────
CHAT_HISTORY_STORE = Path(".tmp/chat_history.json")

# ── Model-chain helpers ────────────────────────────────────────────────────

FREELLMAPI_URL = f"{FREELLMAPI_BASE_URL}/chat/completions"
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}

def _resolve_model_chain(configured_model: str | None = None) -> list[str]:
    fallback = (
        "nemotron-3-ultra-550b",
        "qwen2.5-vl-72b",
        "mistral-small-3.2-24b",
        "free-router",
        "nemotron-3.5-super-vl",
        "kilo-auto",
        "llama-3.3-70b",
        "nemotron-3.5-lightning",
        "qwen3.6-27b",
        "qwen3.5-397b",
        "gpt-oss-120b",
        "auto",
    )
    primary = (configured_model or FREELLMAPI_MODEL or "auto").strip()
    chain: list[str] = []
    if primary and primary.lower() != "auto":
        chain.append(primary)
    for cand in fallback:
        if cand not in chain:
            chain.append(cand)
    return chain or ["auto"]

def _filter_cooled_models(chain: list[str]) -> list[str]:
    now = time.monotonic()
    for mid, until in list(_MODEL_COOLDOWN_UNTIL.items()):
        if until <= now:
            _MODEL_COOLDOWN_UNTIL.pop(mid, None)
    active = [m for m in chain if _MODEL_COOLDOWN_UNTIL.get(m, 0.0) <= now]
    return active if active else chain[:2]

def _record_model_cooldown(model: str, status_code: int) -> None:
    now = time.monotonic()
    if status_code == 429:
        _MODEL_COOLDOWN_UNTIL[model] = now + 300.0
    elif status_code in (502, 503, 504):
        _MODEL_COOLDOWN_UNTIL[model] = now + 60.0

# ── Normalisation ───────────────────────────────────────────────────

def _normalize_arabic(text: str) -> str:
    if not text: return ""
    text = re.sub(r"[أآإا]", "ا", text)
    text = text.replace("ى", "ا").replace("ي", "ي").replace("ـ", "")
    text = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    return text.strip().lower()

_SYNOMAP: dict[str, list[str]] = {
    "امتحان": ["exam", "test", "sınav"],
    "واجب": ["homework", "assignment", "ödev"],
    "حضور": ["attendance", "katılım"],
    "إلغاء": ["cancel", "iptal"],
    "تأجيل": ["postpone", "ertelendi"],
    "عطلة": ["holiday", "tatil"],
}

def _expand_synonyms(tokens: set[str]) -> set[str]:
    expanded = set(tokens)
    for tok in tokens:
        for k, vals in _SYNOMAP.items():
            if tok == k or tok in vals:
                expanded.add(k)
                expanded.update(vals)
    return expanded

def _tokenize_arabic(text: str) -> list[str]:
    if not text: return []
    text = re.sub(r"[أآإا]", "ا", text)
    tokens = re.findall(r"[\u0600-\u06FFa-zA-Z0-9]+", text)
    return [t.lower() for t in tokens]

# ── Retrieval ──────────────────────────────────────────────────────

def _read_messages_snapshot(data_dir: Path | None = None) -> list[dict[str, Any]]:
    from execution.whatsapp_neonize import _work_dir as _wd
    if not data_dir:
        data_dir = Path(__file__).resolve().parent.parent / ".tmp" / "wa_data"
    db_file = data_dir / "wa_messages.db"
    if not db_file.exists(): return []
    
    work_path = Path(_wd("persistent")) / "wa_messages_chat_temp.db"
    work_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(str(db_file), str(work_path))
        conn = sqlite3.connect(str(work_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT m.*, g.name as group_name FROM messages m LEFT JOIN groups g ON m.group_jid = g.jid ORDER BY ts_epoch DESC"
        ).fetchall()
        conn.close()
        if work_path.exists(): work_path.unlink()
        return [dict(r) for r in rows]
    except Exception as exc:
        logger.error("DB error: %s", exc)
        return []

def _score_message(msg: dict, query_tokens: set[str], now: float) -> float:
    text = msg.get("text", "")
    if not text: return 0.0
    msg_tokens = set(_tokenize_arabic(text))
    overlap = len(msg_tokens & query_tokens)
    if overlap == 0: return 0.0
    age_days = (now - msg.get("ts_epoch", 0)) / 86400.0
    recency = 1.0 / (1.0 + age_days * 0.1)
    return overlap + recency

# ── API ─────────────────────────────────────────────────────────────

def retrieve_relevant_messages(question: str, group_names: list[str] | None = None, max_messages: int = 25, data_dir: Path | None = None) -> dict:
    now = time.time()
    q_tokens = _expand_synonyms(set(_tokenize_arabic(_normalize_arabic(question))))
    all_msgs = _read_messages_snapshot(data_dir)
    
    filtered = all_msgs
    if group_names:
        filtered = [m for m in all_msgs if any(str(gn).lower() in str(m.get("group_name", "")).lower() for gn in group_names)]
    
    scored = []
    for m in filtered:
        s = _score_message(m, q_tokens, now)
        if s > 0: scored.append((s, m))
    
    scored.sort(key=lambda x: x[0], reverse=True)
    top = [x[1] for x in scored[:max_messages]]
    if not top: top = filtered[:max_messages]
    
    return {"messages": top}

def ask_chatbot(chat_id: str, question: str, scope: str = "selected", sync_first: bool = False, qr_callback: Any = None) -> dict:
    if sync_first:
        try:
            from execution.whatsapp_neonize import _run_sync_session
            _run_sync_session(mode="fetch", callback=qr_callback)
        except: pass
        
    prefs = get_user_prefs(chat_id)
    groups = prefs.get("selected_groups") if scope == "selected" else None
    retrieval = retrieve_relevant_messages(question, group_names=groups)
    msgs = retrieval["messages"]
    
    if not msgs:
        return {"answer": "\u200F⚠️ لا توجد رسائل في الأرشيف حالياً.", "citations": []}

    context_lines = []
    for i, m in enumerate(msgs[:15], 1):
        context_lines.append(f"MSG#{i} [{m.get('timestamp','')} @ {m.get('group_name','')}] {m.get('sender','')}: {m.get('text','')[:150]}")
    
    sys_prompt = "أنت مساعد يجيب من الرسائل المتاحة فقط بالعربية الفصحى. ابدأ كل سطر بـ \u200F."
    user_prompt = f"السؤال: {question}\n\nالرسائل:\n" + "\n".join(context_lines)
    
    chain = _filter_cooled_models(_resolve_model_chain())
    headers = {"Authorization": f"Bearer {FREELLMAPI_API_KEY}", "Content-Type": "application/json"}
    
    for model in chain:
        try:
            payload = {
                "model": model,
                "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
                "temperature": 0.1,
            }
            if "nemotron" in model.lower():
                payload.update({"reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}})
            
            with httpx.Client(timeout=60) as client:
                resp = client.post(FREELLMAPI_URL, headers=headers, json=payload)
            if resp.status_code == 200:
                ans = resp.json()["choices"][0]["message"]["content"]
                ans = re.sub(r"<think>.*?</think>", "", ans, flags=re.DOTALL)
                formatted = "\n".join("\u200F" + l.lstrip("\u200F") for l in ans.strip().split("\n") if l.strip())
                _save_question_history(chat_id, question)
                return {"answer": formatted, "citations": []}
            _record_model_cooldown(model, resp.status_code)
        except: continue

    fallback = f"\u200F💡 سؤالك: {question}\n\u200F📚 نتائج الأرشيف:\n"
    for m in msgs[:5]:
        fallback += f"\u200F• {m.get('group_name','')}: {m.get('text','')[:100]}\n"
    _save_question_history(chat_id, question)
    return {"answer": fallback, "citations": []}

def _load_history():
    if CHAT_HISTORY_STORE.exists():
        try: return json.loads(CHAT_HISTORY_STORE.read_text(encoding="utf-8"))
        except: return {}
    return {}

def _save_history(h):
    CHAT_HISTORY_STORE.parent.mkdir(parents=True, exist_ok=True)
    CHAT_HISTORY_STORE.write_text(json.dumps(h, ensure_ascii=False), encoding="utf-8")

def _save_question_history(cid, q):
    h = _load_history()
    h[str(cid)] = {"last_question": q}
    _save_history(h)

def get_last_question(cid):
    return _load_history().get(str(cid), {}).get("last_question")

def clear_chat_history(cid):
    h = _load_history()
    if str(cid) in h:
        del h[str(cid)]
        _save_history(h)
