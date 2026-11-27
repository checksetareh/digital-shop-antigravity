"""Telegram transport for the storefront and private customer account."""

from aiogram import Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message, User
from asgiref.sync import sync_to_async
from django.db import DEFAULT_DB_ALIAS, close_old_connections, connections

from orders.services import get_credit_balance, get_or_update_customer

from .catalog import (
    ACCOUNT, CATEGORY_SELECTION_PREFIX, HOME, PURCHASES,
    render_account, render_menu, render_purchases,
)


UNAVAILABLE_MESSAGE = "این پیام در دسترس نیست. برای باز کردن ویترین /start را بفرستید."
PRIVATE_ACCOUNT_NOTICE = "حساب من را در گفت‌وگوی خصوصی خودتان با ربات باز کنید."


def _purchase_callback(data: str) -> bool:
    return data == PURCHASES or data.startswith(PURCHASES + ":")


@sync_to_async
def _configure_worker_connection():
    # The ORM worker has its own thread-local wrapper. Keep Django's web settings separate.
    db = connections[DEFAULT_DB_ALIAS]
    db.settings_dict = {**db.settings_dict, "CONN_MAX_AGE": 60, "CONN_HEALTH_CHECKS": True}


@sync_to_async
def _close_worker_connection():
    db = connections[DEFAULT_DB_ALIAS]
    db.close()
    db.settings_dict = connections.settings[DEFAULT_DB_ALIAS]


@sync_to_async
def read_menu(data: str, *, owner: User | None = None):
    # The polling worker doesn't pass through Django's HTTP connection lifecycle.
    close_old_connections()
    try:
        if owner is not None:
            customer = get_or_update_customer(
                telegram_id=owner.id, display_name=owner.full_name, username=owner.username,
            )
            if data == ACCOUNT:
                return render_account(customer, get_credit_balance(customer))
            if _purchase_callback(data):
                return render_purchases(customer, data)
        return render_menu(data)
    finally:
        close_old_connections()


def _own_private_chat(message: Message, user: User | None) -> bool:
    return user is not None and message.chat.type == "private" and message.chat.id == user.id


async def start(message: Message):
    owner = message.from_user if _own_private_chat(message, message.from_user) else None
    menu = await read_menu(HOME, owner=owner)
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def navigate(query: CallbackQuery):
    message = query.message
    data = query.data or ""
    private_page = data == ACCOUNT or _purchase_callback(data)
    notice = None
    if not isinstance(message, Message):
        notice = UNAVAILABLE_MESSAGE
    elif private_page and not _own_private_chat(message, query.from_user):
        notice = PRIVATE_ACCOUNT_NOTICE
    try:
        await query.answer(text=notice, show_alert=notice is not None)
    except TelegramBadRequest as exc:
        detail = exc.message.lower()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise
    if notice is not None:
        return

    if private_page:
        menu = await read_menu(data, owner=query.from_user)
    else:
        menu = await read_menu(data)
    try:
        await message.edit_text(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)
    except TelegramBadRequest as exc:
        # Repeated taps and old, uneditable messages need no further Telegram request.
        detail = exc.message.lower()
        if not any(reason in detail for reason in (
            "message is not modified", "message to edit not found",
            "message can't be edited", "no text in the message to edit",
        )):
            raise


def create_dispatcher() -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)

    @dispatcher.startup()
    async def open_catalog():
        await _configure_worker_connection()

    @dispatcher.shutdown()
    async def close_catalog():
        await _close_worker_connection()

    dispatcher.message.register(start, CommandStart())
    dispatcher.callback_query.register(navigate, F.data.startswith(("catalog:", CATEGORY_SELECTION_PREFIX)))
    return dispatcher
