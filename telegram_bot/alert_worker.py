"""Deliver lease-fenced automated operational alerts to the configured Telegram group/channel."""

import asyncio
from time import perf_counter

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import LinkPreviewOptions, Message
from django.db import connections

from config.operations import record_operation
from orders.alerts import (
    claim_admin_alert,
    fail_admin_alert,
    finish_admin_alert,
    load_admin_alert,
)


def _call_db_sync(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    finally:
        connections.close_all()


async def _db(fn, *args, **kwargs):
    return await asyncio.to_thread(_call_db_sync, fn, *args, **kwargs)


async def process_one_admin_alert(bot) -> bool:
    started = perf_counter()
    lease = await _db(claim_admin_alert)
    if lease is None:
        return False
    try:
        outcome = await _deliver_admin_alert(bot, lease)
    except Exception:
        record_operation("worker.alert", started, outcome="error")
        raise
    record_operation("worker.alert", started, outcome=outcome)
    return True


async def flush_admin_alerts(bot, *, max_batch: int = 10) -> int:
    """Best-effort immediate flush after an in-bot event; transient errors remain queued for retry."""
    processed = 0
    for _ in range(max_batch):
        try:
            worked = await process_one_admin_alert(bot)
        except Exception:
            break
        if not worked:
            break
        processed += 1
    return processed


async def _deliver_admin_alert(bot, lease) -> str:
    payload = await _db(load_admin_alert, lease)
    if payload is None:
        return "stale"

    backoff = min(300, 5 * 2 ** min(lease.attempts - 1, 6))
    retry_after = None

    try:
        message = await bot.send_message(
            chat_id=payload.chat_id,
            text=payload.text,
            parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            request_timeout=20,
        )
    except TelegramRetryAfter as exc:
        reason, retry_after = "rate_limited", max(1, exc.retry_after)
    except TelegramEntityTooLarge:
        reason = "file_too_large"
    except (TelegramNetworkError, TimeoutError, OSError, ClientDecodeError):
        reason, retry_after = "network", backoff
    except TelegramServerError:
        reason, retry_after = "telegram_server", backoff
    except TelegramForbiddenError:
        reason = "forbidden"
    except TelegramNotFound:
        reason = "invalid_destination"
    except TelegramAPIError:
        reason = "telegram_rejected"
    except Exception:
        reason = "invalid_response"
    else:
        if isinstance(message, Message) and message.chat.id == payload.chat_id and message.message_id > 0:
            saved = await _db(finish_admin_alert, lease, message.message_id)
            return "delivered" if saved else "stale"
        reason = "invalid_response"
    return reason if await _db(fail_admin_alert, lease, reason, retry_after=retry_after) else "stale"
