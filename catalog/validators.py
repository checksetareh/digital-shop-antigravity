"""Shared URL validators used by both Django admin forms and Telegram menus."""

import re
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator


_VALIDATE_HTTPS = URLValidator(schemes=["https"])
_SUPPORT_URL = re.compile(r"https://t\.me/([a-z][a-z0-9_]{2,30}[a-z0-9])", re.ASCII | re.IGNORECASE)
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
