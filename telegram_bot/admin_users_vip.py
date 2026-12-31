"""In-bot Telegram admin panels (/vip & /users) for 4-tier VIP settings, personal discounts, and user Ban/Unban."""

from __future__ import annotations

from decimal import Decimal
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.utils import formats, timezone

from catalog.models import TOMAN_UNIT
from orders.bot_permissions import bot_role_display_label, resolve_bot_staff_role
from orders.models import Customer
from orders.phone_verification import (
    clear_customer_verified_phone,
    normalize_e164_phone,
    phone_verification_summary_stats,
    toggle_customer_phone_exempt,
)
from orders.selectors import customers_with_wallet_summary
from orders.vip import (
    TIER_METADATA,
    active_banned_customers_q,
    ban_customer,
    get_or_create_vip_settings_for_update,
    get_vip_runtime_config,
    get_vip_tier_distribution_stats,
    resolve_customer_vip_profile,
    set_customer_manual_vip_tier,
    set_customer_personal_discount,
    unban_customer,
)
from orders.wallet import confirmed_toman_balance
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _date, _message, _number, _shorten, _text_length


VIP_ADMIN_PREFIX = "catalog:adm:vip:"
OPEN_VIP_HUB = VIP_ADMIN_PREFIX + "hub"
VIP_TOGGLE_ENABLED = VIP_ADMIN_PREFIX + "tgl:en"
VIP_TOGGLE_STACK = VIP_ADMIN_PREFIX + "tgl:st"
VIP_EDIT_TIER_PREFIX = VIP_ADMIN_PREFIX + "edt:"

USER_ADMIN_PREFIX = "catalog:adm:usr:"
OPEN_USERS_HUB = USER_ADMIN_PREFIX + "hub"
USER_SEARCH_ASK = USER_ADMIN_PREFIX + "find"
USER_LIST_PREFIX = USER_ADMIN_PREFIX + "ls:"
USER_VIEW_PREFIX = USER_ADMIN_PREFIX + "v:"
USER_TIER_MENU_PREFIX = USER_ADMIN_PREFIX + "tm:"
USER_SET_TIER_PREFIX = USER_ADMIN_PREFIX + "st:"
USER_PDISC_MENU_PREFIX = USER_ADMIN_PREFIX + "pm:"
USER_PDISC_ASK_PREFIX = USER_ADMIN_PREFIX + "pa:"
USER_PDISC_CLEAR_PREFIX = USER_ADMIN_PREFIX + "pc:"
USER_BAN_MENU_PREFIX = USER_ADMIN_PREFIX + "bm:"
USER_BAN_ASK_PREFIX = USER_ADMIN_PREFIX + "ba:"
USER_UNBAN_PREFIX = USER_ADMIN_PREFIX + "ub:"
USER_TOGGLE_PHONE_EXEMPT_PREFIX = USER_ADMIN_PREFIX + "pe:"
USER_CLEAR_PHONE_PREFIX = USER_ADMIN_PREFIX + "cp:"

ADMIN_PANEL_CALLBACK = "catalog:adm:open"
INPUT_TTL = 1800
USERS_PAGE_SIZE = 6

_DIGIT_NORM = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

_TIER_FIELD_MAP: dict[str, tuple[str, str, str]] = {
    "bronze": ("🥉 سطح ۱ — برنزی", "bronze_min_spend_toman", "bronze_discount_percent"),
    "silver": ("🥈 سطح ۲ — نقره‌ای", "silver_min_spend_toman", "silver_discount_percent"),
    "gold": ("🥇 سطح ۳ — طلایی", "gold_min_spend_toman", "gold_discount_percent"),
    "diamond": ("💎 سطح ۴ — الماسی", "diamond_min_spend_toman", "diamond_discount_percent"),
}


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-usrvip:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def _clean_digits(raw: str) -> str:
    return raw.translate(_DIGIT_NORM).replace(",", "").replace("٬", "").replace("_", "").strip()


def _local_dt(value) -> str:
    return formats.date_format(timezone.localtime(value), "DATETIME_FORMAT").translate(
        str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
    )


def _parse_pos_int(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s or len(s) > 18 or not s.isascii() or not s.isdecimal():
        return None
    val = int(s)
    return val if val > 0 else None


# ---------------------------------------------------------------------------
# 1. VIP Ladder Configuration Hub (/vip)
# ---------------------------------------------------------------------------


def render_vip_settings_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_vip_runtime_config()
    stats = get_vip_tier_distribution_stats(cfg)
    title = "👑 تنظیمات سطوح کاربری VIP و همکار"

    enabled_txt = "🟢 فعال (ارتقا و تخفیف خودکار بر اساس خرید)" if cfg.vip_tiers_enabled else "🔴 غیرفعال (فقط سطوح دستی و تخفیف خاص فعال‌اند)"
    stack_txt = "🟢 مجاز (کد تخفیف روی مبلغ پس از VIP اعمال می‌شود)" if cfg.allow_stacking_with_coupon else "🔴 غیرمجاز (عدم تجمیع با کد تخفیف)"

    body = "\n".join([
        f"• وضعیت پلکان خودکار خرید · {enabled_txt}",
        f"• تجمیع با کد تخفیف · {stack_txt}",
        "",
        f"🥉 برنزی · از {_number(cfg.bronze_min_spend_toman)} {TOMAN_UNIT} ← {_number(cfg.bronze_discount_percent)}٪ تخفیف ({_number(stats['bronze'])} کاربر)",
        f"🥈 نقره‌ای · از {_number(cfg.silver_min_spend_toman)} {TOMAN_UNIT} ← {_number(cfg.silver_discount_percent)}٪ تخفیف ({_number(stats['silver'])} کاربر)",
        f"🥇 طلایی · از {_number(cfg.gold_min_spend_toman)} {TOMAN_UNIT} ← {_number(cfg.gold_discount_percent)}٪ تخفیف ({_number(stats['gold'])} کاربر)",
        f"💎 الماسی · از {_number(cfg.diamond_min_spend_toman)} {TOMAN_UNIT} ← {_number(cfg.diamond_discount_percent)}٪ تخفیف ({_number(stats['diamond'])} کاربر)",
        f"🤝 همکار / نماینده (دستی) · {_number(cfg.partner_discount_percent)}٪ تخفیف ({_number(stats['partner'])} کاربر)",
        f"🎁 دارای تخفیف اختصاصی فعال · {_number(stats['personal'])} کاربر",
    ])
    hint = "برای ویرایش مبلغ خرید لازم (تومان) و درصد تخفیف هر سطح، روی دکمهٔ همان سطح بزنید."
    text = _message(title, notice, body, hint)

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 پلکان خودکار VIP: فعال (لمس برای خاموش کردن)"
                    if cfg.vip_tiers_enabled
                    else "🔴 پلکان خودکار VIP: غیرفعال (لمس برای روشن کردن)"
                ),
                callback_data=VIP_TOGGLE_ENABLED,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🟢 تجمیع با کد تخفیف: مجاز"
                    if cfg.allow_stacking_with_coupon
                    else "🔴 تجمیع با کد تخفیف: غیرمجاز"
                ),
                callback_data=VIP_TOGGLE_STACK,
            )
        ],
        [
            InlineKeyboardButton(text="✏️ ویرایش سطح برنزی 🥉", callback_data=f"{VIP_EDIT_TIER_PREFIX}bronze"),
            InlineKeyboardButton(text="✏️ ویرایش سطح نقره‌ای 🥈", callback_data=f"{VIP_EDIT_TIER_PREFIX}silver"),
        ],
        [
            InlineKeyboardButton(text="✏️ ویرایش سطح طلایی 🥇", callback_data=f"{VIP_EDIT_TIER_PREFIX}gold"),
            InlineKeyboardButton(text="✏️ ویرایش سطح الماسی 💎", callback_data=f"{VIP_EDIT_TIER_PREFIX}diamond"),
        ],
        [
            InlineKeyboardButton(
                text=f"🤝 ویرایش درصد تخفیف همکار ({_number(cfg.partner_discount_percent)}٪)",
                callback_data=f"{VIP_EDIT_TIER_PREFIX}partner",
            )
        ],
        [InlineKeyboardButton(text="👥 مدیریت کاربران، تخفیف خاص و Ban", callback_data=OPEN_USERS_HUB)],
        [_button("↩️ پنل مدیریت", ADMIN_PANEL_CALLBACK), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_vip_tier_prompt(tier_key: str, *, error_message: str = "") -> CatalogMenu:
    cfg = get_vip_runtime_config()
    if tier_key == "partner":
        title = "🤝 ویرایش درصد تخفیف سطح همکار / نماینده"
        body = (
            f"درصد فعلی همکار · {_number(cfg.partner_discount_percent)}٪\n\n"
            "عدد درصد تخفیف جدید (بین ۰ تا ۱۰۰) را ارسال کنید.\n"
            "مثال: 20"
        )
    else:
        label, spend_attr, pct_attr = _TIER_FIELD_MAP[tier_key]
        cur_spend = getattr(cfg, spend_attr)
        cur_pct = getattr(cfg, pct_attr)
        title = f"✏️ ویرایش {label}"
        body = (
            f"مقدار فعلی · حداقل خرید {_number(cur_spend)} {TOMAN_UNIT} ← {_number(cur_pct)}٪ تخفیف خودکار\n\n"
            "حداقل مبلغ خرید (تومان) و درصد تخفیف جدید را با یک فاصله در یک خط ارسال کنید.\n"
            "مثال برای ۱۰ میلیون تومان و ۱۰ درصد تخفیف:\n"
            "10000000 10"
        )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", OPEN_VIP_HUB), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ---------------------------------------------------------------------------
# 2. Users Moderation, Personal Discounts & VIP Assignment Hub (/users)
# ---------------------------------------------------------------------------


def render_users_admin_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_vip_runtime_config()
    stats = get_vip_tier_distribution_stats(cfg)
    pv_stats = phone_verification_summary_stats()
    total_users = Customer.objects.count()
    vip_special_total = (
        stats["bronze"]
        + stats["silver"]
        + stats["gold"]
        + stats["diamond"]
        + stats["partner"]
        + stats["personal"]
    )

    title = "👥 مدیریت کاربران، سطوح VIP و مسدودسازی (Ban)"
    summary = "\n".join([
        f"• کل کاربران ثبت‌شده · {_number(total_users)} نفر",
        f"• کاربران مسدود فعال (Ban) · {_number(stats['banned'])} نفر",
        f"• همکاران / نمایندگان فروش · {_number(stats['partner'])} نفر",
        f"• دارای تخفیف اختصاصی فعال · {_number(stats['personal'])} نفر",
        f"• سطوح پلکانی (برنزی تا الماسی) · {_number(stats['bronze'] + stats['silver'] + stats['gold'] + stats['diamond'])} نفر",
        f"• شماره موبایل تأییدشده · {_number(pv_stats['verified_count'])} نفر (معافیت دستی: {_number(pv_stats['exempt_count'])})",
    ])
    hint = "می‌توانید کاربر را با آیدی عددی تلگرام، شماره موبایل (0912...)، @یوزرنیم یا نام جست‌وجو کنید یا از فهرست‌های زیر انتخاب نمایید."
    rows = [
        [InlineKeyboardButton(text="🔎 جست‌وجوی کاربر (آیدی / موبایل / @یوزرنیم / نام)", callback_data=USER_SEARCH_ASK)],
        [
            InlineKeyboardButton(
                text=f"🚫 مسدودشده‌ها ({_number(stats['banned'])})",
                callback_data=f"{USER_LIST_PREFIX}banned:1",
            ),
            InlineKeyboardButton(
                text=f"👑 VIP و تخفیف خاص ({_number(vip_special_total)})",
                callback_data=f"{USER_LIST_PREFIX}vip:1",
            ),
        ],
        [
            InlineKeyboardButton(text="🏆 پرخریدترین مشتریان", callback_data=f"{USER_LIST_PREFIX}top:1"),
            InlineKeyboardButton(text="👥 آخرین کاربران", callback_data=f"{USER_LIST_PREFIX}all:1"),
        ],
        [InlineKeyboardButton(text="👑 تنظیمات مبالغ و درصدهای ۴ سطح VIP", callback_data=OPEN_VIP_HUB)],
        [_button("↩️ پنل مدیریت", ADMIN_PANEL_CALLBACK), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, summary, hint), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_user_search_prompt(*, error_message: str = "") -> CatalogMenu:
    title = "🔎 جست‌وجوی کاربر برای مدیریت VIP / موبایل / Ban"
    body = (
        "شناسهٔ عددی تلگرام (مثلاً 123456789)، شماره موبایل (مثلاً 09123456789 یا +98912...)، "
        "نام کاربری (مثلاً @ali) یا بخشی از نام کاربر را ارسال کنید."
    )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", OPEN_USERS_HUB), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _customer_short_button_label(c: Customer, cfg) -> str:
    prof = resolve_customer_vip_profile(c, cfg=cfg)
    badge = "🚫 " if c.is_currently_banned() else ""
    vip_tag = f" · {prof.effective_discount_percent}٪" if prof.effective_discount_percent > 0 else ""
    name = _shorten(" ".join(c.display_name.split()) or str(c.telegram_id), 24)
    uname = f" (@{c.username})" if c.username else f" ({c.telegram_id})"
    return f"{badge}{name}{_shorten(uname, 18)}{vip_tag}"


def render_users_list(filter_key: str = "all", page_num: int = 1) -> CatalogMenu:
    cfg = get_vip_runtime_config()
    now = timezone.now()
    base = customers_with_wallet_summary()

    if filter_key == "banned":
        title = "🚫 فهرست کاربران مسدودشده (Ban)"
        qs = base.filter(active_banned_customers_q(now)).order_by("-banned_at", "-pk")
    elif filter_key == "vip":
        title = "👑 مشتریان VIP، همکار و دارای تخفیف اختصاصی"
        vip_q = ~Q(manual_vip_tier__in=(Customer.ManualVipTier.AUTO, Customer.ManualVipTier.NONE)) | (
            Q(personal_discount_percent__gt=0)
            & (Q(personal_discount_expires_at__isnull=True) | Q(personal_discount_expires_at__gt=now))
        )
        if cfg.vip_tiers_enabled:
            vip_q |= Q(manual_vip_tier=Customer.ManualVipTier.AUTO, net_spent_toman__gte=cfg.bronze_min_spend_toman)
        qs = base.filter(vip_q).order_by("-net_spent_toman", "-pk")
    elif filter_key == "top":
        title = "🏆 پرخریدترین مشتریان فروشگاه"
        qs = base.filter(net_spent_toman__gt=0).order_by("-net_spent_toman", "-pk")
    else:
        filter_key = "all"
        title = "👥 آخرین کاربران فروشگاه"
        qs = base.order_by("-joined_at", "-pk")

    paginator = Paginator(qs, USERS_PAGE_SIZE)
    page = paginator.get_page(max(1, page_num))
    rows: list[list[InlineKeyboardButton]] = []
    lines: list[str] = []
    for c in page.object_list:
        spent = getattr(c, "net_spent_toman", Decimal(0)) or Decimal(0)
        prof = resolve_customer_vip_profile(c, cfg=cfg, precomputed_net_spend=spent)
        state = "🚫 مسدود" if c.is_currently_banned(now=now) else prof.tier_label
        disc = f" · تخفیف خودکار {_number(prof.effective_discount_percent)}٪" if prof.effective_discount_percent > 0 else ""
        lines.append(
            f"• {' '.join(c.display_name.split()) or 'بدون نام'} ({c.telegram_id}) — {state}{disc} · خرید: {_number(spent)} {TOMAN_UNIT}"
        )
        rows.append([
            InlineKeyboardButton(
                text=_customer_short_button_label(c, cfg),
                callback_data=f"{USER_VIEW_PREFIX}{c.pk}",
            )
        ])

    body = "\n".join(lines) if lines else "موردی در این فهرست یافت نشد."
    if paginator.num_pages > 1:
        body += f"\n\nصفحهٔ {_number(page.number)} از {_number(paginator.num_pages)}"
        nav = []
        if page.has_previous():
            nav.append(_button("قبلی", f"{USER_LIST_PREFIX}{filter_key}:{page.previous_page_number()}"))
        if page.has_next():
            nav.append(_button("بعدی", f"{USER_LIST_PREFIX}{filter_key}:{page.next_page_number()}"))
        if nav:
            rows.append(nav)

    rows.append([_button("↩️ بخش مدیریت کاربران", OPEN_USERS_HUB), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_user_detail(customer_id: int, *, notice: str = "") -> CatalogMenu:
    customer = customers_with_wallet_summary().filter(pk=customer_id).first()
    if customer is None:
        return render_users_admin_hub(notice="⚠️ کاربر مورد نظر یافت نشد.")

    cfg = get_vip_runtime_config()
    net_spent = getattr(customer, "net_spent_toman", Decimal(0)) or Decimal(0)
    orders_cnt = getattr(customer, "confirmed_orders_total", 0) or 0
    balance = getattr(customer, "confirmed_balance", None)
    if balance is None:
        balance = confirmed_toman_balance(customer.pk)
    prof = resolve_customer_vip_profile(customer, cfg=cfg, precomputed_net_spend=net_spent)
    banned_now = customer.is_currently_banned()

    title = f"👤 پروندهٔ مدیریتی کاربر · {' '.join(customer.display_name.split()) or customer.telegram_id}"
    uname_line = f"@{customer.username}" if customer.username else "ندارد"
    ban_line = (
        f"🚫 مسدود ({'موقت تا ' + _local_dt(customer.banned_until) if customer.banned_until else 'دائمی'})"
        + (f"\n• علت مسدودیت · {customer.ban_reason}" if customer.ban_reason else "")
        if banned_now
        else "✅ آزاد و فعال"
    )
    tier_mode = "تعیین دستی توسط مدیریت" if prof.is_manual_tier else "محاسبهٔ خودکار بر اساس خرید"
    if prof.personal_discount_percent > 0:
        exp_txt = f"موقت تا {_date(prof.personal_discount_expires_at)}" if prof.personal_discount_expires_at else "دائمی"
        note_txt = f" ({prof.personal_discount_note})" if prof.personal_discount_note else ""
        pdisc_line = f"🎁 {_number(prof.personal_discount_percent)}٪ ({exp_txt}){note_txt}"
    else:
        pdisc_line = "ندارد"

    if customer.verified_phone_number:
        pv_ts = f" ({_local_dt(customer.phone_verified_at)})" if customer.phone_verified_at else ""
        phone_line = f"📱 {customer.verified_phone_number}{pv_ts}"
    else:
        phone_line = "ثبت نشده"
    if customer.phone_verification_exempt:
        phone_line += " · 🛡️ معافیت دستی فعال"

    staff_role = resolve_bot_staff_role(customer.telegram_id, customer=customer)
    staff_role_line = bot_role_display_label(staff_role, short=True)

    details = "\n".join([
        f"• شناسهٔ تلگرام · {customer.telegram_id} | نام کاربری · {uname_line}",
        f"• نقش مدیریتی در ربات · {staff_role_line}",
        f"• شماره موبایل تأییدشده · {phone_line}",
        f"• تاریخ عضویت · {_date(customer.joined_at)}",
        f"• وضعیت دسترسی · {ban_line}",
        f"• موجودی کیف‌پول · {_number(balance)} {TOMAN_UNIT}",
        f"• خریدهای قطعی · {_number(orders_cnt)} سفارش | مجموع خرید خالص · {_number(net_spent)} {TOMAN_UNIT}",
        f"• سطح کاربری · {prof.tier_label} ({tier_mode})",
        f"• تخفیف اختصاصی فردی · {pdisc_line}",
        f"• تخفیف خودکار مؤثر روی خریدها · {_number(prof.effective_discount_percent)}٪",
    ])

    phone_buttons = [
        InlineKeyboardButton(
            text=(
                "🛡️ لغو معافیت احراز موبایل"
                if customer.phone_verification_exempt
                else "🛡️ اعطای معافیت احراز موبایل"
            ),
            callback_data=f"{USER_TOGGLE_PHONE_EXEMPT_PREFIX}{customer.pk}",
        )
    ]
    if customer.verified_phone_number:
        phone_buttons.append(
            InlineKeyboardButton(
                text="🗑️ بازنشانی موبایل",
                callback_data=f"{USER_CLEAR_PHONE_PREFIX}{customer.pk}",
            )
        )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="👑 تغییر سطح کاربری (VIP / همکار)",
                callback_data=f"{USER_TIER_MENU_PREFIX}{customer.pk}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🎁 تخفیف اختصاصی دائمی یا موقت",
                callback_data=f"{USER_PDISC_MENU_PREFIX}{customer.pk}",
            )
        ],
        [
            InlineKeyboardButton(
                text="👨‍💻 تنظیم نقش اپراتوری در ربات",
                callback_data=f"catalog:adm:ops:v:{customer.pk}",
            )
        ],
        phone_buttons,
    ]
    if banned_now:
        rows.append([
            InlineKeyboardButton(
                text="✅ رفع مسدودیت کاربر (Unban)",
                callback_data=f"{USER_UNBAN_PREFIX}{customer.pk}",
            )
        ])
    else:
        rows.append([
            InlineKeyboardButton(
                text="🚫 مسدودسازی کاربر متخلف (Ban)",
                callback_data=f"{USER_BAN_MENU_PREFIX}{customer.pk}",
            )
        ])
    rows.append([_button("↩️ بخش مدیریت کاربران", OPEN_USERS_HUB), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, details), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_user_tier_picker(customer_id: int) -> CatalogMenu:
    customer = Customer.objects.filter(pk=customer_id).first()
    if customer is None:
        return render_users_admin_hub(notice="⚠️ کاربر یافت نشد.")
    cfg = get_vip_runtime_config()
    cur = customer.manual_vip_tier
    title = f"👑 انتخاب سطح کاربری · {' '.join(customer.display_name.split()) or customer.telegram_id}"
    body = "سطح مورد نظر برای این کاربر را انتخاب کنید (در حالت خودکار، سطح بر اساس مجموع خریدهای قطعی محاسبه می‌شود):"

    options = [
        ("auto", "🔄 خودکار بر اساس میزان خرید"),
        ("bronze", f"🥉 برنزی ({_number(cfg.bronze_discount_percent)}٪)"),
        ("silver", f"🥈 نقره‌ای ({_number(cfg.silver_discount_percent)}٪)"),
        ("gold", f"🥇 طلایی ({_number(cfg.gold_discount_percent)}٪)"),
        ("diamond", f"💎 الماسی ({_number(cfg.diamond_discount_percent)}٪)"),
        ("partner", f"🤝 همکار / نماینده ({_number(cfg.partner_discount_percent)}٪)"),
        ("none", "⚪ کاربر عادی (بدون سطح VIP)"),
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for key, lbl in options:
        mark = "✅ " if cur == key else ""
        rows.append([
            InlineKeyboardButton(
                text=f"{mark}{lbl}",
                callback_data=f"{USER_SET_TIER_PREFIX}{customer.pk}:{key}",
            )
        ])
    rows.append([_button("↩️ بازگشت به پروندهٔ کاربر", f"{USER_VIEW_PREFIX}{customer.pk}")])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_user_pdisc_menu(customer_id: int) -> CatalogMenu:
    customer = Customer.objects.filter(pk=customer_id).first()
    if customer is None:
        return render_users_admin_hub(notice="⚠️ کاربر یافت نشد.")
    prof = resolve_customer_vip_profile(customer)
    title = f"🎁 تخفیف اختصاصی کاربر · {' '.join(customer.display_name.split()) or customer.telegram_id}"
    if prof.personal_discount_percent > 0:
        exp = f"موقت تا {_date(prof.personal_discount_expires_at)}" if prof.personal_discount_expires_at else "دائمی"
        cur_txt = f"تخفیف اختصاصی فعال فعلی · {_number(prof.personal_discount_percent)}٪ ({exp})"
    else:
        cur_txt = "در حال حاضر تخفیف اختصاصی فردی برای این کاربر ثبت نشده است."
    guide = (
        "نوع تخفیف اختصاصی را انتخاب کنید.\n"
        "این تخفیف بدون نیاز به وارد کردن کد تخفیف، خودکار روی سبد خرید این مشتری اعمال می‌شود."
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="♾️ ثبت تخفیف اختصاصی دائمی",
                callback_data=f"{USER_PDISC_ASK_PREFIX}{customer.pk}:0",
            )
        ],
        [
            InlineKeyboardButton(
                text="⏳ تخفیف موقت ۷ روزه",
                callback_data=f"{USER_PDISC_ASK_PREFIX}{customer.pk}:7",
            ),
            InlineKeyboardButton(
                text="⏳ تخفیف موقت ۳۰ روزه",
                callback_data=f"{USER_PDISC_ASK_PREFIX}{customer.pk}:30",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🗓️ تخفیف موقت با تعداد روز دلخواه",
                callback_data=f"{USER_PDISC_ASK_PREFIX}{customer.pk}:c",
            )
        ],
    ]
    if customer.personal_discount_percent > 0:
        rows.append([
            InlineKeyboardButton(
                text="🗑️ حذف تخفیف اختصاصی فعلی",
                callback_data=f"{USER_PDISC_CLEAR_PREFIX}{customer.pk}",
            )
        ])
    rows.append([_button("↩️ بازگشت به پروندهٔ کاربر", f"{USER_VIEW_PREFIX}{customer.pk}")])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, cur_txt, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_pdisc_input_prompt(customer_id: int, duration_spec: str, *, error_message: str = "") -> CatalogMenu:
    if duration_spec == "c":
        title = "🗓️ ثبت تخفیف اختصاصی موقت (روز دلخواه)"
        body = (
            "درصد تخفیف (۱ تا ۱۰۰) و تعداد روز اعتبار را با فاصله وارد کنید؛ همچنین می‌توانید پس از علامت | یادداشت بنویسید:\n"
            "مثال برای ۲۰ درصد به مدت ۱۴ روز:\n"
            "20 14 | هدیه مشتری ویژه"
        )
    elif duration_spec == "0":
        title = "♾️ ثبت تخفیف اختصاصی دائمی"
        body = (
            "درصد تخفیف دائمی (۱ تا ۱۰۰) را ارسال کنید (می‌توانید پس از | توضیح اختیاری بنویسید):\n"
            "مثال:\n"
            "15 | مشتری وفادار"
        )
    else:
        title = f"⏳ ثبت تخفیف اختصاصی موقت ({_number(int(duration_spec))} روزه)"
        body = (
            "درصد تخفیف (۱ تا ۱۰۰) را ارسال کنید (می‌توانید پس از | توضیح اختیاری بنویسید):\n"
            "مثال:\n"
            "25 | جبران تأخیر"
        )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", f"{USER_PDISC_MENU_PREFIX}{customer_id}"), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_user_ban_menu(customer_id: int) -> CatalogMenu:
    customer = Customer.objects.filter(pk=customer_id).first()
    if customer is None:
        return render_users_admin_hub(notice="⚠️ کاربر یافت نشد.")
    title = f"🚫 مسدودسازی کاربر · {' '.join(customer.display_name.split()) or customer.telegram_id}"
    body = "مدت مسدودسازی حساب این کاربر را انتخاب کنید:"
    rows = [
        [InlineKeyboardButton(text="🚫 مسدودسازی دائمی", callback_data=f"{USER_BAN_ASK_PREFIX}{customer.pk}:perm")],
        [
            InlineKeyboardButton(text="⏳ موقت ۲۴ ساعت", callback_data=f"{USER_BAN_ASK_PREFIX}{customer.pk}:24h"),
            InlineKeyboardButton(text="⏳ موقت ۷ روز", callback_data=f"{USER_BAN_ASK_PREFIX}{customer.pk}:7d"),
        ],
        [
            InlineKeyboardButton(text="⏳ موقت ۳۰ روز", callback_data=f"{USER_BAN_ASK_PREFIX}{customer.pk}:30d"),
            InlineKeyboardButton(text="🗓️ تعداد روز دلخواه", callback_data=f"{USER_BAN_ASK_PREFIX}{customer.pk}:custom"),
        ],
        [_button("↩️ بازگشت به پروندهٔ کاربر", f"{USER_VIEW_PREFIX}{customer.pk}")],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_ban_input_prompt(customer_id: int, ban_spec: str, *, error_message: str = "") -> CatalogMenu:
    if ban_spec == "custom":
        title = "🗓️ مسدودسازی موقت با تعداد روز دلخواه"
        body = (
            "تعداد روز مسدودیت و علت آن را با علامت | جدا کرده و بفرستید:\n"
            "مثال برای ۳ روز:\n"
            "3 | تخلف از قوانین پشتیبانی"
        )
    else:
        labels = {"perm": "دائمی", "24h": "۲۴ ساعت", "7d": "۷ روز", "30d": "۳۰ روز"}
        title = f"🚫 ثبت علت مسدودسازی ({labels.get(ban_spec, ban_spec)})"
        body = (
            "علت مسدودسازی کاربر را بنویسید (این متن به کاربر نمایش داده می‌شود).\n"
            "اگر نمی‌خواهید علتی درج شود، خط تیره (-) ارسال کنید."
        )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", f"{USER_BAN_MENU_PREFIX}{customer_id}"), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ---------------------------------------------------------------------------
# 3. Callback & Typed Input Handlers
# ---------------------------------------------------------------------------


def handle_admin_users_vip_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> tuple[CatalogMenu, bool]:
    """Return (menu, should_flush_customer_notifications)."""
    if data == OPEN_VIP_HUB:
        clear_pending_input(bot_id, chat_id)
        return render_vip_settings_hub(), False

    if data == VIP_TOGGLE_ENABLED:
        clear_pending_input(bot_id, chat_id)
        with transaction.atomic():
            obj = get_or_create_vip_settings_for_update()
            obj.vip_tiers_enabled = not obj.vip_tiers_enabled
            obj.save(update_fields=["vip_tiers_enabled", "updated_at"])
        state = "فعال شد 🟢" if obj.vip_tiers_enabled else "غیرفعال شد 🔴"
        return render_vip_settings_hub(notice=f"✅ سیستم پلکان خودکار VIP بر اساس خرید {state}"), False

    if data == VIP_TOGGLE_STACK:
        clear_pending_input(bot_id, chat_id)
        with transaction.atomic():
            obj = get_or_create_vip_settings_for_update()
            obj.allow_stacking_with_coupon = not obj.allow_stacking_with_coupon
            obj.save(update_fields=["allow_stacking_with_coupon", "updated_at"])
        state = "مجاز شد 🟢" if obj.allow_stacking_with_coupon else "غیرمجاز شد 🔴"
        return render_vip_settings_hub(notice=f"✅ تجمیع تخفیف VIP با کد تخفیف {state}"), False

    if data.startswith(VIP_EDIT_TIER_PREFIX):
        tier_key = data[len(VIP_EDIT_TIER_PREFIX):]
        if tier_key not in (*_TIER_FIELD_MAP.keys(), "partner"):
            return render_vip_settings_hub(), False
        cache.set(pending_input_key(bot_id, chat_id), ("vip_tier_edit", message_id, tier_key), INPUT_TTL)
        return _render_vip_tier_prompt(tier_key), False

    if data == OPEN_USERS_HUB:
        clear_pending_input(bot_id, chat_id)
        return render_users_admin_hub(), False

    if data == USER_SEARCH_ASK:
        cache.set(pending_input_key(bot_id, chat_id), ("user_search", message_id), INPUT_TTL)
        return _render_user_search_prompt(), False

    if data.startswith(USER_LIST_PREFIX):
        clear_pending_input(bot_id, chat_id)
        parts = data[len(USER_LIST_PREFIX):].split(":")
        if len(parts) == 2:
            fk, pg_raw = parts
            pg = _parse_pos_int(pg_raw) or 1
            return render_users_list(fk, pg), False
        return render_users_admin_hub(), False

    if data.startswith(USER_VIEW_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_VIEW_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        return render_admin_user_detail(cid), False

    if data.startswith(USER_TIER_MENU_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_TIER_MENU_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        return _render_user_tier_picker(cid), False

    if data.startswith(USER_SET_TIER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        parts = data[len(USER_SET_TIER_PREFIX):].split(":")
        if len(parts) != 2:
            return render_users_admin_hub(), False
        cid = _parse_pos_int(parts[0])
        tier_val = parts[1]
        if cid is None:
            return render_users_admin_hub(), False
        try:
            updated = set_customer_manual_vip_tier(customer_id=cid, tier=tier_val)
        except ValidationError as exc:
            return render_admin_user_detail(cid, notice=f"❌ {' '.join(exc.messages)}"), False
        return render_admin_user_detail(cid, notice=f"✅ سطح کاربری به «{updated.get_manual_vip_tier_display()}» تغییر یافت."), True

    if data.startswith(USER_PDISC_MENU_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_PDISC_MENU_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        return _render_user_pdisc_menu(cid), False

    if data.startswith(USER_PDISC_CLEAR_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_PDISC_CLEAR_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        try:
            set_customer_personal_discount(customer_id=cid, percent=0)
        except ValidationError as exc:
            return render_admin_user_detail(cid, notice=f"❌ {' '.join(exc.messages)}"), False
        return render_admin_user_detail(cid, notice="✅ تخفیف اختصاصی کاربر حذف شد."), False

    if data.startswith(USER_PDISC_ASK_PREFIX):
        parts = data[len(USER_PDISC_ASK_PREFIX):].split(":")
        if len(parts) != 2:
            return render_users_admin_hub(), False
        cid = _parse_pos_int(parts[0])
        dur_spec = parts[1]
        if cid is None or dur_spec not in ("0", "7", "30", "c"):
            return render_users_admin_hub(), False
        cache.set(pending_input_key(bot_id, chat_id), ("user_pdisc", message_id, cid, dur_spec), INPUT_TTL)
        return _render_pdisc_input_prompt(cid, dur_spec), False

    if data.startswith(USER_BAN_MENU_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_BAN_MENU_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        return _render_user_ban_menu(cid), False

    if data.startswith(USER_BAN_ASK_PREFIX):
        parts = data[len(USER_BAN_ASK_PREFIX):].split(":")
        if len(parts) != 2:
            return render_users_admin_hub(), False
        cid = _parse_pos_int(parts[0])
        ban_spec = parts[1]
        if cid is None or ban_spec not in ("perm", "24h", "7d", "30d", "custom"):
            return render_users_admin_hub(), False
        cache.set(pending_input_key(bot_id, chat_id), ("user_ban", message_id, cid, ban_spec), INPUT_TTL)
        return _render_ban_input_prompt(cid, ban_spec), False

    if data.startswith(USER_UNBAN_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_UNBAN_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        try:
            unban_customer(customer_id=cid)
        except ValidationError as exc:
            return render_admin_user_detail(cid, notice=f"❌ {' '.join(exc.messages)}"), False
        return render_admin_user_detail(cid, notice="✅ مسدودیت کاربر برطرف شد."), True

    if data.startswith(USER_TOGGLE_PHONE_EXEMPT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_TOGGLE_PHONE_EXEMPT_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        try:
            updated = toggle_customer_phone_exempt(cid)
        except ValidationError as exc:
            return render_admin_user_detail(cid, notice=f"❌ {' '.join(exc.messages)}"), False
        msg = (
            "🛡️ معافیت دستی از شرط احراز موبایل برای این کاربر فعال شد."
            if updated.phone_verification_exempt
            else "✅ معافیت احراز موبایل این کاربر لغو شد."
        )
        return render_admin_user_detail(cid, notice=msg), False

    if data.startswith(USER_CLEAR_PHONE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = _parse_pos_int(data[len(USER_CLEAR_PHONE_PREFIX):])
        if cid is None:
            return render_users_admin_hub(), False
        try:
            clear_customer_verified_phone(cid)
        except ValidationError as exc:
            return render_admin_user_detail(cid, notice=f"❌ {' '.join(exc.messages)}"), False
        return render_admin_user_detail(cid, notice="🗑️ شماره موبایل تأییدشدهٔ کاربر پاک (بازنشانی) شد."), False

    return render_users_admin_hub(), False


def apply_typed_admin_users_vip_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> tuple[CatalogMenu, bool]:
    mode = pending_state[0]
    text_clean = (raw_text or "").strip()

    if mode == "vip_tier_edit":
        _, _msg_id, tier_key = pending_state
        norm = _clean_digits(text_clean)
        if tier_key == "partner":
            if not re.fullmatch(r"\d{1,3}", norm):
                return _render_vip_tier_prompt("partner", error_message="درصد تخفیف همکار باید عددی بین ۰ تا ۱۰۰ باشد."), False
            pct = int(norm)
            if not 0 <= pct <= 100:
                return _render_vip_tier_prompt("partner", error_message="درصد تخفیف همکار باید بین ۰ تا ۱۰۰ باشد."), False
            try:
                with transaction.atomic():
                    obj = get_or_create_vip_settings_for_update()
                    obj.partner_discount_percent = pct
                    obj.full_clean()
                    obj.save(update_fields=["partner_discount_percent", "updated_at"])
            except ValidationError as exc:
                return _render_vip_tier_prompt("partner", error_message=" ".join(exc.messages)), False
            clear_pending_input(bot_id, chat_id)
            return render_vip_settings_hub(notice=f"✅ درصد تخفیف سطح همکار روی {_number(pct)}٪ تنظیم شد."), False

        parts = norm.split()
        if len(parts) != 2 or not all(p.isdecimal() for p in parts):
            return _render_vip_tier_prompt(
                tier_key,
                error_message="لطفاً دقیقاً دو عدد صحیح با فاصله وارد کنید: «حداقل_خرید_تومان درصد_تخفیف» (مثلاً: 10000000 10).",
            ), False
        spend_val = int(parts[0])
        pct_val = int(parts[1])
        if spend_val < 1 or not 0 <= pct_val <= 100:
            return _render_vip_tier_prompt(
                tier_key,
                error_message="مبلغ حداقل خرید باید بزرگ‌تر از صفر و درصد تخفیف بین ۰ تا ۱۰۰ باشد.",
            ), False
        label, spend_attr, pct_attr = _TIER_FIELD_MAP[tier_key]
        try:
            with transaction.atomic():
                obj = get_or_create_vip_settings_for_update()
                setattr(obj, spend_attr, Decimal(spend_val))
                setattr(obj, pct_attr, pct_val)
                obj.full_clean()
                obj.save(update_fields=[spend_attr, pct_attr, "updated_at"])
        except ValidationError as exc:
            return _render_vip_tier_prompt(tier_key, error_message=" ".join(exc.messages)), False
        clear_pending_input(bot_id, chat_id)
        return render_vip_settings_hub(
            notice=f"✅ {label} روی حداقل خرید {_number(spend_val)} {TOMAN_UNIT} و {_number(pct_val)}٪ تخفیف ذخیره شد."
        ), False

    if mode == "user_search":
        query_norm = _clean_digits(text_clean).lstrip("#")
        if not query_norm:
            return _render_user_search_prompt(error_message="عبارت جست‌وجو خالی است."), False
        base = customers_with_wallet_summary()
        try:
            norm_phone = normalize_e164_phone(query_norm)
        except ValidationError:
            norm_phone = ""
        if norm_phone:
            exact_p = base.filter(verified_phone_number=norm_phone).first()
            if exact_p is not None:
                clear_pending_input(bot_id, chat_id)
                return render_admin_user_detail(exact_p.pk), False
        if query_norm.isdecimal():
            exact = base.filter(telegram_id=int(query_norm)).first()
            if exact is not None:
                clear_pending_input(bot_id, chat_id)
                return render_admin_user_detail(exact.pk), False
        uname_q = text_clean.lstrip("@").strip()
        if text_clean.startswith("@") and uname_q:
            exact_u = base.filter(username__iexact=uname_q).first()
            if exact_u is not None:
                clear_pending_input(bot_id, chat_id)
                return render_admin_user_detail(exact_u.pk), False

        search_q = Q(display_name__icontains=text_clean) | Q(username__icontains=uname_q)
        digits_only = re.sub(r"\D", "", query_norm)
        if len(digits_only) >= 4:
            phone_tail = digits_only[1:] if digits_only.startswith("09") else digits_only
            search_q |= Q(verified_phone_number__icontains=phone_tail)
        matches = list(base.filter(search_q).order_by("-joined_at", "-pk")[:10])
        if not matches:
            return _render_user_search_prompt(error_message="هیچ کاربری با این مشخصات یافت نشد."), False
        clear_pending_input(bot_id, chat_id)
        if len(matches) == 1:
            return render_admin_user_detail(matches[0].pk), False
        cfg = get_vip_runtime_config()
        title = f"🔎 نتایج جست‌وجو برای «{_shorten(text_clean, 40)}»"
        rows = [
            [
                InlineKeyboardButton(
                    text=_customer_short_button_label(c, cfg),
                    callback_data=f"{USER_VIEW_PREFIX}{c.pk}",
                )
            ]
            for c in matches
        ]
        rows.append([_button("🔎 جست‌وجوی جدید", USER_SEARCH_ASK), _button("↩️ مدیریت کاربران", OPEN_USERS_HUB)])
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(_message(title, "کاربر مورد نظر را انتخاب کنید:"), InlineKeyboardMarkup(inline_keyboard=rows), [bold]), False

    if mode == "user_pdisc":
        _, _msg_id, cid, dur_spec = pending_state
        head, _, note_part = text_clean.partition("|")
        nums = _clean_digits(head).split()
        if dur_spec == "c":
            if len(nums) != 2 or not all(n.isdecimal() for n in nums):
                return _render_pdisc_input_prompt(
                    cid, dur_spec, error_message="فرمت صحیح: «درصد تعداد_روز | یادداشت اختیاری» (مثلاً: 20 14 | هدیه)."
                ), False
            pct = int(nums[0])
            days = int(nums[1])
            if not 1 <= pct <= 100 or not 1 <= days <= 3650:
                return _render_pdisc_input_prompt(
                    cid, dur_spec, error_message="درصد باید بین ۱ تا ۱۰۰ و تعداد روز بین ۱ تا ۳۶۵۰ باشد."
                ), False
        else:
            if len(nums) != 1 or not nums[0].isdecimal():
                return _render_pdisc_input_prompt(
                    cid, dur_spec, error_message="لطفاً درصد تخفیف (عددی بین ۱ تا ۱۰۰) را وارد کنید."
                ), False
            pct = int(nums[0])
            if not 1 <= pct <= 100:
                return _render_pdisc_input_prompt(
                    cid, dur_spec, error_message="درصد تخفیف باید عددی بین ۱ تا ۱۰۰ باشد."
                ), False
            days = None if dur_spec == "0" else int(dur_spec)

        try:
            set_customer_personal_discount(
                customer_id=cid,
                percent=pct,
                duration_days=days,
                note=note_part.strip(),
            )
        except ValidationError as exc:
            return _render_pdisc_input_prompt(cid, dur_spec, error_message=" ".join(exc.messages)), False
        clear_pending_input(bot_id, chat_id)
        dur_lbl = f"موقت ({_number(days)} روزه)" if days else "دائمی"
        return render_admin_user_detail(cid, notice=f"✅ تخفیف اختصاصی {_number(pct)}٪ ({dur_lbl}) برای کاربر فعال شد."), True

    if mode == "user_ban":
        _, _msg_id, cid, ban_spec = pending_state
        dur_days = None
        dur_hours = None
        if ban_spec == "custom":
            days_part, sep, reason_part = text_clean.partition("|")
            days_norm = _clean_digits(days_part)
            if not days_norm.isdecimal() or not 1 <= int(days_norm) <= 3650:
                return _render_ban_input_prompt(
                    cid, ban_spec, error_message="فرمت صحیح: «تعداد_روز | علت مسدودیت» (مثلاً: 3 | تخلف قوانین)."
                ), False
            dur_days = int(days_norm)
            reason = reason_part.strip() if sep else ""
        else:
            reason = "" if text_clean in ("-", "—") else text_clean
            if ban_spec == "24h":
                dur_hours = 24
            elif ban_spec == "7d":
                dur_days = 7
            elif ban_spec == "30d":
                dur_days = 30

        try:
            ban_customer(
                customer_id=cid,
                reason=reason,
                duration_days=dur_days,
                duration_hours=dur_hours,
            )
        except ValidationError as exc:
            return _render_ban_input_prompt(cid, ban_spec, error_message=" ".join(exc.messages)), False
        clear_pending_input(bot_id, chat_id)
        return render_admin_user_detail(cid, notice="🚫 کاربر با موفقیت مسدود شد."), True

    clear_pending_input(bot_id, chat_id)
    return render_users_admin_hub(), False
