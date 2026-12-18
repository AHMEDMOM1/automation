'''
execution/message_store.py

JSON-file backed message persistence layer.
Saves fetched messages to .tmp/messages/ after each successful group scrape.
Provides deduplication by content hash and retrieval by group + date range.
'''

import hashlib
import json
import logging
import os
import re
import tempfile
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_MESSAGES_DIR = _PROJECT_ROOT / '.tmp' / 'messages'
_DIGESTS_DIR = _PROJECT_ROOT / '.tmp' / 'digests'


def _slugify(name: str) -> str:
    '''Convert a group name to a safe filename slug.'''
    if not isinstance(name, str):
        name = str(name or '')
    name = unicodedata.normalize('NFKC', name)
    name = re.sub(r'[^\w\s-]', '', name)
    name = re.sub(r'[\s]+', '_', name.strip())
    return name[:80] or 'unknown'


def _content_hash(text: Any) -> str:
    '''Return a full SHA-256 hash of normalised text.'''
    if text is None:
        text = ''
    elif not isinstance(text, str):
        text = str(text)
    cleaned = re.sub(r'\s+', ' ', text.strip())
    cleaned = unicodedata.normalize('NFKC', cleaned)
    return hashlib.sha256(cleaned.encode('utf-8')).hexdigest()


def _message_hash(msg: dict[str, Any]) -> str | None:
    '''Return a stable deduplication key, or None for content-free messages.'''
    text = msg.get('text')
    if text is not None and str(text).strip():
        return _content_hash(text)

    identity_keys = (
        'id',
        'message_id',
        'timestamp',
        'sender',
        'author',
        'media_id',
        'type',
        'kind',
    )
    identity = {
        key: msg[key]
        for key in identity_keys
        if key in msg and msg[key] is not None
    }
    if not identity:
        return None
    serialized = json.dumps(
        identity,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return _content_hash(serialized)


def _group_key(group_id: str) -> str:
    return hashlib.sha256(str(group_id).encode('utf-8')).hexdigest()


def _message_filepath(group_name: str, group_id: str, day: str) -> Path:
    display_slug = _slugify(group_name)[:40] or 'unknown'
    return _MESSAGES_DIR / f'{display_slug}_{_group_key(group_id)}_{day}.json'


@contextmanager
def _exclusive_file_lock(lock_path: Path):
    '''Lock a file on platforms supporting fcntl; Azure uses this path.'''
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+') as lock_handle:
        try:
            import fcntl
        except ImportError:
            yield
            return

        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _read_payload(filepath: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(filepath.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        logger.warning('Could not read %s: %s', filepath, exc)
        return None

    if not isinstance(data, dict):
        logger.warning('Ignoring non-object JSON payload in %s', filepath)
        return None

    messages = data.get('messages', [])
    if not isinstance(messages, list):
        logger.warning('Ignoring payload with invalid messages in %s', filepath)
        return None
    return data


def _payload_messages(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [msg for msg in data.get('messages', []) if isinstance(msg, dict)]


def save_group_messages(
    group_id: str,
    group_name: str,
    messages: list[dict[str, Any]],
) -> Path:
    '''
    Persist messages for a group to a JSON file.

    New files include a stable group-id key so groups with similar names do
    not share storage. Legacy slug/date files are read when their metadata
    matches the current group.
    '''
    _MESSAGES_DIR.mkdir(parents=True, exist_ok=True)

    today = datetime.now().strftime('%Y-%m-%d')
    filepath = _message_filepath(group_name, group_id, today)
    lock_path = filepath.with_name(filepath.name + '.lock')
    legacy_filepath = _MESSAGES_DIR / f'{_slugify(group_name)}_{today}.json'

    with _exclusive_file_lock(lock_path):
        existing: list[dict[str, Any]] = []
        candidates = [filepath]
        if legacy_filepath != filepath:
            candidates.append(legacy_filepath)

        for candidate in candidates:
            if not candidate.exists():
                continue
            data = _read_payload(candidate)
            if data is None:
                continue
            stored_group_id = data.get('group_id')
            if stored_group_id == group_id or (
                stored_group_id is None
                and data.get('group_name') == group_name
            ):
                existing.extend(_payload_messages(data))

        merged: list[dict[str, Any]] = []
        seen_hashes: set[str] = set()
        for msg in existing:
            msg_hash = _message_hash(msg)
            if msg_hash is None:
                merged.append(msg)
            elif msg_hash not in seen_hashes:
                seen_hashes.add(msg_hash)
                merged.append(msg)

        added = 0
        for msg in messages:
            if not isinstance(msg, dict):
                logger.warning('Skipping non-object message for group %s', group_id)
                continue
            msg_hash = _message_hash(msg)
            if msg_hash is None:
                merged.append(msg)
                added += 1
            elif msg_hash not in seen_hashes:
                seen_hashes.add(msg_hash)
                merged.append(msg)
                added += 1

        payload = {
            'group_id': group_id,
            'group_name': group_name,
            'saved_at': datetime.now(timezone.utc).isoformat(),
            'message_count': len(merged),
            'messages': merged,
        }

        fd, tmp_path = tempfile.mkstemp(
            dir=str(_MESSAGES_DIR),
            suffix='.tmp',
            prefix='msg_',
        )
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(
                    payload,
                    handle,
                    indent=2,
                    ensure_ascii=False,
                    default=str,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, filepath)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    logger.info(
        'Persisted %d messages for %s (%d new) -> %s',
        len(merged),
        group_name,
        added,
        filepath.name,
    )
    return filepath


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.endswith(('Z', 'z')):
        value = value[:-1] + '+00:00'
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _is_before(value: datetime, reference: datetime) -> bool:
    if (value.tzinfo is None) == (reference.tzinfo is None):
        return value < reference

    def as_utc(value_to_convert: datetime) -> datetime:
        if value_to_convert.tzinfo is None:
            return value_to_convert.replace(tzinfo=timezone.utc)
        return value_to_convert.astimezone(timezone.utc)

    return as_utc(value) < as_utc(reference)


def load_group_messages(
    group_name: str,
    since: datetime | None = None,
    group_id: str | None = None,
) -> list[dict[str, Any]]:
    '''Load persisted messages for a group, optionally scoped by group_id.'''
    if not _MESSAGES_DIR.exists():
        return []

    slug = _slugify(group_name)
    pattern = '*.json' if group_id is not None else f'{slug}_*.json'
    all_msgs: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    for filepath in sorted(_MESSAGES_DIR.glob(pattern)):
        data = _read_payload(filepath)
        if data is None:
            continue

        if group_id is not None:
            if data.get('group_id') != group_id:
                continue
        elif data.get('group_name') != group_name:
            continue

        for msg in _payload_messages(data):
            if since is not None:
                timestamp = _parse_timestamp(msg.get('timestamp'))
                if timestamp is None:
                    logger.debug(
                        'Skipping message without valid timestamp in %s',
                        filepath,
                    )
                    continue
                if _is_before(timestamp, since):
                    continue

            msg_hash = _message_hash(msg)
            if msg_hash is not None:
                if msg_hash in seen_hashes:
                    continue
                seen_hashes.add(msg_hash)
            all_msgs.append(msg)

    return all_msgs


def cleanup_old_files(
    retention_days: int = 30,
    messages_dir: Path | None = None,
    digests_dir: Path | None = None,
) -> int:
    '''
    Delete persisted JSON files in .tmp/messages/ and .tmp/digests/ older than
    retention_days. Returns the count of removed files.
    '''
    if retention_days <= 0:
        return 0

    cutoff_ts = (datetime.now() - timedelta(days=retention_days)).timestamp()
    removed = 0
    for directory in (messages_dir or _MESSAGES_DIR, digests_dir or _DIGESTS_DIR):
        if not directory.exists():
            continue
        for filepath in directory.glob('*.json'):
            try:
                if filepath.stat().st_mtime < cutoff_ts:
                    filepath.unlink()
                    removed += 1
            except OSError as exc:
                logger.warning('Could not remove expired file %s: %s', filepath, exc)

    if removed:
        logger.info(
            'Cleaned up %d expired .tmp JSON file(s) (>%dd)',
            removed,
            retention_days,
        )
    return removed
