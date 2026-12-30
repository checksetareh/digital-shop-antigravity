"""Rate-limit-safe outbox workers for targeted Telegram broadcasts and personal loyalty reward push alerts."""

import asyncio
from time import perf_counter

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from django.core.signing import b62_encode
from django.db import connections

from config.operations import logger, record_operation
from orders.broadcasts import (
    BroadcastRecipientPayload,
    claim_broadcast_recipient,
    fail_broadcast_recipient,
    finish_broadcast_recipient,
    load_broadcast_recipient,
    release_broadcast_recipient_lease,
)
from orders.loyalty import (
    claim_customer_notification,
    fail_customer_notification,
    finish_customer_notification,
    load_customer_notification,
)
from orders.models import BroadcastCampaign, CustomerNotification, DeliveryError


def _run_db_sync(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    finally:
        connections.close_all()


async def _db(func, *args, **kwargs):
    return await asyncio.to_thread(_run_db_sync, func, *args, **kwargs)


def _retry_delay_seconds(attempts: int) -> int:
    return min(300, 5 * (2 ** min(max(attempts - 1, 0), 6)))


def _is_permanent_recipient_rejection(detail: str) -> bool:
    lowered = (detail or "").lower()
    return any(
        phrase in lowered
        for phrase in (
            "chat not found",
            "bot was blocked",
            "user is deactivated",
            "forbidden",
            "have no rights to send",
            "peer_id_invalid",
        )
    )


def _build_broadcast_markup(payload: BroadcastRecipientPayload) -> InlineKeyboardMarkup | None:
    if payload.button_kind == BroadcastCampaign.ButtonKind.STOREFRONT and payload.button_label:
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=payload.button_label, callback_data="catalog:home")]]
        )
    if payload.button_kind == BroadcastCampaign.ButtonKind.URL and payload.button_label and payload.button_url:
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=payload.button_label, url=payload.button_url)]]
        )
    return None


async def process_one_customer_notification(bot: Bot) -> bool:
    started = perf_counter()
    lease = await _db(claim_customer_notification)
    if lease is None:
        return False

    try:
        outcome = await _deliver_customer_notification(bot, lease)
    except Exception:
        record_operation("worker.reward_notif", started, outcome="error")
        raise
    record_operation("worker.reward_notif", started, outcome=outcome)
    return True


async def _deliver_customer_notification(bot: Bot, lease) -> str:
    payload = await _db(load_customer_notification, lease)
    if payload is None:
        return "stale"

    if (
        payload.kind in (
            CustomerNotification.Kind.SUBSCRIPTION_EXPIRY_SOON,
            CustomerNotification.Kind.SUBSCRIPTION_EXPIRED,
        )
        and payload.order_id
    ):
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔄 تمدید سریع این اشتراک",
                        callback_data=f"catalog:ren:ord:{b62_encode(payload.order_id)}",
                    )
                ],
                [InlineKeyboardButton(text="🏠 صفحهٔ اول فروشگاه", callback_data="catalog:home")],
            ]
        )
    elif payload.kind == CustomerNotification.Kind.WARRANTY_REPLACEMENT and payload.order_id:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🧾 مشاهده جزئیات سفارش",
                        callback_data=f"catalog:purchases:detail:{payload.order_id}:1",
                    )
                ],
                [InlineKeyboardButton(text="🏠 صفحهٔ اول فروشگاه", callback_data="catalog:home")],
            ]
        )
    elif payload.target_plan_id:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🛒 مشاهده و خرید فوری این محصول",
                        callback_data=f"catalog:plan:{payload.target_plan_id}",
                    )
                ],
                [InlineKeyboardButton(text="🏠 صفحهٔ اول فروشگاه", callback_data="catalog:home")],
            ]
        )
    else:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="👛 مشاهده کیف‌پول من", callback_data="catalog:account")]]
        )
    try:
        sent = await bot.send_message(
            chat_id=payload.chat_id,
            text=payload.text,
            reply_markup=markup,
            parse_mode=None,
        )
    except TelegramForbiddenError:
        await _db(fail_customer_notification, lease, DeliveryError.FORBIDDEN)
        return "forbidden"
    except TelegramRetryAfter as exc:
        await _db(fail_customer_notification, lease, DeliveryError.RATE_LIMITED, retry_after=int(exc.retry_after))
        return "rate_limited"
    except TelegramBadRequest as exc:
        reason = (
            DeliveryError.FORBIDDEN
            if _is_permanent_recipient_rejection(exc.message)
            else DeliveryError.BAD_REQUEST
        )
        await _db(fail_customer_notification, lease, reason)
        return reason
    except (asyncio.TimeoutError, TelegramNetworkError, TelegramAPIError):
        delay = _retry_delay_seconds(lease.attempts)
        await _db(fail_customer_notification, lease, DeliveryError.NETWORK, retry_after=delay)
        return "network"

    msg_id = getattr(sent, "message_id", None)
    if not isinstance(msg_id, int) or msg_id <= 0 or getattr(sent.chat, "id", None) != payload.chat_id:
        await _db(fail_customer_notification, lease, DeliveryError.INVALID_RESPONSE)
        return "invalid_response"

    saved = await _db(finish_customer_notification, lease, msg_id)
    return "delivered" if saved else "stale"


async def flush_customer_notifications(bot: Bot, *, max_batch: int = 20) -> int:
    processed = 0
    for _ in range(max_batch):
        try:
            worked = await process_one_customer_notification(bot)
        except Exception:
            logger.error("event=worker.reward_notif_flush outcome=error")
            break
        if not worked:
            break
        processed += 1
    return processed


async def process_one_broadcast_recipient(bot: Bot) -> bool:
    started = perf_counter()
    lease = await _db(claim_broadcast_recipient)
    if lease is None:
        return False

    try:
        outcome, worked = await _deliver_broadcast_recipient(bot, lease)
    except Exception:
        record_operation("worker.broadcast", started, outcome="error")
        raise
    record_operation("worker.broadcast", started, outcome=outcome)
    return worked


async def _deliver_broadcast_recipient(bot: Bot, lease) -> tuple[str, bool]:
    payload = await _db(load_broadcast_recipient, lease)
    if payload is None:
        await _db(release_broadcast_recipient_lease, lease)
        return "stale", False

    markup = _build_broadcast_markup(payload)
    try:
        sent = await bot.send_message(
            chat_id=payload.chat_id,
            text=payload.body,
            reply_markup=markup,
            parse_mode=None,
        )
    except TelegramForbiddenError:
        await _db(fail_broadcast_recipient, lease, DeliveryError.FORBIDDEN)
        return "forbidden", True
    except TelegramRetryAfter as exc:
        await _db(fail_broadcast_recipient, lease, DeliveryError.RATE_LIMITED, retry_after=int(exc.retry_after))
        return "rate_limited", True
    except TelegramBadRequest as exc:
        reason = (
            DeliveryError.FORBIDDEN
            if _is_permanent_recipient_rejection(exc.message)
            else DeliveryError.BAD_REQUEST
        )
        await _db(fail_broadcast_recipient, lease, reason)
        return reason, True
    except (asyncio.TimeoutError, TelegramNetworkError, TelegramAPIError):
        delay = _retry_delay_seconds(lease.attempts)
        await _db(fail_broadcast_recipient, lease, DeliveryError.NETWORK, retry_after=delay)
        return "network", True

    msg_id = getattr(sent, "message_id", None)
    if not isinstance(msg_id, int) or msg_id <= 0 or getattr(sent.chat, "id", None) != payload.chat_id:
        await _db(fail_broadcast_recipient, lease, DeliveryError.INVALID_RESPONSE)
        return "invalid_response", True

    saved = await _db(finish_broadcast_recipient, lease, msg_id)
    return ("delivered" if saved else "stale"), True


async def flush_broadcast_batch(
    bot: Bot,
    *,
    max_batch: int = 20,
    spacing_seconds: float = 0.05,
) -> int:
    processed = 0
    for idx in range(max_batch):
        if idx > 0 and spacing_seconds > 0:
            await asyncio.sleep(spacing_seconds)
        try:
            worked = await process_one_broadcast_recipient(bot)
        except Exception:
            logger.error("event=worker.broadcast_flush outcome=error")
            break
        if not worked:
            break
        processed += 1
    return processed
