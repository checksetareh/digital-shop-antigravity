"""Telegram transport for the read-only storefront."""

from aiogram import Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message
from asgiref.sync import sync_to_async
from django.db import DEFAULT_DB_ALIAS, close_old_connections, connections

from .catalog import CATEGORY_SELECTION_PREFIX, render_menu


UNAVAILABLE_MESSAGE = "این پیام در دسترس نیست. برای باز کردن ویترین /start را بفرستید."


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
def read_menu(data: str):
    # The polling worker doesn't pass through Django's HTTP connection lifecycle.
    close_old_connections()
    try:
        return render_menu(data)
    finally:
        close_old_connections()


async def start(message: Message):
    menu = await read_menu("catalog:home")
    await message.answer(menu.text, reply_markup=menu.markup, parse_mode=None)


async def navigate(query: CallbackQuery):
    message = query.message
    alert = None if isinstance(message, Message) else UNAVAILABLE_MESSAGE
    try:
        await query.answer(text=alert, show_alert=bool(alert))
    except TelegramBadRequest as exc:
        detail = exc.message.lower()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise
    if alert is not None:
        return

    menu = await read_menu(query.data)
    try:
        await message.edit_text(menu.text, reply_markup=menu.markup, parse_mode=None)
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
