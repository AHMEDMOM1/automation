"""
execution/whatsapp_neonize.py

Chrome-free WhatsApp backend powered by `neonize` (WhatsMeow Go core).
Connects directly to WhatsApp multi-device servers without a browser,
archives group messages and quoted replies in SQLite, and returns the exact
normalised schema expected by `orchestration/digest_pipeline.py`.
"""

import argparse
import io
import json
import logging
import mimetypes
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import segno

import config.settings as settings
from execution.whatsapp_errors import FetchError, SessionExpiredError, is_system_message

logger = logging.getLogger(__name__)

_NEONIZE_LOCK = threading.Lock()
_DB_WRITE_LOCK = threading.Lock()
_LAST_SYNC_STATE: dict[str, Any] = {}

_SESSION_DB_NAME = "wa_session.db"
_MESSAGES_DB_NAME = "wa_messages.db"
_WRAPPER_FIELDS = (
    "ephemeralMessage",
    "viewOnceMessage",
    "viewOnceMessageV2",
    "viewOnceMessageV2Extension",
    "documentWithCaptionMessage",
    "editedMessage",
    "groupStatusMessage",
    "groupStatusMessageV2",
    "associatedChildMessage",
)
_RICH_TEXT_ATTRS = (
    ("extendedTextMessage", "text"),
    ("imageMessage", "caption"),
    ("videoMessage", "caption"),
    ("documentMessage", "caption"),
)


# ── SQLite Helpers (SMB-safe on Azure Files /home) ───────────────────


def _persistent_dir(data_dir: Path | None = None) -> Path:
    return Path(data_dir) if data_dir is not None else Path(settings.WA_DATA_DIR)


def _work_dir(persistent: Path) -> Path:
    """Use local container SSD (/tmp) on Linux so SQLite WAL never runs on SMB."""
    if os.name == "nt":
        return persistent
    return Path(tempfile.gettempdir()) / "furat_wa_work"


def _init_archive_db(db_path: Path, fast_local: bool = False) -> sqlite3.Connection:
    """Open wa_messages.db cleanly; use fast WAL when working on local SSD."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    if fast_local:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
    else:
        conn.execute("PRAGMA journal_mode=DELETE;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS groups (
            jid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            group_jid TEXT NOT NULL,
            msg_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            sender_id TEXT NOT NULL,
            text TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            ts_epoch INTEGER NOT NULL,
            quoted_id TEXT,
            quoted_text TEXT,
            PRIMARY KEY (group_jid, msg_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_group_ts ON messages (group_jid, ts_epoch);"
    )
    conn.commit()
    return conn


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_name(f"{dst.name}.tmp")
    shutil.copy2(src, tmp_dst)
    os.replace(tmp_dst, dst)


def _checkpoint_sqlite(db_path: Path, switch_to_delete: bool = False) -> None:
    if not db_path.exists():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            if switch_to_delete:
                conn.execute("PRAGMA journal_mode=DELETE;")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("SQLite checkpoint skipped for %s: %s", db_path.name, exc)


def _set_sqlite_journal_mode(
    db_path: Path, mode: str, synchronous: str | None = None
) -> None:
    """Switch SQLite journal mode cleanly (used for fast local SSD WAL vs SMB DELETE)."""
    if not db_path.exists():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        try:
            conn.execute(f"PRAGMA journal_mode={mode};")
            if synchronous:
                conn.execute(f"PRAGMA synchronous={synchronous};")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("SQLite journal_mode=%s skipped for %s: %s", mode, db_path.name, exc)


def _prepare_work_dbs(persistent: Path, work: Path) -> tuple[Path, Path]:
    """Copy persistent SQLite files into the working directory before client start."""
    persistent.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    p_session = persistent / _SESSION_DB_NAME
    p_msgs = persistent / _MESSAGES_DB_NAME
    w_session = work / _SESSION_DB_NAME
    w_msgs = work / _MESSAGES_DB_NAME

    if work != persistent:
        for base in (_SESSION_DB_NAME, _MESSAGES_DB_NAME):
            for suffix in ("", "-wal", "-shm", "-journal"):
                stale = work / f"{base}{suffix}"
                if stale.exists():
                    stale.unlink()
        if p_session.exists():
            shutil.copy2(p_session, w_session)
            # Switch session DB to WAL on local container SSD so whatsmeow's
            # concurrent goroutines do not hit `database is locked` during sync.
            _set_sqlite_journal_mode(w_session, "WAL", synchronous="NORMAL")
        if p_msgs.exists():
            shutil.copy2(p_msgs, w_msgs)

    return w_session, w_msgs


def _persist_work_dbs(persistent: Path, work: Path, remove_session: bool = False) -> None:
    """Checkpoint WAL if present and atomically persist DBs back to WA_DATA_DIR."""
    p_session = persistent / _SESSION_DB_NAME
    p_msgs = persistent / _MESSAGES_DB_NAME
    w_session = work / _SESSION_DB_NAME
    w_msgs = work / _MESSAGES_DB_NAME

    if remove_session:
        for target in (w_session, p_session):
            for suffix in ("", "-wal", "-shm", "-journal"):
                path = target.with_name(f"{target.name}{suffix}")
                if path.exists():
                    path.unlink(missing_ok=True)
    elif work != persistent and w_session.exists():
        _checkpoint_sqlite(w_session, switch_to_delete=True)
        _atomic_copy(w_session, p_session)
        for suffix in ("-wal", "-shm"):
            sidecar = p_session.with_name(f"{p_session.name}{suffix}")
            if sidecar.exists():
                sidecar.unlink(missing_ok=True)

    if work != persistent and w_msgs.exists():
        _checkpoint_sqlite(w_msgs, switch_to_delete=True)
        _atomic_copy(w_msgs, p_msgs)
        for suffix in ("-wal", "-shm"):
            sidecar = p_msgs.with_name(f"{p_msgs.name}{suffix}")
            if sidecar.exists():
                sidecar.unlink(missing_ok=True)


# ── Protobuf & Formatting Helpers ────────────────────────────────────


def _has_field(obj: Any, field: str) -> bool:
    if obj is None:
        return False
    has_fn = getattr(obj, "HasField", None)
    if callable(has_fn):
        try:
            return bool(has_fn(field))
        except ValueError:
            return False
    return getattr(obj, field, None) is not None


def _unwrap_message(msg_proto: Any, depth: int = 0) -> Any:
    """Unwrap ephemeral / view-once / edited / group-status protobuf wrappers recursively."""
    if msg_proto is None or depth >= 4:
        return msg_proto
    for wrapper in _WRAPPER_FIELDS:
        if _has_field(msg_proto, wrapper):
            inner = getattr(getattr(msg_proto, wrapper), "message", None)
            if inner is not None:
                return _unwrap_message(inner, depth + 1)
    if _has_field(msg_proto, "protocolMessage"):
        proto_msg = getattr(msg_proto, "protocolMessage", None)
        if proto_msg is not None and _has_field(proto_msg, "editedMessage"):
            edited = getattr(proto_msg, "editedMessage", None)
            if edited is not None:
                return _unwrap_message(edited, depth + 1)
    return msg_proto


def _extract_text_and_quote(
    msg_proto: Any, depth: int = 0
) -> tuple[str, str, str]:
    """
    Extract (text, quoted_id, quoted_text) from a WhatsApp E2E Message protobuf
    or a compatible duck-typed object.
    """
    if msg_proto is None or depth > 3:
        return "", "", ""

    unwrapped = _unwrap_message(msg_proto)
    if unwrapped is None:
        return "", "", ""

    text = ""
    quoted_id = ""
    quoted_text = ""

    conv = getattr(unwrapped, "conversation", "")
    if isinstance(conv, str) and conv.strip():
        text = conv.strip()

    for container_attr, text_attr in _RICH_TEXT_ATTRS:
        if not _has_field(unwrapped, container_attr):
            continue
        sub = getattr(unwrapped, container_attr, None)
        if sub is None:
            continue
        # On real protobuf messages, inspect ListFields() to skip unset sub-messages
        list_fields = getattr(sub, "ListFields", None)
        if callable(list_fields) and not list_fields():
            continue
        candidate = getattr(sub, text_attr, "")
        if isinstance(candidate, str) and candidate.strip() and not text:
            text = candidate.strip()
        if container_attr == "documentMessage":
            doc_name = str(
                getattr(sub, "fileName", "") or getattr(sub, "title", "") or ""
            ).strip()
            if doc_name:
                if not text:
                    text = f"[ملف: {doc_name}]"
                elif doc_name.lower() not in text.lower():
                    text = f"{text} [ملف: {doc_name}]"

        ctx = getattr(sub, "contextInfo", None) if _has_field(sub, "contextInfo") else None
        if ctx is not None:
            q_id = str(getattr(ctx, "stanzaID", "") or "").strip()
            if q_id:
                quoted_id = q_id
            if _has_field(ctx, "quotedMessage") and depth < 2:
                q_msg = getattr(ctx, "quotedMessage", None)
                q_extracted, _, _ = _extract_text_and_quote(q_msg, depth + 1)
                if q_extracted:
                    quoted_text = q_extracted
        if text or quoted_id or quoted_text:
            break

    if not text:
        for poll_attr in ("pollCreationMessageV3", "pollCreationMessage"):
            if not _has_field(unwrapped, poll_attr):
                continue
            poll_sub = getattr(unwrapped, poll_attr, None)
            if poll_sub is None:
                continue
            list_fields = getattr(poll_sub, "ListFields", None)
            if callable(list_fields) and not list_fields():
                continue
            poll_name = str(getattr(poll_sub, "name", "") or "").strip()
            opts = [
                str(getattr(opt, "optionName", "") or "").strip()
                for opt in (getattr(poll_sub, "options", []) or [])
                if str(getattr(opt, "optionName", "") or "").strip()
            ][:6]
            if poll_name:
                text = (
                    f"[استطلاع: {poll_name} | {' / '.join(opts)}]"
                    if opts
                    else f"[استطلاع: {poll_name}]"
                )
                break

    if not text:
        fallback_text = getattr(unwrapped, "text", "")
        if isinstance(fallback_text, str) and fallback_text.strip():
            text = fallback_text.strip()

    return text, quoted_id, quoted_text


def _jid_to_str(jid: Any) -> str:
    if jid is None:
        return ""
    if isinstance(jid, str):
        return jid.strip()
    user = str(getattr(jid, "User", "") or "").strip()
    server = str(getattr(jid, "Server", "") or "").strip()
    if user and server:
        return f"{user}@{server}"
    return user


def _normalize_epoch(ts_raw: Any) -> int:
    try:
        ts = int(ts_raw or 0)
    except (TypeError, ValueError):
        return 0
    if ts > 1_000_000_000_000:
        ts //= 1000
    return max(0, ts)


def _epoch_to_iso(ts_epoch: int) -> str:
    if ts_epoch <= 0:
        return datetime.now(settings.LOCAL_TZ).isoformat()
    return datetime.fromtimestamp(ts_epoch, tz=settings.LOCAL_TZ).isoformat()


def _upsert_group(
    conn: sqlite3.Connection, jid: str, name: str, commit: bool = True
) -> None:
    if not jid or not jid.endswith("@g.us"):
        return
    clean_name = (name or "").strip()
    now_iso = datetime.now(settings.LOCAL_TZ).isoformat()
    with _DB_WRITE_LOCK:
        if clean_name:
            conn.execute(
                """
                INSERT INTO groups (jid, name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(jid) DO UPDATE SET
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                (jid, clean_name, now_iso),
            )
        else:
            conn.execute(
                """
                INSERT INTO groups (jid, name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(jid) DO NOTHING
                """,
                (jid, jid.split("@")[0], now_iso),
            )
        if commit:
            conn.commit()


def _upsert_message(
    conn: sqlite3.Connection,
    group_jid: str,
    msg_id: str,
    sender: str,
    sender_id: str,
    text: str,
    ts_epoch: int,
    quoted_id: str = "",
    quoted_text: str = "",
    commit: bool = True,
) -> None:
    body = text.strip()
    if not group_jid or not msg_id or not body or is_system_message(body):
        return
    if ts_epoch <= 0:
        ts_epoch = int(time.time())
    ts_iso = _epoch_to_iso(ts_epoch)
    clean_sender = (sender or sender_id.split("@")[0] or "Unknown").strip()
    with _DB_WRITE_LOCK:
        conn.execute(
            """
            INSERT INTO messages (
                group_jid, msg_id, sender, sender_id, text,
                timestamp, ts_epoch, quoted_id, quoted_text
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_jid, msg_id) DO UPDATE SET
                sender = COALESCE(NULLIF(excluded.sender, ''), messages.sender),
                text = excluded.text,
                quoted_id = COALESCE(NULLIF(excluded.quoted_id, ''), messages.quoted_id),
                quoted_text = COALESCE(NULLIF(excluded.quoted_text, ''), messages.quoted_text)
            """,
            (
                group_jid,
                msg_id,
                clean_sender,
                sender_id,
                body,
                ts_iso,
                ts_epoch,
                quoted_id,
                quoted_text,
            ),
        )
        if commit:
            conn.commit()


def _store_message_event(conn: sqlite3.Connection, ev: Any) -> int:
    """Persist a live `MessageEv` group message into wa_messages.db."""
    info = getattr(ev, "Info", None)
    src = getattr(info, "MessageSource", None)
    if not info or not src or not getattr(src, "IsGroup", False):
        return 0

    group_jid = _jid_to_str(getattr(src, "Chat", None))
    if not group_jid.endswith("@g.us"):
        return 0

    msg_proto = getattr(ev, "Message", None)
    text, quoted_id, quoted_text = _extract_text_and_quote(msg_proto)
    if not text or is_system_message(text):
        return 0

    sender_jid = _jid_to_str(getattr(src, "Sender", None))
    sender_user = sender_jid.split("@")[0] if sender_jid else ""
    sender = str(getattr(info, "Pushname", "") or "").strip() or sender_user or "Unknown"
    msg_id = str(getattr(info, "ID", "") or "").strip()
    if not msg_id:
        return 0
    ts_epoch = _normalize_epoch(getattr(info, "Timestamp", 0))

    _upsert_group(conn, group_jid, "", commit=False)
    _upsert_message(
        conn,
        group_jid=group_jid,
        msg_id=msg_id,
        sender=sender,
        sender_id=sender_user or sender_jid,
        text=text,
        ts_epoch=ts_epoch,
        quoted_id=quoted_id,
        quoted_text=quoted_text,
        commit=True,
    )
    return 1


def _store_history_sync(conn: sqlite3.Connection, hs_ev: Any) -> int:
    """Persist group conversations from a `HistorySyncEv` payload."""
    data = getattr(hs_ev, "Data", None)
    if data is None:
        return 0

    push_map: dict[str, str] = {}
    for p in getattr(data, "pushnames", []) or []:
        pid = str(getattr(p, "ID", "") or "").strip()
        pname = str(getattr(p, "pushname", "") or "").strip()
        if pid and pname:
            push_map[pid] = pname

    stored = 0
    touched_groups = False
    for conv in getattr(data, "conversations", []) or []:
        conv_jid = str(getattr(conv, "ID", "") or getattr(conv, "newJID", "") or "").strip()
        if not conv_jid.endswith("@g.us"):
            continue
        conv_name = str(getattr(conv, "name", "") or "").strip()
        _upsert_group(conn, conv_jid, conv_name, commit=False)
        touched_groups = True

        for item in getattr(conv, "messages", []) or []:
            wmi = getattr(item, "message", item)
            if wmi is None:
                continue
            key = getattr(wmi, "key", None)
            msg_id = str(getattr(key, "ID", "") or "").strip()
            msg_proto = getattr(wmi, "message", None)
            if not msg_id or msg_proto is None:
                continue

            text, quoted_id, quoted_text = _extract_text_and_quote(msg_proto)
            if not text or is_system_message(text):
                continue

            sender_jid = str(
                getattr(key, "participant", "")
                or getattr(wmi, "participant", "")
                or ""
            ).strip()
            sender_user = sender_jid.split("@")[0] if sender_jid else ""
            sender = (
                str(getattr(wmi, "pushName", "") or "").strip()
                or push_map.get(sender_jid, "")
                or push_map.get(sender_user, "")
                or sender_user
                or "Unknown"
            )
            ts_epoch = _normalize_epoch(getattr(wmi, "messageTimestamp", 0))
            _upsert_message(
                conn,
                group_jid=conv_jid,
                msg_id=msg_id,
                sender=sender,
                sender_id=sender_user or sender_jid,
                text=text,
                ts_epoch=ts_epoch,
                quoted_id=quoted_id,
                quoted_text=quoted_text,
                commit=False,
            )
            stored += 1

    if stored > 0 or touched_groups:
        with _DB_WRITE_LOCK:
            conn.commit()

    return stored


def _prune_old_messages(conn: sqlite3.Connection, retention_days: int) -> None:
    if retention_days <= 0:
        return
    cutoff = int((datetime.now(settings.LOCAL_TZ) - timedelta(days=retention_days)).timestamp())
    with _DB_WRITE_LOCK:
        conn.execute("DELETE FROM messages WHERE ts_epoch > 0 AND ts_epoch < ?", (cutoff,))
        conn.commit()


def _render_qr_png(qr_data: bytes | str) -> bytes:
    payload = qr_data.decode("utf-8", errors="ignore") if isinstance(qr_data, bytes) else str(qr_data)
    buf = io.BytesIO()
    segno.make_qr(payload).save(buf, kind="png", scale=8, border=4)
    return buf.getvalue()


# ── Group Name Matching & Querying ───────────────────────────────────


def _norm_match(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", text or "").casefold()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _tokenize(text: str) -> list[str]:
    norm = _norm_match(text)
    return [t for t in re.split(r"[\s\-_/().,:;]+", norm) if t]


def _match_group_jid(target_name: str, groups_by_jid: dict[str, str]) -> str | None:
    """Match configured WHATSAPP_GROUP_NAMES against synced WhatsApp group names."""
    target_norm = _norm_match(target_name)
    if not target_norm:
        return None

    # Tier 1: exact normalized match
    for jid, name in groups_by_jid.items():
        if _norm_match(name) == target_norm:
            return jid

    # Tier 2: substring containment
    for jid, name in groups_by_jid.items():
        g_norm = _norm_match(name)
        shorter = min(len(target_norm), len(g_norm))
        if shorter >= 3 and (target_norm in g_norm or g_norm in target_norm):
            return jid

    # Tier 3: token-set match (handles reordered words like "طلاب الفرات Yazılım")
    t_tokens = set(_tokenize(target_name))
    if not t_tokens:
        return None
    best_jid = None
    best_score = 0.0
    for jid, name in groups_by_jid.items():
        g_tokens = set(_tokenize(name))
        if not g_tokens:
            continue
        if t_tokens == g_tokens or t_tokens <= g_tokens or g_tokens <= t_tokens:
            return jid
        overlap = len(t_tokens & g_tokens) / max(len(t_tokens), len(g_tokens))
        if overlap >= 0.75 and overlap > best_score:
            best_score = overlap
            best_jid = jid
    return best_jid


def _resolve_groups(scope: str, group_list: list[str] | None) -> list[str]:
    if scope == "list" and group_list:
        return list(group_list)
    return list(settings.WHATSAPP_GROUP_NAMES)


def _iso_to_epoch(ts_str: str | None) -> int | None:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=settings.LOCAL_TZ)
    return int(dt.timestamp())


def _query_group_messages(
    conn: sqlite3.Connection,
    group_jid: str,
    limit: int,
    start_epoch: int | None = None,
    end_epoch: int | None = None,
) -> list[dict[str, Any]]:
    where_clauses = ["group_jid = ?"]
    params: list[Any] = [group_jid]
    if start_epoch is not None:
        where_clauses.append("ts_epoch >= ?")
        params.append(int(start_epoch))
    if end_epoch is not None:
        where_clauses.append("ts_epoch <= ?")
        params.append(int(end_epoch))
    params.append(int(limit))
    where_sql = " AND ".join(where_clauses)

    rows = conn.execute(
        f"""
        SELECT msg_id, timestamp, sender, text, quoted_id, quoted_text
        FROM (
            SELECT msg_id, timestamp, sender, text, quoted_id, quoted_text, ts_epoch
            FROM messages
            WHERE {where_sql}
            ORDER BY ts_epoch DESC, rowid DESC
            LIMIT ?
        )
        ORDER BY ts_epoch ASC
        """,
        params,
    ).fetchall()

    seen_ids: set[str] = set()
    seen_texts: list[tuple[str, str]] = []
    messages: list[dict[str, Any]] = []

    for msg_id, ts_iso, sender, text, quoted_id, quoted_text in rows:
        reply_to = None
        if quoted_id and quoted_id in seen_ids:
            reply_to = quoted_id
        elif quoted_text:
            q_norm = _norm_match(quoted_text)
            if len(q_norm) >= 3:
                for prev_norm, prev_id in reversed(seen_texts):
                    if q_norm == prev_norm or (
                        len(q_norm) >= 8
                        and (q_norm in prev_norm or prev_norm.startswith(q_norm[:40]))
                    ):
                        reply_to = prev_id
                        break

        seen_ids.add(msg_id)
        seen_texts.append((_norm_match(text), msg_id))
        messages.append({
            "msg_id": msg_id,
            "timestamp": ts_iso,
            "sender": sender,
            "text": text,
            "reply_to": reply_to,
            "quoted_text": str(quoted_text or "").strip(),
            "attachments": [],
        })

    return messages


# ── Neonize Session Runner ───────────────────────────────────────────


def _ensure_magic_module() -> None:
    """Install a lightweight `magic` shim if `libmagic` OS library is absent."""
    if "magic" in sys.modules:
        return
    try:
        import magic  # noqa: F401
        return
    except (ImportError, OSError):
        pass

    def _guess_bytes(buf: bytes | bytearray, mime: bool = False) -> str:
        head = bytes(buf[:16])
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png" if mime else "PNG image data"
        if head.startswith(b"\xff\xd8\xff"):
            return "image/jpeg" if mime else "JPEG image data"
        if head.startswith(b"%PDF"):
            return "application/pdf" if mime else "PDF document"
        return "application/octet-stream" if mime else "data"

    def _guess_file(path: str, mime: bool = False) -> str:
        guessed, _ = mimetypes.guess_type(str(path))
        if guessed:
            return guessed
        return "application/octet-stream" if mime else "data"

    shim = types.ModuleType("magic")
    shim.from_buffer = _guess_bytes  # type: ignore[attr-defined]
    shim.from_file = _guess_file  # type: ignore[attr-defined]
    shim.Magic = lambda mime=False, **_kw: types.SimpleNamespace(  # type: ignore[attr-defined]
        from_buffer=lambda buf: _guess_bytes(buf, mime=mime),
        from_file=lambda path: _guess_file(path, mime=mime),
    )
    sys.modules["magic"] = shim


def check_neonize_ready() -> tuple[bool, str]:
    """Verify that `neonize` imports cleanly in the current runtime."""
    try:
        _ensure_magic_module()
        from neonize import NewClient  # noqa: F401
        return True, "ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _refresh_groups(client: Any, conn: sqlite3.Connection) -> None:
    try:
        groups = client.get_joined_groups()
        updated = False
        for g in groups or []:
            jid = _jid_to_str(getattr(g, "JID", None))
            gname_obj = getattr(g, "GroupName", None)
            gname = str(getattr(gname_obj, "Name", "") or "").strip()
            if jid:
                _upsert_group(conn, jid, gname, commit=False)
                updated = True
        if updated:
            with _DB_WRITE_LOCK:
                conn.commit()
    except Exception as exc:
        logger.warning("Could not refresh joined WhatsApp groups: %s", exc)


def _should_stop_sync_loop(
    *,
    offline_sync_done: bool,
    offline_preview_total: int,
    total_elapsed: float,
    idle_elapsed: float,
    min_wait: float,
    base_max_wait: float,
    backlog_max_wait: float,
    logged_out: bool = False,
) -> bool:
    """Decide whether the Neonize sync watchdog should finish draining messages."""
    if logged_out:
        return True
    if offline_sync_done and idle_elapsed >= 3.5:
        return True
    if (
        not offline_sync_done
        and offline_preview_total == 0
        and total_elapsed >= min_wait
        and idle_elapsed >= 5.0
    ):
        return True
    if not offline_sync_done and offline_preview_total > 0:
        if idle_elapsed >= 15.0:
            return True
        if total_elapsed >= backlog_max_wait:
            return True
        return False
    return total_elapsed >= base_max_wait


def _sync_session(
    mode: str,
    qr_callback: Callable[[bytes], None] | None = None,
    login_timeout: int = 90,
    sync_wait: int | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Connect to WhatsApp via Neonize, collect offline/history messages and groups,
    persist SQLite state back to WA_DATA_DIR, and disconnect cleanly.
    """
    # Ensure `import magic` inside neonize works even without system libmagic
    _ensure_magic_module()
    # Lazy import so module import works on Windows even if Go DLL is blocked by policy
    from neonize import NewClient
    from neonize.events import (
        ClientOutdatedEv,
        ConnectedEv,
        ConnectFailureEv,
        DisconnectedEv,
        HistorySyncEv,
        LoggedOutEv,
        MessageEv,
        OfflineSyncCompletedEv,
        OfflineSyncPreviewEv,
        PairStatusEv,
        StreamErrorEv,
        UndecryptableMessageEv,
        event as neonize_stop_event,
    )

    persistent = _persistent_dir(data_dir)
    work = _work_dir(persistent)
    sync_seconds = sync_wait if sync_wait is not None else settings.NEONIZE_SYNC_WAIT

    with _NEONIZE_LOCK:
        w_session, w_msgs = _prepare_work_dbs(persistent, work)
        conn = _init_archive_db(w_msgs, fast_local=(work != persistent))

        connected = threading.Event()
        offline_sync_done = threading.Event()
        state: dict[str, Any] = {
            "saw_qr_login": False,
            "paired": False,
            "logged_out": False,
            "qr_required": False,
            "last_activity": time.monotonic(),
            "last_qr_sent": 0.0,
            "connect_time": 0.0,
            "live_msgs_stored": 0,
            "history_msgs_stored": 0,
            "offline_preview_total": 0,
            "offline_sync_done": False,
            "undecryptable_count": 0,
            "stream_error": "",
        }

        neonize_stop_event.clear()
        client = NewClient(name=str(w_session))

        @client.event.qr
        def on_qr(c: Any, data_qr: bytes) -> None:
            if mode == "fetch" and qr_callback is None:
                state["qr_required"] = True
                c.stop()
                return
            now = time.monotonic()
            if qr_callback and (now - state["last_qr_sent"]) >= 20.0:
                try:
                    png_bytes = _render_qr_png(data_qr)
                    qr_callback(png_bytes)
                    state["last_qr_sent"] = now
                    state["saw_qr_login"] = True
                except Exception as exc:
                    logger.error("Failed delivering Neonize QR callback: %s", exc)

        @client.event(PairStatusEv)
        def on_pair(c: Any, _ev: Any) -> None:
            state["paired"] = True
            state["saw_qr_login"] = True
            state["last_activity"] = time.monotonic()

        @client.event(ConnectedEv)
        def on_connected(c: Any, _ev: Any) -> None:
            # Never perform slow DB/group calls inside CGO Connected callback so
            # WhatsApp offline events dispatch immediately without blocking.
            now = time.monotonic()
            state["connect_time"] = now
            state["last_activity"] = now
            connected.set()

        @client.event(MessageEv)
        def on_message(_c: Any, ev: Any) -> None:
            try:
                stored = _store_message_event(conn, ev)
                if stored:
                    state["live_msgs_stored"] += stored
                    state["last_activity"] = time.monotonic()
            except Exception as exc:
                logger.warning("Failed storing Neonize live message: %s", exc)

        @client.event(HistorySyncEv)
        def on_history(_c: Any, ev: Any) -> None:
            try:
                count = _store_history_sync(conn, ev)
                if count > 0:
                    state["history_msgs_stored"] += count
                    state["last_activity"] = time.monotonic()
                    logger.info("📥 Neonize HistorySync stored %d group messages", count)
            except Exception as exc:
                logger.warning("Failed storing Neonize HistorySync: %s", exc)

        @client.event(OfflineSyncPreviewEv)
        def on_offline_preview(_c: Any, ev: Any) -> None:
            total = int(getattr(ev, "Total", 0) or getattr(ev, "Message", 0) or 0)
            if total > state["offline_preview_total"]:
                state["offline_preview_total"] = total
            state["last_activity"] = time.monotonic()

        @client.event(OfflineSyncCompletedEv)
        def on_offline_done(_c: Any, _ev: Any) -> None:
            state["offline_sync_done"] = True
            state["last_activity"] = time.monotonic()
            offline_sync_done.set()

        @client.event(UndecryptableMessageEv)
        def on_undecryptable(_c: Any, _ev: Any) -> None:
            state["undecryptable_count"] += 1
            state["last_activity"] = time.monotonic()

        @client.event(StreamErrorEv)
        def on_stream_error(_c: Any, ev: Any) -> None:
            code = str(getattr(ev, "Code", "") or "").strip()
            if code:
                state["stream_error"] = f"StreamError:{code}"
                logger.warning("Neonize StreamError: %s", code)

        @client.event(ConnectFailureEv)
        def on_connect_failure(_c: Any, ev: Any) -> None:
            reason = str(getattr(ev, "Message", "") or getattr(ev, "Reason", "") or "").strip()
            if reason:
                state["stream_error"] = f"ConnectFailure:{reason}"
                logger.warning("Neonize ConnectFailure: %s", reason)

        @client.event(ClientOutdatedEv)
        def on_client_outdated(_c: Any, _ev: Any) -> None:
            state["stream_error"] = "ClientOutdated"
            logger.warning("Neonize reported ClientOutdated")

        @client.event(DisconnectedEv)
        def on_disconnected(_c: Any, _ev: Any) -> None:
            logger.debug("Neonize disconnected event observed")

        @client.event(LoggedOutEv)
        def on_logged_out(c: Any, _ev: Any) -> None:
            state["logged_out"] = True
            c.stop()

        watchdog_stop = threading.Event()

        def _watchdog() -> None:
            effective_login_wait = (
                login_timeout
                if qr_callback is not None
                else min(max(login_timeout, 35), 45)
            )
            deadline_login = time.monotonic() + effective_login_wait
            while not connected.is_set() and not watchdog_stop.is_set():
                if (
                    state["qr_required"]
                    or state["logged_out"]
                    or time.monotonic() >= deadline_login
                ):
                    try:
                        client.stop()
                    except Exception:
                        pass
                    return
                watchdog_stop.wait(0.3)

            if watchdog_stop.is_set() or not connected.is_set():
                return

            min_wait = max(sync_seconds, 18) if state["saw_qr_login"] else max(sync_seconds, 10)
            base_max_wait = max(sync_seconds * 4, 60) if state["saw_qr_login"] else max(sync_seconds * 4, 48)
            backlog_max_wait = max(base_max_wait, int(settings.NEONIZE_BACKLOG_MAX_WAIT))
            conn_start = state["connect_time"] or time.monotonic()
            while not watchdog_stop.is_set():
                now = time.monotonic()
                idle_elapsed = now - state["last_activity"]
                total_elapsed = now - conn_start
                if _should_stop_sync_loop(
                    offline_sync_done=offline_sync_done.is_set(),
                    offline_preview_total=int(state["offline_preview_total"]),
                    total_elapsed=total_elapsed,
                    idle_elapsed=idle_elapsed,
                    min_wait=min_wait,
                    base_max_wait=base_max_wait,
                    backlog_max_wait=backlog_max_wait,
                    logged_out=bool(state["logged_out"]),
                ):
                    break
                watchdog_stop.wait(0.4)

            _refresh_groups(client, conn)
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.stop()
            except Exception:
                pass

        watcher = threading.Thread(target=_watchdog, daemon=True)
        watcher.start()
        try:
            client.connect()
        except Exception as exc:
            if not state["qr_required"]:
                raise FetchError(f"Neonize connection error: {exc}") from exc
        finally:
            watchdog_stop.set()
            watcher.join(timeout=3)
            try:
                _prune_old_messages(conn, settings.RETENTION_DAYS)
            except Exception as exc:
                logger.warning("Archive pruning failed: %s", exc)
            conn.close()
            _persist_work_dbs(persistent, work, remove_session=bool(state["logged_out"]))

        logger.info(
            "📡 Neonize sync summary: connected=%s offline_done=%s preview=%d "
            "live_msgs=%d history_msgs=%d undecryptable=%d",
            connected.is_set(),
            state["offline_sync_done"],
            state["offline_preview_total"],
            state["live_msgs_stored"],
            state["history_msgs_stored"],
            state["undecryptable_count"],
        )

        if state["qr_required"]:
            raise SessionExpiredError("WhatsApp session requires QR re-authentication.")
        if state["logged_out"]:
            raise SessionExpiredError("WhatsApp session was logged out.")
        if not connected.is_set():
            if state["saw_qr_login"] or mode == "login":
                raise SessionExpiredError("Timed out waiting for QR code scan.")
            detail = f" ({state['stream_error']})" if state["stream_error"] else ""
            raise FetchError(f"Could not connect to WhatsApp servers within timeout{detail}.")

        return state


# ── Public API ────────────────────────────────────────────────────────


def is_neonize_logged_in(data_dir: Path | None = None) -> bool:
    """Return True if persistent wa_session.db contains a paired WhatsApp device."""
    session_db = _persistent_dir(data_dir) / _SESSION_DB_NAME
    if not session_db.exists():
        return False
    work = _work_dir(session_db.parent)
    check_path = session_db
    if work != session_db.parent:
        work.mkdir(parents=True, exist_ok=True)
        check_path = work / "check_session.db"
        shutil.copy2(session_db, check_path)
    try:
        conn = sqlite3.connect(f"file:{check_path}?mode=ro", uri=True, timeout=3)
        try:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='whatsmeow_device'"
            ).fetchone()
            if not tbl:
                return False
            row = conn.execute("SELECT COUNT(*) FROM whatsmeow_device").fetchone()
            return bool(row and row[0] > 0)
        finally:
            conn.close()
    except Exception:
        return False
    finally:
        if work != session_db.parent and check_path.exists():
            check_path.unlink(missing_ok=True)


def get_synced_groups_count(data_dir: Path | None = None) -> int:
    """Return the count of WhatsApp groups archived in wa_messages.db."""
    msgs_db = _persistent_dir(data_dir) / _MESSAGES_DB_NAME
    if not msgs_db.exists():
        return 0
    work = _work_dir(msgs_db.parent)
    check_path = msgs_db
    if work != msgs_db.parent:
        work.mkdir(parents=True, exist_ok=True)
        check_path = work / "check_msgs.db"
        shutil.copy2(msgs_db, check_path)
    try:
        conn = sqlite3.connect(f"file:{check_path}?mode=ro", uri=True, timeout=3)
        try:
            row = conn.execute("SELECT COUNT(*) FROM groups").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0
    finally:
        if work != msgs_db.parent and check_path.exists():
            check_path.unlink(missing_ok=True)


def get_latest_archived_timestamp(data_dir: Path | None = None) -> str:
    """Return the newest ISO timestamp stored in wa_messages.db (or empty string)."""
    msgs_db = _persistent_dir(data_dir) / _MESSAGES_DB_NAME
    if not msgs_db.exists():
        return ""
    work = _work_dir(msgs_db.parent)
    check_path = msgs_db
    if work != msgs_db.parent:
        work.mkdir(parents=True, exist_ok=True)
        check_path = work / "check_latest_msgs.db"
        shutil.copy2(msgs_db, check_path)
    try:
        conn = sqlite3.connect(f"file:{check_path}?mode=ro", uri=True, timeout=3)
        try:
            row = conn.execute("SELECT MAX(timestamp) FROM messages").fetchone()
            return str(row[0] or "") if row else ""
        finally:
            conn.close()
    except Exception:
        return ""
    finally:
        if work != msgs_db.parent and check_path.exists():
            check_path.unlink(missing_ok=True)


def get_latest_archived_timestamps_by_group(
    group_names: list[str] | None = None,
    data_dir: Path | None = None,
) -> dict[str, str]:
    """Return {group_name: latest_iso_timestamp} scoped strictly to requested groups."""
    targets = list(group_names) if group_names is not None else list(settings.WHATSAPP_GROUP_NAMES)
    if not targets:
        return {}
    msgs_db = _persistent_dir(data_dir) / _MESSAGES_DB_NAME
    if not msgs_db.exists():
        return {}
    work = _work_dir(msgs_db.parent)
    check_path = msgs_db
    if work != msgs_db.parent:
        work.mkdir(parents=True, exist_ok=True)
        check_path = work / "check_latest_by_group.db"
        shutil.copy2(msgs_db, check_path)
    try:
        conn = sqlite3.connect(f"file:{check_path}?mode=ro", uri=True, timeout=3)
        try:
            groups_by_jid = {
                str(jid): str(name)
                for jid, name in conn.execute("SELECT jid, name FROM groups").fetchall()
            }
            latest_by_jid: dict[str, str] = {}
            for gid, ts in conn.execute(
                "SELECT group_jid, timestamp FROM messages ORDER BY ts_epoch DESC, rowid DESC"
            ).fetchall():
                sgid = str(gid)
                if sgid not in latest_by_jid and ts:
                    latest_by_jid[sgid] = str(ts)

            out: dict[str, str] = {}
            for name in targets:
                jid = _match_group_jid(name, groups_by_jid)
                if jid and latest_by_jid.get(jid):
                    out[name] = latest_by_jid[jid]
            return out
        finally:
            conn.close()
    except Exception:
        return {}
    finally:
        if work != msgs_db.parent and check_path.exists():
            check_path.unlink(missing_ok=True)


def get_last_sync_state() -> dict[str, Any]:
    """Return telemetry from the most recent Neonize sync attempt."""
    return dict(_LAST_SYNC_STATE)


def _sync_session_isolated(
    mode: str,
    qr_callback: Callable[[bytes], None] | None = None,
    login_timeout: int = 90,
    sync_wait: int | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Run `_sync_session` in a child process so Go runtime exits never crash the bot."""
    cmd = [
        sys.executable,
        "-m",
        "execution.whatsapp_neonize",
        "--mode",
        mode,
        "--login-timeout",
        str(int(login_timeout)),
    ]
    if sync_wait is not None:
        cmd.extend(["--sync-wait", str(int(sync_wait))])
    if data_dir is not None:
        cmd.extend(["--data-dir", str(data_dir)])
    if qr_callback is not None:
        cmd.append("--has-qr-callback")

    project_root = Path(__file__).resolve().parent.parent
    sync_base = int(sync_wait if sync_wait is not None else settings.NEONIZE_SYNC_WAIT)
    backlog_cap = max(sync_base * 4, 60, int(settings.NEONIZE_BACKLOG_MAX_WAIT))
    timeout_sec = int(login_timeout) + backlog_cap + 45

    proc = subprocess.Popen(
        cmd,
        cwd=str(project_root),
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    line_queue: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line_queue.put(raw_line)
        finally:
            line_queue.put(None)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    parsed_result: dict[str, Any] | None = None
    parsed_error: dict[str, Any] | None = None
    deadline = time.monotonic() + timeout_sec
    eof = False

    try:
        while not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FetchError("Timed out syncing WhatsApp messages in isolated worker.")
            try:
                line = line_queue.get(timeout=min(1.0, remaining))
            except queue.Empty:
                if proc.poll() is not None and not reader_thread.is_alive():
                    break
                continue
            if line is None:
                eof = True
                break
            stripped = line.strip()
            if stripped.startswith("@@QR_FILE@@:"):
                qr_path = Path(stripped.split(":", 1)[1].strip())
                try:
                    if qr_path.exists():
                        png_bytes = qr_path.read_bytes()
                        if qr_callback is not None:
                            qr_callback(png_bytes)
                finally:
                    qr_path.unlink(missing_ok=True)
            elif stripped.startswith("@@RESULT@@:"):
                parsed_result = json.loads(stripped.split(":", 1)[1])
            elif stripped.startswith("@@ERROR@@:"):
                parsed_error = json.loads(stripped.split(":", 1)[1])
    except FetchError:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
        raise
    finally:
        reader_thread.join(timeout=2)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass

    rem_wait = max(2.0, deadline - time.monotonic())
    try:
        proc.wait(timeout=rem_wait)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)
        raise FetchError("Timed out waiting for WhatsApp sync worker to exit.")

    if parsed_error is not None:
        err_type = parsed_error.get("type", "")
        err_msg = parsed_error.get("message", "Unknown WhatsApp sync error")
        if err_type == "SessionExpiredError":
            raise SessionExpiredError(err_msg)
        raise FetchError(err_msg)

    if parsed_result is not None and parsed_result.get("ok"):
        return dict(parsed_result.get("state") or {})

    raise FetchError(f"WhatsApp sync worker exited unexpectedly (code={proc.returncode}).")


def _run_sync_session(
    mode: str,
    qr_callback: Callable[[bytes], None] | None = None,
    login_timeout: int = 90,
    sync_wait: int | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    use_isolated = (
        os.name != "nt"
        and os.getenv("NEONIZE_ISOLATED_SUBPROCESS", "true").lower() == "true"
    )
    if use_isolated:
        return _sync_session_isolated(
            mode=mode,
            qr_callback=qr_callback,
            login_timeout=login_timeout,
            sync_wait=sync_wait,
            data_dir=data_dir,
        )
    return _sync_session(
        mode=mode,
        qr_callback=qr_callback,
        login_timeout=login_timeout,
        sync_wait=sync_wait,
        data_dir=data_dir,
    )


def login_whatsapp_neonize(
    qr_callback: Callable[[bytes], None] | None = None,
    timeout: int = 90,
    data_dir: Path | None = None,
) -> str:
    """Ensure WhatsApp session is logged in via Neonize, sending QR PNG if needed."""
    already = is_neonize_logged_in(data_dir=data_dir)
    state = _run_sync_session(
        mode="login",
        qr_callback=qr_callback,
        login_timeout=timeout,
        data_dir=data_dir,
    )
    if state["saw_qr_login"]:
        return "logged_in"
    return "already_logged_in" if already else "logged_in"


def fetch_messages_neonize(
    time_window: dict[str, Any],
    group_scope: str = "all",
    group_list: list[str] | None = None,
    qr_callback: Callable[[bytes], None] | None = None,
    data_dir: Path | None = None,
    message_limit: int | None = None,
) -> list[dict[str, Any]]:
    """Sync recent WhatsApp messages via Neonize and return normalised per-group dicts."""
    target_groups = _resolve_groups(group_scope, group_list)
    if not target_groups:
        logger.warning("No target groups configured. Check WHATSAPP_GROUP_NAMES.")
        return []

    sync_state = _run_sync_session(
        mode="fetch",
        qr_callback=qr_callback,
        login_timeout=90 if qr_callback is not None else 35,
        data_dir=data_dir,
    )
    _LAST_SYNC_STATE.clear()
    _LAST_SYNC_STATE.update(sync_state or {})

    persistent = _persistent_dir(data_dir)
    work = _work_dir(persistent)
    _, w_msgs = _prepare_work_dbs(persistent, work)
    conn = _init_archive_db(w_msgs)
    try:
        groups_by_jid = {
            jid: name for jid, name in conn.execute("SELECT jid, name FROM groups").fetchall()
        }
        mode = str((time_window or {}).get("mode", "")).strip().lower()
        default_start_epoch = None if mode == "all" else _iso_to_epoch((time_window or {}).get("start"))
        end_epoch = None if mode == "all" else _iso_to_epoch((time_window or {}).get("end"))
        per_group_start = (time_window or {}).get("per_group_start") or {}

        # Fetch the entire time window (up to safety ceiling) so downstream importance
        # scoring selects the top N messages from across the full period.
        window_fetch_limit = max(settings.MAX_MESSAGES_PER_GROUP, int(message_limit or 0), 500)

        results: list[dict[str, Any]] = []
        missing_groups: list[str] = []

        for target_name in target_groups:
            matched_jid = _match_group_jid(target_name, groups_by_jid)
            if not matched_jid:
                logger.warning("⚠️ Skipping group '%s': not found in synced WhatsApp groups", target_name)
                missing_groups.append(target_name)
                continue

            g_start_epoch = (
                None
                if mode == "all"
                else (_iso_to_epoch(per_group_start.get(target_name)) or default_start_epoch)
            )
            normalised = _query_group_messages(
                conn,
                matched_jid,
                window_fetch_limit,
                start_epoch=g_start_epoch,
                end_epoch=end_epoch,
            )
            logger.info(
                "📋 Group '%s' (%s): %d archived messages loaded",
                target_name,
                groups_by_jid.get(matched_jid, matched_jid),
                len(normalised),
            )
            try:
                from execution.message_store import save_group_messages

                save_group_messages(target_name, groups_by_jid.get(matched_jid, target_name), normalised)
            except Exception as store_exc:
                logger.warning("Could not persist JSON snapshot: %s", store_exc)

            results.append({
                "group_id": target_name,
                "group_name": target_name,
                "messages": normalised,
            })

        if not results and missing_groups:
            raise FetchError(
                f"None of the target groups were found in WhatsApp: {', '.join(missing_groups)}"
            )

        return results
    finally:
        conn.close()


def _cli_main() -> None:
    """Isolated worker entry point so Neonize Go finalizers cannot kill the bot."""
    parser = argparse.ArgumentParser(description="Isolated Neonize WhatsApp sync worker")
    parser.add_argument("--mode", choices=("fetch", "login"), required=True)
    parser.add_argument("--login-timeout", type=int, default=90)
    parser.add_argument("--sync-wait", type=int, default=None)
    parser.add_argument("--data-dir", type=str, default=None)
    parser.add_argument("--has-qr-callback", action="store_true")
    args = parser.parse_args()

    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            stream=sys.stderr,
            format="%(asctime)s │ %(name)s │ %(levelname)s │ %(message)s",
        )

    def _emit_qr(png_bytes: bytes) -> None:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_path = tf.name
        print(f"@@QR_FILE@@:{tmp_path}", flush=True)

    qr_cb = _emit_qr if args.has_qr_callback else None
    data_dir = Path(args.data_dir) if args.data_dir else None

    try:
        state = _sync_session(
            mode=args.mode,
            qr_callback=qr_cb,
            login_timeout=args.login_timeout,
            sync_wait=args.sync_wait,
            data_dir=data_dir,
        )
        print(
            f"@@RESULT@@:{json.dumps({'ok': True, 'state': state}, default=str)}",
            flush=True,
        )
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    except (SessionExpiredError, FetchError) as exc:
        print(
            f"@@ERROR@@:{json.dumps({'type': type(exc).__name__, 'message': str(exc)})}",
            flush=True,
        )
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
    except Exception as exc:
        logger.exception("Unhandled Neonize worker error")
        print(
            f"@@ERROR@@:{json.dumps({'type': type(exc).__name__, 'message': str(exc)})}",
            flush=True,
        )
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)


if __name__ == "__main__":
    _cli_main()
