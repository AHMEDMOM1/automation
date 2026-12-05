"""Shared WhatsApp exceptions and message noise helpers."""

import re

_SYSTEM_PATTERNS = [
    r"added\s",
    r"removed\s",
    r"left$",
    r"changed the subject",
    r"changed the group",
    r"created group",
    r"Messages and calls are end-to-end encrypted",
    r"الرسائل والمكالمات مشفرة",
    r"uçtan uca şifrelidir",
    r"انضم",
    r"غادر",
    r"أضاف",
    r"أزال",
    r"تم تغيير",
    r"ekledi",
    r"ayrıldı",
    r"çıkardı",
    r"grubun konusunu",
]


class SessionExpiredError(Exception):
    """WhatsApp session needs QR re-authentication."""


class FetchError(Exception):
    """Generic WhatsApp fetch failure."""


class ChatNotFoundError(FetchError):
    """Configured group could not be found in WhatsApp."""


def is_system_message(text: str) -> bool:
    """Return True if text matches a WhatsApp system/encryption banner notice."""
    for pat in _SYSTEM_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            return True
    return False
