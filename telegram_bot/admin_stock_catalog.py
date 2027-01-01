"""In-bot Telegram Admin Manager (/stock, /catalog, /coupons) for quick account restock, price editing, and discount codes."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from catalog.models import DiscountCode, Product, StockUnit, TOMAN_UNIT
from orders.bot_catalog_admin import (
    clear_product_banner,
    coupons_with_usage_summary,
    create_auto_stock_plan_from_spec,
    create_discount_code_from_spec,
    cycle_discount_per_customer_limit,
    plans_with_stock_and_waitlist_summary,
    restock_plan_from_raw_input,
    set_discount_product_scope,
    set_product_account_terms,
    set_product_banner_url,
    set_product_telegram_banner,
    toggle_discount_code_active,
    toggle_discount_first_purchase_only,
    toggle_plan_active_state,
    toggle_product_terms_requirement,
    update_plan_activation_guide,
    update_plan_duration_days,
    update_plan_price_toman,
    update_plan_stars_price,
    update_plan_usd_price,
)
from orders.exchange_rates import format_usd_decimal, resolve_plan_toman_price
from orders.models import StockWaitlistEntry
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _date, _message, _number, _shorten, _text_length


STOCK_ADMIN_PREFIX = "catalog:adm:stk:"
OPEN_STOCK_HUB = STOCK_ADMIN_PREFIX + "hub"
LIST_PLANS_PREFIX = STOCK_ADMIN_PREFIX + "ls:"  # catalog:adm:stk:ls:<filter>:<page>
PLAN_VIEW_PREFIX = STOCK_ADMIN_PREFIX + "pv:"
ASK_NEW_AUTO_PLAN = STOCK_ADMIN_PREFIX + "newp"
ASK_RESTOCK_CODE_PREFIX = STOCK_ADMIN_PREFIX + "rc:"
ASK_RESTOCK_SINGLE_PREFIX = STOCK_ADMIN_PREFIX + "rt:"
ASK_RESTOCK_LINK_PREFIX = STOCK_ADMIN_PREFIX + "rl:"
ASK_PRICE_PREFIX = STOCK_ADMIN_PREFIX + "pr:"
ASK_USD_PRICE_PREFIX = STOCK_ADMIN_PREFIX + "usd:"
ASK_STARS_PREFIX = STOCK_ADMIN_PREFIX + "st:"
ASK_DAYS_PREFIX = STOCK_ADMIN_PREFIX + "dy:"
ASK_GUIDE_PREFIX = STOCK_ADMIN_PREFIX + "gd:"
TOGGLE_PLAN_PREFIX = STOCK_ADMIN_PREFIX + "tg:"
PROD_MEDIA_TERMS_PREFIX = STOCK_ADMIN_PREFIX + "pmt:"
ASK_PROD_BANNER_PREFIX = STOCK_ADMIN_PREFIX + "pbn:"
CLEAR_PROD_BANNER_PREFIX = STOCK_ADMIN_PREFIX + "pbc:"
ASK_PROD_TERMS_PREFIX = STOCK_ADMIN_PREFIX + "ptr:"
TOGGLE_PROD_TERMS_PREFIX = STOCK_ADMIN_PREFIX + "ptt:"
PLAN_LINKS_PREFIX = STOCK_ADMIN_PREFIX + "lnk:"
PLAN_SEND_CHANNEL_POST_PREFIX = STOCK_ADMIN_PREFIX + "post:"

COUPON_ADMIN_PREFIX = "catalog:adm:cpn:"
OPEN_COUPONS_HUB = COUPON_ADMIN_PREFIX + "hub"
COUPON_PAGE_PREFIX = COUPON_ADMIN_PREFIX + "pg:"
ASK_NEW_COUPON = COUPON_ADMIN_PREFIX + "new"
COUPON_VIEW_PREFIX = COUPON_ADMIN_PREFIX + "v:"
COUPON_TOGGLE_PREFIX = COUPON_ADMIN_PREFIX + "tg:"
COUPON_FIRST_PREFIX = COUPON_ADMIN_PREFIX + "fp:"
COUPON_PERUSER_PREFIX = COUPON_ADMIN_PREFIX + "pu:"
COUPON_SCOPE_MENU_PREFIX = COUPON_ADMIN_PREFIX + "sc:"
COUPON_SET_SCOPE_PREFIX = COUPON_ADMIN_PREFIX + "ss:"  # catalog:adm:cpn:ss:<cpn_id>:<prod_id_or_0>

STATE_TTL = 3600


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-stk-cpn:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def _render_prompt(title: str, prompt: str, back_callback: str, *, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=back_callback)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ==============================================================================
# Stock Restock & Plan Price / Catalog Editor (/stock, /catalog)
# ==============================================================================

def render_admin_stock_hub(*, filter_mode: str = "low", page: int = 1, notice: str = "") -> CatalogMenu:
    if filter_mode not in ("low", "stock", "all"):
        filter_mode = "low"
    page = max(1, int(page))
    per_page = 7

    all_stock_plans = list(plans_with_stock_and_waitlist_summary(only_stock_plans=True, include_inactive=True))
    out_of_stock_cnt = sum(1 for p in all_stock_plans if p.is_active and p.product.is_active and p.available_stock_cnt == 0)
    total_waiting_cnt = StockWaitlistEntry.objects.filter(status=StockWaitlistEntry.Status.WAITING).count()

    if filter_mode == "low":
        items_all = [
            p
            for p in all_stock_plans
            if (p.is_active and p.product.is_active and (p.available_stock_cnt <= 3 or p.waiting_customers_cnt > 0))
        ]
        items_all.sort(key=lambda p: (-p.waiting_customers_cnt, p.available_stock_cnt, p.pk))
        if not items_all and all_stock_plans:
            # Automatically fall back to showing all stock plans if none are low/empty!
            filter_mode = "stock"
            items_all = sorted(all_stock_plans, key=lambda p: (not p.is_active, p.available_stock_cnt, p.pk))
    elif filter_mode == "stock":
        items_all = sorted(all_stock_plans, key=lambda p: (not p.is_active, -p.waiting_customers_cnt, p.available_stock_cnt, p.pk))
    else:
        every_plan = list(plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True))
        items_all = sorted(every_plan, key=lambda p: (not p.is_active, p.product.name, p.sort_order, p.pk))

    total = len(items_all)
    slice_items = items_all[(page - 1) * per_page : page * per_page]

    title = "📥 شارژ سریع انبار اکانت/کد و ویرایش قیمت‌ها"
    summary_lines = [
        f"• پلن‌های انبار کد تمام‌شده (۰ موجودی) · {_number(out_of_stock_cnt)} پلن",
        f"• مشتریان منتظر در «🔔 خبرم کن» · {_number(total_waiting_cnt)} نفر",
        "",
        "💡 روی هر پلن بزنید تا مستقیماً با «ارسال متن خط‌به‌خط» یا «آپلود فایل .txt» انبار آن را شارژ کنید "
        "(اعلان موجود شدن خودکار برای منتظران ارسال می‌شود) یا قیمت آن را تغییر دهید:",
    ]
    if not slice_items:
        summary_lines.append("\nهنوز پلنی در این بخش وجود ندارد.")

    filter_tabs = [
        InlineKeyboardButton(
            text=("✅ کم‌موجودی/منتظر" if filter_mode == "low" else "🚨 کم‌موجودی/منتظر"),
            callback_data=f"{LIST_PLANS_PREFIX}low:1",
        ),
        InlineKeyboardButton(
            text=("✅ انبار کد" if filter_mode == "stock" else "📦 انبار کد"),
            callback_data=f"{LIST_PLANS_PREFIX}stock:1",
        ),
        InlineKeyboardButton(
            text=("✅ همهٔ پلن‌ها" if filter_mode == "all" else "🗂️ همهٔ پلن‌ها"),
            callback_data=f"{LIST_PLANS_PREFIX}all:1",
        ),
    ]

    rows: list[list[InlineKeyboardButton]] = [filter_tabs]
    for p in slice_items:
        active_flag = p.is_active and p.product.is_active and p.product.category.is_active
        icon = "🗄️" if not active_flag else (
            "🌐" if p.supplier_provider_id else (
                "👨‍💻" if p.manual_fulfillment else ("🚨" if p.available_stock_cnt == 0 else "🟢")
            )
        )
        stock_badge = (
            "API" if p.supplier_provider_id else (
                "دستی" if p.manual_fulfillment else f"موجودی {_number(p.available_stock_cnt)}"
            )
        )
        wait_badge = f" · 🔔{_number(p.waiting_customers_cnt)}" if p.waiting_customers_cnt > 0 else ""
        lbl = _shorten(f"{icon} {p.product.name} — {p.name}", 28)
        eff_tmn = resolve_plan_toman_price(p)
        usd_tag = f"{format_usd_decimal(p.usd_price, include_persian_unit=False)} / " if p.usd_price is not None else ""
        rows.append([
            InlineKeyboardButton(
                text=f"{lbl} ({usd_tag}{_number(eff_tmn)} ت · {stock_badge}{wait_badge})",
                callback_data=f"{PLAN_VIEW_PREFIX}{p.pk}",
            )
        ])

    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"{LIST_PLANS_PREFIX}{filter_mode}:{page - 1}"))
    if page * per_page < total:
        nav_row.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"{LIST_PLANS_PREFIX}{filter_mode}:{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="➕ تعریف محصول/پلن جدید (انبار خودکار)", callback_data=ASK_NEW_AUTO_PLAN)
    ])
    rows.append([
        InlineKeyboardButton(text="🎟️ مدیریت کدهای تخفیف", callback_data=OPEN_COUPONS_HUB),
        InlineKeyboardButton(text="↩️ پنل مدیریت", callback_data="catalog:adm:open"),
    ])
    rows.append([_button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(summary_lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_plan_detail(plan_id: int, *, notice: str = "") -> CatalogMenu:
    plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=plan_id).first()
    if plan is None:
        return render_admin_stock_hub(notice="⚠️ پلن مورد نظر یافت نشد.")

    hierarchy_active = plan.is_active and plan.product.is_active and plan.product.category.is_active
    state_lbl = "🟢 فعال و قابل نمایش در ویترین" if hierarchy_active else (
        "🗄️ پلن بایگانی‌شده" if not plan.is_active else "🟡 محصول یا دسته‌بندی والد بایگانی است"
    )
    stars_lbl = f"{_number(plan.stars_price)} ⭐ (اختصاصی)" if plan.stars_price else "خودکار بر اساس نرخ پنل"
    mode_lbl = (
        f"🌐 فروش مجدد API ({plan.supplier_provider.name})"
        if plan.supplier_provider_id
        else ("👨‍💻 تحویل دستی اپراتور" if plan.manual_fulfillment else "📦 تحویل خودکار از انبار کد/اکانت")
    )

    eff_tmn = resolve_plan_toman_price(plan)
    usd_lbl = (
        f"{format_usd_decimal(plan.usd_price)} (مبنای قیمت لحظه‌ای تومانی و پرداخت کریپتو)"
        if plan.usd_price is not None
        else "ثبت‌نشده (فقط قیمت ثابت تومانی)"
    )
    title = f"⚙️ مدیریت پلن · {_shorten(plan.product.name, 26)}"
    lines = [
        f"دسته‌بندی · {plan.product.category.name}",
        f"محصول · {plan.product.name}",
        f"پلن · {plan.name} ({_number(plan.duration_days)} روز)",
        f"وضعیت · {state_lbl}",
        f"نوع تحویل · {mode_lbl}",
        f"💵 قیمت دلاری ($) · {usd_lbl}",
        f"💰 قیمت تومانی مؤثر · {_number(eff_tmn)} {TOMAN_UNIT}",
        f"⭐ قیمت استارز · {stars_lbl}",
    ]
    if not plan.is_on_demand_fulfillment:
        lines.extend([
            f"📦 موجودی آزاد فعلی · {_number(plan.available_stock_cnt)} عدد",
            f"🧾 تعداد فروخته‌شده · {_number(plan.sold_stock_cnt)} عدد",
        ])
    lines.append(f"🔔 مشتریان منتظر در «خبرم کن» · {_number(plan.waiting_customers_cnt)} نفر")
    banner_lbl = "ثبت‌شده ✅" if plan.product.has_banner else "بدون بنر (نمایش متنی)"
    terms_lbl = (
        "🟢 فعال (تأیید پیش از پرداخت الزامی است)"
        if plan.product.requires_pre_purchase_terms
        else "⚪ غیرفعال (خرید مستقیم بدون تیک قوانین)"
    )
    lines.extend([
        f"🖼️ بنر محصول · {banner_lbl}",
        f"📜 قوانین اکانت پیش از خرید · {terms_lbl}",
    ])
    if plan.activation_guide:
        lines.append(f"📖 راهنمای فعال‌سازی · {_shorten(' '.join(plan.activation_guide.split()), 140)}")

    rows: list[list[InlineKeyboardButton]] = []
    if not plan.is_on_demand_fulfillment:
        rows.append([
            InlineKeyboardButton(
                text="📥 شارژ سریع اکانت/کد (متن خط‌به‌خط یا فایل .txt)",
                callback_data=f"{ASK_RESTOCK_CODE_PREFIX}{plan.pk}",
            )
        ])
        rows.append([
            InlineKeyboardButton(
                text="📄 ثبت ۱ اکانت چندخطی",
                callback_data=f"{ASK_RESTOCK_SINGLE_PREFIX}{plan.pk}",
            ),
            InlineKeyboardButton(
                text="🔗 شارژ لینک خصوصی",
                callback_data=f"{ASK_RESTOCK_LINK_PREFIX}{plan.pk}",
            ),
        ])

    rows.append([
        InlineKeyboardButton(text="💵 قیمت دلاری ($)", callback_data=f"{ASK_USD_PRICE_PREFIX}{plan.pk}"),
        InlineKeyboardButton(text="💰 تغییر قیمت تومانی", callback_data=f"{ASK_PRICE_PREFIX}{plan.pk}"),
    ])
    rows.append([
        InlineKeyboardButton(text="⭐ تغییر قیمت استارز", callback_data=f"{ASK_STARS_PREFIX}{plan.pk}"),
        InlineKeyboardButton(text="⏱️ تغییر مدت (روز)", callback_data=f"{ASK_DAYS_PREFIX}{plan.pk}"),
    ])
    rows.append([
        InlineKeyboardButton(text="📖 ویرایش راهنما", callback_data=f"{ASK_GUIDE_PREFIX}{plan.pk}"),
    ])
    rows.append([
        InlineKeyboardButton(
            text="🖼️ تصویر بنر و قوانین اکانت محصول",
            callback_data=f"{PROD_MEDIA_TERMS_PREFIX}{plan.pk}",
        )
    ])
    rows.append([
        InlineKeyboardButton(
            text="🔗 لینک مستقیم خرید و پست آمادهٔ کانال",
            callback_data=f"{PLAN_LINKS_PREFIX}{plan.pk}",
        )
    ])
    rows.append([
        InlineKeyboardButton(
            text=("🗄️ بایگانی کردن این پلن" if plan.is_active else "♻️ فعال‌سازی مجدد این پلن"),
            callback_data=f"{TOGGLE_PLAN_PREFIX}{plan.pk}",
        )
    ])
    rows.append([
        InlineKeyboardButton(text="↩️ فهرست پلن‌ها", callback_data=f"{LIST_PLANS_PREFIX}stock:1"),
        _button(HOME_LABEL, HOME),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_product_media_terms(plan_id: int, *, notice: str = "") -> CatalogMenu:
    plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=plan_id).first()
    if plan is None:
        return render_admin_stock_hub(notice="⚠️ پلن یا محصول مورد نظر یافت نشد.")
    product = plan.product
    title = f"🖼️ بنر و قوانین پیش از خرید · {_shorten(product.name, 26)}"

    if product.banner_image:
        banner_state = "🟢 فعال (فایل آپلودشده در پنل وب)"
    elif product.telegram_banner_file_id:
        banner_state = "🟢 فعال (تصویر ثبت‌شده مستقیم در ربات تلگرام)"
    elif product.banner_url:
        banner_state = f"🟢 فعال (لینک HTTPS: {_shorten(product.banner_url, 44)})"
    else:
        banner_state = "⚪ بدون بنر (نمایش متنی استاندارد)"

    terms_state = (
        "🟢 فعال — مشتری پیش از دیدن درگاه پرداخت باید تیک تأیید قوانین را بزند"
        if product.requires_pre_purchase_terms
        else "⚪ غیرفعال — مشتری بدون مرحلهٔ تأیید قوانین مستقیماً خرید می‌کند"
    )
    terms_preview = (
        f"«{_shorten(product.effective_account_terms, 320)}»"
        if product.effective_account_terms
        else "ثبت نشده"
    )

    body = "\n".join([
        f"محصول · {product.name} (تغییرات روی تمام پلن‌های این محصول اعمال می‌شود)",
        f"• وضعیت تصویر/بنر · {banner_state}",
        f"• وضعیت تأیید قوانین پیش از خرید · {terms_state}",
        f"• متن قوانین اکانت · {terms_preview}",
    ])

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🖼️ ارسال عکس یا لینک بنر محصول",
                callback_data=f"{ASK_PROD_BANNER_PREFIX}{plan.pk}",
            )
        ],
    ]
    if product.has_banner:
        rows.append([
            InlineKeyboardButton(
                text="🗑️ حذف تصویر بنر محصول",
                callback_data=f"{CLEAR_PROD_BANNER_PREFIX}{plan.pk}",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text="📜 ثبت / ویرایش متن قوانین اکانت",
            callback_data=f"{ASK_PROD_TERMS_PREFIX}{plan.pk}",
        )
    ])
    rows.append([
        InlineKeyboardButton(
            text=(
                "🟢 الزام تأیید قوانین پیش از خرید: فعال (لمس برای خاموش)"
                if product.requires_pre_purchase_terms
                else "⚪ الزام تأیید قوانین پیش از خرید: غیرفعال (لمس برای روشن)"
            ),
            callback_data=f"{TOGGLE_PROD_TERMS_PREFIX}{plan.pk}",
        )
    ])
    rows.append([
        InlineKeyboardButton(text="↩️ بازگشت به مدیریت پلن", callback_data=f"{PLAN_VIEW_PREFIX}{plan.pk}"),
        _button(HOME_LABEL, HOME),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ==============================================================================
# Discount Code (Coupon) Manager (/coupons, /discounts)
# ==============================================================================

def _format_coupon_value(c: DiscountCode) -> str:
    if c.kind == DiscountCode.Kind.PERCENT:
        cap = f" (تا سقف {_number(c.max_discount_amount)} ت)" if c.max_discount_amount else ""
        return f"{_number(c.value)}٪{cap}"
    return f"{_number(c.value)} {TOMAN_UNIT}"


def _format_coupon_scope(c: DiscountCode) -> str:
    if c.plan_id:
        return f"فقط پلن «{c.plan.product.name} — {c.plan.name}»"
    if c.product_id:
        return f"فقط محصول «{c.product.name}»"
    if c.category_id:
        return f"فقط دستهٔ «{c.category.name}»"
    return "همهٔ محصولات فروشگاه"


def render_admin_coupons_hub(*, page: int = 1, notice: str = "") -> CatalogMenu:
    page = max(1, int(page))
    per_page = 7
    all_coupons = list(coupons_with_usage_summary())
    now = timezone.now()
    active_cnt = sum(
        1
        for c in all_coupons
        if c.is_active and (c.expires_at is None or c.expires_at > now)
    )
    total = len(all_coupons)
    items = all_coupons[(page - 1) * per_page : page * per_page]

    title = f"🎟️ مدیریت و ساخت کدهای تخفیف ({_number(active_cnt)} کد فعال)"
    if not items:
        body = "هنوز هیچ کد تخفیفی ثبت نشده است. روی «➕ ساخت کد تخفیف جدید» بزنید."
    else:
        lines = []
        for idx, c in enumerate(items, start=(page - 1) * per_page + 1):
            expired = bool(c.expires_at and c.expires_at <= now)
            st = "🗄️ بایگانی" if not c.is_active else ("⌛ منقضی" if expired else "🟢 فعال")
            uses_cap = f" از {_number(c.max_total_uses)}" if c.max_total_uses else ""
            lines.append(
                f"{_number(idx)}. {st} · {c.code} · {_format_coupon_value(c)} "
                f"(مصرف: {_number(c.used_orders_cnt)}{uses_cap})"
            )
        body = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ ساخت سریع کد تخفیف جدید", callback_data=ASK_NEW_COUPON)]
    ]
    for c in items:
        expired = bool(c.expires_at and c.expires_at <= now)
        icon = "🗄️" if not c.is_active else ("⌛" if expired else "🎟️")
        rows.append([
            InlineKeyboardButton(
                text=f"{icon} {c.code} · {_format_coupon_value(c)} ({_number(c.used_orders_cnt)} مصرف)",
                callback_data=f"{COUPON_VIEW_PREFIX}{c.pk}",
            )
        ])

    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"{COUPON_PAGE_PREFIX}{page - 1}"))
    if page * per_page < total:
        nav_row.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"{COUPON_PAGE_PREFIX}{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="📥 انبار و قیمت‌ها", callback_data=OPEN_STOCK_HUB),
        InlineKeyboardButton(text="↩️ پنل مدیریت", callback_data="catalog:adm:open"),
    ])
    rows.append([_button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_coupon_detail(coupon_id: int, *, notice: str = "") -> CatalogMenu:
    coupon = coupons_with_usage_summary().filter(pk=coupon_id).first()
    if coupon is None:
        return render_admin_coupons_hub(notice="⚠️ کد تخفیف مورد نظر یافت نشد.")

    now = timezone.now()
    expired = bool(coupon.expires_at and coupon.expires_at <= now)
    state_lbl = "🗄️ بایگانی‌شده (غیرفعال)" if not coupon.is_active else (
        "⌛ منقضی‌شده" if expired else "🟢 فعال و قابل استفاده"
    )
    cap_lbl = f"{_number(coupon.max_total_uses)} بار" if coupon.max_total_uses else "نامحدود"
    per_user_lbl = f"حداکثر {_number(coupon.max_uses_per_customer)} بار" if coupon.max_uses_per_customer else "نامحدود"
    exp_lbl = _date(coupon.expires_at) if coupon.expires_at else "دائمی (بدون انقضا)"
    min_ord_lbl = f"{_number(coupon.min_order_amount)} {TOMAN_UNIT}" if coupon.min_order_amount > 0 else "بدون شرط حداقل مبلغ"

    title = f"🎟️ جزئیات کد تخفیف · {coupon.code}"
    details = [
        f"وضعیت · {state_lbl}",
        f"کد تخفیف (کپی) · {coupon.code}",
        f"مقدار تخفیف · {_format_coupon_value(coupon)}",
        f"حداقل مبلغ خرید · {min_ord_lbl}",
        f"دفعات استفاده تا کنون · {_number(coupon.used_orders_cnt)} (سقف کل: {cap_lbl})",
        f"سقف استفاده هر مشتری · {per_user_lbl}",
        f"مخصوص خرید اول · {'✅ بله' if coupon.first_purchase_only else ' خیر'}",
        f"محدودهٔ اعمال · {_format_coupon_scope(coupon)}",
        f"اعتبار زمانی · {exp_lbl}",
    ]

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🆕 فقط خرید اول: روشن (لمس برای خاموش)"
                    if coupon.first_purchase_only
                    else "⚪ فقط خرید اول: خاموش (لمس برای روشن)"
                ),
                callback_data=f"{COUPON_FIRST_PREFIX}{coupon.pk}",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"👤 سقف هر کاربر: {per_user_lbl} (لمس برای تغییر)",
                callback_data=f"{COUPON_PERUSER_PREFIX}{coupon.pk}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🎯 تغییر محدوده (همه / محصول خاص)",
                callback_data=f"{COUPON_SCOPE_MENU_PREFIX}{coupon.pk}",
            )
        ],
        [
            InlineKeyboardButton(
                text=("🗄️ بایگانی و توقف کد تخفیف" if coupon.is_active else "♻️ فعال‌سازی مجدد کد تخفیف"),
                callback_data=f"{COUPON_TOGGLE_PREFIX}{coupon.pk}",
            )
        ],
        [
            InlineKeyboardButton(text="↩️ فهرست کدهای تخفیف", callback_data=OPEN_COUPONS_HUB),
            _button(HOME_LABEL, HOME),
        ],
    ]
    full_text = _message(title, notice, "\n".join(details))
    entities = [MessageEntity(type="bold", offset=0, length=_text_length(title))]
    marker = f"کد تخفیف (کپی) · {coupon.code}"
    idx = full_text.find(marker)
    if idx != -1:
        prefix_str = full_text[: idx + len("کد تخفیف (کپی) · ")]
        entities.append(
            MessageEntity(
                type="code",
                offset=_text_length(prefix_str),
                length=_text_length(coupon.code),
            )
        )
    return CatalogMenu(full_text, InlineKeyboardMarkup(inline_keyboard=rows), entities)


def _render_coupon_scope_picker(coupon_id: int) -> CatalogMenu:
    products = list(Product.objects.active().order_by("sort_order", "pk")[:14])
    title = "🎯 انتخاب محدودهٔ اعمال کد تخفیف"
    body = "مشخص کنید این کد تخفیف روی همهٔ محصولات فروشگاه اعمال شود یا فقط روی یک محصول خاص:"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🌐 همهٔ محصولات فروشگاه (بدون محدودیت)",
                callback_data=f"{COUPON_SET_SCOPE_PREFIX}{coupon_id}:0",
            )
        ]
    ]
    for p in products:
        rows.append([
            InlineKeyboardButton(
                text=f"📦 فقط «{_shorten(p.name, 34)}»",
                callback_data=f"{COUPON_SET_SCOPE_PREFIX}{coupon_id}:{p.pk}",
            )
        ])
    rows.append([InlineKeyboardButton(text="↩️ بازگشت به کد تخفیف", callback_data=f"{COUPON_VIEW_PREFIX}{coupon_id}")])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


# ==============================================================================
# Callback & Input Dispatchers
# ==============================================================================

def handle_admin_stock_or_coupon_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> tuple[CatalogMenu, bool]:
    """Return (CatalogMenu, should_flush_customer_notifications)."""
    if data == OPEN_STOCK_HUB:
        clear_pending_input(bot_id, chat_id)
        return render_admin_stock_hub(), False

    if data.startswith(LIST_PLANS_PREFIX):
        clear_pending_input(bot_id, chat_id)
        parts = data[len(LIST_PLANS_PREFIX) :].split(":")
        f_mode = parts[0] if parts else "low"
        p_num = int(parts[1]) if len(parts) >= 2 and parts[1].isdecimal() else 1
        return render_admin_stock_hub(filter_mode=f_mode, page=p_num), False

    if data.startswith(PLAN_VIEW_PREFIX):
        clear_pending_input(bot_id, chat_id)
        pid = int(data[len(PLAN_VIEW_PREFIX) :])
        return render_admin_plan_detail(pid), False

    if data == ASK_NEW_AUTO_PLAN:
        cache.set(pending_input_key(bot_id, chat_id), ("new_auto_plan", message_id, 0), STATE_TTL)
        return (
            _render_prompt(
                "➕ تعریف محصول و پلن جدید (تحویل خودکار از انبار)",
                "مشخصات را با جداکنندهٔ | به ترتیب زیر بفرستید:\n\n"
                "نام دسته‌بندی | نام محصول | نام پلن | مدت (روز) | قیمت (تومان) | راهنمای فعال‌سازی (اختیاری)\n\n"
                "نمونه:\n"
                "هوش مصنوعی | اکانت ChatGPT Plus | اختصاصی ۳۰ روزه | 30 | 850000 | پس از ورود رمز را تغییر ندهید.",
                OPEN_STOCK_HUB,
            ),
            False,
        )

    if data.startswith(ASK_RESTOCK_CODE_PREFIX):
        pid = int(data[len(ASK_RESTOCK_CODE_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("restock_code", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "📥 شارژ سریع انبار اکانت / کد لایسنس",
                "اکانت‌ها یا کدهای لایسنس را **هر مورد در یک خط جداگانه** همین‌جا بفرستید، "
                "یا یک **فایل `.txt`** حاوی لیست اکانت‌ها/کدها آپلود کنید!\n\n"
                "نمونه:\n"
                "user1@mail.com:Pass1234\n"
                "user2@mail.com:Pass5678\n\n"
                "🔒 همهٔ موارد با کلید Fernet رمزنگاری می‌شوند، موارد تکراری خودکار رد می‌شوند و "
                "به محض شارژ، به مشتریان منتظر در «🔔 خبرم کن» پیام موجود شدن ارسال می‌گردد.",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_RESTOCK_SINGLE_PREFIX):
        pid = int(data[len(ASK_RESTOCK_SINGLE_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("restock_single_text", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "📄 ثبت ۱ واحد اکانت چندخطی",
                "متن کامل مشخصات این ۱ واحد اکانت (مثلاً ایمیل، پسورد، کد بکاپ و توضیحات در چند خط) را در یک پیام بفرستید:",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_RESTOCK_LINK_PREFIX):
        pid = int(data[len(ASK_RESTOCK_LINK_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("restock_link", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "🔗 شارژ لینک‌های خصوصی تحویل",
                "لینک‌های اختصاصی (با پیشوند https://) را هر لینک در یک سطر بفرستید یا فایل `.txt` آپلود کنید:",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_USD_PRICE_PREFIX):
        pid = int(data[len(ASK_USD_PRICE_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_usd_price", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "💵 تنظیم قیمت دلاری ($) پلن",
                "قیمت پایهٔ دلاری این پلن را وارد کنید (مثلاً 4.99 یا 10؛ قیمت تومانی خودکار بر اساس نرخ لحظه‌ای دلار + درصد پنل محاسبه خواهد شد.\n"
                "برای حذف قیمت دلاری و بازگشت به قیمت ثابت تومانی، عدد 0 یا - بفرستید):",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_PRICE_PREFIX):
        pid = int(data[len(ASK_PRICE_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_price", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                f"💰 تغییر قیمت تومانی پلن",
                f"قیمت جدید این پلن را به {TOMAN_UNIT} وارد کنید (مثلاً 250000؛ سفارش‌های قبلی بدون تغییر حفظ می‌شوند):",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_STARS_PREFIX):
        pid = int(data[len(ASK_STARS_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_stars", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "⭐ تغییر قیمت اختصاصی استارز (XTR)",
                "تعداد استارز اختصاصی این پلن را وارد کنید (برای محاسبهٔ خودکار از نرخ کلی پنل، عدد ۰ یا - بفرستید):",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_DAYS_PREFIX):
        pid = int(data[len(ASK_DAYS_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_days", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "⏱️ تغییر مدت اشتراک پلن",
                "مدت زمان اشتراک این پلن را به «روز» وارد کنید (مثلاً 30 یا 90 یا 365):",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(ASK_GUIDE_PREFIX):
        pid = int(data[len(ASK_GUIDE_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_guide", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "📖 ویرایش راهنمای فعال‌سازی پلن",
                "متن راهنمای استفاده که همراه اکانت/کد برای خریدار ارسال می‌شود را بنویسید (برای حذف، علامت - بفرستید):",
                f"{PLAN_VIEW_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(TOGGLE_PLAN_PREFIX):
        clear_pending_input(bot_id, chat_id)
        pid = int(data[len(TOGGLE_PLAN_PREFIX) :])
        plan, notified = toggle_plan_active_state(plan_id=pid)
        word = "فعال و بازگردانی شد 🟢" if plan.is_active else "بایگانی شد 🗄️"
        extra = f" · 🔔 اعلان موجود شدن برای {_number(notified)} مشتری ارسال شد!" if notified > 0 else ""
        return render_admin_plan_detail(pid, notice=f"✅ پلن {word}{extra}"), notified > 0

    if data.startswith(PROD_MEDIA_TERMS_PREFIX):
        clear_pending_input(bot_id, chat_id)
        pid = int(data[len(PROD_MEDIA_TERMS_PREFIX) :])
        return render_admin_product_media_terms(pid), False

    if data.startswith(ASK_PROD_BANNER_PREFIX):
        pid = int(data[len(ASK_PROD_BANNER_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_prod_banner", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "🖼️ ارسال تصویر / بنر اختصاصی محصول",
                "عکس مورد نظر خود را مستقیماً به‌صورت «تصویر (Photo)» در همین گفت‌وگو ارسال کنید، "
                "یا لینک مستقیم HTTPS تصویر را بفرستید (برای حذف بنر، علامت - بفرستید):",
                f"{PROD_MEDIA_TERMS_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(CLEAR_PROD_BANNER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        pid = int(data[len(CLEAR_PROD_BANNER_PREFIX) :])
        plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=pid).first()
        if plan is None:
            return render_admin_stock_hub(notice="⚠️ پلن یافت نشد."), False
        clear_product_banner(product_id=plan.product_id)
        return render_admin_product_media_terms(pid, notice="🗑️ تصویر بنر محصول حذف شد."), False

    if data.startswith(ASK_PROD_TERMS_PREFIX):
        pid = int(data[len(ASK_PROD_TERMS_PREFIX) :])
        cache.set(pending_input_key(bot_id, chat_id), ("edit_prod_terms", message_id, pid), STATE_TTL)
        return (
            _render_prompt(
                "📜 ثبت / ویرایش قوانین مهم استفاده از اکانت",
                "متن قوانین مهم این محصول را بنویسید (با ذخیرهٔ متن، تیک تأیید پیش از خرید برای این محصول فعال می‌شود؛ "
                "برای حذف کامل قوانین، علامت - بفرستید):\n\n"
                "نمونه: تغییر رمز یا پروفایل اکانت اشتراکی باعث ابطال فوری گارانتی می‌شود.",
                f"{PROD_MEDIA_TERMS_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(TOGGLE_PROD_TERMS_PREFIX):
        clear_pending_input(bot_id, chat_id)
        pid = int(data[len(TOGGLE_PROD_TERMS_PREFIX) :])
        plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=pid).first()
        if plan is None:
            return render_admin_stock_hub(notice="⚠️ پلن یافت نشد."), False
        try:
            updated_prod = toggle_product_terms_requirement(product_id=plan.product_id)
        except ValidationError:
            cache.set(pending_input_key(bot_id, chat_id), ("edit_prod_terms", message_id, pid), STATE_TTL)
            return (
                _render_prompt(
                    "📜 ثبت متن قوانین پیش از فعال‌سازی",
                    "هنوز متنی برای قوانین این محصول ثبت نشده است. لطفاً متن قوانین استفاده از اکانت را ارسال کنید تا فعال شود:",
                    f"{PROD_MEDIA_TERMS_PREFIX}{pid}",
                ),
                False,
            )
        state_word = (
            "فعال شد 🟢 (مشتری پیش از پرداخت باید قوانین را تأیید کند)"
            if updated_prod.require_terms_acceptance
            else "غیرفعال شد ⚪ (مشتری بدون تیک قوانین مستقیماً خرید می‌کند)"
        )
        return render_admin_product_media_terms(pid, notice=f"✅ الزام تأیید قوانین {state_word}"), False

    # --- Coupon callbacks ---
    if data == OPEN_COUPONS_HUB:
        clear_pending_input(bot_id, chat_id)
        return render_admin_coupons_hub(), False

    if data.startswith(COUPON_PAGE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_p = data[len(COUPON_PAGE_PREFIX) :]
        return render_admin_coupons_hub(page=int(raw_p) if raw_p.isdecimal() else 1), False

    if data == ASK_NEW_COUPON:
        cache.set(pending_input_key(bot_id, chat_id), ("new_coupon", message_id, 0), STATE_TTL)
        return (
            _render_prompt(
                "➕ ساخت سریع کد تخفیف جدید",
                "مشخصات کد تخفیف را با جداکنندهٔ | بفرستید:\n\n"
                "کد | مقدار (با % برای درصدی، یا عدد تومان برای مبلغ ثابت) | سقف کل استفاده (۰=نامحدود) | اعتبار به روز (۰=دائمی) | سقف/حداقل مبلغ (اختیاری)\n\n"
                "نمونه‌های آماده:\n"
                "• درصدی ساده: OFF20 | 20%\n"
                "• درصدی با سقف و انقضا: SPRING30 | 30% | 100 | 7 | 200000\n"
                "• مبلغ ثابت ۵۰ هزار تومان: GIFT50 | 50000 | 50 | 14",
                OPEN_COUPONS_HUB,
            ),
            False,
        )

    if data.startswith(COUPON_VIEW_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = int(data[len(COUPON_VIEW_PREFIX) :])
        return render_admin_coupon_detail(cid), False

    if data.startswith(COUPON_TOGGLE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = int(data[len(COUPON_TOGGLE_PREFIX) :])
        c = toggle_discount_code_active(cid)
        word = "فعال شد 🟢" if c.is_active else "بایگانی شد 🗄️"
        return render_admin_coupon_detail(cid, notice=f"✅ کد تخفیف {c.code} {word}"), False

    if data.startswith(COUPON_FIRST_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = int(data[len(COUPON_FIRST_PREFIX) :])
        c = toggle_discount_first_purchase_only(cid)
        word = "فعال شد" if c.first_purchase_only else "غیرفعال شد"
        return render_admin_coupon_detail(cid, notice=f"✅ شرط «فقط خرید اول» {word}."), False

    if data.startswith(COUPON_PERUSER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = int(data[len(COUPON_PERUSER_PREFIX) :])
        c = cycle_discount_per_customer_limit(cid)
        lbl = f"{_number(c.max_uses_per_customer)} بار" if c.max_uses_per_customer else "نامحدود"
        return render_admin_coupon_detail(cid, notice=f"✅ سقف استفادهٔ هر مشتری روی «{lbl}» تنظیم شد."), False

    if data.startswith(COUPON_SCOPE_MENU_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid = int(data[len(COUPON_SCOPE_MENU_PREFIX) :])
        return _render_coupon_scope_picker(cid), False

    if data.startswith(COUPON_SET_SCOPE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        cid_str, pid_str = data[len(COUPON_SET_SCOPE_PREFIX) :].split(":", 1)
        cid = int(cid_str)
        prod_id = int(pid_str) if pid_str != "0" else None
        c = set_discount_product_scope(cid, prod_id)
        return render_admin_coupon_detail(cid, notice=f"✅ محدودهٔ کد تغییر یافت به: {_format_coupon_scope(c)}"), False

    return render_admin_stock_hub(), False


@sensitive_variables("raw_text")
def apply_typed_or_file_admin_stock_input_sync(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> tuple[CatalogMenu, bool]:
    """Process admin typed message or uploaded .txt file content; return (menu, flush_customer_notifications)."""
    mode, _target_msg_id, target_id = pending_state
    try:
        if mode in ("restock_code", "restock_link", "restock_single_text"):
            kind = (
                StockUnit.Kind.LINK
                if mode == "restock_link"
                else (StockUnit.Kind.TEXT if mode == "restock_single_text" else StockUnit.Kind.CODE)
            )
            single_multi = mode == "restock_single_text"
            try:
                res = restock_plan_from_raw_input(
                    plan_id=target_id,
                    raw_payload=raw_text,
                    kind=kind,
                    single_multiline_unit=single_multi,
                )
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "📥 شارژ انبار اکانت / کد",
                        "موارد اصلاح‌شده را دوباره ارسال کنید (یا انصراف بزنید):",
                        f"{PLAN_VIEW_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            dup_note = (
                f" ({_number(res.skipped_duplicates)} مورد تکراری نادیده گرفته شد)"
                if res.skipped_duplicates > 0
                else ""
            )
            wait_note = (
                f"\n🔔 اعلان موجود شدن برای {_number(res.waitlist_notified_count)} مشتری منتظر ارسال شد!"
                if res.waitlist_notified_count > 0
                else ""
            )
            notice = (
                f"✅ {_number(res.added_count)} واحد جدید با موفقیت رمزنگاری و به انبار اضافه شد!{dup_note}"
                f"\n📦 موجودی آزاد فعلی · {_number(res.available_after)} عدد{wait_note}"
            )
            return render_admin_plan_detail(target_id, notice=notice), res.waitlist_notified_count > 0

        if mode == "edit_usd_price":
            try:
                p = update_plan_usd_price(plan_id=target_id, raw_usd=raw_text)
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "💵 تنظیم قیمت دلاری ($) پلن",
                        "مبلغ دلاری معتبر (مثلاً 4.99 یا 10، یا - برای حذف) وارد کنید:",
                        f"{PLAN_VIEW_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            if p.usd_price is not None:
                msg = (
                    f"✅ قیمت دلاری روی {format_usd_decimal(p.usd_price)} ذخیره شد "
                    f"(قیمت تومانی فعلی: {_number(resolve_plan_toman_price(p))} {TOMAN_UNIT})."
                )
            else:
                msg = "✅ قیمت دلاری حذف شد و پلن به حالت قیمت ثابت تومانی بازگشت."
            return render_admin_plan_detail(p.pk, notice=msg), False

        if mode == "edit_price":
            try:
                p = update_plan_price_toman(plan_id=target_id, raw_price=raw_text)
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "💰 تغییر قیمت تومانی پلن",
                        f"قیمت جدید را به {TOMAN_UNIT} به‌صورت عدد صحیح وارد کنید:",
                        f"{PLAN_VIEW_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            return render_admin_plan_detail(p.pk, notice=f"✅ قیمت پلن به {_number(p.price)} {TOMAN_UNIT} تغییر یافت."), False

        if mode == "edit_stars":
            try:
                p = update_plan_stars_price(plan_id=target_id, raw_stars=raw_text)
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "⭐ تغییر قیمت استارز",
                        "تعداد استارز (عدد صحیح مثبت، یا ۰ برای خودکار) را وارد کنید:",
                        f"{PLAN_VIEW_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            lbl = f"{_number(p.stars_price)} ⭐" if p.stars_price else "محاسبهٔ خودکار"
            return render_admin_plan_detail(p.pk, notice=f"✅ قیمت استارز روی «{lbl}» تنظیم شد."), False

        if mode == "edit_days":
            try:
                p = update_plan_duration_days(plan_id=target_id, raw_days=raw_text)
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "⏱️ تغییر مدت اشتراک",
                        "تعداد روز اشتراک را به‌صورت عدد صحیح مثبت وارد کنید:",
                        f"{PLAN_VIEW_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            return render_admin_plan_detail(p.pk, notice=f"✅ مدت اشتراک به {_number(p.duration_days)} روز تغییر یافت."), False

        if mode == "edit_guide":
            try:
                p = update_plan_activation_guide(plan_id=target_id, raw_guide=raw_text)
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "📖 ویرایش راهنمای فعال‌سازی",
                        "متن راهنما (حداکثر ۳٬۵۰۰ نویسه) را وارد کنید:",
                        f"{PLAN_VIEW_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            return render_admin_plan_detail(p.pk, notice="✅ راهنمای فعال‌سازی پلن ذخیره شد."), False

        if mode == "edit_prod_banner":
            plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=target_id).first()
            if plan is None:
                clear_pending_input(bot_id, chat_id)
                return render_admin_stock_hub(notice="⚠️ پلن یافت نشد."), False
            try:
                updated_prod = set_product_banner_url(product_id=plan.product_id, raw_url=raw_text)
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "🖼️ ارسال تصویر / بنر اختصاصی محصول",
                        "یک تصویر (Photo) ارسال کنید یا لینک مستقیم معتبر با پیشوند https:// بفرستید:",
                        f"{PROD_MEDIA_TERMS_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            msg = "✅ لینک بنر محصول ذخیره شد." if updated_prod.has_banner else "🗑️ تصویر بنر محصول حذف شد."
            return render_admin_product_media_terms(target_id, notice=msg), False

        if mode == "edit_prod_terms":
            plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=target_id).first()
            if plan is None:
                clear_pending_input(bot_id, chat_id)
                return render_admin_stock_hub(notice="⚠️ پلن یافت نشد."), False
            try:
                updated_prod = set_product_account_terms(
                    product_id=plan.product_id,
                    raw_terms=raw_text,
                    enable_requirement=True,
                )
            except ValidationError as exc:
                return (
                    _render_prompt(
                        "📜 ثبت قوانین مهم استفاده از اکانت",
                        "متن قوانین (حداکثر ۱٬۲۰۰ نویسه) را وارد کنید:",
                        f"{PROD_MEDIA_TERMS_PREFIX}{target_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            msg = (
                "✅ قوانین اکانت ذخیره و تأیید پیش از خرید برای این محصول فعال شد."
                if updated_prod.requires_pre_purchase_terms
                else "🗑️ قوانین اکانت حذف و تأیید پیش از خرید غیرفعال شد."
            )
            return render_admin_product_media_terms(target_id, notice=msg), False

        if mode == "new_auto_plan":
            try:
                p = create_auto_stock_plan_from_spec(raw_text)
            except ValidationError as exc:
                err = " ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                return (
                    _render_prompt(
                        "➕ تعریف محصول و پلن جدید (انبار خودکار)",
                        "نام دسته‌بندی | نام محصول | نام پلن | مدت (روز) | قیمت (تومان) | راهنما (اختیاری)",
                        OPEN_STOCK_HUB,
                        error_notice=err,
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            return (
                render_admin_plan_detail(
                    p.pk,
                    notice="✅ محصول و پلن جدید ساخته شد! اکنون روی «📥 شارژ سریع اکانت/کد» بزنید تا موجودی آن را وارد کنید.",
                ),
                False,
            )

        if mode == "new_coupon":
            try:
                c = create_discount_code_from_spec(raw_text)
            except ValidationError as exc:
                err = " ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                return (
                    _render_prompt(
                        "➕ ساخت سریع کد تخفیف جدید",
                        "کد | مقدار (مثلاً 25% یا 50000) | سقف کل (۰=نامحدود) | اعتبار به روز (۰=دائمی)",
                        OPEN_COUPONS_HUB,
                        error_notice=err,
                    ),
                    False,
                )
            clear_pending_input(bot_id, chat_id)
            return render_admin_coupon_detail(c.pk, notice=f"✅ کد تخفیف «{c.code}» با موفقیت ساخته و فعال شد!"), False

        clear_pending_input(bot_id, chat_id)
        return render_admin_stock_hub(), False
    finally:
        connections.close_all()


def apply_uploaded_admin_product_photo_sync(
    photo_file_id: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu | None:
    """Save an uploaded Telegram Photo (`file_id`) as the product's custom banner when awaiting `edit_prod_banner`."""
    try:
        mode, _target_msg_id, target_id = pending_state
        if mode != "edit_prod_banner":
            return None
        plan = plans_with_stock_and_waitlist_summary(only_stock_plans=False, include_inactive=True).filter(pk=target_id).first()
        if plan is None:
            clear_pending_input(bot_id, chat_id)
            return render_admin_stock_hub(notice="⚠️ پلن مورد نظر یافت نشد.")
        set_product_telegram_banner(product_id=plan.product_id, file_id=photo_file_id)
        clear_pending_input(bot_id, chat_id)
        return render_admin_product_media_terms(
            target_id,
            notice="✅ تصویر/بنر اختصاصی محصول با موفقیت در دیتابیس ذخیره شد!",
        )
    finally:
        connections.close_all()
