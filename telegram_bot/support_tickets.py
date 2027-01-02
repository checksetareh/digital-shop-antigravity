"""Interactive two-way Telegram support tickets for customers and authorized bot admins."""

import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.signing import b62_decode, b62_encode
from django.utils import formats, timezone

from catalog.models import SupportFaqItem
from catalog.selectors import get_active_support_faqs, get_storefront_config
from orders.models import Customer, Order, SupportMessage, SupportTicket
from orders.services import get_or_update_customer
from orders.support import (
    PHOTO_ONLY_PLACEHOLDER_BODY,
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
NEW_DIRECT_CALLBACK = PREFIX + "newd"
FAQ_LIST_CALLBACK = PREFIX + "faq"
FAQ_VIEW_PREFIX = PREFIX + "faqv:"
CATEGORY_PREFIX = PREFIX + "cat:"
ORDER_PREFIX = PREFIX + "ord:"
WARRANTY_PREFIX = PREFIX + "war:"
WARRANTY_DIRECT_PREFIX = PREFIX + "ward:"
VIEW_PREFIX = PREFIX + "view:"
VIEW_PHOTOS_PREFIX = PREFIX + "imgs:"
REPLY_PREFIX = PREFIX + "rep:"
CLOSE_PREFIX = PREFIX + "cls:"

ADMIN_LIST_PREFIX = "catalog:adm:tlist:"
ADMIN_VIEW_PREFIX = "catalog:adm:tview:"
ADMIN_VIEW_PHOTOS_PREFIX = "catalog:adm:timgs:"
ADMIN_REPLY_PREFIX = "catalog:adm:trep:"
ADMIN_CLOSE_PREFIX = "catalog:adm:tcls:"
ADMIN_REOPEN_PREFIX = "catalog:adm:trop:"
ADMIN_WARRANTY_ASK_PREFIX = "catalog:adm:twar:"
ADMIN_WARRANTY_TOGGLE_UNIT_PREFIX = "catalog:adm:twaru:"
ADMIN_WARRANTY_SELECT_ALL_PREFIX = "catalog:adm:twara:"
ADMIN_WARRANTY_CONFIRM_PREFIX = "catalog:adm:twarc:"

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


def warranty_selection_key(bot_id: int, chat_id: int, ticket_id: int) -> str:
    return f"store-ticket:warsel:{bot_id}:{chat_id}:{ticket_id}"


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
        msg_body = _shorten(m.body, 350)
        if m.has_attachment and m.body != PHOTO_ONLY_PLACEHOLDER_BODY:
            msg_body = f"🖼️ [تصویر پیوست]\n{msg_body}"
        blocks.append(f"{who} · {stamp}\n{msg_body}")
    return "\n\n".join(blocks) if blocks else "هنوز پیامی ثبت نشده است."


def _ticket_attachments_count(ticket: SupportTicket) -> int:
    return (
        ticket.messages.exclude(attachment_telegram_file_id="", attachment_image="")
        .exclude(attachment_telegram_file_id="", attachment_image__isnull=True)
        .count()
    )


def load_ticket_attachments_for_chat(
    ticket_id: int,
    *,
    customer_telegram_id: int | None = None,
    for_admin: bool = False,
) -> tuple[SupportTicket | None, list[dict]]:
    qs = SupportTicket.objects.select_related("customer", "order").filter(pk=ticket_id)
    if not for_admin:
        if not customer_telegram_id:
            return None, []
        qs = qs.filter(customer__telegram_id=customer_telegram_id)
    ticket = qs.first()
    if ticket is None:
        return None, []
    msgs = list(ticket.messages.order_by("created_at", "pk"))
    attachments = []
    for m in msgs:
        if not m.has_attachment:
            continue
        who = "مشتری" if m.sender == SupportMessage.Sender.CUSTOMER else "پشتیبانی"
        local_path = ""
        if m.attachment_image:
            try:
                local_path = m.attachment_image.path
            except (ValueError, NotImplementedError, OSError):
                local_path = ""
        caption_body = "" if m.body == PHOTO_ONLY_PLACEHOLDER_BODY else _shorten(m.body, 750)
        caption = f"📎 تصویر پیوست تیکت {ticket.number} ({who} · {_short_dt(m.created_at)})"
        if caption_body:
            caption = f"{caption}\n{caption_body}"
        attachments.append(
            {
                "telegram_file_id": (m.attachment_telegram_file_id or "").strip(),
                "local_path": local_path,
                "caption": caption,
            }
        )
    return ticket, attachments


# ---------------------------------------------------------------------------
# Customer Support Ticket Views & Actions
# ---------------------------------------------------------------------------


def render_customer_tickets_hub(customer: Customer, *, page_num: int = 1, notice: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    if not cfg.support_tickets_enabled:
        return render_zibal_notice("سیستم تیکت پشتیبانی در حال حاضر فعال نیست.", ACCOUNT)

    qs = SupportTicket.objects.filter(customer=customer).order_by("-last_message_at", "-pk")
    paginator = Paginator(qs, TICKETS_PER_PAGE)
    page = paginator.get_page(max(1, page_num))

    title = "🎫 تیکت‌های پشتیبانی من"
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ ثبت تیکت جدید", callback_data=NEW_CALLBACK)]
    ]
    if cfg.support_faq_enabled and get_active_support_faqs(for_warranty=False, limit=1):
        rows.append([InlineKeyboardButton(text="❓ سؤالات پرتکرار و راهنمای فوری", callback_data=FAQ_LIST_CALLBACK)])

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


def render_customer_pre_ticket_faq(
    faqs: list[SupportFaqItem],
    *,
    intro_text: str,
    continue_callback: str,
    back_callback: str,
    context_key: str,
    heading: str = "❓ سؤالات پرتکرار و راهنمای فوری",
    continue_label: str = "✉️ پاسخ را نیافتم — ادامه و ثبت تیکت",
) -> CatalogMenu:
    rows: list[list[InlineKeyboardButton]] = []
    for item in faqs:
        rows.append([
            InlineKeyboardButton(
                text=f"❓ {_shorten(item.question, 54)}",
                callback_data=f"{FAQ_VIEW_PREFIX}{context_key}:{b62_encode(item.pk)}",
            )
        ])
    rows.append([InlineKeyboardButton(text=continue_label, callback_data=continue_callback)])
    rows.append([_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(heading))
    return CatalogMenu(_message(heading, intro_text), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_customer_faq_answer(
    faq: SupportFaqItem,
    *,
    context_key: str,
) -> CatalogMenu:
    title = f"❓ {faq.question}"
    if context_key.startswith("war_"):
        ord_b62 = context_key[4:]
        ord_id = _decode_id(ord_b62)
        resolved_cb = f"{PURCHASES}:detail:{ord_id}:1" if ord_id else PURCHASES
        rows = [
            [InlineKeyboardButton(text="✅ مشکلم حل شد — بازگشت به سفارش", callback_data=resolved_cb)],
            [
                InlineKeyboardButton(
                    text="🛡️ مشکل پابرجاست — ثبت درخواست گارانتی",
                    callback_data=f"{WARRANTY_DIRECT_PREFIX}{ord_b62}",
                )
            ],
            [_button("↩️ سایر راهنماها", f"{WARRANTY_PREFIX}{ord_b62}"), _button(HOME_LABEL, HOME)],
        ]
    elif context_key == "hub":
        rows = [
            [InlineKeyboardButton(text="✅ مشکلم حل شد", callback_data=HOME_CALLBACK)],
            [InlineKeyboardButton(text="✉️ ادامه و ثبت تیکت پشتیبانی", callback_data=NEW_DIRECT_CALLBACK)],
            [_button("↩️ سایر سؤالات پرتکرار", FAQ_LIST_CALLBACK), _button(HOME_LABEL, HOME)],
        ]
    else:
        rows = [
            [InlineKeyboardButton(text="✅ مشکلم حل شد — نیازی به ثبت تیکت نیست", callback_data=HOME_CALLBACK)],
            [InlineKeyboardButton(text="✉️ پاسخ را نیافتم — ادامه و ثبت تیکت", callback_data=NEW_DIRECT_CALLBACK)],
            [_button("↩️ سایر سؤالات پرتکرار", NEW_CALLBACK), _button(HOME_LABEL, HOME)],
        ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, _shorten(faq.answer, 3400)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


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
    att_cnt = _ticket_attachments_count(ticket)
    rows: list[list[InlineKeyboardButton]] = []
    tid_b62 = b62_encode(ticket.pk)
    if ticket.status != SupportTicket.Status.CLOSED:
        rows.append([InlineKeyboardButton(text="✍️ ارسال پیام جدید در این تیکت (متن/تصویر)", callback_data=f"{REPLY_PREFIX}{tid_b62}")])
        if att_cnt > 0:
            rows.append([
                InlineKeyboardButton(
                    text=f"🖼️ مشاهدهٔ تصاویر پیوست ({_number(att_cnt)})",
                    callback_data=f"{VIEW_PHOTOS_PREFIX}{tid_b62}",
                )
            ])
        rows.append([InlineKeyboardButton(text="✅ بستن تیکت", callback_data=f"{CLOSE_PREFIX}{tid_b62}")])
    else:
        if att_cnt > 0:
            rows.append([
                InlineKeyboardButton(
                    text=f"🖼️ مشاهدهٔ تصاویر پیوست ({_number(att_cnt)})",
                    callback_data=f"{VIEW_PHOTOS_PREFIX}{tid_b62}",
                )
            ])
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

    if data == FAQ_LIST_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        cfg = get_storefront_config()
        faqs = get_active_support_faqs(for_warranty=False, limit=cfg.support_faq_max_items) if cfg.support_faq_enabled else []
        if not faqs:
            return render_customer_tickets_hub(customer, notice="در حال حاضر سؤال پرتکراری ثبت نشده است.")
        return render_customer_pre_ticket_faq(
            faqs,
            intro_text=cfg.support_faq_intro_text,
            continue_callback=NEW_DIRECT_CALLBACK,
            back_callback=HOME_CALLBACK,
            context_key="hub",
            continue_label="➕ ثبت تیکت پشتیبانی جدید",
        )

    if data.startswith(FAQ_VIEW_PREFIX):
        clear_pending_input(bot_id, chat_id)
        tail = data[len(FAQ_VIEW_PREFIX):]
        if ":" not in tail:
            return render_customer_tickets_hub(customer)
        ctx_key, faq_b62 = tail.split(":", 1)
        faq_id = _decode_id(faq_b62)
        faq = SupportFaqItem.objects.active().filter(pk=faq_id).first() if faq_id else None
        if faq is None:
            return render_customer_topic_picker()
        return render_customer_faq_answer(faq, context_key=ctx_key)

    if data == NEW_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        cfg = get_storefront_config()
        if cfg.support_faq_enabled:
            faqs = get_active_support_faqs(for_warranty=False, limit=cfg.support_faq_max_items)
            if faqs:
                return render_customer_pre_ticket_faq(
                    faqs,
                    intro_text=cfg.support_faq_intro_text,
                    continue_callback=NEW_DIRECT_CALLBACK,
                    back_callback=HOME_CALLBACK,
                    context_key="new",
                )
        return render_customer_topic_picker()

    if data == NEW_DIRECT_CALLBACK:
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
            prompt=(
                "متن کامل سؤال یا مشکل خود را بنویسید یا عکس/اسکرین‌شات خطا را (با توضیح یا بدون متن) در همین گفت‌وگو ارسال کنید:"
            ),
            cancel_callback=NEW_DIRECT_CALLBACK,
        )

    if data.startswith((WARRANTY_PREFIX, WARRANTY_DIRECT_PREFIX)):
        clear_pending_input(bot_id, chat_id)
        is_direct_warranty = data.startswith(WARRANTY_DIRECT_PREFIX)
        cfg = get_storefront_config()
        if not cfg.warranty_claims_enabled:
            return render_zibal_notice("بخش ثبت درخواست گارانتی در حال حاضر غیرفعال است.", PURCHASES)
        raw_ord = data[len(WARRANTY_DIRECT_PREFIX if is_direct_warranty else WARRANTY_PREFIX):]
        order_id = _decode_id(raw_ord)
        order = (
            Order.objects.select_related("settlement", "plan").filter(pk=order_id, customer=customer).first()
            if order_id
            else None
        )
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
                notice="ℹ️ یک تیکت فعال برای این سفارش وجود دارد. گزارش یا اسکرین‌شات خرابی اکانت را در همین تیکت ارسال کنید.",
            )
        if not is_direct_warranty and cfg.support_faq_enabled:
            prod_id = order.plan.product_id if order.plan_id and order.plan is not None else None
            w_faqs = get_active_support_faqs(
                for_warranty=True,
                product_id=prod_id,
                limit=cfg.support_faq_max_items,
            )
            if w_faqs:
                ord_b62 = b62_encode(order.pk)
                return render_customer_pre_ticket_faq(
                    w_faqs,
                    intro_text=cfg.support_faq_intro_text,
                    continue_callback=f"{WARRANTY_DIRECT_PREFIX}{ord_b62}",
                    back_callback=f"{PURCHASES}:detail:{order.pk}:1",
                    context_key=f"war_{ord_b62}",
                    heading="🛡️ راهنمای فوری عیب‌یابی پیش از ثبت گارانتی",
                    continue_label="🛡️ مشکل پابرجاست — ادامه و ثبت درخواست گارانتی",
                )
        cache.set(pending_input_key(bot_id, chat_id), ("customer_warranty", message_id, "order", order.pk), INPUT_TTL)
        multi_hint = (
            f"\n💡 توجه: این سفارش شامل {_number(order.quantity)} عدد اکانت/کد است؛ لطفاً در پیام یا اسکرین‌شات خود دقیقاً مشخص کنید کدام اکانت/کد دچار مشکل شده است تا فقط همان مورد تعویض شود.\n"
            if int(order.quantity or 1) > 1
            else ""
        )
        return render_ticket_text_prompt(
            title="🛡️ ثبت درخواست گارانتی و تعویض اکانت",
            prompt=(
                f"سفارش · {order.number} ({' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())})\n"
                f"{multi_hint}\n"
                f"لطفاً مشکل اکانت را کوتاه بنویسید یا اسکرین‌شات خطا را در همین گفت‌وگو بفرستید تا کارشناسان بررسی و تعویض کنند:"
            ),
            cancel_callback=f"{PURCHASES}:detail:{order.pk}:1",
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
            prompt="پیام جدید یا عکس/اسکرین‌شات خود را برای پشتیبانی در همین گفت‌وگو ارسال کنید:",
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
        from orders.warranty import inspect_order_warranty

        w_info = inspect_order_warranty(ticket.order)
        if w_info.window is not None:
            w_badge = (
                f"🛡️ تحت پوشش گارانتی ({_number(w_info.window.remaining_days)} روز باقی‌مانده)"
                if w_info.is_under_warranty
                else "⌛ مهلت گارانتی پایان یافته است"
            )
            if w_info.replacements_count:
                w_badge += f" · تعویض‌های قبلی: {_number(w_info.replacements_count)} بار"
            meta_lines.append(f"گارانتی سفارش · {w_badge}")
    else:
        w_info = None

    thread_text = _format_thread_messages(ticket, for_admin=True)
    att_cnt = _ticket_attachments_count(ticket)
    tid_b62 = b62_encode(ticket.pk)
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="✍️ ارسال پاسخ پشتیبانی به مشتری (متن/تصویر)", callback_data=f"{ADMIN_REPLY_PREFIX}{tid_b62}")],
    ]
    if att_cnt > 0:
        rows.append([
            InlineKeyboardButton(
                text=f"🖼️ مشاهدهٔ تصاویر پیوست تیکت ({_number(att_cnt)})",
                callback_data=f"{ADMIN_VIEW_PHOTOS_PREFIX}{tid_b62}",
            )
        ])
    if (
        w_info is not None
        and get_storefront_config().warranty_auto_replace_enabled
        and w_info.is_stock_replaceable
    ):
        rows.append([
            InlineKeyboardButton(
                text=f"🔄 تعویض یک‌کلیکه با اکانت سالم از انبار (موجودی: {_number(w_info.available_stock_count)})",
                callback_data=f"{ADMIN_WARRANTY_ASK_PREFIX}{tid_b62}",
            )
        ])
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


def _render_admin_warranty_replace_picker(
    ticket: SupportTicket,
    *,
    bot_id: int,
    chat_id: int,
    notice: str = "",
) -> CatalogMenu:
    from orders.warranty import inspect_order_warranty, list_order_sold_units_for_warranty

    w_info = inspect_order_warranty(ticket.order)
    tid_b62 = b62_encode(ticket.pk)
    if not get_storefront_config().warranty_auto_replace_enabled or not w_info.is_stock_replaceable:
        return render_admin_ticket_detail(ticket, notice=f"⚠️ {w_info.ineligible_reason or 'تعویض خودکار غیرفعال است.'}")

    sold_units = list_order_sold_units_for_warranty(ticket.order)
    if not sold_units:
        return render_admin_ticket_detail(ticket, notice="⚠️ واحد فروخته‌شدهٔ فعالی روی این سفارش یافت نشد.")

    title = f"🛡️ تأیید تعویض گارانتی سفارش {ticket.order.number}"
    is_multi = len(sold_units) > 1 or int(ticket.order.quantity or 1) > 1

    if not is_multi:
        only_unit = sold_units[0]
        body = (
            f"مشتری · {' '.join(ticket.customer.display_name.split())}\n"
            f"محصول · {' '.join(ticket.order.product_name.split())} — {' '.join(ticket.order.plan_name.split())}\n"
            f"واحد فعلی سفارش · واحد #{_number(only_unit.unit_id)} ({only_unit.preview})\n"
            f"موجودی آزاد انبار · {_number(w_info.available_stock_count)} عدد\n\n"
            f"با تأیید این عملیات:\n"
            f"۱. واحد معیوب قبلی بایگانی می‌شود تا به مشتری دیگری فروخته نشود.\n"
            f"۲. یک واحد سالم جدید از انبار بدون ثبت درآمد تکراری به این سفارش اختصاص می‌یابد.\n"
            f"۳. اطلاعات اکانت جدید بلافاصله در گفت‌وگوی خصوصی مشتری ارسال و پاسخ گارانتی در تیکت ثبت می‌شود."
        )
        rows = [
            [
                InlineKeyboardButton(
                    text="✅ تأیید تعویض و ارسال فوری اکانت جدید",
                    callback_data=f"{ADMIN_WARRANTY_CONFIRM_PREFIX}{tid_b62}",
                )
            ],
            [InlineKeyboardButton(text="↩️ انصراف و بازگشت به تیکت", callback_data=f"{ADMIN_VIEW_PREFIX}{tid_b62}")],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

    sel_key = warranty_selection_key(bot_id, chat_id, ticket.pk)
    raw_selected = cache.get(sel_key) or set()
    valid_unit_ids = {u.unit_id for u in sold_units}
    selected_ids = {int(uid) for uid in raw_selected if int(uid) in valid_unit_ids}
    cache.set(sel_key, selected_ids, INPUT_TTL)

    unit_lines = [
        f"ردیف {_number(u.index)} (واحد #{_number(u.unit_id)}) · {u.preview}"
        for u in sold_units
    ]
    body = (
        f"مشتری · {' '.join(ticket.customer.display_name.split())}\n"
        f"محصول · {' '.join(ticket.order.product_name.split())} — {' '.join(ticket.order.plan_name.split())}\n"
        f"تعداد واحدهای این سفارش · {_number(len(sold_units))} عدد | موجودی آزاد انبار · {_number(w_info.available_stock_count)} عدد\n\n"
        f"⚠️ این سفارش خرید تعدادی است؛ هیچ واحدی به‌طور پیش‌فرض معیوب فرض نمی‌شود.\n"
        f"لطفاً دقیقاً اکانت/کد(های) معیوب گزارش‌شده توسط مشتری را از فهرست زیر تیک بزنید (واحدهای سالمِ تیک‌نخورده دست‌نخورده حفظ می‌شوند):\n\n"
        + "\n".join(unit_lines)
    )

    rows: list[list[InlineKeyboardButton]] = []
    for u in sold_units:
        checked = u.unit_id in selected_ids
        box = "☑️" if checked else "⬜"
        rows.append([
            InlineKeyboardButton(
                text=f"{box} {_number(u.index)}. #{_number(u.unit_id)} · {_shorten(u.preview, 36)}",
                callback_data=f"{ADMIN_WARRANTY_TOGGLE_UNIT_PREFIX}{tid_b62}:{b62_encode(u.unit_id)}",
            )
        ])

    all_checked = len(selected_ids) == len(sold_units)
    rows.append([
        InlineKeyboardButton(
            text=("⬜ پاک‌کردن همهٔ تیک‌ها" if all_checked else f"☑️ انتخاب همهٔ {_number(len(sold_units))} واحد"),
            callback_data=f"{ADMIN_WARRANTY_SELECT_ALL_PREFIX}{tid_b62}",
        )
    ])

    if selected_ids:
        rows.append([
            InlineKeyboardButton(
                text=f"✅ تعویض {_number(len(selected_ids))} واحد انتخاب‌شده و ارسال فوری از انبار",
                callback_data=f"{ADMIN_WARRANTY_CONFIRM_PREFIX}{tid_b62}",
            )
        ])
    else:
        rows.append([
            InlineKeyboardButton(
                text="⚪ ابتدا واحد(های) معیوب را از فهرست بالا تیک بزنید",
                callback_data=f"{ADMIN_WARRANTY_CONFIRM_PREFIX}{tid_b62}",
            )
        ])
    rows.append([InlineKeyboardButton(text="↩️ انصراف و بازگشت به تیکت", callback_data=f"{ADMIN_VIEW_PREFIX}{tid_b62}")])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_ticket_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
    actor_telegram_id: int | None = None,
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
                f"متن پاسخ یا تصویر راهنما/اسکرین‌شات را ارسال کنید؛ بلافاصله برای مشتری در تلگرام ارسال خواهد شد:"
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

    if data.startswith(ADMIN_WARRANTY_ASK_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(ADMIN_WARRANTY_ASK_PREFIX):])
        ticket = SupportTicket.objects.select_related("customer", "order").filter(pk=ticket_id).first() if ticket_id else None
        if ticket is None or not ticket.order_id:
            return render_admin_tickets_list(notice="تیکت یا سفارش مرتبط یافت نشد.")
        cache.delete(warranty_selection_key(bot_id, chat_id, ticket.pk))
        return _render_admin_warranty_replace_picker(ticket, bot_id=bot_id, chat_id=chat_id)

    if data.startswith(ADMIN_WARRANTY_TOGGLE_UNIT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        tail = data[len(ADMIN_WARRANTY_TOGGLE_UNIT_PREFIX):]
        if ":" not in tail:
            return render_admin_tickets_list()
        raw_tid, raw_uid = tail.split(":", 1)
        ticket_id = _decode_id(raw_tid)
        unit_id = _decode_id(raw_uid)
        ticket = SupportTicket.objects.select_related("customer", "order").filter(pk=ticket_id).first() if ticket_id else None
        if ticket is None or not ticket.order_id or not unit_id:
            return render_admin_tickets_list(notice="تیکت یا واحد مورد نظر یافت نشد.")
        sel_key = warranty_selection_key(bot_id, chat_id, ticket.pk)
        selected_ids = set(cache.get(sel_key) or set())
        if unit_id in selected_ids:
            selected_ids.remove(unit_id)
        else:
            selected_ids.add(unit_id)
        cache.set(sel_key, selected_ids, INPUT_TTL)
        return _render_admin_warranty_replace_picker(ticket, bot_id=bot_id, chat_id=chat_id)

    if data.startswith(ADMIN_WARRANTY_SELECT_ALL_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(ADMIN_WARRANTY_SELECT_ALL_PREFIX):])
        ticket = SupportTicket.objects.select_related("customer", "order").filter(pk=ticket_id).first() if ticket_id else None
        if ticket is None or not ticket.order_id:
            return render_admin_tickets_list(notice="تیکت یا سفارش مرتبط یافت نشد.")
        from orders.warranty import list_order_sold_units_for_warranty

        sold_units = list_order_sold_units_for_warranty(ticket.order)
        all_ids = {u.unit_id for u in sold_units}
        sel_key = warranty_selection_key(bot_id, chat_id, ticket.pk)
        current = {int(x) for x in (cache.get(sel_key) or set()) if int(x) in all_ids}
        cache.set(sel_key, set() if current == all_ids else all_ids, INPUT_TTL)
        return _render_admin_warranty_replace_picker(ticket, bot_id=bot_id, chat_id=chat_id)

    if data.startswith(ADMIN_WARRANTY_CONFIRM_PREFIX):
        clear_pending_input(bot_id, chat_id)
        ticket_id = _decode_id(data[len(ADMIN_WARRANTY_CONFIRM_PREFIX):])
        ticket = SupportTicket.objects.select_related("customer", "order").filter(pk=ticket_id).first() if ticket_id else None
        if ticket is None or not ticket.order_id:
            return render_admin_tickets_list(notice="تیکت یا سفارش مرتبط یافت نشد.")
        from orders.warranty import issue_warranty_stock_replacements, list_order_sold_units_for_warranty

        sold_units = list_order_sold_units_for_warranty(ticket.order)
        is_multi = len(sold_units) > 1 or int(ticket.order.quantity or 1) > 1
        sel_key = warranty_selection_key(bot_id, chat_id, ticket.pk)
        if is_multi:
            valid_ids = {u.unit_id for u in sold_units}
            chosen_ids = [u.unit_id for u in sold_units if u.unit_id in (cache.get(sel_key) or set()) and u.unit_id in valid_ids]
            if not chosen_ids:
                return _render_admin_warranty_replace_picker(
                    ticket,
                    bot_id=bot_id,
                    chat_id=chat_id,
                    notice="⚠️ لطفاً ابتدا حداقل یک اکانت/کد معیوب را از فهرست تیک بزنید.",
                )
        else:
            chosen_ids = [sold_units[0].unit_id] if sold_units else []

        try:
            reps = issue_warranty_stock_replacements(
                order_id=ticket.order_id,
                target_stock_unit_ids=chosen_ids,
                ticket_id=ticket.pk,
                actor_telegram_id=actor_telegram_id or chat_id,
                note="تعویض گارانتی توسط اپراتور ربات",
            )
        except ValidationError as exc:
            return _render_admin_warranty_replace_picker(
                ticket,
                bot_id=bot_id,
                chat_id=chat_id,
                notice=f"❌ {' '.join(exc.messages)}",
            )
        cache.delete(sel_key)
        ticket = SupportTicket.objects.select_related("customer", "order").get(pk=ticket.pk)
        new_ids_str = "، ".join(f"#{_number(r.replacement_stock_unit_id)}" for r in reps)
        return render_admin_ticket_detail(
            ticket,
            notice=f"✅ تعداد {_number(len(reps))} واحد جایگزین ({new_ids_str}) تخصیص یافت و بستهٔ به‌روز سفارش برای مشتری ارسال شد.",
        )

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
    attachment_telegram_file_id: str = "",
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
                attachment_telegram_file_id=attachment_telegram_file_id,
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

    if mode in ("customer_new", "customer_warranty"):
        order = Order.objects.filter(pk=ref_id, customer=customer).first() if ref_id else None
        cancel_cb = f"{PURCHASES}:detail:{order.pk}:1" if order else NEW_DIRECT_CALLBACK
        explicit_subj = (
            f"🛡️ درخواست گارانتی سفارش {order.number}"
            if (mode == "customer_warranty" and order is not None)
            else ""
        )
        try:
            ticket, _ = create_support_ticket(
                customer=customer,
                body=raw_text,
                category=category or SupportTicket.Category.OTHER,
                order=order,
                subject=explicit_subj,
                attachment_telegram_file_id=attachment_telegram_file_id,
            )
        except ValidationError as exc:
            return render_ticket_text_prompt(
                title="🛡️ ثبت درخواست گارانتی اکانت" if mode == "customer_warranty" else "✍️ ثبت تیکت جدید",
                prompt="متن پیام یا تصویر خود را اصلاح و دوباره ارسال کنید:",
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
                attachment_telegram_file_id=attachment_telegram_file_id,
            )
        except ValidationError as exc:
            return render_ticket_text_prompt(
                title=f"✍️ ارسال پیام در تیکت {ticket.number}",
                prompt="متن پیام یا تصویر خود را اصلاح و دوباره ارسال کنید:",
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


def apply_photo_ticket_message(
    *,
    photo_file_id: str,
    caption: str,
    pending_state: tuple,
    user: User,
    bot_id: int,
    chat_id: int,
    is_admin: bool,
) -> CatalogMenu:
    return apply_typed_ticket_message(
        caption or "",
        pending_state=pending_state,
        user=user,
        bot_id=bot_id,
        chat_id=chat_id,
        is_admin=is_admin,
        attachment_telegram_file_id=photo_file_id,
    )
