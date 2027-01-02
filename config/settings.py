"""Settings shared by the Django admin and the future Telegram worker."""
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured

from .environment import env_bool, env_list, env_positive_int, required_env
from .zibal_sandbox import parse_id

BASE_DIR = Path(__file__).resolve().parent.parent
SHOP_ENVIRONMENT = os.environ.get("SHOP_ENVIRONMENT", "development")
if SHOP_ENVIRONMENT not in ("development", "staging", "production"):
    raise ImproperlyConfigured("Invalid SHOP_ENVIRONMENT.")
deployed = SHOP_ENVIRONMENT != "development"
default_file = f".env.{SHOP_ENVIRONMENT}" if deployed else ".env"
env_file = BASE_DIR / os.environ.get("SHOP_ENV_FILE", default_file)
if "SHOP_ENV_FILE" in os.environ and not env_file.is_file():
    raise ImproperlyConfigured("SHOP_ENV_FILE must identify a readable environment file.")
load_dotenv(env_file, override=False, encoding="utf-8-sig")

SECRET_KEY = required_env("DJANGO_SECRET_KEY")
DEBUG = env_bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "" if deployed else "127.0.0.1,localhost")
COOKIE_PREFIX = os.environ.get("DJANGO_COOKIE_PREFIX", "agy_").strip()
if not re.fullmatch(r"[A-Za-z0-9_]{0,24}", COOKIE_PREFIX):
    raise ImproperlyConfigured("Invalid DJANGO_COOKIE_PREFIX.")
SESSION_COOKIE_NAME = f"{COOKIE_PREFIX}sessionid"
CSRF_COOKIE_NAME = f"{COOKIE_PREFIX}csrftoken"
if deployed:
    if DEBUG or not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
        raise ImproperlyConfigured("Deployment requires DEBUG=False and explicit DJANGO_ALLOWED_HOSTS.")
    if env_bool("DJANGO_TRUST_X_FORWARDED_PROTO", default=False):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = env_bool("DJANGO_USE_X_FORWARDED_HOST", default=False)
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = env_positive_int("DJANGO_HSTS_SECONDS", 3600)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("DJANGO_HSTS_INCLUDE_SUBDOMAINS")
    SECURE_HSTS_PRELOAD = env_bool("DJANGO_HSTS_PRELOAD")

INSTALLED_APPS = [
    "config.apps.StoreAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "catalog.apps.CatalogConfig",
    "orders.apps.OrdersConfig",
    "telegram_bot.apps.TelegramBotConfig",
]

MIDDLEWARE = [
    "config.http_monitoring.admin_timing",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": required_env("DB_NAME"),
        "USER": required_env("DB_USER"),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
        "PORT": os.environ.get("DB_PORT", "5432"),
        "OPTIONS": {"connect_timeout": 5},
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "fa"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "Asia/Tehran")
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Importing Django must never initialize a bot or require a Telegram token.
BOT_STORE_NAME = (
    os.environ.get("BOT_STORE_NAME", "").strip()
    or os.environ.get("STORE_NAME", "").strip()
    or "فروشگاه دیجیتال"
)
BOT_WEBSITE_URL = os.environ.get("BOT_WEBSITE_URL", "").strip()
BOT_SUPPORT_URL = os.environ.get("BOT_SUPPORT_URL", "").strip()
STORE_CREDIT_ENABLED = env_bool("STORE_CREDIT_ENABLED", default=False)
SUPPORT_TICKETS_ENABLED = env_bool("SUPPORT_TICKETS_ENABLED", default=False)
FORCED_JOIN_ENABLED = env_bool("FORCED_JOIN_ENABLED", default=True)
STOCK_MASTER_KEY = os.environ.get("STOCK_MASTER_KEY", "").strip()
RESERVATION_TTL_MINUTES = env_positive_int("RESERVATION_TTL_MINUTES", 10)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_BOT_USERNAME = os.environ.get("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
TELEGRAM_PROXY_URL = os.environ.get("TELEGRAM_PROXY_URL", "").strip()
TELEGRAM_WEBHOOK_ENABLED = env_bool("TELEGRAM_WEBHOOK_ENABLED", default=False)
_raw_tg_wh_path = os.environ.get("TELEGRAM_WEBHOOK_PATH", "/telegram/webhook/").strip().strip("/") or "telegram/webhook"
if not re.fullmatch(r"[A-Za-z0-9/_-]+", _raw_tg_wh_path) or "//" in _raw_tg_wh_path:
    raise ImproperlyConfigured("Invalid TELEGRAM_WEBHOOK_PATH.")
TELEGRAM_WEBHOOK_PATH = f"/{_raw_tg_wh_path}/"
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
if TELEGRAM_WEBHOOK_SECRET and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", TELEGRAM_WEBHOOK_SECRET):
    raise ImproperlyConfigured(
        "TELEGRAM_WEBHOOK_SECRET must be 1..256 characters of A-Z, a-z, 0-9, '_' or '-'."
    )
BOT_ADMIN_IDS = frozenset(
    parse_id(value.strip(), "BOT_ADMIN_IDS")
    for value in os.environ.get("BOT_ADMIN_IDS", "").split(",")
    if value.strip()
)
PAYMENT_PUBLIC_BASE_URL = os.environ.get("PAYMENT_PUBLIC_BASE_URL", "").strip().rstrip("/")
TELEGRAM_WEBHOOK_BASE_URL = (
    os.environ.get("TELEGRAM_WEBHOOK_BASE_URL", "").strip().rstrip("/") or PAYMENT_PUBLIC_BASE_URL
)
ZIBAL_MERCHANT_ID = os.environ.get("ZIBAL_MERCHANT_ID", "").strip()
ZARINPAL_MERCHANT_ID = os.environ.get("ZARINPAL_MERCHANT_ID", "").strip()
CCPAYMENT_APP_ID = os.environ.get("CCPAYMENT_APP_ID", "").strip()
CCPAYMENT_APP_SECRET = os.environ.get("CCPAYMENT_APP_SECRET", "").strip()
CRYPTOBOT_API_TOKEN = os.environ.get("CRYPTOBOT_API_TOKEN", "").strip()
# Live payment processing stays disabled independently of the sandbox.
PAYMENTS_ENABLED = False
ZIBAL_SANDBOX_ENABLED = env_bool("ZIBAL_SANDBOX_ENABLED")
ZIBAL_SANDBOX_MERCHANT = os.environ.get("ZIBAL_SANDBOX_MERCHANT", "")
ZIBAL_SANDBOX_CALLBACK_URL = os.environ.get("ZIBAL_SANDBOX_CALLBACK_URL", "")
ZIBAL_SANDBOX_DB_NAME = os.environ.get("ZIBAL_SANDBOX_DB_NAME", "")
ZIBAL_SANDBOX_BOT_ID = None
ZIBAL_SANDBOX_BOT_USERNAME = os.environ.get("ZIBAL_SANDBOX_BOT_USERNAME", "").strip()
ZIBAL_SANDBOX_PLAN_ID = None
ZIBAL_SANDBOX_TESTER_IDS = frozenset()
if ZIBAL_SANDBOX_ENABLED:
    ZIBAL_SANDBOX_BOT_ID = parse_id(required_env("ZIBAL_SANDBOX_BOT_ID"), "ZIBAL_SANDBOX_BOT_ID")
    ZIBAL_SANDBOX_PLAN_ID = parse_id(required_env("ZIBAL_SANDBOX_PLAN_ID"), "ZIBAL_SANDBOX_PLAN_ID")
    ZIBAL_SANDBOX_TESTER_IDS = frozenset(
        parse_id(value.strip(), "ZIBAL_SANDBOX_TESTER_IDS")
        for value in required_env("ZIBAL_SANDBOX_TESTER_IDS").split(",")
    )

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "http_safe": {"()": "config.http_monitoring.SafeHttpFormatter"},
        "telegram_safe": {"()": "config.operations.TelegramRuntimeFormatter"},
        "operation": {"format": "{asctime} {levelname} {message}", "style": "{"},
    },
    "handlers": {
        name: {"class": "logging.StreamHandler", "formatter": name}
        for name in ("operation", "http_safe", "telegram_safe")
    },
    "loggers": {
        "shop.operations": {"handlers": ["operation"], "level": "INFO", "propagate": False},
        "aiogram": {"handlers": ["telegram_safe"], "level": "WARNING", "propagate": False},
        **{
            name: {"handlers": ["http_safe"], "level": "WARNING", "propagate": False}
            for name in ("django.request", "django.security", "django.server", "waitress")
        },
    },
}
