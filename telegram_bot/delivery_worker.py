"""Send one fenced PostgreSQL delivery job using the buyer's private chat."""

from time import perf_counter

from aiogram.exceptions import (
    ClientDecodeError, TelegramAPIError, TelegramEntityTooLarge, TelegramForbiddenError,
    TelegramNetworkError, TelegramNotFound, TelegramRetryAfter, TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile, LinkPreviewOptions, Message
from asgiref.sync import sync_to_async
from django.core.management.base import CommandError
from django.views.decorators.debug import sensitive_variables

from config.operations import record_operation
from orders.delivery import InvalidDelivery, claim_delivery, fail_delivery, finish_delivery, load_delivery


@sensitive_variables()
async def _send(bot, delivery):
    heading = f"📦 سفارش شما آماده است\nشمارهٔ سفارش · {delivery.number}"
    guide = delivery.guide.strip() or "راهنمای جداگانه‌ای برای این پلن ثبت نشده است."
    text = f"{heading}\n\nاطلاعات تحویل\n{delivery.payload}\n\nراهنمای استفاده\n{guide}"
    options = dict(chat_id=delivery.chat_id, protect_content=True, parse_mode=None, request_timeout=30)
    if len(text.encode("utf-16-le")) // 2 <= 4096:
        return await bot.send_message(text=text, link_preview_options=LinkPreviewOptions(is_disabled=True), **options)
    # Keep long credentials intact, in a single API request with a single message ID.
    document = BufferedInputFile(text.encode("utf-8"), filename="order.txt")
    return await bot.send_document(document=document, caption=heading, **options)


@sensitive_variables()
async def process_one(bot) -> bool:
    started = perf_counter()
    lease = None
    try:
        lease = await sync_to_async(claim_delivery)()
        if lease is None:
            return False
        outcome = await _deliver(bot, lease)
    except Exception:
        record_operation("worker.delivery", started, outcome="error", order_id=lease.order_id if lease else None)
        raise
    record_operation("worker.delivery", started, outcome=outcome, order_id=lease.order_id)
    return True


@sensitive_variables()
async def _deliver(bot, lease):
    fail = sync_to_async(fail_delivery)
    try:
        delivery = await sync_to_async(load_delivery)(lease)
    except InvalidDelivery:
        return "invalid_delivery" if await fail(lease, "invalid_delivery") else "stale"
    if delivery is None:  # Another worker now owns the lease.
        return "stale"

    backoff = min(300, 5 * 2 ** min(lease.attempts - 1, 6))
    retry_after = None
    # Transport errors can carry the whole request, including the private payload.
    # Only fixed reason codes and scheduling information cross this boundary.
    try:
        message = await _send(bot, delivery)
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
    except TelegramUnauthorizedError:
        await fail(lease, "telegram_rejected", retry_after=300)
        raise CommandError("توکن worker را بررسی کنید و دوباره فرمان تحویل را اجرا کنید.") from None
    except TelegramAPIError:
        reason = "telegram_rejected"
    except Exception:
        # SDK serialization/validation errors may also embed the outgoing request.
        reason = "invalid_response"
    else:
        if (isinstance(message, Message) and message.chat.id == delivery.chat_id
                and message.chat.type == "private" and message.message_id > 0):
            saved = await sync_to_async(finish_delivery)(lease, message.message_id)
            return "delivered" if saved else "stale"
        reason = "invalid_response"
    return reason if await fail(lease, reason, retry_after=retry_after) else "stale"
