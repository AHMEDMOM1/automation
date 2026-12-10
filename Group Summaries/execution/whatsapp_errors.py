"""Shared WhatsApp exceptions and message noise helpers."""

import re
from typing import Final

# Patterns representing WhatsApp system notifications in multiple languages
_SYSTEM_PATTERNS: Final[list[str]] = [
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

# Pre-compile for performance during batch processing
_SYSTEM_REGEX: Final = re.compile("|".join(_SYSTEM_PATTERNS), re.IGNORECASE | re.UNICODE)


class SessionExpiredError(Exception):
    """WhatsApp session needs QR re-authentication."""


class FetchError(Exception):
    """Generic WhatsApp fetch failure."""


class ChatNotFoundError(FetchError):
    """Configured group could not be found in WhatsApp."""


def is_system_message(text: str) -> bool:
    """
    Return True if text matches a WhatsApp system/encryption banner notice.
    
    Args:
        text: The message content to check.
        
    Returns:
        bool: True if the message is identified as noise/system message.
    """
    if not text or not isinstance(text, str):
        return False
    return bool(_SYSTEM_REGEX.search(text))
