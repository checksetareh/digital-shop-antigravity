"""In-bot Telegram admin panel (/faq) for managing pre-ticket FAQ text, max display count, and items live."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator

from catalog.models import MAX_SUPPORT_FAQ_ITEMS_LIMIT, SupportFaqItem
from catalog.selectors import get_storefront_config, toggle_storefront_flag
from catalog.services import (
    create_support_faq_from_input,
    cycle_support_faq_scope,
    delete_archived_support_faq,
    toggle_single_support_faq,
    update_support_faq_answer,
    update_support_faq_question,
    update_support_faq_settings,
    update_support_faq_sort_order,
)
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _shorten, _text_length


FAQ_ADMIN_PREFIX = "catalog:adm:faq:"
OPEN_FAQ_ADMIN = FAQ_ADMIN_PREFIX + "hub"
FAQ_PAGE_PREFIX = FAQ_ADMIN_PREFIX + "p:"
FAQ_TOGGLE_ENABLED = FAQ_ADMIN_PREFIX + "tg"
FAQ_ASK_INTRO = FAQ_ADMIN_PREFIX + "intro"
FAQ_ASK_MAX = FAQ_ADMIN_PREFIX + "max"
FAQ_ADD_SCOPE_PICK = FAQ_ADMIN_PREFIX + "addpick"
FAQ_ADD_PREFIX = FAQ_ADMIN_PREFIX + "add:"
FAQ_ITEM_PREFIX = FAQ_ADMIN_PREFIX + "it:"
FAQ_EDIT_Q_PREFIX = FAQ_ADMIN_PREFIX + "eq:"
FAQ_EDIT_A_PREFIX = FAQ_ADMIN_PREFIX + "ea:"
FAQ_EDIT_SORT_PREFIX = FAQ_ADMIN_PREFIX + "es:"
FAQ_CYCLE_SCOPE_PREFIX = FAQ_ADMIN_PREFIX + "sc:"
FAQ_TOGGLE_ITEM_PREFIX = FAQ_ADMIN_PREFIX + "ti:"
FAQ_DELETE_ITEM_PREFIX = FAQ_ADMIN_PREFIX + "del:"

FAQS_PER_ADMIN_PAGE = 6
INPUT_TTL = 1800

_SCOPE_SHORT = {
    SupportFaqItem.Scope.ALL: "همهٔ بخش‌ها",
    SupportFaqItem.Scope.GENERAL: "تیکت عمومی",
    SupportFaqItem.Scope.WARRANTY: "گارانتی",
}


def pending_admin_faq_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-adm-faq:input:{bot_id}:{chat_id}"


def clear_pending_admin_faq_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_faq_input_key(bot_id, chat_id))


def _parse_int_id(raw: str) -> int | None:
    cleaned = (raw or "").strip()
    if cleaned.isascii() and cleaned.isdecimal() and 1 <= len(cleaned) <= 9:
        val = int(cleaned)
        return val if val > 0 else None
    return None


def render_admin_faq_hub(*, page_num: int = 1, notice: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    qs = SupportFaqItem.objects.select_related("product").order_by("sort_order", "pk")
    total_cnt = qs.count()
    active_cnt = qs.filter(is_active=True).count()
    paginator = Paginator(qs, FAQS_PER_ADMIN_PAGE)
    page = paginator.get_page(max(1, page_num))

    title = "❓ مدیریت سؤالات پرتکرار پیش از تیکت (FAQ)"
    state_lbl = (
        f"🟢 فعال ({_number(active_cnt)} سؤال فعال)"
        if (cfg.support_faq_enabled and active_cnt > 0)
        else (
            "⚪ فعال (اما هنوز سؤالی ثبت/فعال نشده است)"
            if cfg.support_faq_enabled
            else "🔴 غیرفعال (ورود مستقیم به ثبت تیکت)"
        )
    )
    summary_lines = [
        f"• وضعیت نمایش پیش از تیکت · {state_lbl}",
        f"• کل سؤالات ثبت‌شده · {_number(total_cnt)} مورد ({_number(active_cnt)} فعال)",
        f"• حداکثر تعداد نمایش در هر صفحه · {_number(cfg.support_faq_max_items)} سؤال",
        f"• متن راهنمای بالای صفحه:\n«{_shorten(cfg.support_faq_intro_text, 220)}»",
    ]

    if page.object_list:
        item_lines = ["📋 فهرست سؤالات پرتکرار (لمس برای ویرایش یا بایگانی):"]
        for item in page.object_list:
            icon = "🟢" if item.is_active else "⚪"
            sc = _SCOPE_SHORT.get(item.scope, item.scope)
            prod = f" · {item.product.name}" if item.product_id else ""
            item_lines.append(
                f"{icon} [{_number(item.sort_order)}] {_shorten(item.question, 52)} ({sc}{prod})"
            )
        if paginator.num_pages > 1:
            item_lines.append(f"\nصفحهٔ {_number(page.number)} از {_number(paginator.num_pages)}")
        list_block = "\n".join(item_lines)
    else:
        list_block = "هنوز هیچ سؤال پرتکراری ثبت نشده است. روی «➕ افزودن سؤال پرتکرار جدید» بزنید."

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 نمایش پیش از تیکت: فعال (لمس برای خاموش‌کردن)"
                    if cfg.support_faq_enabled
                    else "🔴 نمایش پیش از تیکت: غیرفعال (لمس برای روشن‌کردن)"
                ),
                callback_data=FAQ_TOGGLE_ENABLED,
            )
        ],
        [
            InlineKeyboardButton(
                text="➕ افزودن سؤال پرتکرار جدید",
                callback_data=FAQ_ADD_SCOPE_PICK,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🔢 سقف تعداد نمایش ({_number(cfg.support_faq_max_items)})",
                callback_data=FAQ_ASK_MAX,
            ),
            InlineKeyboardButton(
                text="✏️ متن راهنمای بالای صفحه",
                callback_data=FAQ_ASK_INTRO,
            ),
        ],
    ]

    for item in page.object_list:
        icon = "🟢" if item.is_active else "⚪"
        sc = _SCOPE_SHORT.get(item.scope, "")
        rows.append([
            InlineKeyboardButton(
                text=f"{icon} #{_number(item.sort_order)} · {_shorten(item.question, 30)} ({sc})",
                callback_data=f"{FAQ_ITEM_PREFIX}{item.pk}",
            )
        ])

    nav_row = []
    if page.has_previous():
        nav_row.append(_button("قبلی", f"{FAQ_PAGE_PREFIX}{page.previous_page_number()}"))
    if page.has_next():
        nav_row.append(_button("بعدی", f"{FAQ_PAGE_PREFIX}{page.next_page_number()}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="🎫 تیکت‌های پشتیبانی", callback_data="catalog:adm:tlist:open:1"),
        InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"),
    ])
    rows.append([_button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, notice, "\n".join(summary_lines), list_block),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def render_admin_faq_item_detail(item: SupportFaqItem, *, notice: str = "") -> CatalogMenu:
    icon = "🟢 فعال" if item.is_active else "⚪ بایگانی‌شده"
    title = f"❓ سؤال پرتکرار #{_number(item.pk)}"
    prod_line = f"محصول مرتبط · {item.product.name}" if item.product_id else "محصول مرتبط · عمومی (همهٔ محصولات)"
    meta = "\n".join([
        f"وضعیت · {icon}",
        f"محل نمایش · {item.get_scope_display()}",
        prod_line,
        f"ترتیب نمایش · {_number(item.sort_order)}",
        f"\nسؤال:\n{item.question}",
        f"\nپاسخ:\n{_shorten(item.answer, 2400)}",
    ])
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="✏️ ویرایش متن سؤال", callback_data=f"{FAQ_EDIT_Q_PREFIX}{item.pk}"),
            InlineKeyboardButton(text="📝 ویرایش متن پاسخ", callback_data=f"{FAQ_EDIT_A_PREFIX}{item.pk}"),
        ],
        [
            InlineKeyboardButton(
                text=f"🔄 محل نمایش: {_SCOPE_SHORT.get(item.scope, item.scope)}",
                callback_data=f"{FAQ_CYCLE_SCOPE_PREFIX}{item.pk}",
            ),
            InlineKeyboardButton(
                text=f"↕️ ترتیب: {_number(item.sort_order)}",
                callback_data=f"{FAQ_EDIT_SORT_PREFIX}{item.pk}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=("📦 بایگانی این سؤال" if item.is_active else "♻️ بازگردانی و فعال‌سازی"),
                callback_data=f"{FAQ_TOGGLE_ITEM_PREFIX}{item.pk}",
            )
        ],
    ]
    if not item.is_active:
        rows.append([
            InlineKeyboardButton(
                text="🗑️ حذف دائمی این سؤال بایگانی‌شده",
                callback_data=f"{FAQ_DELETE_ITEM_PREFIX}{item.pk}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="↩️ فهرست سؤالات پرتکرار", callback_data=OPEN_FAQ_ADMIN),
        _button(HOME_LABEL, HOME),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, meta), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_prompt(*, title: str, prompt: str, cancel_callback: str, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=cancel_callback), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_faq_callback(
    data: str,
    *,
    bot_id: int = 0,
    chat_id: int = 0,
    message_id: int = 0,
) -> CatalogMenu:
    if data == OPEN_FAQ_ADMIN:
        clear_pending_admin_faq_input(bot_id, chat_id)
        return render_admin_faq_hub()

    if data.startswith(FAQ_PAGE_PREFIX):
        clear_pending_admin_faq_input(bot_id, chat_id)
        p = _parse_int_id(data[len(FAQ_PAGE_PREFIX):]) or 1
        return render_admin_faq_hub(page_num=p)

    if data == FAQ_TOGGLE_ENABLED:
        clear_pending_admin_faq_input(bot_id, chat_id)
        updated = toggle_storefront_flag("support_faq_enabled")
        state = "فعال شد 🟢" if updated.support_faq_enabled else "غیرفعال شد 🔴"
        return render_admin_faq_hub(notice=f"✅ نمایش سؤالات پرتکرار پیش از ثبت تیکت {state}")

    if data == FAQ_ASK_MAX:
        cfg = get_storefront_config()
        cache.set(pending_admin_faq_input_key(bot_id, chat_id), ("set_max", message_id, 0), INPUT_TTL)
        return _render_prompt(
            title="🔢 تغییر حداکثر تعداد سؤالات پرتکرار نمایشی",
            prompt=(
                f"مقدار فعلی: {_number(cfg.support_faq_max_items)} سؤال\n\n"
                f"یک عدد صحیح بین ۱ تا {_number(MAX_SUPPORT_FAQ_ITEMS_LIMIT)} ارسال کنید "
                f"(تعداد کل سؤالات فعال را هم با افزودن یا بایگانی هر سؤال کنترل می‌کنید):"
            ),
            cancel_callback=OPEN_FAQ_ADMIN,
        )

    if data == FAQ_ASK_INTRO:
        cfg = get_storefront_config()
        cache.set(pending_admin_faq_input_key(bot_id, chat_id), ("set_intro", message_id, 0), INPUT_TTL)
        return _render_prompt(
            title="✏️ ویرایش متن راهنمای بالای صفحهٔ سؤالات پرتکرار",
            prompt=(
                f"متن فعلی:\n«{cfg.support_faq_intro_text}»\n\n"
                f"متن جدید را ارسال کنید (برای بازگشت به متن پیش‌فرض، کلمهٔ «پیشفرض» یا «-» بفرستید):"
            ),
            cancel_callback=OPEN_FAQ_ADMIN,
        )

    if data == FAQ_ADD_SCOPE_PICK:
        clear_pending_admin_faq_input(bot_id, chat_id)
        title = "➕ انتخاب محل نمایش سؤال پرتکرار جدید"
        body = "مشخص کنید این سؤال و راهنما در کدام بخش نمایش داده شود:"
        rows = [
            [InlineKeyboardButton(text="🌐 همهٔ بخش‌ها (تیکت عمومی و گارانتی)", callback_data=f"{FAQ_ADD_PREFIX}all")],
            [InlineKeyboardButton(text="🎫 فقط پیش از ثبت تیکت عمومی", callback_data=f"{FAQ_ADD_PREFIX}general")],
            [InlineKeyboardButton(text="🛡️ فقط پیش از درخواست گارانتی اکانت", callback_data=f"{FAQ_ADD_PREFIX}warranty")],
            [InlineKeyboardButton(text="↩️ بازگشت", callback_data=OPEN_FAQ_ADMIN)],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

    if data.startswith(FAQ_ADD_PREFIX):
        scope = data[len(FAQ_ADD_PREFIX):]
        if scope not in SupportFaqItem.Scope.values:
            scope = SupportFaqItem.Scope.ALL
        cache.set(pending_admin_faq_input_key(bot_id, chat_id), (f"add:{scope}", message_id, 0), INPUT_TTL)
        return _render_prompt(
            title=f"➕ ثبت سؤال پرتکرار جدید ({_SCOPE_SHORT.get(scope, scope)})",
            prompt=(
                "در یک پیام، خط اول را «عنوان سؤال (متن دکمه)» و از خط دوم به بعد «متن کامل پاسخ و راهنما» را بنویسید:\n\n"
                "نمونه:\n"
                "🔑 رمز یا کد ورود کار نمی‌کند چه کنم؟\n"
                "۱. ابتدا کیبورد را انگلیسی کنید و فاصلهٔ اضافی ابتدا/انتهای رمز را پاک کنید.\n"
                "۲. در صورت دریافت کد دو مرحله‌ای، از بخش خریدهای من راهنمای محصول را ببینید."
            ),
            cancel_callback=OPEN_FAQ_ADMIN,
        )

    if data.startswith(FAQ_ITEM_PREFIX):
        clear_pending_admin_faq_input(bot_id, chat_id)
        fid = _parse_int_id(data[len(FAQ_ITEM_PREFIX):])
        item = SupportFaqItem.objects.select_related("product").filter(pk=fid).first() if fid else None
        if item is None:
            return render_admin_faq_hub(notice="⚠️ سؤال مورد نظر یافت نشد.")
        return render_admin_faq_item_detail(item)

    if data.startswith(FAQ_EDIT_Q_PREFIX):
        fid = _parse_int_id(data[len(FAQ_EDIT_Q_PREFIX):])
        item = SupportFaqItem.objects.filter(pk=fid).first() if fid else None
        if item is None:
            return render_admin_faq_hub(notice="⚠️ سؤال مورد نظر یافت نشد.")
        cache.set(pending_admin_faq_input_key(bot_id, chat_id), ("edit_q", message_id, item.pk), INPUT_TTL)
        return _render_prompt(
            title="✏️ ویرایش عنوان سؤال پرتکرار",
            prompt=f"عنوان فعلی:\n{item.question}\n\nعنوان جدید دکمهٔ سؤال را بنویسید (حداکثر ۱۶۰ نویسه):",
            cancel_callback=f"{FAQ_ITEM_PREFIX}{item.pk}",
        )

    if data.startswith(FAQ_EDIT_A_PREFIX):
        fid = _parse_int_id(data[len(FAQ_EDIT_A_PREFIX):])
        item = SupportFaqItem.objects.filter(pk=fid).first() if fid else None
        if item is None:
            return render_admin_faq_hub(notice="⚠️ سؤال مورد نظر یافت نشد.")
        cache.set(pending_admin_faq_input_key(bot_id, chat_id), ("edit_a", message_id, item.pk), INPUT_TTL)
        return _render_prompt(
            title="📝 ویرایش متن پاسخ سؤال پرتکرار",
            prompt=f"سؤال: {item.question}\n\nمتن کامل پاسخ جدید را ارسال کنید (حداکثر ۳٬۰۰۰ نویسه):",
            cancel_callback=f"{FAQ_ITEM_PREFIX}{item.pk}",
        )

    if data.startswith(FAQ_EDIT_SORT_PREFIX):
        fid = _parse_int_id(data[len(FAQ_EDIT_SORT_PREFIX):])
        item = SupportFaqItem.objects.filter(pk=fid).first() if fid else None
        if item is None:
            return render_admin_faq_hub(notice="⚠️ سؤال مورد نظر یافت نشد.")
        cache.set(pending_admin_faq_input_key(bot_id, chat_id), ("edit_sort", message_id, item.pk), INPUT_TTL)
        return _render_prompt(
            title="↕️ تغییر ترتیب نمایش سؤال",
            prompt=f"ترتیب فعلی: {_number(item.sort_order)}\n\nعدد ترتیب جدید (مثلاً ۱ برای نمایش در بالای فهرست) را بفرستید:",
            cancel_callback=f"{FAQ_ITEM_PREFIX}{item.pk}",
        )

    if data.startswith(FAQ_CYCLE_SCOPE_PREFIX):
        clear_pending_admin_faq_input(bot_id, chat_id)
        fid = _parse_int_id(data[len(FAQ_CYCLE_SCOPE_PREFIX):])
        if fid is None:
            return render_admin_faq_hub()
        try:
            updated = cycle_support_faq_scope(fid)
            updated = SupportFaqItem.objects.select_related("product").get(pk=updated.pk)
            return render_admin_faq_item_detail(updated, notice=f"✅ محل نمایش به «{updated.get_scope_display()}» تغییر کرد.")
        except ValidationError as exc:
            return render_admin_faq_hub(notice=f"⚠️ {' '.join(exc.messages)}")

    if data.startswith(FAQ_TOGGLE_ITEM_PREFIX):
        clear_pending_admin_faq_input(bot_id, chat_id)
        fid = _parse_int_id(data[len(FAQ_TOGGLE_ITEM_PREFIX):])
        if fid is None:
            return render_admin_faq_hub()
        try:
            updated = toggle_single_support_faq(fid)
            updated = SupportFaqItem.objects.select_related("product").get(pk=updated.pk)
            note = "✅ سؤال فعال شد." if updated.is_active else "📦 سؤال بایگانی شد و از دید کاربران پنهان گردید."
            return render_admin_faq_item_detail(updated, notice=note)
        except ValidationError as exc:
            return render_admin_faq_hub(notice=f"⚠️ {' '.join(exc.messages)}")

    if data.startswith(FAQ_DELETE_ITEM_PREFIX):
        clear_pending_admin_faq_input(bot_id, chat_id)
        fid = _parse_int_id(data[len(FAQ_DELETE_ITEM_PREFIX):])
        if fid is None:
            return render_admin_faq_hub()
        try:
            deleted_q = delete_archived_support_faq(fid)
            return render_admin_faq_hub(notice=f"🗑️ سؤال بایگانی‌شدهٔ «{_shorten(deleted_q, 45)}» حذف دائمی شد.")
        except ValidationError as exc:
            return render_admin_faq_hub(notice=f"⚠️ {' '.join(exc.messages)}")

    return render_admin_faq_hub()


def apply_typed_admin_faq_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode, _target_msg_id, item_id = pending_state

    if mode == "set_max":
        try:
            updated = update_support_faq_settings(max_items=raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="🔢 تغییر حداکثر تعداد سؤالات پرتکرار نمایشی",
                prompt=f"یک عدد صحیح بین ۱ تا {_number(MAX_SUPPORT_FAQ_ITEMS_LIMIT)} ارسال کنید:",
                cancel_callback=OPEN_FAQ_ADMIN,
                error_notice=" ".join(exc.messages),
            )
        clear_pending_admin_faq_input(bot_id, chat_id)
        return render_admin_faq_hub(
            notice=f"✅ حداکثر تعداد سؤالات پرتکرار نمایشی روی {_number(updated.support_faq_max_items)} تنظیم شد."
        )

    if mode == "set_intro":
        try:
            update_support_faq_settings(intro_text=raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="✏️ ویرایش متن راهنمای بالای صفحهٔ سؤالات پرتکرار",
                prompt="متن راهنما را اصلاح و دوباره ارسال کنید (حداکثر ۸۰۰ نویسه):",
                cancel_callback=OPEN_FAQ_ADMIN,
                error_notice=" ".join(exc.messages),
            )
        clear_pending_admin_faq_input(bot_id, chat_id)
        return render_admin_faq_hub(notice="✅ متن راهنمای بالای صفحهٔ سؤالات پرتکرار ذخیره شد.")

    if str(mode).startswith("add:"):
        scope = str(mode).split(":", 1)[1]
        try:
            created = create_support_faq_from_input(raw_text, scope=scope)
        except ValidationError as exc:
            return _render_prompt(
                title=f"➕ ثبت سؤال پرتکرار جدید ({_SCOPE_SHORT.get(scope, scope)})",
                prompt="خط اول را «عنوان سؤال» و خط‌های بعدی را «متن کامل پاسخ» بنویسید (یا «سؤال | پاسخ»):",
                cancel_callback=OPEN_FAQ_ADMIN,
                error_notice=" ".join(exc.messages),
            )
        clear_pending_admin_faq_input(bot_id, chat_id)
        created = SupportFaqItem.objects.select_related("product").get(pk=created.pk)
        return render_admin_faq_item_detail(created, notice="✅ سؤال پرتکرار جدید با موفقیت ثبت و فعال شد.")

    if mode == "edit_q":
        try:
            updated = update_support_faq_question(int(item_id), raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="✏️ ویرایش عنوان سؤال پرتکرار",
                prompt="عنوان سؤال را اصلاح و دوباره ارسال کنید:",
                cancel_callback=f"{FAQ_ITEM_PREFIX}{item_id}",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_admin_faq_input(bot_id, chat_id)
        updated = SupportFaqItem.objects.select_related("product").get(pk=updated.pk)
        return render_admin_faq_item_detail(updated, notice="✅ عنوان سؤال بروزرسانی شد.")

    if mode == "edit_a":
        try:
            updated = update_support_faq_answer(int(item_id), raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="📝 ویرایش متن پاسخ سؤال پرتکرار",
                prompt="متن پاسخ را اصلاح و دوباره ارسال کنید:",
                cancel_callback=f"{FAQ_ITEM_PREFIX}{item_id}",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_admin_faq_input(bot_id, chat_id)
        updated = SupportFaqItem.objects.select_related("product").get(pk=updated.pk)
        return render_admin_faq_item_detail(updated, notice="✅ متن پاسخ بروزرسانی شد.")

    if mode == "edit_sort":
        try:
            updated = update_support_faq_sort_order(int(item_id), raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="↕️ تغییر ترتیب نمایش سؤال",
                prompt="یک عدد صحیح غیرمنفی (مثلاً 1 یا 2) ارسال کنید:",
                cancel_callback=f"{FAQ_ITEM_PREFIX}{item_id}",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_admin_faq_input(bot_id, chat_id)
        updated = SupportFaqItem.objects.select_related("product").get(pk=updated.pk)
        return render_admin_faq_item_detail(updated, notice=f"✅ ترتیب نمایش به {_number(updated.sort_order)} تغییر یافت.")

    clear_pending_admin_faq_input(bot_id, chat_id)
    return render_admin_faq_hub()
