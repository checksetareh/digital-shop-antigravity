"""Deliver lease-fenced support ticket notifications to customers and bot admins in Telegram."""

import asyncio
from pathlib import Path
from time import perf_counter

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from django.core.signing import b62_encode
from django.db import connections

from config.operations import record_operation
from orders.models import SupportNotification, SupportTicket
from orders.support import (
    SupportNotificationPayload,
    claim_support_notification,
    fail_support_notification,
    finish_support_notification,
    load_support_notification,
)
from .catalog import HOME, HOME_LABEL, _button, _shorten


def _call_db_sync(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    finally:
        connections.close_all()


async def _db(fn, *args, **kwargs):
    return await asyncio.to_thread(_call_db_sync, fn, *args, **kwargs)


def _format_notification(payload: SupportNotificationPayload) -> tuple[str, InlineKeyboardMarkup]:
    tid_b62 = b62_encode(payload.ticket_id)
    order_line = f"\nسفارش مرتبط · {payload.order_number}" if payload.order_number else ""

    if payload.recipient_kind == SupportNotification.Recipient.CUSTOMER:
        heading = (
            "💬 پاسخ جدید از پشتیبانی فروشگاه (تیکت بسته شد)"
            if payload.ticket_status == SupportTicket.Status.CLOSED
            else "💬 پاسخ جدید از پشتیبانی فروشگاه"
        )
        body = _shorten(payload.message_body, 3200)
        text = (
            f"{heading}\n"
            f"شمارهٔ تیکت · {payload.ticket_number}\n"
            f"عنوان · {payload.ticket_subject}{order_line}\n\n"
            f"پاسخ پشتیبانی:\n{body}"
        )
        rows = [
            [InlineKeyboardButton(text="💬 مشاهدهٔ تیکت و ارسال پاسخ", callback_data=f"catalog:t:view:{tid_b62}")],
        ]
        if payload.ticket_status != SupportTicket.Status.CLOSED:
            rows.append([InlineKeyboardButton(text="✅ بستن تیکت", callback_data=f"catalog:t:cls:{tid_b62}")])
        rows.append([_button(HOME_LABEL, HOME)])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    # Admin notification
    body = _shorten(payload.message_body, 3200)
    text = (
        f"🔔 پیام جدید مشتری در تیکت پشتیبانی\n"
        f"شمارهٔ تیکت · {payload.ticket_number}\n"
        f"مشتری · {' '.join(payload.customer_name.split())}\n"
        f"عنوان · {payload.ticket_subject}{order_line}\n\n"
        f"متن پیام مشتری:\n{body}"
    )
    rows = [
        [InlineKeyboardButton(text="💬 مشاهده و پاسخ سریع", callback_data=f"catalog:adm:tview:{tid_b62}")],
        [InlineKeyboardButton(text="🎫 فهرست تیکت‌های باز", callback_data="catalog:adm:tlist:open:1")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def process_one_support_notification(bot) -> bool:
    started = perf_counter()
    lease = await _db(claim_support_notification)
    if lease is None:
        return False
    try:
        outcome = await _deliver_support_notification(bot, lease)
    except Exception:
        record_operation("worker.support", started, outcome="error")
        raise
    record_operation("worker.support", started, outcome=outcome)
    return True


async def flush_support_notifications(bot, *, max_batch: int = 8) -> int:
    """Best-effort immediate flush after an in-bot ticket event; transient errors stay queued for retry."""
    processed = 0
    for _ in range(max_batch):
        try:
            worked = await process_one_support_notification(bot)
        except Exception:
            break
        if not worked:
            break
        processed += 1
    return processed


async def _resolve_notification_photo_input(payload: SupportNotificationPayload):
    if payload.attachment_telegram_file_id:
        return payload.attachment_telegram_file_id
    if payload.attachment_image_path:
        path = Path(payload.attachment_image_path)
        try:
            raw = await asyncio.to_thread(path.read_bytes)
        except OSError:
            return None
        if raw:
            return BufferedInputFile(raw, filename=path.name)
    return None


async def _send_notification_to_chat(bot, payload: SupportNotificationPayload, text: str, markup: InlineKeyboardMarkup):
    photo_input = await _resolve_notification_photo_input(payload)
    if photo_input is not None:
        try:
            if len(text) <= 1024:
                return await bot.send_photo(
                    chat_id=payload.chat_id,
                    photo=photo_input,
                    caption=text,
                    reply_markup=markup,
                    parse_mode=None,
                    request_timeout=25,
                )
            await bot.send_photo(
                chat_id=payload.chat_id,
                photo=photo_input,
                caption=f"📎 تصویر پیوست تیکت {payload.ticket_number}",
                parse_mode=None,
                request_timeout=25,
            )
        except TelegramBadRequest:
            # If a Telegram file_id cannot be rendered in the current bot context, still deliver full text!
            pass
    return await bot.send_message(
        chat_id=payload.chat_id,
        text=text,
        reply_markup=markup,
        parse_mode=None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        request_timeout=20,
    )


async def _deliver_support_notification(bot, lease) -> str:
    payload = await _db(load_support_notification, lease)
    if payload is None:
        return "stale"

    text, markup = _format_notification(payload)
    backoff = min(300, 5 * 2 ** min(lease.attempts - 1, 6))
    retry_after = None

    try:
        message = await _send_notification_to_chat(bot, payload, text, markup)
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
            saved = await _db(finish_support_notification, lease, message.message_id)
            return "delivered" if saved else "stale"
        reason = "invalid_response"
    return reason if await _db(fail_support_notification, lease, reason, retry_after=retry_after) else "stale"
