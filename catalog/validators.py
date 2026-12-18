"""Shared URL validators used by both Django admin forms and Telegram menus."""

import re
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator


_VALIDATE_HTTPS = URLValidator(schemes=["https"])
_SUPPORT_URL = re.compile(r"https://t\.me/([a-z][a-z0-9_]{2,30}[a-z0-9])", re.ASCII | re.IGNORECASE)
_TG_PUBLIC_USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$", re.ASCII)
_TG_NUMERIC_GROUP_OR_CHANNEL_ID = re.compile(r"^-[1-9][0-9]{3,19}$", re.ASCII)
_TG_JOIN_PUBLIC_URL = re.compile(r"^https://t\.me/([A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9])$", re.ASCII)
_TG_JOIN_INVITE_URL = re.compile(
    r"^https://t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{4,128})$",
    re.ASCII,
)
_DIGIT_AND_MINUS_MAP = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹−–—",
    "01234567890123456789---",
)
# These Telegram deep links open features instead of direct username conversations.
TELEGRAM_RESERVED_ROUTES = frozenset(
    "addemoji addlist addstickers addstyle addtheme auction auth boost call confirmphone contact "
    "giftcode invoice joinchat login proxy setlanguage share socks".split()
)


def is_valid_https_url(url: str) -> bool:
    if not url or "\\" in url or any(ord(char) < 32 or ord(char) == 127 for char in url):
        return False
    try:
        _VALIDATE_HTTPS(url)
        parsed = urlsplit(url)
        return parsed.username is None and parsed.port != 0
    except (ValidationError, ValueError):
        return False


def is_valid_telegram_support_url(url: str) -> bool:
    if not url:
        return False
    match = _SUPPORT_URL.fullmatch(url)
    return bool(match and match[1].lower() not in TELEGRAM_RESERVED_ROUTES)


def normalize_telegram_join_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if lower.startswith(("t.me/", "telegram.me/")):
        cleaned = "https://" + cleaned
        lower = cleaned.lower()
    if lower.startswith("https://telegram.me/"):
        cleaned = "https://t.me/" + cleaned[len("https://telegram.me/"):]
    if cleaned.endswith("/") and cleaned.count("/") >= 3:
        cleaned = cleaned.rstrip("/")
    return cleaned


def is_valid_telegram_join_url(url: str) -> bool:
    if not is_valid_https_url(url):
        return False
    pub_match = _TG_JOIN_PUBLIC_URL.fullmatch(url)
    if pub_match:
        return pub_match[1].lower() not in TELEGRAM_RESERVED_ROUTES
    return bool(_TG_JOIN_INVITE_URL.fullmatch(url))


def extract_public_username_from_join_url(url: str) -> str:
    pub_match = _TG_JOIN_PUBLIC_URL.fullmatch(url or "")
    if pub_match and pub_match[1].lower() not in TELEGRAM_RESERVED_ROUTES:
        return pub_match[1]
    return ""


def normalize_telegram_chat_reference(raw_ref: str) -> str:
    """Normalize '@username', 'username', 'https://t.me/username', or '-100...' into canonical '@username' or '-100...'."""
    cleaned = (raw_ref or "").strip().translate(_DIGIT_AND_MINUS_MAP)
    cleaned = "".join(cleaned.split())
    if not cleaned:
        return ""
    if _TG_NUMERIC_GROUP_OR_CHANNEL_ID.fullmatch(cleaned):
        return cleaned
    maybe_url = normalize_telegram_join_url(cleaned)
    username_from_url = extract_public_username_from_join_url(maybe_url)
    if username_from_url:
        return f"@{username_from_url}"
    candidate = cleaned[1:] if cleaned.startswith("@") else cleaned
    if _TG_PUBLIC_USERNAME.fullmatch(candidate) and candidate.lower() not in TELEGRAM_RESERVED_ROUTES:
        return f"@{candidate}"
    return cleaned


def is_valid_telegram_chat_reference(ref: str) -> bool:
    if not ref:
        return False
    if _TG_NUMERIC_GROUP_OR_CHANNEL_ID.fullmatch(ref):
        return True
    if ref.startswith("@"):
        username = ref[1:]
        return bool(_TG_PUBLIC_USERNAME.fullmatch(username) and username.lower() not in TELEGRAM_RESERVED_ROUTES)
    return False
