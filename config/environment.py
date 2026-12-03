"""Environment parsing with errors that never include secret values."""
import os

from django.core.exceptions import ImproperlyConfigured


def required_env(name):
    value = os.environ.get(name, "")
    if not value.strip():
        raise ImproperlyConfigured(f"Set {name} in your environment or .env file.")
    return value


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ImproperlyConfigured(f"{name} must be a boolean value.")


def env_list(name, default=""):
    return [part.strip() for part in os.environ.get(name, default).split(",") if part.strip()]


def env_positive_int(name, default):
    try:
        value = int(os.environ.get(name, default))
        if value > 0:
            return value
    except ValueError:
        pass
    raise ImproperlyConfigured(f"{name} must be a positive integer.")
