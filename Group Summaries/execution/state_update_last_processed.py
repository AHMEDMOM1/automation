"""
execution/state_update_last_processed.py

Manages persistent state for the last-processed timestamp per group.
Uses atomic writes and thread locking to avoid corruption.
"""

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from config.settings import DIGEST_STATE_STORE

logger = logging.getLogger(__name__)
_lock = threading.Lock()


def _ensure_state_file() -> Path:
    """Ensure the state file and its parent directories exist."""
    path = Path(DIGEST_STATE_STORE)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    return path


def _load_state_unsafe() -> dict[str, Any]:
    """Read the state file without locking (internal use)."""
    path = _ensure_state_file()
    try:
        content = path.read_text(encoding="utf-8")
        return json.loads(content) if content.strip() else {}
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read state file, starting fresh: %s", exc)
        return {}


def _save_state_unsafe(state: dict[str, Any]) -> None:
    """Atomically write the state file without locking (internal use)."""
    path = _ensure_state_file()
    # Create temp file in the same directory to ensure os.replace works across partitions
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), suffix=".tmp", prefix="state_"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        # os.replace is atomic on both POSIX and Windows (Python 3.3+)
        os.replace(tmp_path, str(path))
    except Exception as exc:
        logger.error("Failed to save state file: %s", exc)
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


# ── Public API ────────────────────────────────────────────────────────


def get_last_processed(group_id: str) -> str | None:
    """
    Get the last-processed timestamp for a group.

    Returns
    -------
    str | None
        ISO-8601 timestamp, or None if the group hasn't been processed.
    """
    with _lock:
        state = _load_state_unsafe()
        return state.get(group_id, {}).get("last_processed")


def update_state(group_id: str, last_timestamp: str) -> None:
    """
    Update the last-processed timestamp for a group.

    Parameters
    ----------
    group_id : str
        WhatsApp group ID.
    last_timestamp : str
        ISO-8601 timestamp of the most recent processed message.
    """
    if not group_id:
        logger.error("Attempted to update state with empty group_id")
        return

    with _lock:
        state = _load_state_unsafe()
        
        # Merge with existing group data to avoid wiping other metadata
        group_data = state.get(group_id, {})
        group_data["last_processed"] = last_timestamp
        state[group_id] = group_data
        
        _save_state_unsafe(state)
        
    logger.info("State updated for group %s: %s", group_id, last_timestamp)
"
