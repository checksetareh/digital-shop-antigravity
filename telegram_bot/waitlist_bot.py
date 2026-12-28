"""Telegram Bot UI for '🔔 موجود شد خبرم کن!' (Back-in-Stock Waitlist) on out-of-stock plans."""

from dataclasses import replace

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, User
from django.core.cache import cache
from django.core.exceptions import ValidationError

from orders.services import get_or_update_customer
from orders.waitlist import (
    is_customer_waiting_for_plan,
    subscribe_back_in_stock,
    unsubscribe_back_in_stock,
)
from .catalog import CatalogMenu, HOME, MAX_OBJECT_ID, _shorten


PREFIX = "catalog:wl:"
SUB_PREFIX = PREFIX + "sub:"
UNSUB_PREFIX = PREFIX + "unsub:"
PRIVATE_NOTICE = "ثبت یادآور موجود شدن محصول فقط در گفت‌وگوی خصوصی با ربات امکان‌پذیر است."
BACK_TTL = 3600


def _summary_back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-waitlist:back:{bot_id}:{telegram_id}:{message_id}"


def _parse_plan_id(data: str, prefix: str) -> int | None:
    if not data.startswith(prefix):
        return None
    raw = data[len(prefix) :]
    if not raw or len(raw) > 19 or not raw.isascii() or not raw.isdecimal():
        return None
    val = int(raw)
    return val if 0 < val <= MAX_OBJECT_ID else None


def decorate_out_of_stock_summary(
    menu: CatalogMenu,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    summary_callback: str,
    flash_notice: str = "",
) -> CatalogMenu:
    """Attach '🔔 موجود شد به من خبر بده' (or unsubscribe toggle) onto out-of-stock private plan summaries."""
    selection = menu.selection
    if selection is None or selection.is_purchasable:
        return menu

    cache.set(_summary_back_key(bot_id, user.id, message_id), summary_callback, BACK_TTL)
    waiting = is_customer_waiting_for_plan(telegram_id=user.id, plan_id=selection.plan_id)

    if waiting:
        btn = InlineKeyboardButton(
            text="🔕 لغو یادآور (در لیست انتظار هستید ✅)",
            callback_data=f"{UNSUB_PREFIX}{selection.plan_id}",
        )
        status_note = "🔔 شما در لیست انتظار این پلن هستید؛ به محض شارژ موجودی در همین گفت‌وگو اطلاع می‌دهیم."
    else:
        btn = InlineKeyboardButton(
            text="🔔 موجود شد به من خبر بده",
            callback_data=f"{SUB_PREFIX}{selection.plan_id}",
        )
        status_note = ""

    extra_blocks = [b for b in (flash_notice, status_note) if b]
    new_text = menu.text
    if extra_blocks:
        new_text = _shorten(f"{menu.text}\n\n" + "\n".join(extra_blocks), 4096)

    new_rows = [[btn], *menu.markup.inline_keyboard]
    return replace(menu, text=new_text, markup=InlineKeyboardMarkup(inline_keyboard=new_rows))


def handle_waitlist_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> tuple[str, str]:
    """Process subscribe / unsubscribe tap and return (summary_callback_to_render, flash_notice)."""
    saved_cb = cache.get(_summary_back_key(bot_id, user.id, message_id))
    customer = get_or_update_customer(
        telegram_id=user.id,
        display_name=user.full_name,
        username=user.username,
    )

    if data.startswith(SUB_PREFIX):
        plan_id = _parse_plan_id(data, SUB_PREFIX)
        fallback_cb = saved_cb if isinstance(saved_cb, str) and saved_cb else (f"catalog:plan:{plan_id}" if plan_id else HOME)
        if plan_id is None:
            return HOME, ""
        try:
            _entry, outcome = subscribe_back_in_stock(customer=customer, plan_id=plan_id)
        except ValidationError as exc:
            return fallback_cb, f"⚠️ {' '.join(exc.messages)}"
        if outcome == "already_in_stock":
            return fallback_cb, "🎉 این محصول هم‌اکنون موجود شده و آمادهٔ خرید است!"
        if outcome == "already_waiting":
            return fallback_cb, "✅ شما از قبل در لیست انتظار این محصول قرار دارید."
        return fallback_cb, "✅ درخواست شما ثبت شد! به محض شارژ موجودی در همین گفت‌وگو خبرتان می‌کنیم."

    if data.startswith(UNSUB_PREFIX):
        plan_id = _parse_plan_id(data, UNSUB_PREFIX)
        fallback_cb = saved_cb if isinstance(saved_cb, str) and saved_cb else (f"catalog:plan:{plan_id}" if plan_id else HOME)
        if plan_id is None:
            return HOME, ""
        removed = unsubscribe_back_in_stock(customer=customer, plan_id=plan_id)
        notice = "🔕 یادآور موجود شدن این پلن لغو شد." if removed else "یادآور فعالی برای این پلن ثبت نبود."
        return fallback_cb, notice

    return HOME, ""
