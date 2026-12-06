"""
execution/user_prefs.py

Thread-safe, persistent per-chat user preferences store (JSON) for
selected WhatsApp groups, default time window, message limit, max summary
tasks/bullets, and pending interactive input state.
"""

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

import config.settings as settings

logger = logging.getLogger(__name__)

MIN_MESSAGE_LIMIT = 5
MAX_MESSAGE_LIMIT = 500
MIN_MAX_TASKS = 0
MAX_MAX_TASKS = 30

_PREFS_LOCK = threading.Lock()
_DIGIT_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def parse_arabic_int(raw: str) -> int | None:
    """Parse ASCII or Arabic/Persian digits into an integer, or return None."""
    if not isinstance(raw, str):
        return None
    normalized = raw.translate(_DIGIT_MAP).strip()
    if not normalized or not normalized.isdigit():
        return None
    return int(normalized)


def clamp_message_limit(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = settings.LAST_N_MESSAGES
    return max(MIN_MESSAGE_LIMIT, min(num, MAX_MESSAGE_LIMIT))


def clamp_max_tasks(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = 0
    return max(MIN_MAX_TASKS, min(num, MAX_MAX_TASKS))


def default_prefs(available_groups: list[str] | None = None) -> dict[str, Any]:
    """Return a clean default preferences dictionary for a chat."""
    groups = (
        list(available_groups)
        if available_groups is not None
        else list(settings.WHATSAPP_GROUP_NAMES)
    )
    return {
        "selected_groups": groups,
        "time_window": settings.DEFAULT_TIME_WINDOW,
        "message_limit": clamp_message_limit(settings.LAST_N_MESSAGES),
        "max_tasks": 0,
        "message_types": list(settings.DEFAULT_MESSAGE_TYPES),
        "awaiting_input": "",
    }


def _resolve_store(store_path: Path | None) -> Path:
    return Path(store_path) if store_path is not None else Path(settings.USER_PREFS_STORE)


def _read_all_unlocked(path: Path) -> dict[str, Any]:
    """Reads the entire store. Raises OSError or JSONDecodeError if file exists but is invalid."""
    if not path.exists():
        return {}
    content = path.read_text(encoding="utf-8").strip()
    if not content:
        return {}
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError(f"Malformed prefs file at {path}: expected dict")
    return data


def _write_all_unlocked(path: Path, data: dict[str, Any]) -> None:
    """Writes data to a temporary file, syncs to disk, and replaces the target file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception as exc:
        logger.error("Failed to write user prefs to %s: %s", path, exc)
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _normalize_prefs(raw: dict[str, Any] | None) -> dict[str, Any]:
    defaults = default_prefs()
    if not isinstance(raw, dict):
        return defaults

    available = list(settings.WHATSAPP_GROUP_NAMES)
    if "selected_groups" in raw and isinstance(raw["selected_groups"], list):
        wanted = set(raw["selected_groups"])
        selected = [g for g in available if g in wanted]
    else:
        selected = defaults["selected_groups"]

    tw = str(raw.get("time_window") or defaults["time_window"]).strip() or defaults["time_window"]
    awaiting = str(raw.get("awaiting_input") or "").strip()

    return {
        "selected_groups": selected,
        "time_window": tw,
        "message_limit": clamp_message_limit(raw.get("message_limit", defaults["message_limit"])),
        "max_tasks": clamp_max_tasks(raw.get("max_tasks", defaults["max_tasks"])),
        "message_types": settings.normalize_message_types(raw.get("message_types")),
        "awaiting_input": awaiting,
    }


def get_user_prefs(chat_id: str, store_path: Path | None = None) -> dict[str, Any]:
    """Load and normalize preferences for `chat_id`."""
    path = _resolve_store(store_path)
    with _PREFS_LOCK:
        try:
            all_prefs = _read_all_unlocked(path)
            return _normalize_prefs(all_prefs.get(str(chat_id)))
        except Exception as exc:
            logger.error("Could not read user prefs for %s: %s", chat_id, exc)
            return default_prefs()


def update_user_prefs(
    chat_id: str, updates: dict[str, Any], store_path: Path | None = None
) -> dict[str, Any]:
    """Merge `updates` into `chat_id` preferences, save atomically, and return result."""
    path = _resolve_store(store_path)
    cid = str(chat_id)
    with _PREFS_LOCK:
        try:
            all_prefs = _read_all_unlocked(path)
            current = _normalize_prefs(all_prefs.get(cid))
            merged = {**current, **updates}
            normalized = _normalize_prefs(merged)
            all_prefs[cid] = normalized
            _write_all_unlocked(path, all_prefs)
            return normalized
        except Exception as exc:
            logger.error("Failed to update user prefs for %s: %s", chat_id, exc)
            # Return a safe normalized version of updates merged with defaults
            return _normalize_prefs(updates)


def reset_user_prefs(chat_id: str, store_path: Path | None = None) -> dict[str, Any]:
    """Reset `chat_id` preferences back to defaults and persist."""
    path = _resolve_store(store_path)
    cid = str(chat_id)
    with _PREFS_LOCK:
        try:
            all_prefs = _read_all_unlocked(path)
            fresh = default_prefs()
            all_prefs[cid] = fresh
            _write_all_unlocked(path, all_prefs)
            return fresh
        except Exception as exc:
            logger.error("Failed to reset user prefs for %s: %s", chat_id, exc)
            return default_prefs()
"
