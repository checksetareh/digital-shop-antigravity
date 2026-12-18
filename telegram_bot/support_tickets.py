"""Interactive two-way Telegram support tickets for customers and authorized bot admins."""

import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.signing import b62_decode, b62_encode
from django.utils import formats, timezone

from catalog.selectors import get_storefront_config
from orders.models import Customer, Order, SupportMessage, SupportTicket
from orders.services import get_or_update_customer
from orders.support import (
    add_customer_ticket_reply,
    close_support_ticket,
    create_support_ticket,
    reopen_support_ticket,
    reply_to_support_ticket,
)
from .catalog import (
    ACCOUNT,
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    PURCHASES,
    _button,
    _message,
    _number,
    _shorten,
    _text_length,
    render_zibal_notice,
)


PREFIX = "catalog:t:"
HOME_CALLBACK = PREFIX + "home"
LIST_PREFIX = PREFIX + "list:"
NEW_CALLBACK = PREFIX + "new"
CATEGORY_PREFIX = PREFIX + "cat:"
ORDER_PREFIX = PREFIX + "ord:"
VIEW_PREFIX = PREFIX + "view:"
REPLY_PREFIX = PREFIX + "rep:"
CLOSE_PREFIX = PREFIX + "cls:"

ADMIN_LIST_PREFIX = "catalog:adm:tlist:"
ADMIN_VIEW_PREFIX = "catalog:adm:tview:"
ADMIN_REPLY_PREFIX = "catalog:adm:trep:"
ADMIN_CLOSE_PREFIX = "catalog:adm:tcls:"
ADMIN_REOPEN_PREFIX = "catalog:adm:trop:"

PRIVATE_NOTICE = "تیکت‌های پشتیبانی فقط در گفت‌وگوی خصوصی خودتان با ربات در دسترس است."
STALE_NOTICE = "این دکمه منقضی شده است. فهرست تیکت‌ها را دوباره باز کنید."
TICKETS_PER_PAGE = 5
INPUT_TTL = 3600
_B62_RE = re.compile(r"[0-9A-Za-z]{1,11}")

_STATUS_ICON = {
    SupportTicket.Status.OPEN: "🟡",
    SupportTicket.Status.ANSWERED: "🟢",
    SupportTicket.Status.CLOSED: "⚪",
}


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-ticket:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def _decode_id(raw: str) -> int | None:
    if not _B62_RE.fullmatch(raw):
        return None
    val = b62_decode(raw)
    return val if 0 < val <= MAX_OBJECT_ID else None


def _short_dt(value) -> str:
    return formats.date_format(timezone.localtime(value), "DATETIME_FORMAT")


def _format_thread_messages(ticket: SupportTicket, *, for_admin: bool) -> str:
    recent = list(ticket.messages.select_related("author_staff").order_by("-created_at", "-pk")[:8])
    recent.reverse()
    blocks = []
    for m in recent:
        stamp = _short_dt(m.created_at)
        if m.sender == SupportMessage.Sender.CUSTOMER:
            who = f"👤 مشتری ({' '.join(ticket.customer.display_name.split())})" if for_admin else "👤 شما"
        else:
            who = "👨‍💻 پشتیبانی"
        blocks.append(f"{who} · {stamp}\n{_shorten(m.body, 350)}")
    return "\n\n".join(blocks) if blocks else "هنوز پیامی ثبت نشده است."


# ---------------------------------------------------------------------------
# Customer Support Ticket Views & Actions
# ---------------------------------------------------------------------------


def render_customer_tickets_hub(customer: Customer, *, page_num: int = 1, notice: str = "") -> CatalogMenu:
    if not get_storefront_config().support_tickets_enabled:
        return render_zibal_notice("سیستم تیکت پشتیبانی در حال حاضر فعال نیست.", ACCOUNT)

    qs = SupportTicket.objects.filter(customer=customer).order_by("-last_message_at", "-pk")
    paginator = Paginator(qs, TICKETS_PER_PAGE)
    page = paginator.get_page(max(1, page_num))

    title = "🎫 تیکت‌های پشتیبانی من"
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ ثبت تیکت جدید", callback_data=NEW_CALLBACK)]
    ]

    if page.object_list:
        lines = []
        for t in page.object_list:
            icon = _STATUS_ICON.get(t.status, "•")
            lines.append(f"{icon} {t.number} · {_shorten(t.subject, 55)}\nوضعیت: {t.get_status_display()}")
            btn_label = f"{icon} {t.number} · {_shorten(t.subject, 30)}"
            rows.append([InlineKeyboardButton(text=btn_label, callback_data=f"{VIEW_PREFIX}{b62_encode(t.pk)}")])
        body = "\n\n".join(lines)
        if paginator.num_pages > 1:
            body += f"\n\nصفحهٔ {_number(page.number)} از {_number(paginator.num_pages)}"
    else:
        body = "هنوز تیکت پشتیبانی ثبت نکرده‌اید. برای ارسال سؤال یا پیگیری خرید، روی «➕ ثبت تیکت جدید» بزنید."

    nav_page = []
    if page.has_previous():
        nav_page.append(_button("قبلی", f"{LIST_PREFIX}{page.previous_page_number()}"))
    if page.has_next():
        nav_page.append(_button("بعدی", f"{LIST_PREFIX}{page.next_page_number()}"))
    if nav_page:
        rows.append(nav_page)

    rows.append([_button("👤 حساب من", ACCOUNT), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_customer_topic_picker() -> CatalogMenu:
    title = "➕ انتخاب موضوع تیکت جدید"
    guide = "موضوع درخواست خود را انتخاب کنید تا کارشناسان سریع‌تر بررسی نمایند:"
    rows = [
        [InlineKeyboardButton(text="📦 پیگیری سفارش و تحویل", callback_data=f"{CATEGORY_PREFIX}order")],
        [InlineKeyboardButton(text="💳 پرداخت و شارژ کیف‌پول", callback_data=f"{CATEGORY_PREFIX}payment")],
        [InlineKeyboardButton(text="🛍️ مشاوره پیش از خرید", callback_data=f"{CATEGORY_PREFIX}pre_sale")],
        [InlineKeyboardButton(text="💬 سایر موارد", callback_data=f"{CATEGORY_PREFIX}other")],
        [_button("↩️ فهرست تیکت‌ها", HOME_CALLBACK), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_ticket_text_prompt(
    *,
    title: str,
    prompt: str,
    cancel_callback: str,
    error_notice: str = "",
) -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[_button("↩️ انصراف و بازگشت", cancel_callback), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_customer_ticket_detail(ticket: SupportTicket, *, notice: str = "") -> CatalogMenu:
    icon = _STATUS_ICON.get(ticket.status, "🎫")
    title = f"{icon} تیکت {ticket.number}"
    meta_lines = [
        f"عنوان · {ticket.subject}",
        f"موضوع · {ticket.get_category_display()}",
        f"وضعیت · {ticket.get_status_display()}",
    ]
    if ticket.order_id:
        meta_lines.append(f"سفارش مرتبط · {ticket.order.number}")

    thread_text = _format_thread_messages(ticket, for_admin=False)
    rows: list[list[InlineKeyboardButton]] = []
    tid_b62 = b62_encode(ticket.pk)
    if ticket.status != SupportTicket.Status.CLOSED:
        rows.append([InlineKeyboardButton(text="✍️ ارسال پیام جدید در این تیکت", callback_data=f"{REPLY_PREFIX}{tid_b62}")])
        rows.append([InlineKeyboardButton(text="✅ بستن تیکت", callback_data=f"{CLOSE_PREFIX}{tid_b62}")])
    else:
        rows.append([InlineKeyboardButton(text="➕ ثبت تیکت جدید", callback_data=NEW_CALLBACK)])
    rows.append([_button("↩️ فهرست تیکت‌ها", HOME_CALLBACK), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, notice, "\n".join(meta_lines), thread_text),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def handle_customer_ticket_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    if not get_storefront_config().support_tickets_enabled and not data.startswith((VIEW_PREFIX, CLOSE_PREFIX)):
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("سیستم تیکت پشتیبانی در حال حاضر فعال نیست.", ACCOUNT)

    if data == HOME_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        return render_customer_tickets_hub(customer, page_num=1)

    if data.startswith(LIST_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_page = data[len(LIST_PREFIX):]
        page_num = int(raw_page) if raw_page.isascii() and raw_page.isdecimal() and len(raw_page) <= 6 else 1
        return render_customer_tickets_hub(customer, page_num=page_num)

    if data == NEW_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        return render_customer_topic_picker()

    if data.startswith(CATEGORY_PREFIX):
        cat = data[len(CATEGORY_PREFIX):]
        if cat not in SupportTicket.Category.values:
            return render_customer_topic_picker()
        cat_label = dict(SupportTicket.Category.choices)[cat]
        cache.set(pending_input_key(bot_id, chat_id), ("customer_new", message_id, cat, None), INPUT_TTL)
        return render_ticket_text_prompt(
            title=f"✍️ ثبت تیکت جدید ({cat_label})",
            prompt="متن کامل سؤال یا مشکل خود را در یک پیام در همین گفت‌وگو بنویسید و ارسال کنید:",
            cancel_callback=NEW_CALLBACK,
        )

    if data.startswith(ORDER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        order_id = _decode_id(data[len(ORDER_PREFIX):])
        order = Order.objects.filter(pk=order_id, customer=customer).first() if order_id else None
        if order is None:
            return render_zibal_notice("این سفارش در دسترس نیست.", PURCHASES)
        existing_active = (
            SupportTicket.objects.select_related("order")
            .filter(customer=customer, order=order)
            .exclude(status=SupportTicket.Status.CLOSED)
            .order_by("-pk")
            .first()
        )
        if existing_active is not None:
            return render_customer_ticket_detail(
                existing_active,
                notice="ℹ️ یک تیکت فعال برای این سفارش وجود دارد. می‌توانید در همین تیکت پیام تازه بفرستید.",
            )
        cache.set(pending_input_key(bot_id, chat_id), ("customer_new", message_id, "order", order.pk), INPUT_TTL)
        return render_ticket_text_prompt(
            title="🎫 ثبت تیکت پیگیری سفارش",
            prompt=(
                f"شمارهٔ سفارش · {order.number}\n"
                f"محصول · {' '.join(order.product_name.split())}\n\n"
                f"لطفاً سؤال یا مشکل مربوط به این سفارش را در همین گفت‌وگو بنویسید:"
            ),
            cancel_callback=f"{PURCHASES}:detail:{order.pk}:1",
        )

    if data.startswith(VIEW_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(VIEW_PREFIX):])
        ticket = (
            SupportTicket.objects.select_related("order", "customer")
            .filter(pk=ticket_id, customer=customer)
            .first()
            if ticket_id
            else None
        )
        if ticket is None:
            return render_zibal_notice("این تیکت یافت نشد.", HOME_CALLBACK)
        return render_customer_ticket_detail(ticket)

    if data.startswith(REPLY_PREFIX):
        ticket_id = _decode_id(data[len(REPLY_PREFIX):])
        ticket = (
            SupportTicket.objects.filter(pk=ticket_id, customer=customer).first()
            if ticket_id
            else None
        )
        if ticket is None:
            return render_zibal_notice("این تیکت یافت نشد.", HOME_CALLBACK)
        if ticket.status == SupportTicket.Status.CLOSED:
            return render_customer_ticket_detail(ticket, notice="این تیکت بسته شده است.")
        cache.set(pending_input_key(bot_id, chat_id), ("customer_reply", message_id, "", ticket.pk), INPUT_TTL)
        return render_ticket_text_prompt(
            title=f"✍️ ارسال پیام در تیکت {ticket.number}",
            prompt="پیام جدید خود را برای پشتیبانی در همین گفت‌وگو بنویسید:",
            cancel_callback=f"{VIEW_PREFIX}{b62_encode(ticket.pk)}",
        )

    if data.startswith(CLOSE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(CLOSE_PREFIX):])
        if ticket_id is None:
            return render_zibal_notice(STALE_NOTICE, HOME_CALLBACK)
        try:
            closed = close_support_ticket(ticket_id=ticket_id, customer=customer)
            closed = SupportTicket.objects.select_related("order", "customer").get(pk=closed.pk)
            return render_customer_ticket_detail(closed, notice="✅ این تیکت بسته شد.")
        except ValidationError as exc:
            return render_zibal_notice(" ".join(exc.messages), HOME_CALLBACK)

    return render_customer_tickets_hub(customer)


# ---------------------------------------------------------------------------
# In-Bot Admin Ticket Management Views & Actions
# ---------------------------------------------------------------------------


def render_admin_tickets_list(*, filter_mode: str = "open", page_num: int = 1, notice: str = "") -> CatalogMenu:
    mode = "all" if filter_mode == "all" else "open"
    qs = SupportTicket.objects.select_related("customer", "order").order_by("-last_message_at", "-pk")
    if mode == "open":
        qs = qs.filter(status=SupportTicket.Status.OPEN)

    paginator = Paginator(qs, TICKETS_PER_PAGE)
    page = paginator.get_page(max(1, page_num))
    open_total = SupportTicket.objects.filter(status=SupportTicket.Status.OPEN).count()

    title = (
        f"🎫 تیکت‌های منتظر پاسخ ({_number(open_total)})"
        if mode == "open"
        else "🎫 همهٔ تیکت‌های پشتیبانی"
    )
    filter_row = [
        InlineKeyboardButton(
            text=(f"✅ منتظر پاسخ ({_number(open_total)})" if mode == "open" else f"🟡 منتظر پاسخ ({_number(open_total)})"),
            callback_data=f"{ADMIN_LIST_PREFIX}open:1",
        ),
        InlineKeyboardButton(
            text=("✅ همهٔ تیکت‌ها" if mode == "all" else "📋 همهٔ تیکت‌ها"),
            callback_data=f"{ADMIN_LIST_PREFIX}all:1",
        ),
    ]
    rows: list[list[InlineKeyboardButton]] = [filter_row]

    if page.object_list:
        lines = []
        for t in page.object_list:
            icon = _STATUS_ICON.get(t.status, "•")
            cname = " ".join(t.customer.display_name.split())
            lines.append(f"{icon} {t.number} · {_shorten(cname, 28)}\nعنوان: {_shorten(t.subject, 60)}")
            btn_label = f"{icon} {t.number} · {_shorten(cname, 16)} · {_shorten(t.subject, 20)}"
            rows.append([InlineKeyboardButton(text=btn_label, callback_data=f"{ADMIN_VIEW_PREFIX}{b62_encode(t.pk)}")])
        body = "\n\n".join(lines)
        if paginator.num_pages > 1:
            body += f"\n\nصفحهٔ {_number(page.number)} از {_number(paginator.num_pages)}"
    else:
        body = "هیچ تیکت منتظر پاسخی وجود ندارد. 🎉" if mode == "open" else "هنوز هیچ تیکتی در سیستم ثبت نشده است."

    nav_page = []
    if page.has_previous():
        nav_page.append(_button("قبلی", f"{ADMIN_LIST_PREFIX}{mode}:{page.previous_page_number()}"))
    if page.has_next():
        nav_page.append(_button("بعدی", f"{ADMIN_LIST_PREFIX}{mode}:{page.next_page_number()}"))
    if nav_page:
        rows.append(nav_page)

    rows.append([InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_ticket_detail(ticket: SupportTicket, *, notice: str = "") -> CatalogMenu:
    icon = _STATUS_ICON.get(ticket.status, "🎫")
    title = f"👨‍💻 مدیریت تیکت {ticket.number}"
    uname = f" (@{ticket.customer.username})" if ticket.customer.username else ""
    meta_lines = [
        f"مشتری · {' '.join(ticket.customer.display_name.split())}{uname}",
        f"شناسهٔ تلگرام · {ticket.customer.telegram_id}",
        f"عنوان · {ticket.subject}",
        f"موضوع · {ticket.get_category_display()}",
        f"وضعیت · {icon} {ticket.get_status_display()}",
    ]
    if ticket.order_id:
        meta_lines.append(f"سفارش مرتبط · {ticket.order.number}")

    thread_text = _format_thread_messages(ticket, for_admin=True)
    tid_b62 = b62_encode(ticket.pk)
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="✍️ ارسال پاسخ پشتیبانی به مشتری", callback_data=f"{ADMIN_REPLY_PREFIX}{tid_b62}")],
    ]
    if ticket.status != SupportTicket.Status.CLOSED:
        rows.append([InlineKeyboardButton(text="🔒 بستن تیکت", callback_data=f"{ADMIN_CLOSE_PREFIX}{tid_b62}")])
    else:
        rows.append([InlineKeyboardButton(text="🔓 بازگشایی تیکت", callback_data=f"{ADMIN_REOPEN_PREFIX}{tid_b62}")])
    rows.append([
        InlineKeyboardButton(text="↩️ فهرست تیکت‌ها", callback_data=f"{ADMIN_LIST_PREFIX}open:1"),
        InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, notice, "\n".join(meta_lines), thread_text),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def handle_admin_ticket_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data.startswith(ADMIN_LIST_PREFIX):
        clear_pending_input(bot_id, chat_id)
        parts = data[len(ADMIN_LIST_PREFIX):].split(":")
        mode = parts[0] if parts else "open"
        raw_page = parts[1] if len(parts) > 1 else "1"
        page_num = int(raw_page) if raw_page.isascii() and raw_page.isdecimal() and len(raw_page) <= 6 else 1
        return render_admin_tickets_list(filter_mode=mode, page_num=page_num)

    if data.startswith(ADMIN_VIEW_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(ADMIN_VIEW_PREFIX):])
        ticket = (
            SupportTicket.objects.select_related("customer", "order").filter(pk=ticket_id).first()
            if ticket_id
            else None
        )
        if ticket is None:
            return render_admin_tickets_list(notice="این تیکت یافت نشد.")
        return render_admin_ticket_detail(ticket)

    if data.startswith(ADMIN_REPLY_PREFIX):
        ticket_id = _decode_id(data[len(ADMIN_REPLY_PREFIX):])
        ticket = SupportTicket.objects.select_related("customer").filter(pk=ticket_id).first() if ticket_id else None
        if ticket is None:
            return render_admin_tickets_list(notice="این تیکت یافت نشد.")
        cache.set(pending_input_key(bot_id, chat_id), ("admin_reply", message_id, "", ticket.pk), INPUT_TTL)
        return render_ticket_text_prompt(
            title=f"👨‍💻 پاسخ پشتیبانی به تیکت {ticket.number}",
            prompt=(
                f"مشتری · {' '.join(ticket.customer.display_name.split())}\n"
                f"عنوان · {ticket.subject}\n\n"
                f"متن پاسخ خود را بنویسید؛ بلافاصله برای مشتری در تلگرام ارسال خواهد شد:"
            ),
            cancel_callback=f"{ADMIN_VIEW_PREFIX}{b62_encode(ticket.pk)}",
        )

    if data.startswith(ADMIN_CLOSE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(ADMIN_CLOSE_PREFIX):])
        if ticket_id is None:
            return render_admin_tickets_list()
        closed = close_support_ticket(ticket_id=ticket_id)
        closed = SupportTicket.objects.select_related("customer", "order").get(pk=closed.pk)
        return render_admin_ticket_detail(closed, notice="🔒 تیکت بسته شد.")

    if data.startswith(ADMIN_REOPEN_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(ADMIN_REOPEN_PREFIX):])
        if ticket_id is None:
            return render_admin_tickets_list()
        reopened = reopen_support_ticket(ticket_id=ticket_id)
        reopened = SupportTicket.objects.select_related("customer", "order").get(pk=reopened.pk)
        return render_admin_ticket_detail(reopened, notice="🔓 تیکت بازگشایی شد.")

    return render_admin_tickets_list()


# ---------------------------------------------------------------------------
# Unified Text Input Processor (Customer New, Customer Reply, Admin Reply)
# ---------------------------------------------------------------------------


def apply_typed_ticket_message(
    raw_text: str,
    *,
    pending_state: tuple,
    user: User,
    bot_id: int,
    chat_id: int,
    is_admin: bool,
) -> CatalogMenu:
    mode, _target_msg_id, category, ref_id = pending_state

    if mode == "admin_reply":
        if not is_admin:
            clear_pending_input(bot_id, chat_id)
            return render_zibal_notice("شما مجوز ارسال پاسخ پشتیبانی ندارید.", HOME)
        ticket = SupportTicket.objects.select_related("customer", "order").filter(pk=ref_id).first()
        if ticket is None:
            clear_pending_input(bot_id, chat_id)
            return render_admin_tickets_list(notice="این تیکت یافت نشد.")
        try:
            updated, _ = reply_to_support_ticket(
                ticket_id=ticket.pk,
                body=raw_text,
                author_telegram_id=user.id,
                close_ticket=False,
            )
        except ValidationError as exc:
            return render_ticket_text_prompt(
                title=f"👨‍💻 پاسخ پشتیبانی به تیکت {ticket.number}",
                prompt="متن پاسخ خود را اصلاح و دوباره ارسال کنید:",
                cancel_callback=f"{ADMIN_VIEW_PREFIX}{b62_encode(ticket.pk)}",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_input(bot_id, chat_id)
        updated = SupportTicket.objects.select_related("customer", "order").get(pk=updated.pk)
        return render_admin_ticket_detail(updated, notice="✅ پاسخ شما ثبت و برای مشتری ارسال شد.")

    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )

    if mode == "customer_new":
        order = Order.objects.filter(pk=ref_id, customer=customer).first() if ref_id else None
        cancel_cb = f"{PURCHASES}:detail:{order.pk}:1" if order else NEW_CALLBACK
        try:
            ticket, _ = create_support_ticket(
                customer=customer,
                body=raw_text,
                category=category or SupportTicket.Category.OTHER,
                order=order,
            )
        except ValidationError as exc:
            return render_ticket_text_prompt(
                title="✍️ ثبت تیکت جدید",
                prompt="متن پیام خود را اصلاح و دوباره ارسال کنید:",
                cancel_callback=cancel_cb,
                error_notice=" ".join(exc.messages),
            )
        clear_pending_input(bot_id, chat_id)
        ticket = SupportTicket.objects.select_related("order", "customer").get(pk=ticket.pk)
        return render_customer_ticket_detail(
            ticket,
            notice=f"✅ تیکت شما با شمارهٔ {ticket.number} ثبت شد. به‌محض پاسخ کارشناسان در همین گفت‌وگو به شما اطلاع داده می‌شود.",
        )

    if mode == "customer_reply":
        ticket = SupportTicket.objects.select_related("order", "customer").filter(pk=ref_id, customer=customer).first()
        if ticket is None:
            clear_pending_input(bot_id, chat_id)
            return render_customer_tickets_hub(customer, notice="تیکت مورد نظر یافت نشد.")
        try:
            updated, _ = add_customer_ticket_reply(
                customer=customer,
                ticket_id=ticket.pk,
                body=raw_text,
            )
        except ValidationError as exc:
            return render_ticket_text_prompt(
                title=f"✍️ ارسال پیام در تیکت {ticket.number}",
                prompt="متن پیام خود را اصلاح و دوباره ارسال کنید:",
                cancel_callback=f"{VIEW_PREFIX}{b62_encode(ticket.pk)}",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_input(bot_id, chat_id)
        updated = SupportTicket.objects.select_related("order", "customer").get(pk=updated.pk)
        return render_customer_ticket_detail(
            updated,
            notice="✅ پیام شما ثبت و برای تیم پشتیبانی ارسال شد.",
        )

    clear_pending_input(bot_id, chat_id)
    return render_customer_tickets_hub(customer)
