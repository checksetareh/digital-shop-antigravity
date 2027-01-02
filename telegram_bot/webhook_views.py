"""Optional ASGI Telegram Webhook endpoint running alongside the default Long Polling mode."""

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import re

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import (
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseNotFound,
    JsonResponse,
)
from django.views.decorators.csrf import csrf_exempt
from pydantic import ValidationError as PydanticValidationError

from catalog.validators import is_valid_https_url
from config.operations import logger
from .handlers import create_dispatcher
from .transport import make_session


MAX_TELEGRAM_WEBHOOK_BYTES = 256 * 1024
WEBHOOK_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
_WEBHOOK_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


@dataclass
class _WebhookBotRuntime:
    bot: Bot
    dispatcher: Dispatcher
    token: str
    proxy_url: str
    owns_session: bool = True


_LOOP_RUNTIMES: dict[int, _WebhookBotRuntime] = {}
_LOOP_LOCKS: dict[int, asyncio.Lock] = {}
_TEST_OVERRIDE_RUNTIME: _WebhookBotRuntime | None = None


def resolve_telegram_webhook_secret() -> str:
    """Return configured TELEGRAM_WEBHOOK_SECRET or a deterministic 256-bit HMAC token derived from SECRET_KEY."""
    explicit = (getattr(settings, "TELEGRAM_WEBHOOK_SECRET", "") or "").strip()
    if explicit:
        if not _WEBHOOK_SECRET_RE.fullmatch(explicit):
            raise ValidationError(
                "TELEGRAM_WEBHOOK_SECRET فقط می‌تواند شامل حروف انگلیسی، ارقام، خط تیره (-) و زیرخط (_) تا ۲۵۶ کاراکتر باشد."
            )
        return explicit
    digest = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        b"agy-shop-telegram-webhook-secret-token-v1",
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def resolve_public_telegram_webhook_url(explicit_url: str = "") -> str:
    """Build and validate the full HTTPS URL registered with Telegram's setWebhook API."""
    candidate = (explicit_url or "").strip()
    if not candidate:
        base = (
            (getattr(settings, "TELEGRAM_WEBHOOK_BASE_URL", "") or "").strip().rstrip("/")
            or (getattr(settings, "PAYMENT_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
        )
        if not base:
            raise ValidationError(
                "نشانی عمومی HTTPS سرور تنظیم نشده است. متغیر TELEGRAM_WEBHOOK_BASE_URL یا PAYMENT_PUBLIC_BASE_URL را تنظیم کنید یا گزینهٔ --url را بدهید."
            )
        wh_path = "/" + (getattr(settings, "TELEGRAM_WEBHOOK_PATH", "/telegram/webhook/") or "/telegram/webhook/").strip("/") + "/"
        candidate = f"{base}{wh_path}"
    if not is_valid_https_url(candidate):
        raise ValidationError("نشانی وب‌هوک تلگرام باید یک آدرس معتبر با پیشوند https:// باشد.")
    return candidate


def set_webhook_runtime_for_testing(bot: Bot | None, dispatcher: Dispatcher | None) -> None:
    """Inject or clear an in-memory Bot + Dispatcher pair for offline unit tests."""
    global _TEST_OVERRIDE_RUNTIME
    if bot is None or dispatcher is None:
        _TEST_OVERRIDE_RUNTIME = None
    else:
        _TEST_OVERRIDE_RUNTIME = _WebhookBotRuntime(
            bot=bot,
            dispatcher=dispatcher,
            token="test",
            proxy_url="",
            owns_session=False,
        )


async def _get_or_init_runtime(token: str, proxy_url: str) -> _WebhookBotRuntime:
    if _TEST_OVERRIDE_RUNTIME is not None:
        return _TEST_OVERRIDE_RUNTIME

    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    lock = _LOOP_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_LOCKS[loop_id] = lock

    async with lock:
        existing = _LOOP_RUNTIMES.get(loop_id)
        if existing is not None and existing.token == token and existing.proxy_url == proxy_url:
            return existing
        if existing is not None:
            try:
                await existing.dispatcher.emit_shutdown(bot=existing.bot)
            except Exception:
                pass
            if existing.owns_session:
                try:
                    await existing.bot.session.close()
                except Exception:
                    pass
            _LOOP_RUNTIMES.pop(loop_id, None)

        session = make_session(proxy_url)
        bot = Bot(token=token, session=session)
        dispatcher = create_dispatcher()
        await dispatcher.emit_startup(bot=bot)
        runtime = _WebhookBotRuntime(
            bot=bot,
            dispatcher=dispatcher,
            token=token,
            proxy_url=proxy_url,
            owns_session=True,
        )
        _LOOP_RUNTIMES[loop_id] = runtime
        return runtime


async def shutdown_current_loop_webhook_runtime() -> None:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    runtime = _LOOP_RUNTIMES.pop(loop_id, None)
    _LOOP_LOCKS.pop(loop_id, None)
    if runtime is not None:
        try:
            await runtime.dispatcher.emit_shutdown(bot=runtime.bot)
        finally:
            if runtime.owns_session:
                await runtime.bot.session.close()


@csrf_exempt
async def telegram_webhook_view(request):
    """Receive signed Telegram Bot API Updates over HTTPS when TELEGRAM_WEBHOOK_ENABLED=True."""
    if not getattr(settings, "TELEGRAM_WEBHOOK_ENABLED", False):
        return HttpResponseNotFound("Telegram webhook mode is disabled.")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    provided_secret = request.headers.get(WEBHOOK_SECRET_HEADER, "")
    expected_secret = resolve_telegram_webhook_secret()
    if not provided_secret or not hmac.compare_digest(
        provided_secret.encode("utf-8"),
        expected_secret.encode("utf-8"),
    ):
        logger.warning("event=telegram.webhook outcome=forbidden reason=invalid_secret_header")
        return HttpResponseForbidden("Invalid webhook secret token.")

    token = (getattr(settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()
    if not token:
        logger.error("event=telegram.webhook outcome=error reason=missing_bot_token")
        return JsonResponse({"ok": False, "error": "bot_not_configured"}, status=503)

    raw_body = request.body
    if not raw_body:
        return HttpResponseBadRequest("Empty request body.")
    if len(raw_body) > MAX_TELEGRAM_WEBHOOK_BYTES:
        return HttpResponseBadRequest("Webhook payload exceeds maximum allowed size.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HttpResponseBadRequest("Invalid JSON payload.")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Telegram update must be a JSON object.")

    runtime = await _get_or_init_runtime(token, (getattr(settings, "TELEGRAM_PROXY_URL", "") or "").strip())
    try:
        update = Update.model_validate(payload, context={"bot": runtime.bot})
    except PydanticValidationError:
        return HttpResponseBadRequest("Invalid Telegram Update schema.")

    try:
        await runtime.dispatcher.feed_update(runtime.bot, update)
    except Exception:
        logger.exception("event=telegram.webhook outcome=handler_error update_id=%s", update.update_id)
        return JsonResponse({"ok": False, "error": "internal_handler_error"}, status=500)

    return JsonResponse({"ok": True})
