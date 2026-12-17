"""Telegram transport for the storefront and private customer account."""

import asyncio
from contextlib import nullcontext
from functools import partial
from secrets import randbelow

from aiogram import Dispatcher, F
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message, User
from aiogram.types.update import UpdateTypeLookupError
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections

from config.operations import logger, observe
from catalog.selectors import normalize_product_search
from orders.delivery import request_redelivery
from orders.services import get_credit_balance, get_or_update_customer

from .catalog import (
    ACCOUNT, CATEGORY_SELECTION_PREFIX, HOME, MAX_OBJECT_ID, PURCHASES, RESEND_PREFIX,
    RESULTS, SEARCH, SEARCH_FROM, SEARCH_SELECTION_PREFIX, expired_search, parse_redelivery,
    render_account, render_menu, render_purchases, search_back, search_prompt, search_results,
)
from .menu_threads import MenuThreads
from . import discount_checkout, wallet_checkout, zibal_checkout


UNAVAILABLE_MESSAGE = "این پیام در دسترس نیست. برای باز کردن ویترین /start را بفرستید."
PRIVATE_ACCOUNT_NOTICE = "حساب من را در گفت‌وگوی خصوصی خودتان با ربات باز کنید."
PRIVATE_SEARCH_NOTICE = "برای جست‌وجو، ویترین را در گفت‌وگوی خصوصی ربات باز کن."
SEARCH_TTL = 3600
CHECKOUT_PROGRESS_DELAY = 1.0


def _purchase_callback(data: str) -> bool:
    return data == PURCHASES or data.startswith(PURCHASES + ":")


async def read_menu(data, *, threads, chat_id, owner=None, search=None, wallet_context=None, coupon_input_args=None):
    return await threads.run(
        chat_id,
        _read_menu,
        data,
        owner=owner,
        search=search,
        wallet_context=wallet_context,
        coupon_input_args=coupon_input_args,
    )


def _decorate_private_summary(menu, *, user, bot_id, message_id, summary_callback, flash_notice=""):
    menu, discount_quote = discount_checkout.decorate_summary_with_discount(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
        flash_notice=flash_notice,
    )
    return wallet_checkout.attach_wallet_option(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
        discount_quote=discount_quote,
    )


def _read_menu(data: str, *, owner: User | None = None, search=None, wallet_context=None, coupon_input_args=None):
    # The polling worker doesn't pass through Django's HTTP connection lifecycle.
    close_old_connections()
    try:
        if search is not None:
            return search_results(*search)
        if coupon_input_args is not None:
            raw_text, user, bot_id, chat_id, target_msg_id, plan_id, summary_cb = coupon_input_args
            menu, applied_cb, flash = discount_checkout.apply_typed_coupon(
                raw_text,
                user=user,
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=target_msg_id,
                plan_id=plan_id,
                summary_callback=summary_cb,
            )
            if applied_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=target_msg_id,
                    summary_callback=applied_cb,
                    flash_notice=flash,
                )
            return menu
        if data.startswith(discount_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            menu, redecorate_cb = discount_checkout.handle_discount_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
            if redecorate_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=message_id,
                    summary_callback=redecorate_cb,
                    flash_notice="کد تخفیف حذف شد.",
                )
            return menu
        if data.startswith(wallet_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, button_present = wallet_context
            return wallet_checkout.handle_wallet_callback(
                data,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
                button_present=button_present,
            )
        if owner is not None:
            customer = get_or_update_customer(
                telegram_id=owner.id, display_name=owner.full_name, username=owner.username,
            )
            if data == ACCOUNT:
                return render_account(customer, get_credit_balance(customer))
            if _purchase_callback(data):
                notice = ""
                if data.startswith(RESEND_PREFIX):
                    selection = parse_redelivery(data)
                    if selection:
                        order_id, page, attempt = selection
                        if request_redelivery(customer=customer, order_id=order_id, expected_attempts=attempt):
                            notice = "درخواست دریافت دوباره ثبت شد."
                        data = f"{PURCHASES}:detail:{order_id}:{page}"
                return render_purchases(customer, data, notice=notice)
        menu = render_menu(data)
        if wallet_context is not None and menu.selection is not None:
            user, bot_id, message_id, _ = wallet_context
            menu = _decorate_private_summary(
                menu,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
                summary_callback=data,
            )
        return menu
    finally:
        close_old_connections()


def _own_private_chat(message: Message, user: User | None) -> bool:
    return user is not None and message.chat.type == "private" and message.chat.id == user.id


async def _observe_handler(handler, event, data):
    message = event.message if isinstance(event, CallbackQuery) else event
    # Inline-only callbacks are acknowledged without a catalog read.
    chat_id = message.chat.id if message is not None else event.from_user.id
    data["menu_reader"] = partial(read_menu, threads=data["menu_threads"], chat_id=chat_id)
    if data["handler"].callback is search_input:
        operation = "bot.search"
    elif data["handler"].callback is coupon_input:
        operation = "bot.discount"
    else:
        operation = "bot.start"
    if isinstance(event, CallbackQuery):
        callback = event.data or ""
        if _purchase_callback(callback):
            operation = "bot.purchases"
        elif callback == ACCOUNT:
            operation = "bot.account"
        elif callback.startswith((SEARCH, RESULTS)):
            operation = "bot.search"
        elif callback == HOME:
            operation = "bot.home"
        elif callback.startswith(discount_checkout.PREFIX):
            operation = "bot.discount"
        elif callback.startswith(wallet_checkout.PREFIX):
            operation = "bot.wallet"
        elif callback.startswith(zibal_checkout.PREFIX):
            operation = "bot.zibal"
        elif callback.startswith(("catalog:P", "catalog:S", "catalog:product:", "catalog:plan:", CATEGORY_SELECTION_PREFIX)):
            operation = "bot.selection"
        else:
            operation = "bot.catalog"
    with observe(operation):
        return await handler(event, data)


async def start(message: Message, menu_reader):
    owner = message.from_user if _own_private_chat(message, message.from_user) else None
    if owner:
        cache.delete(_pending_key(message))
        discount_checkout.clear_pending_input(message.bot.id, message.chat.id)
    menu = await menu_reader(HOME, owner=owner)
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


def _pending_key(message):
    return f"store-search:{message.bot.id}:{message.chat.id}:input"


def _results_key(message, target, token):
    return f"store-search:{message.bot.id}:{message.chat.id}:{target}:{token}"


async def pending_search(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(_pending_key(message))
    return {"search_target": pending} if pending else False


async def search_input(message: Message, search_target, menu_reader):
    target, back = search_target
    term = " ".join(message.text.split())
    if not normalize_product_search(term) or len(term) > 200:
        menu = search_prompt(back, invalid=True)
    else:
        cache.delete(_pending_key(message))
        token = 1 + randbelow(MAX_OBJECT_ID)
        cache.set(_results_key(message, target, token), (term, back), SEARCH_TTL)
        menu = await menu_reader(RESULTS, search=(term, token, 1, back))
    await _edit_menu(message.bot, message.chat.id, target, menu)


async def pending_coupon(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(discount_checkout.pending_input_key(message.bot.id, message.chat.id))
    return {"coupon_target": pending} if pending else False


async def coupon_input(message: Message, coupon_target, menu_reader):
    target_message_id, plan_id, summary_callback = coupon_target
    menu = await menu_reader(
        discount_checkout.PREFIX,
        coupon_input_args=(
            message.text,
            message.from_user,
            message.bot.id,
            message.chat.id,
            target_message_id,
            plan_id,
            summary_callback,
        ),
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


def _button_in_message(message, data):
    return bool(message.reply_markup and any(
        button.callback_data == data for row in message.reply_markup.inline_keyboard for button in row
    ))


async def navigate(query: CallbackQuery, menu_reader, sandbox_locks, wallet_locks):
    message = query.message
    data = query.data or ""
    private_page = data == ACCOUNT or _purchase_callback(data)
    search_page = data.startswith((SEARCH, RESULTS, SEARCH_SELECTION_PREFIX))
    wallet_page = data.startswith(wallet_checkout.PREFIX)
    discount_page = data.startswith(discount_checkout.PREFIX)
    notice = None
    if not isinstance(message, Message):
        notice = UNAVAILABLE_MESSAGE
    elif discount_page and not _own_private_chat(message, query.from_user):
        notice = discount_checkout.PRIVATE_NOTICE
    elif wallet_page and not _own_private_chat(message, query.from_user):
        notice = wallet_checkout.PRIVATE_NOTICE
    elif data.startswith(zibal_checkout.PREFIX) and not _own_private_chat(message, query.from_user):
        notice = zibal_checkout.PRIVATE
    elif private_page and not _own_private_chat(message, query.from_user):
        notice = PRIVATE_ACCOUNT_NOTICE
    elif search_page and not _own_private_chat(message, query.from_user):
        notice = PRIVATE_SEARCH_NOTICE
    try:
        await query.answer(text=notice, show_alert=notice is not None)
    except TelegramBadRequest as exc:
        detail = exc.message.lower()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise
        if data.startswith((zibal_checkout.PREFIX, wallet_checkout.PREFIX, discount_checkout.PREFIX)):
            return
        acknowledged = False
    else:
        acknowledged = True
    if notice is not None:
        return

    legacy_checkout = data.startswith(zibal_checkout.PREFIX)
    priced_button = data.startswith(("catalog:S", CATEGORY_SELECTION_PREFIX, SEARCH_SELECTION_PREFIX))
    sandbox = None
    lock = sandbox_locks.get(query.from_user.id)
    if (
        acknowledged and (legacy_checkout or priced_button) and _button_in_message(message, data)
        and _own_private_chat(message, query.from_user) and not query.from_user.is_bot
        and message.from_user and message.from_user.is_bot and message.from_user.id == query.bot.id
        and zibal_checkout.enabled_for(query.bot.id, query.from_user.id)
    ):
        sandbox = zibal_checkout.SandboxMenu(query.bot.id, query.from_user.id, message.message_id, message.date)
        lock = sandbox_locks.setdefault(query.from_user.id, asyncio.Lock())
    if wallet_page and acknowledged and _own_private_chat(message, query.from_user) and not query.from_user.is_bot:
        lock = wallet_locks.setdefault(query.from_user.id, asyncio.Lock())
    # Keep Back/Home behind an in-flight checkout edit for this tester.
    async with lock if lock is not None else nullcontext():
        if legacy_checkout:
            if sandbox:
                menu = await asyncio.to_thread(sandbox.status, data)
                await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
            return
        await _navigate_menu(query, menu_reader, sandbox=sandbox)


async def _navigate_menu(query, menu_reader, *, sandbox=None):
    message = query.message
    data = query.data or ""
    if _own_private_chat(message, query.from_user):
        pending = cache.get(_pending_key(message))
        if (pending and pending[0] == message.message_id) or data.startswith(discount_checkout.ASK_PREFIX):
            cache.delete(_pending_key(message))
        pending_disc = cache.get(discount_checkout.pending_input_key(query.bot.id, message.chat.id))
        if pending_disc and pending_disc[0] == message.message_id and not data.startswith(discount_checkout.ASK_PREFIX):
            discount_checkout.clear_pending_input(query.bot.id, message.chat.id)
    if data == SEARCH or data.startswith(SEARCH_FROM):
        discount_checkout.clear_pending_input(query.bot.id, message.chat.id)
        back = search_back(data)
        cache.set(_pending_key(message), (message.message_id, back), SEARCH_TTL)
        menu = search_prompt(back)
    elif data.startswith(RESULTS):
        fields = data[len(RESULTS):].split(":")
        menu = expired_search()
        if len(fields) == 2 and all(v.isascii() and v.isdecimal() and len(v) <= 19 for v in fields):
            token, page = map(int, fields)
            saved = cache.get(_results_key(message, message.message_id, token))
            if saved and 0 < page <= MAX_OBJECT_ID:
                term, back = saved
                menu = await menu_reader(data, search=(term, token, page, back))
    elif data == ACCOUNT or _purchase_callback(data):
        menu = await menu_reader(data, owner=query.from_user)
    else:
        wallet_ctx = None
        if (
            _own_private_chat(message, query.from_user)
            and not query.from_user.is_bot
            and message.from_user
            and message.from_user.is_bot
            and message.from_user.id == query.bot.id
        ):
            wallet_ctx = (
                query.from_user,
                query.bot.id,
                message.message_id,
                _button_in_message(message, data),
            )
        menu = await menu_reader(data, wallet_context=wallet_ctx)
    if (sandbox and menu.selection and menu.selection.quoted_price is not None
            and menu.selection.plan_id == settings.ZIBAL_SANDBOX_PLAN_ID):
        menu = await _prepare_summary(query, menu, sandbox)
    await _edit_menu(query.bot, message.chat.id, message.message_id, menu)


async def _prepare_summary(query, menu, sandbox):
    # Keep the gateway off the catalog reader pool. Fast and already saved links need just the final edit.
    checkout = asyncio.create_task(asyncio.to_thread(sandbox.prepare, menu))
    try:
        done, _ = await asyncio.wait((checkout,), timeout=CHECKOUT_PROGRESS_DELAY)
        if not done:
            progress = zibal_checkout.summary_notice(menu, "در حال آماده‌کردن لینک آزمایشی…")
            await _edit_menu(query.bot, query.message.chat.id, query.message.message_id, progress)
    finally:
        # Finish the in-flight checkout before releasing the tester's lock, even if the progress edit fails.
        summary = await checkout
    return summary


async def _edit_menu(bot, chat_id, message_id, menu):
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=menu.text,
                                    entities=menu.entities, reply_markup=menu.markup, parse_mode=None)
    except TelegramBadRequest as exc:
        # Repeated taps and old, uneditable messages need no further Telegram request.
        detail = exc.message.lower()
        if not any(reason in detail for reason in (
            "message is not modified", "message to edit not found",
            "message can't be edited", "no text in the message to edit",
        )):
            raise


def create_dispatcher() -> Dispatcher:
    threads = MenuThreads()
    threads.open()  # Executors acquire threads and database connections on first use.
    dispatcher = Dispatcher(disable_fsm=True, menu_threads=threads, sandbox_locks={}, wallet_locks={})
    dispatcher.message.middleware(_observe_handler)
    dispatcher.callback_query.middleware(_observe_handler)

    @dispatcher.update.outer_middleware()
    async def ignore_unknown_update(handler, event, data):
        # aiogram's fallback RuntimeWarning embeds the entire unrecognized Update.
        try:
            event.event_type
        except UpdateTypeLookupError:
            logger.warning("event=telegram.unknown_update outcome=rejected")
            return UNHANDLED
        return await handler(event, data)

    @dispatcher.startup()
    async def open_catalog():
        threads.open()

    @dispatcher.shutdown()
    async def close_catalog():
        await threads.close()

    dispatcher.message.register(start, CommandStart())
    dispatcher.message.register(search_input, F.text, pending_search)
    dispatcher.message.register(coupon_input, F.text, pending_coupon)
    dispatcher.callback_query.register(navigate, F.data.startswith(("catalog:", CATEGORY_SELECTION_PREFIX, SEARCH_SELECTION_PREFIX)))
    return dispatcher
