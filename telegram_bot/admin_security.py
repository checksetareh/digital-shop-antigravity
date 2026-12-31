"""In-bot Security, Anti-Hoarding, Anti-Spam, Maintenance/Sales-Pause, and Operator Roles hub (/security, /maintenance, /operators)."""

import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections
from django.utils import timezone

from catalog.models import MAX_ACTIVE_RESERVATIONS_LIMIT
from catalog.selectors import (
    get_storefront_config,
    toggle_storefront_flag,
    update_storefront_security_settings,
)
from orders.bot_permissions import (
    ROLE_C2C_OP,
    ROLE_FULL_ADMIN,
    ROLE_OPS_ALL,
    ROLE_SHORT_LABELS,
    ROLE_STOCK_MGR,
    ROLE_SUPPORT_OP,
    bot_role_display_label,
    resolve_bot_staff_role,
    set_customer_bot_admin_role,
)
from orders.models import Customer, Order
from orders.security_guards import (
    active_customer_reservations_queryset,
    cancel_customer_unpaid_open_reservations,
)
from orders.services import get_or_update_customer
from orders.vip import active_banned_customers_q
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _shorten, _text_length


SEC_PREFIX = "catalog:adm:sec:"
OPEN_SECURITY_HUB = SEC_PREFIX + "hub"
SEC_TOGGLE_PREFIX = SEC_PREFIX + "tg:"
SEC_ASK_MAX_RES = SEC_PREFIX + "ask_res"
SEC_ASK_RATE_LIM = SEC_PREFIX + "ask_rl"
SEC_ASK_MAINT_MSG = SEC_PREFIX + "ask_mmsg"
SEC_ASK_PAUSE_MSG = SEC_PREFIX + "ask_pmsg"

OP_PREFIX = "catalog:adm:ops:"
OPEN_OPERATORS_HUB = OP_PREFIX + "hub"
OP_ASK_ADD = OP_PREFIX + "ask_add"
OP_VIEW_PREFIX = OP_PREFIX + "v:"
OP_SET_ROLE_PREFIX = OP_PREFIX + "sr:"

BUYER_OPEN_RES_PREFIX = "catalog:openres:"
BUYER_VIEW_OPEN_RES = BUYER_OPEN_RES_PREFIX + "list"
BUYER_CANCEL_OPEN_RES = BUYER_OPEN_RES_PREFIX + "cancel"

INPUT_TTL = 1800
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def pending_admin_security_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-adm-security:input:{bot_id}:{chat_id}"


def clear_pending_admin_security_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_security_input_key(bot_id, chat_id))


def render_maintenance_gate_menu(*, message_text: str, support_url: str = "") -> CatalogMenu:
    title = "🛠️ فروشگاه در حال بروزرسانی"
    rows: list[list[InlineKeyboardButton]] = []
    if support_url:
        rows.append([InlineKeyboardButton(text="💬 ارتباط با پشتیبانی", url=support_url)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, message_text), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ---------------------------------------------------------------------------
# Buyer Open Reservations Self-Service Cleanup (when hitting anti-hoarding cap)
# ---------------------------------------------------------------------------


def render_buyer_open_reservations_menu(user: User, *, notice: str = "") -> CatalogMenu:
    customer = get_or_update_customer(
        telegram_id=user.id,
        display_name=user.full_name,
        username=user.username,
    )
    now = timezone.now()
    open_orders = list(active_customer_reservations_queryset(customer, now=now)[:10])
    title = "⏳ سفارش‌های در انتظار پرداخت شما"
    if not open_orders:
        body = "شما هم‌اکنون هیچ سفارش ناتمام یا رزرو فعالی ندارید و می‌توانید بدون محدودیت خرید جدید ثبت کنید."
        rows = [[_button(HOME_LABEL, HOME)]]
    else:
        lines = []
        for idx, ord_obj in enumerate(open_orders, start=1):
            rem_min = max(1, int(((ord_obj.reserved_until - now).total_seconds() + 59) // 60))
            lines.append(
                f"{_number(idx)}. {' '.join(ord_obj.product_name.split())} — {' '.join(ord_obj.plan_name.split())}\n"
                f"   مبلغ: {_number(ord_obj.amount)} {ord_obj.unit} · آزادسازی خودکار تا {_number(rem_min)} دقیقه دیگر"
            )
        body = "\n\n".join(lines)
        rows = [
            [
                InlineKeyboardButton(
                    text="🗑️ لغو همهٔ سفارش‌های ناتمام و آزادسازی ظرفیت خرید",
                    callback_data=BUYER_CANCEL_OPEN_RES,
                )
            ],
            [_button(HOME_LABEL, HOME)],
        ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_buyer_open_reservations_callback(data: str, *, user: User) -> CatalogMenu:
    if data == BUYER_CANCEL_OPEN_RES:
        customer = get_or_update_customer(
            telegram_id=user.id,
            display_name=user.full_name,
            username=user.username,
        )
        cancelled = cancel_customer_unpaid_open_reservations(customer)
        if cancelled > 0:
            return render_buyer_open_reservations_menu(
                user,
                notice=f"✅ {_number(cancelled)} سفارش ناتمام لغو شد و ظرفیت خرید شما آزاد گردید.",
            )
        return render_buyer_open_reservations_menu(
            user,
            notice="ℹ️ سفارش قابل لغوی یافت نشد (سفارش‌های دارای رسید ارسالی تا بررسی اپراتور باز می‌مانند).",
        )
    return render_buyer_open_reservations_menu(user)


# ---------------------------------------------------------------------------
# Admin Security, Maintenance & Sales Pause Hub (/security, /maintenance)
# ---------------------------------------------------------------------------


def render_admin_security_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    active_res_total = Order.objects.filter(status=Order.Status.PENDING, reserved_until__gt=timezone.now()).count()
    title = "🛡️ امنیت عملیاتی، ضدقفل انبار و حالت تعمیرات"

    maint_state = "🟠 روشن (ربات برای کاربران عادی بسته است!)" if cfg.maintenance_mode_enabled else "🟢 خاموش (ربات باز است)"
    pause_state = "🟠 متوقف (فروش جدید موقتاً بسته است!)" if cfg.sales_paused_enabled else "🟢 عادی (فروش برقرار است)"
    cap_state = (
        f"🟢 فعال (حداکثر {_number(cfg.max_active_reservations_per_customer)} رزرو باز هم‌زمان)"
        if cfg.max_active_reservations_enabled
        else "🔴 غیرفعال"
    )
    rl_state = (
        f"🟢 فعال ({_number(cfg.bot_rate_limit_per_window)} درخواست در ۱۰ ثانیه)"
        if cfg.bot_rate_limit_enabled
        else "⚪ غیرفعال"
    )

    body = (
        f"• وضعیت حالت تعمیرات ربات · {maint_state}\n"
        f"• وضعیت ثبت سفارش و شارژ جدید · {pause_state}\n"
        f"• محافظ ضدقفل انبار (سقف رزرو هم‌زمان) · {cap_state}\n"
        f"• رزروهای در انتظار پرداخت کل فروشگاه هم‌اکنون · {_number(active_res_total)} سفارش\n"
        f"• محافظ ضداسپم نرخ پیام/کلیک · {rl_state}\n\n"
        f"📝 پیام فعلی توقف فروش:\n«{_shorten(cfg.sales_pause_message, 160)}»\n\n"
        f"📝 پیام فعلی حالت تعمیرات:\n«{_shorten(cfg.maintenance_message, 160)}»"
    )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 پایان توقف و ازسرگیری فوری فروش"
                    if cfg.sales_paused_enabled
                    else "⏸️ توقف موقت فروش جدید (Emergency Pause)"
                ),
                callback_data=f"{SEC_TOGGLE_PREFIX}pause",
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🟢 خروج از حالت تعمیرات و بازگشایی ربات"
                    if cfg.maintenance_mode_enabled
                    else "🛠️ فعال‌سازی حالت تعمیرات (بستن موقت برای کاربران)"
                ),
                callback_data=f"{SEC_TOGGLE_PREFIX}maint",
            )
        ],
        [
            InlineKeyboardButton(text="✏️ متن پیام توقف فروش", callback_data=SEC_ASK_PAUSE_MSG),
            InlineKeyboardButton(text="✏️ متن پیام تعمیرات", callback_data=SEC_ASK_MAINT_MSG),
        ],
        [
            InlineKeyboardButton(
                text=f"🔒 سقف رزرو هم‌زمان: {'فعال 🟢' if cfg.max_active_reservations_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{SEC_TOGGLE_PREFIX}res_cap",
            ),
            InlineKeyboardButton(
                text=f"🔢 تغییر سقف ({_number(cfg.max_active_reservations_per_customer)} سفارش)",
                callback_data=SEC_ASK_MAX_RES,
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⚡ ضداسپم نرخ کلیک: {'فعال 🟢' if cfg.bot_rate_limit_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{SEC_TOGGLE_PREFIX}rate_lim",
            ),
            InlineKeyboardButton(
                text=f"⏱️ سقف ۱۰ ثانیه ({_number(cfg.bot_rate_limit_per_window)})",
                callback_data=SEC_ASK_RATE_LIM,
            ),
        ],
        [
            InlineKeyboardButton(text="👨‍💻 مدیریت اپراتورها و نقش‌های ربات", callback_data=OPEN_OPERATORS_HUB),
        ],
        [
            InlineKeyboardButton(text="🎛️ کلیدهای امکانات", callback_data="catalog:adm:feat:hub"),
            InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"),
        ],
        [_button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ---------------------------------------------------------------------------
# In-Bot Staff & Operator Roles Manager (/operators)
# ---------------------------------------------------------------------------


def render_admin_operators_hub(*, viewer_telegram_id: int, notice: str = "") -> CatalogMenu:
    title = "👨‍💻 مدیریت اپراتورها و سطح دسترسی ادمین‌های ربات"
    env_owners = sorted(int(x) for x in settings.BOT_ADMIN_IDS if isinstance(x, int) and x > 0)
    db_staff = list(
        Customer.objects.filter(is_bot_admin=True)
        .exclude(active_banned_customers_q())
        .order_by("bot_admin_role", "pk")
    )

    lines = ["👑 مالکان اصلی تعریف‌شده در سرور (BOT_ADMIN_IDS):"]
    if env_owners:
        for uid in env_owners:
            lines.append(f"• شناسهٔ {uid} — مالک کل (غیرقابل حذف)")
    else:
        lines.append("• ثبت نشده")

    lines.append("\n👨‍💻 مدیران و اپراتورهای تعریف‌شده در دیتابیس:")
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ افزودن / تغییر نقش اپراتور با آیدی یا @یوزرنیم", callback_data=OP_ASK_ADD)],
    ]
    if not db_staff:
        lines.append("• هنوز اپراتور جداگانه‌ای ثبت نشده است.")
    else:
        for staff in db_staff:
            if staff.telegram_id in settings.BOT_ADMIN_IDS:
                continue
            uname = f" (@{staff.username})" if staff.username else ""
            rlbl = ROLE_SHORT_LABELS.get(staff.bot_admin_role, staff.bot_admin_role)
            lines.append(f"• {' '.join(staff.display_name.split()) or staff.telegram_id}{uname} [{staff.telegram_id}]\n   نقش: {rlbl}")
            rows.append([
                InlineKeyboardButton(
                    text=f"⚙️ {_shorten(staff.display_name or str(staff.telegram_id), 18)} · {rlbl}",
                    callback_data=f"{OP_VIEW_PREFIX}{staff.pk}",
                )
            ])

    lines.append(
        "\n💡 راهنمای نقش‌ها:\n"
        "• «اپراتور روزانه» به تیکت‌ها، سفارش‌های تحویل دستی و تأیید کارت‌به‌کارت دسترسی دارد اما گزارش مالی، بکاپ دیتابیس، کدهای تخفیف و تنظیمات درگاه را نمی‌بیند."
    )
    rows.append([
        InlineKeyboardButton(text="🛡️ امنیت و تعمیرات", callback_data=OPEN_SECURITY_HUB),
        InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"),
    ])
    rows.append([_button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_operator_role_picker(customer: Customer, *, viewer_telegram_id: int, notice: str = "") -> CatalogMenu:
    eff_role = resolve_bot_staff_role(customer.telegram_id, customer=customer)
    title = f"👨‍💻 تنظیم نقش اپراتوری · {' '.join(customer.display_name.split()) or customer.telegram_id}"
    uname = f"@{customer.username}" if customer.username else "ندارد"
    body = (
        f"شناسهٔ تلگرام · {customer.telegram_id} (یوزرنیم: {uname})\n"
        f"وضعیت فعلی · {bot_role_display_label(eff_role)}\n\n"
        "نقش مورد نظر برای این کاربر را در داخل ربات انتخاب کنید:"
    )

    role_options = [
        (ROLE_OPS_ALL, "👨‍💻 اپراتور کامل روزانه (تیکت + دستی + کارت‌به‌کارت)"),
        (ROLE_SUPPORT_OP, "🎧 پشتیبان تیکت، گارانتی و سفارش دستی"),
        (ROLE_C2C_OP, "💳 اپراتور تأیید رسیدهای کارت‌به‌کارت"),
        (ROLE_STOCK_MGR, "📦 مسئول انبار، محصولات و قیمت‌ها"),
    ]
    if viewer_telegram_id in settings.BOT_ADMIN_IDS:
        role_options.append((ROLE_FULL_ADMIN, "👑 مدیر کامل ربات (همهٔ بخش‌ها و گزارش مالی)"))

    rows: list[list[InlineKeyboardButton]] = []
    for r_key, r_lbl in role_options:
        active_mark = "✅ " if (customer.is_bot_admin and customer.bot_admin_role == r_key) else ""
        rows.append([
            InlineKeyboardButton(
                text=f"{active_mark}{r_lbl}",
                callback_data=f"{OP_SET_ROLE_PREFIX}{customer.pk}:{r_key}",
            )
        ])

    if customer.is_bot_admin and customer.telegram_id not in settings.BOT_ADMIN_IDS:
        rows.append([
            InlineKeyboardButton(
                text="❌ لغو کامل دسترسی مدیریت / اپراتوری این کاربر",
                callback_data=f"{OP_SET_ROLE_PREFIX}{customer.pk}:revoke",
            )
        ])

    rows.append([
        InlineKeyboardButton(text="👤 پروندهٔ کاربر", callback_data=f"catalog:adm:usr:v:{customer.pk}"),
        InlineKeyboardButton(text="↩️ فهرست اپراتورها", callback_data=OPEN_OPERATORS_HUB),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_prompt(*, title: str, prompt: str, cancel_cb: str, error_notice: str = "") -> CatalogMenu:
    sections = [s for s in (f"❌ {error_notice}" if error_notice else "", prompt) if s]
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=cancel_cb), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_security_or_operators_callback(
    data: str,
    *,
    viewer_telegram_id: int,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_SECURITY_HUB:
        clear_pending_admin_security_input(bot_id, chat_id)
        return render_admin_security_hub()

    if data.startswith(SEC_TOGGLE_PREFIX):
        clear_pending_admin_security_input(bot_id, chat_id)
        key = data[len(SEC_TOGGLE_PREFIX):]
        tmap = {
            "pause": ("sales_paused_enabled", "توقف موقت فروش و شارژ جدید"),
            "maint": ("maintenance_mode_enabled", "حالت تعمیرات کامل ربات"),
            "res_cap": ("max_active_reservations_enabled", "سقف رزرو باز هم‌زمان (ضدقفل انبار)"),
            "rate_lim": ("bot_rate_limit_enabled", "محدودیت نرخ کلیک و پیام (ضداسپم)"),
        }
        if key in tmap:
            field_name, label = tmap[key]
            updated = toggle_storefront_flag(field_name)
            state_txt = "فعال شد" if getattr(updated, field_name) else "غیرفعال شد"
            return render_admin_security_hub(notice=f"✅ {label} اکنون {state_txt}.")
        return render_admin_security_hub()

    if data == SEC_ASK_MAX_RES:
        cache.set(pending_admin_security_input_key(bot_id, chat_id), ("max_res", message_id), INPUT_TTL)
        return _render_prompt(
            title="🔢 تنظیم سقف سفارش‌های باز هم‌زمان برای هر مشتری",
            prompt=f"عددی صحیح بین ۱ تا {_number(MAX_ACTIVE_RESERVATIONS_LIMIT)} وارد کنید (مثلاً 2 یا 3):",
            cancel_cb=OPEN_SECURITY_HUB,
        )

    if data == SEC_ASK_RATE_LIM:
        cache.set(pending_admin_security_input_key(bot_id, chat_id), ("rate_lim", message_id), INPUT_TTL)
        return _render_prompt(
            title="⏱️ تنظیم سقف درخواست مجاز در هر ۱۰ ثانیه (ضداسپم)",
            prompt="عددی صحیح بین ۵ تا ۱۲۰ وارد کنید (مثلاً 20):",
            cancel_cb=OPEN_SECURITY_HUB,
        )

    if data == SEC_ASK_PAUSE_MSG:
        cache.set(pending_admin_security_input_key(bot_id, chat_id), ("pause_msg", message_id), INPUT_TTL)
        return _render_prompt(
            title="✏️ تنظیم متن پیام توقف موقت فروش",
            prompt="متن دلخواهی که هنگام توقف فروش به مشتریان نمایش داده شود را بنویسید (یا برای بازگشت به متن پیش‌فرض، کلمهٔ «پیشفرض» را بفرستید):",
            cancel_cb=OPEN_SECURITY_HUB,
        )

    if data == SEC_ASK_MAINT_MSG:
        cache.set(pending_admin_security_input_key(bot_id, chat_id), ("maint_msg", message_id), INPUT_TTL)
        return _render_prompt(
            title="✏️ تنظیم متن پیام حالت تعمیرات ربات",
            prompt="متن دلخواهی که در حالت تعمیرات به کاربران نمایش داده شود را بنویسید (یا برای متن پیش‌فرض، کلمهٔ «پیشفرض» را بفرستید):",
            cancel_cb=OPEN_SECURITY_HUB,
        )

    if data == OPEN_OPERATORS_HUB:
        clear_pending_admin_security_input(bot_id, chat_id)
        return render_admin_operators_hub(viewer_telegram_id=viewer_telegram_id)

    if data == OP_ASK_ADD:
        cache.set(pending_admin_security_input_key(bot_id, chat_id), ("find_op", message_id), INPUT_TTL)
        return _render_prompt(
            title="➕ انتخاب کاربر برای اعطای نقش اپراتوری ربات",
            prompt=(
                "شناسهٔ عددی تلگرام (مثلاً 123456789) یا @یوزرنیم کاربری که قبلاً در ربات /start زده است را ارسال کنید:"
            ),
            cancel_cb=OPEN_OPERATORS_HUB,
        )

    if data.startswith(OP_VIEW_PREFIX):
        clear_pending_admin_security_input(bot_id, chat_id)
        raw_id = data[len(OP_VIEW_PREFIX):]
        cid = int(raw_id) if raw_id.isascii() and raw_id.isdecimal() else 0
        target = Customer.objects.filter(pk=cid).first() if cid else None
        if target is None:
            return render_admin_operators_hub(viewer_telegram_id=viewer_telegram_id, notice="⚠️ کاربر یافت نشد.")
        return render_operator_role_picker(target, viewer_telegram_id=viewer_telegram_id)

    if data.startswith(OP_SET_ROLE_PREFIX):
        clear_pending_admin_security_input(bot_id, chat_id)
        parts = data[len(OP_SET_ROLE_PREFIX):].split(":", 1)
        if len(parts) != 2 or not parts[0].isascii() or not parts[0].isdecimal():
            return render_admin_operators_hub(viewer_telegram_id=viewer_telegram_id)
        cid, role_arg = int(parts[0]), parts[1]
        try:
            if role_arg == "revoke":
                updated = set_customer_bot_admin_role(
                    customer_id=cid,
                    is_admin=False,
                    actor_telegram_id=viewer_telegram_id,
                )
                return render_admin_operators_hub(
                    viewer_telegram_id=viewer_telegram_id,
                    notice=f"✅ دسترسی مدیریتی «{updated.display_name or updated.telegram_id}» لغو شد.",
                )
            updated = set_customer_bot_admin_role(
                customer_id=cid,
                is_admin=True,
                role=role_arg,
                actor_telegram_id=viewer_telegram_id,
            )
            return render_operator_role_picker(
                updated,
                viewer_telegram_id=viewer_telegram_id,
                notice=f"✅ نقش «{ROLE_SHORT_LABELS.get(updated.bot_admin_role, updated.bot_admin_role)}» ثبت شد.",
            )
        except ValidationError as exc:
            target = Customer.objects.filter(pk=cid).first()
            if target is not None:
                return render_operator_role_picker(
                    target,
                    viewer_telegram_id=viewer_telegram_id,
                    notice=f"❌ {' '.join(exc.messages)}",
                )
            return render_admin_operators_hub(
                viewer_telegram_id=viewer_telegram_id,
                notice=f"❌ {' '.join(exc.messages)}",
            )

    return render_admin_security_hub()


def apply_typed_admin_security_input(
    raw_text: str,
    *,
    pending_state: tuple,
    viewer_telegram_id: int,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    try:
        mode = pending_state[0]
        text = (raw_text or "").strip()
        digits = text.translate(_DIGIT_MAP).strip()

        if mode == "max_res":
            if not re.fullmatch(r"[0-9]{1,2}", digits):
                return _render_prompt(
                    title="🔢 تنظیم سقف سفارش‌های باز هم‌زمان",
                    prompt=f"عددی صحیح بین ۱ تا {_number(MAX_ACTIVE_RESERVATIONS_LIMIT)} وارد کنید:",
                    cancel_cb=OPEN_SECURITY_HUB,
                    error_notice="مقدار واردشده عدد معتبری نیست.",
                )
            try:
                updated = update_storefront_security_settings(max_active_reservations=int(digits))
            except ValidationError as exc:
                return _render_prompt(
                    title="🔢 تنظیم سقف سفارش‌های باز هم‌زمان",
                    prompt="مقدار معتبر وارد کنید:",
                    cancel_cb=OPEN_SECURITY_HUB,
                    error_notice=" ".join(exc.messages),
                )
            clear_pending_admin_security_input(bot_id, chat_id)
            return render_admin_security_hub(
                notice=f"✅ سقف رزرو هم‌زمان روی {_number(updated.max_active_reservations_per_customer)} سفارش تنظیم شد."
            )

        if mode == "rate_lim":
            if not re.fullmatch(r"[0-9]{1,3}", digits):
                return _render_prompt(
                    title="⏱️ تنظیم سقف درخواست ضداسپم (۱۰ ثانیه)",
                    prompt="عددی صحیح بین ۵ تا ۱۲۰ وارد کنید:",
                    cancel_cb=OPEN_SECURITY_HUB,
                    error_notice="مقدار واردشده عدد معتبری نیست.",
                )
            try:
                updated = update_storefront_security_settings(rate_limit_per_window=int(digits))
            except ValidationError as exc:
                return _render_prompt(
                    title="⏱️ تنظیم سقف درخواست ضداسپم (۱۰ ثانیه)",
                    prompt="عددی بین ۵ تا ۱۲۰ وارد کنید:",
                    cancel_cb=OPEN_SECURITY_HUB,
                    error_notice=" ".join(exc.messages),
                )
            clear_pending_admin_security_input(bot_id, chat_id)
            return render_admin_security_hub(
                notice=f"✅ سقف ضداسپم روی {_number(updated.bot_rate_limit_per_window)} درخواست در ۱۰ ثانیه تنظیم شد."
            )

        if mode == "pause_msg":
            if not text:
                return _render_prompt(
                    title="✏️ تنظیم متن پیام توقف فروش",
                    prompt="متن پیام یا کلمهٔ «پیشفرض» را وارد کنید:",
                    cancel_cb=OPEN_SECURITY_HUB,
                    error_notice="متن پیام نمی‌تواند خالی باشد.",
                )
            update_storefront_security_settings(sales_pause_message=text)
            clear_pending_admin_security_input(bot_id, chat_id)
            return render_admin_security_hub(notice="✅ متن پیام توقف موقت فروش ذخیره شد.")

        if mode == "maint_msg":
            if not text:
                return _render_prompt(
                    title="✏️ تنظیم متن پیام حالت تعمیرات",
                    prompt="متن پیام یا کلمهٔ «پیشفرض» را وارد کنید:",
                    cancel_cb=OPEN_SECURITY_HUB,
                    error_notice="متن پیام نمی‌تواند خالی باشد.",
                )
            update_storefront_security_settings(maintenance_message=text)
            clear_pending_admin_security_input(bot_id, chat_id)
            return render_admin_security_hub(notice="✅ متن پیام حالت تعمیرات ذخیره شد.")

        if mode == "find_op":
            target = None
            if digits.isascii() and digits.isdecimal():
                target = Customer.objects.filter(telegram_id=int(digits)).first()
            else:
                uname = text.lstrip("@").strip()
                if uname:
                    target = Customer.objects.filter(username__iexact=uname).first()
            if target is None:
                return _render_prompt(
                    title="➕ انتخاب کاربر برای نقش اپراتوری",
                    prompt="شناسهٔ عددی یا @یوزرنیم معتبر بفرستید (کاربر ابتدا باید یک‌بار در ربات /start زده باشد):",
                    cancel_cb=OPEN_OPERATORS_HUB,
                    error_notice="کاربری با این مشخصات در دیتابیس ربات یافت نشد.",
                )
            clear_pending_admin_security_input(bot_id, chat_id)
            return render_operator_role_picker(target, viewer_telegram_id=viewer_telegram_id)

        clear_pending_admin_security_input(bot_id, chat_id)
        return render_admin_security_hub()
    finally:
        connections.close_all()
