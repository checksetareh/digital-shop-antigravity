"""In-bot Telegram admin panel (/suppliers & /resell) for managing upstream bot API suppliers, resell plans, and retries."""

from decimal import Decimal
from uuid import uuid4

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import slugify

from catalog.models import Category, Product, ProductPlan, SupplierProvider, TOMAN_UNIT
from catalog.services import deletion_block_reason
from orders.supplier_adapters import get_supplier_adapter, list_supplier_adapters
from orders.suppliers import (
    check_and_record_supplier_health,
    failed_or_fallback_supplier_orders,
    fetch_supplier_remote_services,
    retry_supplier_fulfillment,
)
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _shorten, _text_length


SUPPLIER_ADMIN_PREFIX = "catalog:adm:sp:"
OPEN_SUPPLIERS_HUB = SUPPLIER_ADMIN_PREFIX + "open"
VIEW_PROVIDER_PREFIX = SUPPLIER_ADMIN_PREFIX + "v:"
CHECK_HEALTH_PREFIX = SUPPLIER_ADMIN_PREFIX + "chk:"
FETCH_SERVICES_PREFIX = SUPPLIER_ADMIN_PREFIX + "srv:"
TOGGLE_PROVIDER_PREFIX = SUPPLIER_ADMIN_PREFIX + "tgl:"
TOGGLE_FALLBACK_PREFIX = SUPPLIER_ADMIN_PREFIX + "fb:"
ASK_API_KEY_PREFIX = SUPPLIER_ADMIN_PREFIX + "key:"
DELETE_PROVIDER_PREFIX = SUPPLIER_ADMIN_PREFIX + "del:"

NEW_SUPPLIER_START = SUPPLIER_ADMIN_PREFIX + "new"
PICK_ADAPTER_PREFIX = SUPPLIER_ADMIN_PREFIX + "adp:"

NEW_RESELL_PLAN_PREFIX = SUPPLIER_ADMIN_PREFIX + "rp:st:"
RP_PICK_CAT_PREFIX = SUPPLIER_ADMIN_PREFIX + "rp:cat:"
RP_ASK_NEW_CAT = SUPPLIER_ADMIN_PREFIX + "rp:ncat"
RP_PICK_PROD_PREFIX = SUPPLIER_ADMIN_PREFIX + "rp:prd:"
RP_ASK_NEW_PROD_PREFIX = SUPPLIER_ADMIN_PREFIX + "rp:nprd:"
RP_MODE_WITH_INPUT = SUPPLIER_ADMIN_PREFIX + "rp:m:in"
RP_MODE_NO_INPUT = SUPPLIER_ADMIN_PREFIX + "rp:m:no"

ISSUE_ORDERS_LIST = SUPPLIER_ADMIN_PREFIX + "iss"
RETRY_ORDER_PREFIX = SUPPLIER_ADMIN_PREFIX + "rty:"

STATE_TTL = 3600
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩,٬_", "01234567890123456789   ")


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-supplier:input:{bot_id}:{chat_id}"


def draft_state_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-supplier:draft:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def clear_all_state(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))
    cache.delete(draft_state_key(bot_id, chat_id))


def _unique_slug(model_cls, raw_name: str, fallback_prefix: str) -> str:
    base = slugify(raw_name, allow_unicode=True).strip("-") or f"{fallback_prefix}-{uuid4().hex[:8]}"
    base = base[:140]
    candidate = base
    idx = 2
    while model_cls.objects.filter(slug=candidate).exists():
        candidate = f"{base}-{idx}"
        idx += 1
    return candidate


def _render_prompt(*, title: str, prompt: str, cancel_cb: str = OPEN_SUPPLIERS_HUB, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=cancel_cb), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_suppliers_hub(*, notice: str = "") -> CatalogMenu:
    providers = list(
        SupplierProvider.objects.annotate(
            plans_total=models.Count("plans", filter=models.Q(plans__is_active=True))
        ).order_by("sort_order", "pk")[:20]
    )
    active_cnt = sum(1 for p in providers if p.is_active)
    resell_plans_cnt = ProductPlan.objects.filter(
        is_active=True,
        supplier_provider__isnull=False,
        supplier_provider__is_active=True,
    ).count()
    issues_cnt = failed_or_fallback_supplier_orders().count()

    title = "🌐 مدیریت تأمین‌کنندگان API و فروش مجدد (Resell)"
    summary = (
        f"• تأمین‌کنندگان فعال · {_number(active_cnt)} مورد (کل: {_number(len(providers))})\n"
        f"• پلن‌های فعال فروش مجدد در ویترین · {_number(resell_plans_cnt)} پلن\n"
        f"• سفارش‌های نیازمند تلاش مجدد API · {_number(issues_cnt)} سفارش"
    )
    sections = [summary]

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ افزودن تأمین‌کننده / ربات API جدید", callback_data=NEW_SUPPLIER_START)],
    ]
    if issues_cnt > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🔄 سفارش‌های خطادار / منتظر تلاش مجدد API ({_number(issues_cnt)})",
                    callback_data=ISSUE_ORDERS_LIST,
                )
            ]
        )

    if providers:
        lines = ["📋 فهرست تأمین‌کنندگان ثبت‌شده:"]
        for idx, prv in enumerate(providers, start=1):
            st_icon = "🟢" if prv.is_active else "🔴"
            hlth = (
                "متصل"
                if prv.last_health_status == SupplierProvider.HealthStatus.OK
                else ("خطا" if prv.last_health_status == SupplierProvider.HealthStatus.ERROR else "تست‌نشده")
            )
            bal_part = ""
            if prv.last_known_balance is not None:
                bal_int = int(prv.last_known_balance)
                bal_part = f" · موجودی: {_number(bal_int)} {prv.balance_currency or TOMAN_UNIT}"
            bot_part = f" ({prv.bot_username})" if prv.bot_username else ""
            lines.append(
                f"{_number(idx)}. {st_icon} {prv.name}{bot_part}\n"
                f"   وضعیت اتصال: {hlth}{bal_part} · {_number(prv.plans_total)} پلن فعال"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{st_icon} مدیریت «{_shorten(prv.name, 26)}» ({_number(prv.plans_total)} پلن)",
                        callback_data=f"{VIEW_PROVIDER_PREFIX}{prv.pk}",
                    )
                ]
            )
        sections.append("\n".join(lines))
    else:
        sections.append(
            "هنوز تأمین‌کنندهٔ API ثبت نشده است. با دکمهٔ بالا می‌توانید هر ربات تلگرامی دارای وب‌سرویس یا شبیه‌ساز آزمایشی را متصل کنید."
        )

    rows.append(
        [
            InlineKeyboardButton(text="⚙️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ]
    )
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_provider_detail(provider_id: int, *, notice: str = "", remote_services=None) -> CatalogMenu:
    prv = SupplierProvider.objects.filter(pk=provider_id).first()
    if prv is None:
        return render_suppliers_hub(notice="⚠️ تأمین‌کنندهٔ مورد نظر یافت نشد.")

    ad = get_supplier_adapter(prv.adapter_key)
    ad_lbl = ad.label if ad else prv.adapter_key
    active_plans = ProductPlan.objects.filter(supplier_provider=prv, is_active=True).count()
    total_plans = ProductPlan.objects.filter(supplier_provider=prv).count()
    state_txt = "🟢 فعال در فروشگاه" if prv.is_active else "🔴 بایگانی‌شده (فروش پلن‌های متصل متوقف است)"
    fb_txt = "🟢 فعال (انتقال خودکار به /manual)" if prv.fallback_to_manual_on_error else "🔴 غیرفعال"
    bal_txt = (
        f"{_number(int(prv.last_known_balance))} {prv.balance_currency or TOMAN_UNIT}"
        if prv.last_known_balance is not None
        else "استعلام‌نشده"
    )

    title = f"🌐 تأمین‌کننده · {_shorten(prv.name, 36)}"
    info_lines = [
        f"وضعیت · {state_txt}",
        f"ربات مرجع · {prv.bot_username or '—'}",
        f"آداپتور · {ad_lbl}",
        f"نشانی API · {prv.base_url or '(داخلی / بدون URL)'}",
        f"کلید API · {prv.api_key_hint or 'ثبت‌نشده'} ({prv.get_auth_scheme_display()})",
        f"موجودی حساب شما نزد تأمین‌کننده · {bal_txt}",
        f"وضعیت اتصال · {prv.get_last_health_status_display()}"
        + (f" ({prv.last_health_message})" if prv.last_health_message else ""),
        f"حفاظت خطای API · {fb_txt}",
        f"پلن‌های متصل · {_number(active_plans)} فعال از {_number(total_plans)} پلن",
    ]
    sections = ["\n".join(info_lines)]

    if remote_services is not None:
        if remote_services:
            srv_lines = [f"📥 سرویس‌های دریافت‌شده از API ({_number(len(remote_services))} مورد اول):"]
            for srv in remote_services[:12]:
                cost_s = f" · خرید: {_number(int(srv.cost_price))} {srv.currency}" if srv.cost_price is not None else ""
                in_s = " · 📝 نیازمند ورودی" if srv.requires_input else ""
                srv_lines.append(f"• کد سرویس: {srv.service_id}\n  {_shorten(srv.name, 45)}{cost_s}{in_s}")
            sections.append("\n".join(srv_lines))
        else:
            sections.append("📥 هیچ سرویسی از API این تأمین‌کننده بازگردانده نشد.")

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ تعریف محصول / پلن فروش مجدد روی این تأمین‌کننده",
                callback_data=f"{NEW_RESELL_PLAN_PREFIX}{prv.pk}",
            )
        ],
        [
            InlineKeyboardButton(text="🔌 تست اتصال و موجودی", callback_data=f"{CHECK_HEALTH_PREFIX}{prv.pk}"),
            InlineKeyboardButton(text="📥 دریافت سرویس‌های API", callback_data=f"{FETCH_SERVICES_PREFIX}{prv.pk}"),
        ],
        [
            InlineKeyboardButton(text="🔑 ثبت / تغییر کلید API", callback_data=f"{ASK_API_KEY_PREFIX}{prv.pk}"),
            InlineKeyboardButton(
                text=("🔄 Fallback اپراتور: روشن" if prv.fallback_to_manual_on_error else "⚪ Fallback اپراتور: خاموش"),
                callback_data=f"{TOGGLE_FALLBACK_PREFIX}{prv.pk}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=("🔴 بایگانی تأمین‌کننده (توقف فروش)" if prv.is_active else "🟢 فعال‌سازی مجدد تأمین‌کننده"),
                callback_data=f"{TOGGLE_PROVIDER_PREFIX}{prv.pk}",
            )
        ],
    ]
    if not prv.is_active:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑️ حذف دائم این تأمین‌کننده",
                    callback_data=f"{DELETE_PROVIDER_PREFIX}{prv.pk}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="↩️ فهرست تأمین‌کنندگان", callback_data=OPEN_SUPPLIERS_HUB),
            _button(HOME_LABEL, HOME),
        ]
    )
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_adapter_picker() -> CatalogMenu:
    title = "➕ گام ۱ از ۲ · انتخاب نوع پروتکل / آداپتور API ربات تأمین‌کننده"
    adapters = list_supplier_adapters()
    lines = ["نوع وب‌سرویس ربات یا پنل تأمین‌کننده را انتخاب کنید:"]
    rows: list[list[InlineKeyboardButton]] = []
    for ad in adapters:
        short_lbl = ad.label.split("(")[0].strip()
        lines.append(f"• {ad.label}\n  {_shorten(ad.description, 110)}")
        rows.append([InlineKeyboardButton(text=f"🌐 {short_lbl}", callback_data=f"{PICK_ADAPTER_PREFIX}{ad.key}")])
    rows.append([InlineKeyboardButton(text="↩️ انصراف", callback_data=OPEN_SUPPLIERS_HUB), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, "\n\n".join(lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_issue_orders(*, notice: str = "") -> CatalogMenu:
    orders = list(failed_or_fallback_supplier_orders()[:8])
    title = "🔄 سفارش‌های فروش مجدد نیازمند تلاش مجدد API"
    rows: list[list[InlineKeyboardButton]] = []
    if orders:
        lines = ["با زدن دکمهٔ هر سفارش، درخواست خرید مجدداً به API تأمین‌کننده ارسال و در صورت موفقیت آنی به مشتری تحویل می‌شود:"]
        for idx, ord_obj in enumerate(orders, start=1):
            sup = ord_obj.supplier_provider_name_snapshot or "API"
            err = f"\n   ⚠️ {_shorten(ord_obj.supplier_last_error, 60)}" if ord_obj.supplier_last_error else ""
            lines.append(
                f"{_number(idx)}. #{ord_obj.number[:10]}… · {sup} ({ord_obj.supplier_service_id_snapshot})\n"
                f"   📦 {_shorten(ord_obj.product_name, 26)} · {_number(ord_obj.amount)} {ord_obj.unit}{err}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🔄 تلاش مجدد API برای #{ord_obj.number[:8]} ({_shorten(sup, 16)})",
                        callback_data=f"{RETRY_ORDER_PREFIX}{ord_obj.pk}",
                    )
                ]
            )
        body = "\n".join(lines)
    else:
        body = "✅ هیچ سفارش فروش مجدد خطاداری وجود ندارد."

    rows.append([InlineKeyboardButton(text="↩️ بازگشت به تأمین‌کنندگان", callback_data=OPEN_SUPPLIERS_HUB), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_rp_category_picker(provider: SupplierProvider) -> CatalogMenu:
    cats = list(Category.objects.order_by("sort_order", "pk")[:16])
    title = f"➕ گام ۱ از ۴ · انتخاب دسته‌بندی (تأمین از «{_shorten(provider.name, 22)}»)"
    rows = [[InlineKeyboardButton(text="➕ ساخت دسته‌بندی جدید…", callback_data=RP_ASK_NEW_CAT)]]
    for cat in cats:
        st = "" if cat.is_active else " (بایگانی)"
        rows.append([InlineKeyboardButton(text=f"🗂️ {_shorten(cat.name, 34)}{st}", callback_data=f"{RP_PICK_CAT_PREFIX}{cat.pk}")])
    rows.append([InlineKeyboardButton(text="↩️ انصراف", callback_data=f"{VIEW_PROVIDER_PREFIX}{provider.pk}"), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, "دسته‌بندی محصول فروش مجدد را انتخاب کنید یا دستهٔ جدید بسازید:"),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def _render_rp_product_picker(provider_id: int, category: Category) -> CatalogMenu:
    prods = list(Product.objects.filter(category=category).order_by("sort_order", "pk")[:16])
    title = f"➕ گام ۲ از ۴ · انتخاب محصول در «{_shorten(category.name, 28)}»"
    rows = [[InlineKeyboardButton(text="➕ ساخت محصول جدید در این دسته…", callback_data=f"{RP_ASK_NEW_PROD_PREFIX}{category.pk}")]]
    for prd in prods:
        st = "" if prd.is_active else " (بایگانی)"
        rows.append([InlineKeyboardButton(text=f"📦 {_shorten(prd.name, 34)}{st}", callback_data=f"{RP_PICK_PROD_PREFIX}{prd.pk}")])
    rows.append([InlineKeyboardButton(text="↩️ تغییر دسته‌بندی", callback_data=f"{NEW_RESELL_PLAN_PREFIX}{provider_id}"), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, "محصول مورد نظر را انتخاب کنید یا محصول تازه‌ای بسازید:"),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def _render_rp_mode_picker(provider_id: int, product: Product) -> CatalogMenu:
    title = f"➕ گام ۳ از ۴ · ورودی مشتری برای «{_shorten(product.name, 28)}»"
    prompt = "آیا این سرویسِ تأمین‌کننده نیاز دارد هنگام خرید از مشتری مشخصات اکانت (ایمیل / یوزرنیم / لینک) گرفته و به API ارسال شود؟"
    rows = [
        [InlineKeyboardButton(text="⚡ خیر — تحویل آنی کد / لایسنس / اکانت آماده از API", callback_data=RP_MODE_NO_INPUT)],
        [InlineKeyboardButton(text="📝 بله — دریافت مشخصات اکانت از مشتری و ارسال به API", callback_data=RP_MODE_WITH_INPUT)],
        [InlineKeyboardButton(text="↩️ انصراف", callback_data=f"{VIEW_PROVIDER_PREFIX}{provider_id}"), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, prompt), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _resell_plan_spec_prompt(*, product_name: str, provider_name: str, requires_input: bool) -> tuple[str, str]:
    title = f"➕ گام ۴ از ۴ · مشخصات پلن فروش مجدد («{_shorten(provider_name, 20)}»)"
    lines = [
        f"محصول · {product_name}\nمشخصات پلن را خط‌به‌خط ارسال کنید:\n",
        "خط ۱: نام پلن در فروشگاه شما (مثلاً: اشتراک یک‌ماهه تحویل آنی)",
        "خط ۲: قیمت فروش به مشتری به تومان (مثلاً: 290000)",
        "خط ۳: مدت اشتراک به روز (مثلاً: 30)",
        "خط ۴: شناسهٔ سرویس در API تأمین‌کننده (مثلاً: SIM-LICENSE-30D)",
        "خط ۵ (اختیاری): قیمت خرید از تأمین‌کننده به تومان جهت محاسبه سود (مثلاً: 190000 یا -)",
    ]
    if requires_input:
        lines.append("خط ۶ (اختیاری): متن سؤال از مشتری هنگام خرید (مثلاً: ایمیل اکانت خود را وارد کنید)")
    return title, "\n".join(lines)


def handle_admin_supplier_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> tuple[CatalogMenu, bool]:
    """Return (CatalogMenu, flush_supplier_worker_now)."""
    if data == OPEN_SUPPLIERS_HUB:
        clear_all_state(bot_id, chat_id)
        return render_suppliers_hub(), False

    if data == ISSUE_ORDERS_LIST:
        clear_pending_input(bot_id, chat_id)
        return _render_issue_orders(), False

    if data.startswith(RETRY_ORDER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_oid = data[len(RETRY_ORDER_PREFIX):]
        if not (raw_oid.isascii() and raw_oid.isdecimal()):
            return _render_issue_orders(), False
        try:
            ord_obj = retry_supplier_fulfillment(order_id=int(raw_oid))
        except ValidationError as exc:
            return _render_issue_orders(notice="⚠️ " + " ".join(exc.messages)), False
        return (
            _render_issue_orders(
                notice=f"🔄 سفارش #{ord_obj.number[:10]} مجدداً به API تأمین‌کننده ارسال شد."
            ),
            True,
        )

    if data == NEW_SUPPLIER_START:
        clear_all_state(bot_id, chat_id)
        return _render_adapter_picker(), False

    if data.startswith(PICK_ADAPTER_PREFIX):
        ad_key = data[len(PICK_ADAPTER_PREFIX):].strip()
        ad = get_supplier_adapter(ad_key)
        if ad is None:
            return _render_adapter_picker(), False
        cache.set(draft_state_key(bot_id, chat_id), {"adapter_key": ad.key}, STATE_TTL)
        cache.set(pending_input_key(bot_id, chat_id), ("new_supplier", message_id), STATE_TTL)
        if ad.requires_base_url:
            prompt = (
                f"آداپتور انتخاب‌شده · {ad.label}\n\n"
                "مشخصات اتصال به ربات/پنل تأمین‌کننده را در ۳ یا ۴ خط ارسال کنید:\n\n"
                "خط ۱: نام نمایشی تأمین‌کننده (مثلاً: ربات عمده اکانت پرمیوم)\n"
                "خط ۲: نشانی پایهٔ HTTPS وب‌سرویس (مثلاً: https://api.supplierbot.example/v1)\n"
                "خط ۳: کلید / توکن API دریافتی از ربات تأمین‌کننده\n"
                "خط ۴ (اختیاری): یوزرنیم ربات مرجع (مثلاً: @VipSupplierBot)"
            )
        else:
            prompt = (
                f"آداپتور انتخاب‌شده · {ad.label}\n\n"
                "نام تأمین‌کنندهٔ آزمایشی (و در خط دوم یوزرنیم اختیاری ربات) را ارسال کنید:\n\n"
                "مثال:\nربات تأمین‌کننده آزمایشی\n@DemoSupplierBot"
            )
        return _render_prompt(title="➕ گام ۲ از ۲ · مشخصات تأمین‌کنندهٔ API", prompt=prompt, cancel_cb=NEW_SUPPLIER_START), False

    if data.startswith(VIEW_PROVIDER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(VIEW_PROVIDER_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        return render_provider_detail(int(raw_id)), False

    if data.startswith(CHECK_HEALTH_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(CHECK_HEALTH_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        pid = int(raw_id)
        try:
            _prv, res = check_and_record_supplier_health(pid)
            icon = "✅" if res.ok else "⚠️"
            return render_provider_detail(pid, notice=f"{icon} نتیجهٔ تست زنده: {res.message}"), False
        except ValidationError as exc:
            return render_provider_detail(pid, notice="⚠️ " + " ".join(exc.messages)), False

    if data.startswith(FETCH_SERVICES_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(FETCH_SERVICES_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        pid = int(raw_id)
        try:
            services = fetch_supplier_remote_services(pid)
            return render_provider_detail(
                pid,
                notice=f"✅ تعداد {_number(len(services))} سرویس از API دریافت شد.",
                remote_services=services,
            ), False
        except Exception as exc:
            err = " ".join(exc.messages) if isinstance(exc, ValidationError) else "خطا در ارتباط با API تأمین‌کننده."
            return render_provider_detail(pid, notice=f"⚠️ {err}"), False

    if data.startswith(TOGGLE_PROVIDER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(TOGGLE_PROVIDER_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        pid = int(raw_id)
        with transaction.atomic():
            prv = SupplierProvider.objects.select_for_update().filter(pk=pid).first()
            if prv is None:
                return render_suppliers_hub(notice="⚠️ تأمین‌کننده یافت نشد."), False
            prv.is_active = not prv.is_active
            prv.updated_at = timezone.now()
            prv.save(update_fields=["is_active", "updated_at"])
        st = "فعال شد 🟢" if prv.is_active else "بایگانی شد و فروش پلن‌های متصل متوقف گردید 🔴"
        return render_provider_detail(pid, notice=f"✅ تأمین‌کننده «{prv.name}» {st}."), False

    if data.startswith(TOGGLE_FALLBACK_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(TOGGLE_FALLBACK_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        pid = int(raw_id)
        with transaction.atomic():
            prv = SupplierProvider.objects.select_for_update().filter(pk=pid).first()
            if prv is None:
                return render_suppliers_hub(notice="⚠️ تأمین‌کننده یافت نشد."), False
            prv.fallback_to_manual_on_error = not prv.fallback_to_manual_on_error
            prv.updated_at = timezone.now()
            prv.save(update_fields=["fallback_to_manual_on_error", "updated_at"])
        st = "روشن شد" if prv.fallback_to_manual_on_error else "خاموش شد"
        return render_provider_detail(pid, notice=f"✅ انتقال خودکار سفارش به اپراتور در صورت خطای API {st}."), False

    if data.startswith(ASK_API_KEY_PREFIX):
        raw_id = data[len(ASK_API_KEY_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        pid = int(raw_id)
        prv = SupplierProvider.objects.filter(pk=pid).first()
        if prv is None:
            return render_suppliers_hub(), False
        cache.set(pending_input_key(bot_id, chat_id), (f"set_key:{pid}", message_id), STATE_TTL)
        return (
            _render_prompt(
                title=f"🔑 تغییر کلید API برای «{_shorten(prv.name, 26)}»",
                prompt="توکن / کلید API جدید دریافتی از ربات تأمین‌کننده را ارسال کنید (به صورت رمزنگاری‌شده ذخیره خواهد شد):",
                cancel_cb=f"{VIEW_PROVIDER_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(DELETE_PROVIDER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(DELETE_PROVIDER_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_suppliers_hub(), False
        pid = int(raw_id)
        with transaction.atomic():
            prv = SupplierProvider.objects.select_for_update().filter(pk=pid).first()
            if prv is None:
                return render_suppliers_hub(), False
            reason = deletion_block_reason(prv)
            if reason:
                return render_provider_detail(pid, notice=f"⚠️ {reason}"), False
            name = prv.name
            prv.delete()
        return render_suppliers_hub(notice=f"🗑️ تأمین‌کننده «{name}» حذف شد."), False

    if data.startswith(NEW_RESELL_PLAN_PREFIX):
        raw_id = data[len(NEW_RESELL_PLAN_PREFIX):]
        prv = SupplierProvider.objects.filter(pk=int(raw_id)).first() if raw_id.isascii() and raw_id.isdecimal() else None
        if prv is None:
            return render_suppliers_hub(), False
        clear_pending_input(bot_id, chat_id)
        cache.set(draft_state_key(bot_id, chat_id), {"provider_id": prv.pk, "provider_name": prv.name}, STATE_TTL)
        return _render_rp_category_picker(prv), False

    if data == RP_ASK_NEW_CAT:
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        if not pid:
            return render_suppliers_hub(), False
        cache.set(pending_input_key(bot_id, chat_id), ("rp_new_cat", message_id), STATE_TTL)
        return (
            _render_prompt(
                title="➕ ساخت دسته‌بندی جدید",
                prompt="نام دسته‌بندی جدید را ارسال کنید:",
                cancel_cb=f"{NEW_RESELL_PLAN_PREFIX}{pid}",
            ),
            False,
        )

    if data.startswith(RP_PICK_CAT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        raw_cid = data[len(RP_PICK_CAT_PREFIX):]
        cat = Category.objects.filter(pk=int(raw_cid)).first() if (pid and raw_cid.isascii() and raw_cid.isdecimal()) else None
        if cat is None:
            return render_suppliers_hub(), False
        return _render_rp_product_picker(pid, cat), False

    if data.startswith(RP_ASK_NEW_PROD_PREFIX):
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        raw_cid = data[len(RP_ASK_NEW_PROD_PREFIX):]
        cat = Category.objects.filter(pk=int(raw_cid)).first() if (pid and raw_cid.isascii() and raw_cid.isdecimal()) else None
        if cat is None:
            return render_suppliers_hub(), False
        cache.set(pending_input_key(bot_id, chat_id), (f"rp_new_prod:{cat.pk}", message_id), STATE_TTL)
        return (
            _render_prompt(
                title=f"➕ ساخت محصول جدید در «{_shorten(cat.name, 26)}»",
                prompt="نام محصول جدید (و در صورت تمایل توضیحات آن در خط دوم) را ارسال کنید:",
                cancel_cb=f"{RP_PICK_CAT_PREFIX}{cat.pk}",
            ),
            False,
        )

    if data.startswith(RP_PICK_PROD_PREFIX):
        clear_pending_input(bot_id, chat_id)
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        raw_prdid = data[len(RP_PICK_PROD_PREFIX):]
        prd = Product.objects.filter(pk=int(raw_prdid)).first() if (pid and raw_prdid.isascii() and raw_prdid.isdecimal()) else None
        if prd is None:
            return render_suppliers_hub(), False
        draft.update({"product_id": prd.pk, "product_name": prd.name})
        cache.set(draft_state_key(bot_id, chat_id), draft, STATE_TTL)
        return _render_rp_mode_picker(pid, prd), False

    if data in (RP_MODE_NO_INPUT, RP_MODE_WITH_INPUT):
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        prdid = draft.get("product_id")
        if not pid or not prdid:
            return render_suppliers_hub(), False
        req_in = data == RP_MODE_WITH_INPUT
        draft["requires_input"] = req_in
        cache.set(draft_state_key(bot_id, chat_id), draft, STATE_TTL)
        cache.set(pending_input_key(bot_id, chat_id), ("rp_plan_spec", message_id), STATE_TTL)
        title, prompt = _resell_plan_spec_prompt(
            product_name=draft.get("product_name", ""),
            provider_name=draft.get("provider_name", ""),
            requires_input=req_in,
        )
        return _render_prompt(title=title, prompt=prompt, cancel_cb=f"{RP_PICK_PROD_PREFIX}{prdid}"), False

    return render_suppliers_hub(), False


def apply_typed_admin_supplier_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode, _target_msg_id = pending_state

    if mode == "new_supplier":
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        ad_key = draft.get("adapter_key") or "generic_json_rest"
        ad = get_supplier_adapter(ad_key)
        if ad is None:
            clear_all_state(bot_id, chat_id)
            return _render_adapter_picker()

        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        if ad.requires_base_url:
            if len(lines) < 3:
                return _render_prompt(
                    title="➕ گام ۲ از ۲ · مشخصات تأمین‌کنندهٔ API",
                    prompt="لطفاً حداقل ۳ خط (نام تأمین‌کننده، آدرس پایهٔ https://... و کلید API) را ارسال کنید:",
                    cancel_cb=NEW_SUPPLIER_START,
                    error_notice="تعداد خطوط ورودی کافی نیست.",
                )
            sup_name, base_url, api_key = lines[0], lines[1], lines[2]
            bot_uname = lines[3] if len(lines) >= 4 else ""
        else:
            if not lines:
                return _render_prompt(
                    title="➕ گام ۲ از ۲ · نام شبیه‌ساز آزمایشی",
                    prompt="نام تأمین‌کنندهٔ آزمایشی را وارد کنید:",
                    cancel_cb=NEW_SUPPLIER_START,
                    error_notice="نام نمی‌تواند خالی باشد.",
                )
            sup_name = lines[0]
            base_url = ""
            api_key = "sim-demo-token"
            bot_uname = lines[1] if len(lines) >= 2 else ""

        try:
            with transaction.atomic():
                last_ord = SupplierProvider.objects.aggregate(m=models.Max("sort_order"))["m"]
                prv = SupplierProvider(
                    name=sup_name,
                    slug=_unique_slug(SupplierProvider, sup_name, "supplier"),
                    bot_username=bot_uname,
                    adapter_key=ad.key,
                    base_url=base_url,
                    auth_scheme=(
                        SupplierProvider.AuthScheme.BODY_KEY
                        if ad.key == "reseller_api_v2"
                        else SupplierProvider.AuthScheme.BEARER
                    ),
                    is_active=True,
                    sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
                )
                prv.set_api_key(api_key)
                prv.full_clean()
                prv.save()
        except ValidationError as exc:
            return _render_prompt(
                title="➕ گام ۲ از ۲ · مشخصات تأمین‌کنندهٔ API",
                prompt="اطلاعات را اصلاح و دوباره ارسال کنید:",
                cancel_cb=NEW_SUPPLIER_START,
                error_notice=" ".join(exc.messages),
            )

        clear_all_state(bot_id, chat_id)
        return render_provider_detail(
            prv.pk,
            notice=f"✅ تأمین‌کنندهٔ «{prv.name}» با کلید رمزنگاری‌شده ثبت شد. اکنون می‌توانید اتصال را تست یا پلن فروش مجدد تعریف کنید.",
        )

    if mode.startswith("set_key:"):
        pid = int(mode.split(":", 1)[1])
        cleaned_key = (raw_text or "").strip()
        if not cleaned_key or len(cleaned_key) > 500:
            return _render_prompt(
                title="🔑 تغییر کلید API",
                prompt="یک کلید API معتبر (۱ تا ۵۰۰ نویسه) ارسال کنید:",
                cancel_cb=f"{VIEW_PROVIDER_PREFIX}{pid}",
                error_notice="کلید واردشده معتبر نیست.",
            )
        with transaction.atomic():
            prv = SupplierProvider.objects.select_for_update().filter(pk=pid).first()
            if prv is None:
                clear_all_state(bot_id, chat_id)
                return render_suppliers_hub(notice="⚠️ تأمین‌کننده یافت نشد.")
            prv.set_api_key(cleaned_key)
            prv.updated_at = timezone.now()
            prv.save(update_fields=["api_key_ciphertext", "api_key_hint", "updated_at"])
        clear_pending_input(bot_id, chat_id)
        return render_provider_detail(pid, notice=f"✅ کلید API جدید ({prv.api_key_hint}) رمزنگاری و ذخیره شد.")

    if mode == "rp_new_cat":
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        if not pid:
            clear_all_state(bot_id, chat_id)
            return render_suppliers_hub()
        name = " ".join((raw_text or "").split())
        if not name or len(name) > 150:
            return _render_prompt(
                title="➕ ساخت دسته‌بندی جدید",
                prompt="نام معتبر دسته‌بندی (۱ تا ۱۵۰ نویسه) را وارد کنید:",
                cancel_cb=f"{NEW_RESELL_PLAN_PREFIX}{pid}",
                error_notice="نام دسته‌بندی نامعتبر است.",
            )
        with transaction.atomic():
            last_ord = Category.objects.aggregate(m=models.Max("sort_order"))["m"]
            cat = Category(
                name=name,
                slug=_unique_slug(Category, name, "cat"),
                is_active=True,
                sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
            )
            cat.full_clean()
            cat.save()
        clear_pending_input(bot_id, chat_id)
        return _render_rp_product_picker(pid, cat)

    if mode.startswith("rp_new_prod:"):
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        cat_id = int(mode.split(":", 1)[1])
        cat = Category.objects.filter(pk=cat_id).first() if pid else None
        if cat is None:
            clear_all_state(bot_id, chat_id)
            return render_suppliers_hub()
        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        if not lines or len(lines[0]) > 200:
            return _render_prompt(
                title="➕ ساخت محصول جدید",
                prompt="نام محصول (۱ تا ۲۰۰ نویسه) را در خط اول بفرستید:",
                cancel_cb=f"{RP_PICK_CAT_PREFIX}{cat.pk}",
                error_notice="نام محصول معتبر نیست.",
            )
        prod_name = " ".join(lines[0].split())
        prod_desc = "\n".join(lines[1:])[:1500] if len(lines) > 1 else ""
        with transaction.atomic():
            if not cat.is_active:
                cat.is_active = True
                cat.save(update_fields=["is_active"])
            last_ord = Product.objects.filter(category=cat).aggregate(m=models.Max("sort_order"))["m"]
            prd = Product(
                category=cat,
                name=prod_name,
                slug=_unique_slug(Product, prod_name, "prod"),
                description=prod_desc,
                is_active=True,
                sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
            )
            prd.full_clean()
            prd.save()
        clear_pending_input(bot_id, chat_id)
        draft.update({"product_id": prd.pk, "product_name": prd.name})
        cache.set(draft_state_key(bot_id, chat_id), draft, STATE_TTL)
        return _render_rp_mode_picker(pid, prd)

    if mode == "rp_plan_spec":
        draft = cache.get(draft_state_key(bot_id, chat_id)) or {}
        pid = draft.get("provider_id")
        prdid = draft.get("product_id")
        req_in = bool(draft.get("requires_input", False))
        prv = SupplierProvider.objects.filter(pk=pid).first() if pid else None
        prd = Product.objects.select_related("category").filter(pk=prdid).first() if prdid else None
        if prv is None or prd is None:
            clear_all_state(bot_id, chat_id)
            return render_suppliers_hub()

        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        title_p, prompt_p = _resell_plan_spec_prompt(
            product_name=prd.name,
            provider_name=prv.name,
            requires_input=req_in,
        )
        if len(lines) < 4:
            return _render_prompt(
                title=title_p,
                prompt=prompt_p,
                cancel_cb=f"{RP_PICK_PROD_PREFIX}{prd.pk}",
                error_notice="لطفاً حداقل ۴ خط (نام پلن، قیمت فروش، مدت به روز و شناسهٔ سرویس تأمین‌کننده) را وارد کنید.",
            )
        plan_name = " ".join(lines[0].split())
        price_clean = "".join(lines[1].translate(_DIGIT_MAP).split())
        days_clean = "".join(lines[2].translate(_DIGIT_MAP).split())
        service_id = lines[3].strip()
        cost_val: Decimal | None = None
        if len(lines) >= 5 and lines[4].strip() not in ("-", "—", "ندارد"):
            c_clean = "".join(lines[4].translate(_DIGIT_MAP).split())
            if not c_clean.isdecimal():
                return _render_prompt(
                    title=title_p,
                    prompt=prompt_p,
                    cancel_cb=f"{RP_PICK_PROD_PREFIX}{prd.pk}",
                    error_notice="قیمت خرید در خط ۵ باید عدد صحیح تومانی یا خط تیره (-) باشد.",
                )
            cost_val = Decimal(int(c_clean))
        custom_prompt = " ".join(lines[5].split()) if (req_in and len(lines) >= 6) else ""

        if not price_clean.isdecimal() or not days_clean.isdecimal() or int(days_clean) < 1:
            return _render_prompt(
                title=title_p,
                prompt=prompt_p,
                cancel_cb=f"{RP_PICK_PROD_PREFIX}{prd.pk}",
                error_notice="قیمت فروش باید عدد صحیح غیرمنفی و مدت اشتراک حداقل ۱ روز باشد.",
            )

        try:
            with transaction.atomic():
                if not prd.category.is_active:
                    prd.category.is_active = True
                    prd.category.save(update_fields=["is_active"])
                if not prd.is_active:
                    prd.is_active = True
                    prd.save(update_fields=["is_active"])
                last_ord = ProductPlan.objects.filter(product=prd).aggregate(m=models.Max("sort_order"))["m"]
                plan = ProductPlan(
                    product=prd,
                    name=plan_name,
                    price=Decimal(int(price_clean)),
                    duration_days=int(days_clean),
                    supplier_provider=prv,
                    supplier_service_id=service_id,
                    supplier_cost_price=cost_val,
                    manual_fulfillment=False,
                    requires_customer_input=req_in,
                    customer_input_prompt=custom_prompt,
                    is_active=True,
                    sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
                )
                plan.full_clean()
                plan.save()
        except ValidationError as exc:
            return _render_prompt(
                title=title_p,
                prompt=prompt_p,
                cancel_cb=f"{RP_PICK_PROD_PREFIX}{prd.pk}",
                error_notice=" ".join(exc.messages),
            )

        clear_all_state(bot_id, chat_id)
        return render_provider_detail(
            prv.pk,
            notice=(
                f"✅ پلن فروش مجدد «{prd.name} — {plan.name}» "
                f"(سرویس: {plan.supplier_service_id} · قیمت فروش: {_number(plan.price)} {TOMAN_UNIT}) "
                f"ساخته شد و در ویترین فعال گردید!"
            ),
        )

    clear_all_state(bot_id, chat_id)
    return render_suppliers_hub()
