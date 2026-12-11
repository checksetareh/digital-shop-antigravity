"""Check the local operator's sandbox configuration before gateway access."""

import re
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator
from django.db import connections


RETURN_PATH = "/payments/zibal/return/"
_https_url = URLValidator(schemes=["https"])
_max_id = 2**63 - 1


def positive_id(value):
    return type(value) is int and 0 < value <= _max_id


def parse_id(value, setting):
    if not re.fullmatch(r"[0-9]{1,19}", value) or not positive_id(int(value)):
        raise ImproperlyConfigured(f"Set a positive numeric ID in {setting}.")
    return int(value)


def require_sandbox():
    """Recheck the effective settings and selected database at the point of use."""
    if settings.ZIBAL_SANDBOX_ENABLED is not True or settings.SHOP_ENVIRONMENT not in {"development", "staging"}:
        raise ImproperlyConfigured("Zibal sandbox requires an enabled development or staging profile.")
    if settings.ZIBAL_SANDBOX_MERCHANT != "zibal":
        raise ImproperlyConfigured("ZIBAL_SANDBOX_MERCHANT must be zibal.")
    if not settings.ZIBAL_SANDBOX_DB_NAME or settings.ZIBAL_SANDBOX_DB_NAME != connections["default"].settings_dict["NAME"]:
        raise ImproperlyConfigured("ZIBAL_SANDBOX_DB_NAME must match the selected test database.")
    token = re.fullmatch(r"([1-9][0-9]{0,18}):[A-Za-z0-9_-]+", settings.TELEGRAM_BOT_TOKEN)
    if (not positive_id(settings.ZIBAL_SANDBOX_BOT_ID) or not token
            or int(token[1]) != settings.ZIBAL_SANDBOX_BOT_ID):
        raise ImproperlyConfigured("ZIBAL_SANDBOX_BOT_ID must match the configured test bot.")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,28}bot", settings.ZIBAL_SANDBOX_BOT_USERNAME, flags=re.I | re.ASCII):
        raise ImproperlyConfigured("Set ZIBAL_SANDBOX_BOT_USERNAME to the test bot username without @.")
    if not positive_id(settings.ZIBAL_SANDBOX_PLAN_ID):
        raise ImproperlyConfigured("Set ZIBAL_SANDBOX_PLAN_ID to the dedicated test plan.")
    testers = settings.ZIBAL_SANDBOX_TESTER_IDS
    if not testers or not all(positive_id(value) for value in testers):
        raise ImproperlyConfigured("Set ZIBAL_SANDBOX_TESTER_IDS to numeric tester IDs.")

    url = settings.ZIBAL_SANDBOX_CALLBACK_URL
    try:
        _https_url(url)
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname in {host.lower() for host in settings.ALLOWED_HOSTS}
                 and parsed.username is None and parsed.port != 0 and parsed.path == RETURN_PATH
                 and not any(char in url for char in ("?", "#", "\\")) and not any(char.isspace() for char in url))
    except (ValueError, ValidationError):
        valid = False
    if not valid:
        raise ImproperlyConfigured("Set ZIBAL_SANDBOX_CALLBACK_URL to the HTTPS return route on an explicit allowed host.")
