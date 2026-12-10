execution/message_store.py

JSON-file backed message persistence layer.
Saves fetched messages to .tmp/messages/ after each successful group scrape.
Provides deduplication by content hash and retrieval by group + date range.
"""

import hashlib
import json
import logging
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_MESSAGES_DIR = _PROJECT_ROOT / ".tmp" / "messages"
_DIGESTS_DIR = _PROJECT_ROOT / ".tmp" / "digests"


def _slugify(name: str) -> str:
    """Convert a group name to a safe filename slug supporting Arabic."""
    name = unicodedata.normalize("NFKC", name)
    # Keep alphanumeric, spaces, and underscores (Unicode aware)
    name = re.sub(r"[^\w\s-]", "", name, flags=re.UNICODE)
    name = re.sub(r"[\s]+", "_", name.strip())
    return name[:50] or "group"


def _message_hash(msg: dict[str, Any]) -> str:
    """
    SHA-256 hash of message unique attributes for dedup.
    Includes sender and timestamp to ensure identical text from different users isn't lost.
    """
    text = str(msg.get("text", "")).strip()
    sender = str(msg.get("sender", ""))
    ts = str(msg.get("timestamp", ""))
    
    cleaned_text = unicodedata.normalize("NFKC", text)
    combined = f"{sender}|{ts}|{cleaned_text}"
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()[:16]


def save_group_messages(
    group_id: str,
    group_name: str,
    messages: list[dict[str, Any]],
) -> Path:
    """
    Persist messages for a group to a JSON file.

    File: .tmp/messages/{slug}_{safe_id}_{YYYY-MM-DD}.json
    """
    _MESSAGES_DIR.mkdir(parents=True, exist_ok=True)

    slug = _slugify(group_name)
    # Extract numeric part of JID to ensure uniqueness even if slugs collide
    safe_id = re.sub(r"\W+", "", group_id.split("@")[0])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filepath = _MESSAGES_DIR / f"{slug}_{safe_id}_{today}.json"

    existing: list[dict[str, Any]] = []
    if filepath.exists():
        try:
            data = json.loads(filepath.read_text(encoding="utf-8"))
            existing = data.get("messages", [])
        except (json.JSONDecodeError, OSError) as e:
            logger.error("Failed to read existing messages from %s: %s", filepath, e)
            existing = []

    # Build set of existing hashes
    seen_hashes: set[str] = { _message_hash(msg) for msg in existing }

    added = 0
    for msg in messages:
        h = _message_hash(msg)
        if h not in seen_hashes:
            seen_hashes.add(h)
            existing.append(msg)
            added += 1

    # Atomic write
    payload = {
        "group_id": group_id,
        "group_name": group_name,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "message_count": len(existing),
        "messages": existing,
    }

    fd, tmp_path = tempfile.mkstemp(
        dir=str(_MESSAGES_DIR), suffix=".tmp", prefix="msg_"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
        # os.replace is atomic and cross-platform safe
        os.replace(tmp_path, str(filepath))
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    if added > 0:
        logger.info(
            "Persisted %d messages for '%s' (%d new) → %s",
            len(existing), group_name, added, filepath.name,
        )
    return filepath


def load_group_messages(
    group_name: str,
    group_id: str | None = None,
    since: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Load persisted messages for a group.
    """
    slug = _slugify(group_name)
    safe_id = re.sub(r"\W+", "", group_id.split("@")[0]) if group_id else ""
    
    if not _MESSAGES_DIR.exists():
        return []

    all_msgs: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    # Search for files matching slug or safe_id
    pattern = f"*{safe_id}*.json" if safe_id else f"{slug}_*.json"
    
    for filepath in sorted(_MESSAGES_DIR.glob(pattern)):
        try:
            data = json.loads(filepath.read_text(encoding="utf-8"))
            # Verify group_id if provided to avoid slug collisions
            if group_id and data.get("group_id") != group_id:
                continue

            for msg in data.get("messages", []):
                h = _message_hash(msg)
                if h in seen_hashes:
                    continue
                seen_hashes.add(h)

                if since and msg.get("timestamp"):
                    try:
                        ts_str = msg["timestamp"]
                        # Handle potential Z or offset
                        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=timezone.utc)
                        if ts < since:
                            continue
                    except (ValueError, TypeError):
                        pass

                all_msgs.append(msg)
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Could not read %s: %s", filepath, exc)

    return all_msgs


def cleanup_old_files(
    retention_days: int = 30,
    messages_dir: Path | None = None,
    digests_dir: Path | None = None,
) -> int:
    """
    Delete persisted JSON files older than retention_days.
    """
    if retention_days <= 0:
        return 0

    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=retention_days)).timestamp()
    removed = 0
    for directory in (messages_dir or _MESSAGES_DIR, digests_dir or _DIGESTS_DIR):
        if not directory.exists():
            continue
        for filepath in directory.glob("*.json"):
            try:
                if filepath.stat().st_mtime < cutoff_ts:
                    filepath.unlink()
                    removed += 1
            except OSError as exc:
                logger.warning("Could not remove expired file %s: %s", filepath, exc)

    if removed:
        logger.info("Cleaned up %d expired .tmp JSON file(s) (>%dd)", removed, retention_days)
    return removed
