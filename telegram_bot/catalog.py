"""Render the shared Django catalog as plain text and Telegram inline buttons."""

import re
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from struct import Struct

import emoji
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.paginator import Page, Paginator
from django.core.signing import b62_decode, b62_encode
from django.utils import formats, timezone

from catalog import selectors
from catalog.models import StockUnit, StorefrontButton, USD_CENTS_UNIT
from catalog.validators import is_valid_https_url, is_valid_telegram_support_url
from orders.crypto_gateways import can_topup_usd_wallet
from orders.exchange_rates import (
    compute_toman_price_from_usd,
    format_money_amount,
    format_usd_cents,
    format_usd_decimal,
    get_usd_exchange_rate_snapshot,
    resolve_plan_toman_price,
    resolve_plan_usd_cents,
)
from orders.gateways import get_gateway_runtime_config
from orders.loyalty import get_loyalty_runtime_config
from orders.models import CreditEntry, Customer, DeliveryJob, Order
from orders.phone_verification import customer_satisfies_phone_policy
from orders.selectors import confirmed_purchases
from orders.vip import TIER_METADATA, get_vip_runtime_config, resolve_customer_vip_profile
from orders.wallet import confirmed_usd_cents_balance
from orders.wallet_topups import can_topup_wallet


PAGE_SIZE = 8
FEATURED_LIMIT = 3
MAX_CALLBACK_BYTES = 64
MAX_MESSAGE_LENGTH = 4096
MAX_OBJECT_ID = (1 << 63) - 1
# A category selection has three IDs, two page numbers and a 12-digit toman price.
# Its 45 bytes become exactly 60 base64 characters, leaving four bytes for the prefix.
CATEGORY_SELECTION_PREFIX = "cat:"
SEARCH_SELECTION_PREFIX = "src:"
SEARCH = "catalog:find"
SEARCH_FROM = "catalog:find:"
RESULTS = "catalog:results:"
SEARCH_LABEL = "🔎 جست‌وجوی محصول"
_CATEGORY_SELECTION = Struct(">QQQQQ5s")
_PERSIAN_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")
HOME = "catalog:home"
ALL_PRODUCTS = "🛍️ همهٔ محصولات"
BACK = "↩️ بازگشت"
HOME_LABEL = "🏠 خانه"
EMPTY = "فعلاً محصولی برای نمایش نداریم"
UNAVAILABLE_PRODUCT = "این محصول فعلاً در دسترس نیست"
ACCOUNT = "catalog:account"
ACCOUNT_LABEL = "👤 حساب من"
PURCHASES = "catalog:purchases"
PURCHASES_LABEL = "🧾 خریدهای من"
RESEND_PREFIX = PURCHASES + ":resend:"
CUSTOM_BUTTON_PREFIX = "catalog:btn:"


@dataclass(frozen=True, slots=True)
class ProductBannerSpec:
    product_id: int
    local_path: str = ""
    telegram_file_id: str = ""
    https_url: str = ""
    cache_token: str = ""


def resolve_product_banner(product) -> ProductBannerSpec | None:
    if product is None:
        return None
    banner_field = getattr(product, "banner_image", None)
    if banner_field:
        try:
            local_p = banner_field.path
            if local_p and Path(local_p).is_file():
                ts = int(product.updated_at.timestamp()) if getattr(product, "updated_at", None) else 0
                return ProductBannerSpec(
                    product_id=product.pk,
                    local_path=str(local_p),
                    cache_token=f"local:{product.pk}:{banner_field.name}:{ts}",
                )
        except (ValueError, OSError, NotImplementedError):
            pass
    tg_id = (getattr(product, "telegram_banner_file_id", "") or "").strip()
    if tg_id:
        return ProductBannerSpec(
            product_id=product.pk,
            telegram_file_id=tg_id,
            cache_token=f"tg:{product.pk}:{tg_id}",
        )
    url = (getattr(product, "banner_url", "") or "").strip()
    if url and is_valid_https_url(url):
        return ProductBannerSpec(
            product_id=product.pk,
            https_url=url,
            cache_token=f"url:{product.pk}:{url}",
        )
    return None


@dataclass(frozen=True, slots=True)
class PlanSelection:
    plan_id: int
    price: Decimal
    back: str
    quoted_price: int | None
    available_count: int = 0
    stars_price: int | None = None
    manual_fulfillment: bool = False
    supplier_fulfillment: bool = False
    requires_customer_input: bool = False
    customer_input_prompt: str = ""
    product_id: int = 0
    require_terms_acceptance: bool = False
    account_terms_text: str = ""
    usd_price_cents: int | None = None

    @property
    def is_purchasable(self) -> bool:
        return self.manual_fulfillment or self.supplier_fulfillment or self.available_count > 0


@dataclass(frozen=True, slots=True)
class CatalogMenu:
    text: str
    markup: InlineKeyboardMarkup
    entities: list[MessageEntity] | None = None
    selection: PlanSelection | None = None
    photo: ProductBannerSpec | None = None


@dataclass(frozen=True, slots=True)
class StorePage:
    # Zero identifies the three-product home; positive numbers belong to a full list.
    number: int = 0
    category_id: int | None = None
    search_id: int | None = None

    def link(self, number=None):
        number = self.number if number is None else number
        if self.search_id is not None:
            return f"{RESULTS}{self.search_id}:{number}"
        if self.category_id is not None:
            return f"catalog:category:{self.category_id}:{number}"
        return HOME if number == 0 else f"catalog:all:{number}"

    def selection(self, product_id, plan_page=0, plan_id=None, price=0):
        if self.category_id is None and self.search_id is None:
            if plan_id is None:
                return _compact_link("P", product_id, self.number, plan_page)
            return _compact_link("S", product_id, plan_id, self.number, plan_page, int(price))
        packed = _CATEGORY_SELECTION.pack(
            self.search_id or self.category_id, product_id, plan_id or 0, self.number, plan_page,
            int(price).to_bytes(5, "big"),
        )
        prefix = SEARCH_SELECTION_PREFIX if self.search_id is not None else CATEGORY_SELECTION_PREFIX
        return prefix + urlsafe_b64encode(packed).decode("ascii")

    def search_button(self):
        if self.search_id is not None:
            origin = f"s{b62_encode(self.search_id)}."
        elif self.category_id is not None:
            origin = f"c{b62_encode(self.category_id)}."
        else:
            origin = "a"
        return _button(SEARCH_LABEL, SEARCH_FROM + origin + b62_encode(self.number))


def search_back(data):
    match = re.fullmatch(r"([acs])([0-9A-Za-z]{1,11})(?:\.([0-9A-Za-z]{1,11}))?",
                         data.removeprefix(SEARCH_FROM))
    if not match:
        return HOME
    kind, first, second = match.groups()
    value = b62_decode(first)
    if not 0 < value <= MAX_OBJECT_ID:
        return HOME
    if kind == "a" and second is None:
        return StorePage(value).link()
    if kind in ("c", "s") and second is not None:
        page = b62_decode(second)
        if 0 < page <= MAX_OBJECT_ID:
            return (StorePage(page, value) if kind == "c" else StorePage(page, search_id=value)).link()
    return HOME


def _number(value: int | Decimal) -> str:
    formatted = format(value, ",d") if isinstance(value, int) else format(value, ",.0f")
    return formatted.translate(_PERSIAN_DIGITS)


def _stock_label(count: int) -> str:
    return f"{_number(count)} عدد" if count else "ناموجود"


def _stock_heading(count: int) -> str:
    return f"📦 موجودی قابل خرید · {_number(count)} عدد" + ("" if count else " · ناموجود")


def _date(value) -> str:
    return formats.date_format(timezone.localdate(value), "j F Y").translate(_PERSIAN_DIGITS)


def _text_length(text: str) -> int:
    # Telegram entities use UTF-16 offsets; this also bounds emoji-heavy text.
    return len(text.encode("utf-16-le")) // 2


def _shorten(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    if len(encoded) <= limit * 2:
        return text
    return encoded[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def _message(title: str, *sections: str, description: str = "") -> str:
    """Keep the selection and its current price ahead of long descriptions."""
    fixed = "\n\n".join(part for part in (title, *sections) if part)
    description = _shorten(
        description.strip(), MAX_MESSAGE_LENGTH - _text_length(fixed) - 2
    )
    text = "\n\n".join(part for part in (fixed, description) if part)
    return _shorten(text, MAX_MESSAGE_LENGTH)


def _button_label(text: str) -> str:
    # Catalog names can contain flags, keycaps and multi-codepoint ZWJ emoji.
    # Keep one visual marker on the button; detail text retains the stored name.
    matches = emoji.emoji_list(text)
    if len(matches) > 1:
        end = matches[0]["match_end"]
        text = text[:end] + emoji.replace_emoji(text[end:], replace="")
    return text


def _button(text: str, callback: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=_button_label(text), callback_data=callback)


def _navigation(back):
    return [_button(BACK, back), _button(HOME_LABEL, HOME)]


def render_zibal_notice(text, back=HOME):
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=[_navigation(back)]))


def render_account(
    customer: Customer,
    balance: Decimal | None,
    usd_balance_cents: int | None = None,
) -> CatalogMenu:
    name = " ".join(customer.display_name.split())
    joined = _date(customer.joined_at)
    if balance is None:
        credit = "اعتبار فروشگاه هنوز فعال نشده است"
    else:
        resolved_usd = (
            confirmed_usd_cents_balance(customer.pk)
            if usd_balance_cents is None
            else int(usd_balance_cents)
        )
        credit = (
            f"اعتبار فروشگاه · {_number(balance)} {CreditEntry.TOMAN}\n"
            f"اعتبار دلاری (کریپتو) · {format_usd_cents(resolved_usd)}"
        )
    text = f"{ACCOUNT_LABEL}\n\nنام · {name}\nعضو از · {joined}\n{credit}"
    gw_cfg = get_gateway_runtime_config()
    if customer.verified_phone_number:
        text += f"\nشماره موبایل · تأییدشده ({customer.masked_verified_phone}) ✅"
    elif customer.phone_verification_exempt:
        text += "\nاحراز شماره موبایل · معافیت ویژه ✅"
    elif gw_cfg.phone_verification_enabled:
        text += "\nشماره موبایل · تأییدنشده (پیش از پرداخت الزامی است)"
    vip_cfg = get_vip_runtime_config()
    if (
        vip_cfg.vip_tiers_enabled
        or customer.manual_vip_tier != Customer.ManualVipTier.AUTO
        or customer.personal_discount_percent > 0
    ):
        prof = resolve_customer_vip_profile(customer, cfg=vip_cfg)
        if vip_cfg.vip_tiers_enabled or prof.is_manual_tier or prof.personal_discount_percent > 0:
            vip_lines = [f"سطح کاربری · {prof.tier_label}"]
            if prof.personal_discount_percent > 0:
                exp_str = (
                    f"موقت تا {_date(prof.personal_discount_expires_at)}"
                    if prof.personal_discount_expires_at
                    else "دائمی"
                )
                vip_lines.append(
                    f"تخفیف اختصاصی شما · {_number(prof.personal_discount_percent)}٪ ({exp_str})"
                )
            if prof.effective_discount_percent > 0:
                vip_lines.append(f"تخفیف خودکار روی خریدها · {_number(prof.effective_discount_percent)}٪")
            if vip_cfg.vip_tiers_enabled and not prof.is_manual_tier:
                vip_lines.append(f"مجموع خرید قطعی · {_number(prof.net_spend_toman)} {CreditEntry.TOMAN}")
                if prof.remaining_to_next_tier_toman is not None:
                    vip_lines.append(
                        f"مانده تا {prof.next_tier_label} ({_number(prof.next_tier_percent)}٪ تخفیف) · "
                        f"{_number(prof.remaining_to_next_tier_toman)} {CreditEntry.TOMAN}"
                    )
            text = f"{text}\n\n" + "\n".join(vip_lines)
    rows: list[list[InlineKeyboardButton]] = []
    if gw_cfg.phone_verification_enabled and not customer_satisfies_phone_policy(customer, cfg=gw_cfg):
        rows.append([InlineKeyboardButton(text="📱 تأیید شماره موبایل حساب", callback_data="catalog:pv:open")])
    if balance is not None and can_topup_wallet():
        rows.append([InlineKeyboardButton(text="➕ شارژ کیف‌پول", callback_data="catalog:wt:open")])
    if balance is not None and can_topup_usd_wallet(gw_cfg):
        rows.append([InlineKeyboardButton(text="💵 شارژ کیف‌پول دلاری (کریپتو)", callback_data="catalog:wtu:open")])
    loyalty_cfg = get_loyalty_runtime_config()
    if loyalty_cfg.referral_enabled or loyalty_cfg.cashback_enabled:
        rows.append([InlineKeyboardButton(text="🎁 دعوت از دوستان و دریافت هدیه", callback_data="catalog:ref:open")])
    if selectors.get_storefront_config().support_tickets_enabled:
        rows.append([InlineKeyboardButton(text="🎫 تیکت‌های پشتیبانی", callback_data="catalog:t:home")])
    rows.extend([[_button(PURCHASES_LABEL, PURCHASES)], [_button(HOME_LABEL, HOME)]])
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows))


def _unavailable(text: str, store_page=StorePage()) -> CatalogMenu:
    if store_page.category_id and not selectors.get_sellable_categories().filter(pk=store_page.category_id).exists():
        store_page = StorePage()
    return CatalogMenu(text=text, markup=InlineKeyboardMarkup(inline_keyboard=[_navigation(store_page.link())]))


def _positive_integer(value: str) -> int | None:
    # Check length before int() to handle untrusted or corrupted callback data.
    if not value or len(value) > 19 or not value.isascii() or not value.isdecimal():
        return None
    number = int(value)
    return number if 0 < number <= MAX_OBJECT_ID else None


def _parse_legacy(data: str):
    """Public buttons from the category-first menu used decimal IDs."""
    parts = data.split(":")
    if len(parts) < 2 or parts[0] != "catalog":
        return None
    kind = parts[1]
    if kind in ("home", "all") and len(parts) in (2, 3):
        page = 1 if len(parts) == 2 else _positive_integer(parts[2])
        return (kind, None, page) if page is not None else None
    if kind not in ("category", "product", "plan") or len(parts) not in (3, 4):
        return None
    if kind == "plan" and len(parts) != 3:
        return None
    object_id = _positive_integer(parts[2])
    page = 1 if len(parts) == 3 else _positive_integer(parts[3])
    if object_id is None or page is None:
        return None
    return kind, object_id, page


def _page(queryset, requested_page: int):
    paginator = Paginator(queryset, PAGE_SIZE)
    if requested_page != 1:
        # Clamp stale buttons to the last remaining page.
        return paginator.get_page(requested_page)
    rows = list(queryset[:PAGE_SIZE])
    if len(rows) < PAGE_SIZE:
        return Paginator(rows, PAGE_SIZE).page(1)
    return Page(rows, 1, paginator)


def _pagination_rows(page, link):
    buttons = []
    if page.has_previous():
        buttons.append(_button("قبلی", link(page.previous_page_number())))
    if page.has_next():
        buttons.append(_button("بعدی", link(page.next_page_number())))
    return [buttons] if buttons else []


def _page_label(page) -> str:
    if page.paginator.num_pages <= 1:
        return ""
    return f"صفحهٔ {_number(page.number)} از {_number(page.paginator.num_pages)}"


def _purchase_page_link(number):
    return f"{PURCHASES}:page:{number}"


def _purchase_account_button():
    return _button("👤 بازگشت به حساب", ACCOUNT)


def _purchase_status(order):
    settlement = getattr(order, "settlement", None)
    if settlement is None:
        payment = "سفارش تأیید شد"
    elif settlement.refunded_amount:
        payment = order.purchase_status_label
    else:
        payment = "پرداخت تأیید شد"
    job = getattr(order, "delivery_job", None)
    if order.is_manual_fulfillment and order.manual_fulfillment_status == Order.ManualFulfillmentStatus.WAITING_OPERATOR:
        delivery = "منتظر انجام توسط اپراتور"
    elif order.is_manual_fulfillment and order.manual_fulfillment_status == Order.ManualFulfillmentStatus.REFUNDED:
        delivery = "لغو و بازگشت وجه به کیف‌پول"
    elif order.is_supplier_fulfillment and order.supplier_fulfillment_status in (
        Order.SupplierFulfillmentStatus.QUEUED,
        Order.SupplierFulfillmentStatus.REMOTE_PROCESSING,
    ):
        delivery = "در حال آماده‌سازی و تحویل خودکار"
    else:
        delivery = job.get_status_display() if job else "سابقهٔ تحویل ثبت نشده است"
        if job and job.status == DeliveryJob.Status.DELIVERED:
            delivery += " · دریافت دوباره"
    status = f"{payment} · {delivery}"
    if order.payment_unknown or order.has_review_receipt:
        status += " · نیازمند بررسی مالی"
    return status


def _needs_support(order):
    job = getattr(order, "delivery_job", None)
    return order.payment_unknown or order.has_review_receipt or (job is not None and job.status == DeliveryJob.Status.FAILED)


def _fmt_order_money(amount: int | Decimal, unit: str) -> str:
    if unit == USD_CENTS_UNIT:
        return format_money_amount(amount, unit)
    return f"{_number(amount)} {unit}"


def _purchase_list(orders, number):
    page = _page(orders, number)
    sections = [PURCHASES_LABEL]
    rows = []
    show_support = False
    for index, order in enumerate(page.object_list, start=page.start_index()):
        name = " ".join(order.product_name.split())
        qty_tag = f" × {_number(order.quantity)} عدد" if order.quantity > 1 else ""
        sections.append(
            f"{_number(index)}. {_shorten(name, 84)}{qty_tag}\n{_date(order.placed_at)}\n"
            f"مبلغ سفارش · {_fmt_order_money(order.amount, order.unit)}\n{_purchase_status(order)}"
        )
        if _needs_support(order):
            sections[-1] += f"\nشمارهٔ سفارش · {order.number}"
            show_support = True
        label = f"جزئیات {_number(index)} · {_shorten(name, 32)}"
        rows.append([_button(label, f"{PURCHASES}:detail:{order.pk}:{page.number}")])
    if not rows:
        sections.append("هنوز خرید تأییدشده‌ای ثبت نشده است")
    if page.paginator.num_pages > 1:
        sections.append(_page_label(page))
    rows.extend(_pagination_rows(page, _purchase_page_link))
    if show_support and (support := _support_button()):
        rows.append([support])
    rows.append([_purchase_account_button()])
    return CatalogMenu("\n\n".join(sections), InlineKeyboardMarkup(inline_keyboard=rows))


def _purchase_detail(order, page_number, notice=""):
    lines = [
        "🧾 جزئیات خرید",
        f"شمارهٔ سفارش · {order.number}",
        f"محصول · {' '.join(order.product_name.split())}",
        f"پلن · {' '.join(order.plan_name.split())}",
        *( [f"تعداد · {_number(order.quantity)} عدد"] if order.quantity > 1 else [] ),
        f"مدت · {_number(order.duration_days)} روز",
        f"تاریخ · {_date(order.placed_at)}",
        f"وضعیت · {_purchase_status(order)}",
        f"مبلغ سفارش · {_fmt_order_money(order.amount, order.unit)}",
    ]
    if order.discount_amount:
        if order.vip_discount_amount > 0:
            coupon_part = max(Decimal(0), order.discount_amount - order.vip_discount_amount)
            tier_lbl = TIER_METADATA.get(order.vip_tier_snapshot, ("VIP", "VIP"))[1]
            if coupon_part > 0 and order.discount_code_text:
                lines.append(
                    f"تخفیف · {_fmt_order_money(order.discount_amount, order.unit)} "
                    f"(VIP {tier_lbl} {_number(order.vip_discount_percent_snapshot)}٪ + کد {order.discount_code_text})"
                )
            else:
                lines.append(
                    f"تخفیف · {_fmt_order_money(order.vip_discount_amount, order.unit)} "
                    f"(تخفیف خودکار {tier_lbl} {_number(order.vip_discount_percent_snapshot)}٪)"
                )
        else:
            code_suffix = f" ({order.discount_code_text})" if order.discount_code_text else ""
            lines.append(f"تخفیف · {_fmt_order_money(order.discount_amount, order.unit)}{code_suffix}")
    if order.customer_input:
        lines.append(f"مشخصات ثبت‌شدهٔ شما · {order.customer_input}")
    if (
        order.is_manual_fulfillment
        and order.manual_fulfillment_status == Order.ManualFulfillmentStatus.REFUNDED
        and order.manual_delivery_note
    ):
        lines.append(f"علت لغو · {order.manual_delivery_note}")
    settlement = getattr(order, "settlement", None)
    if settlement is not None:
        lines.append(f"مبلغ پرداخت‌شده · {_fmt_order_money(settlement.amount, order.unit)}")
        if settlement.refunded_amount:
            lines.append(f"مبلغ بازگشتی · {_fmt_order_money(settlement.refunded_amount, order.unit)}")
    storefront_cfg = selectors.get_storefront_config()
    from orders.renewals import compute_order_subscription_window

    sub_win = compute_order_subscription_window(
        order,
        days_before=storefront_cfg.renewal_days_before,
    )
    if storefront_cfg.renewal_purchase_button_enabled and sub_win is not None:
        if sub_win.is_expired:
            lines.append(f"اعتبار اشتراک · ⌛ پایان‌یافته در {_date(sub_win.expires_at)}")
        else:
            lines.append(
                f"اعتبار اشتراک · ⏳ فعال تا {_date(sub_win.expires_at)} ({_number(sub_win.remaining_days)} روز باقی‌مانده)"
            )
    under_warranty = bool(
        storefront_cfg.support_tickets_enabled
        and storefront_cfg.warranty_claims_enabled
        and sub_win is not None
        and not sub_win.is_expired
    )
    if under_warranty:
        lines.append(f"وضعیت گارانتی · 🛡️ تحت پوشش گارانتی ({_number(sub_win.remaining_days)} روز باقی‌مانده)")
    if notice:
        lines.extend(["", notice])
    rows = []
    job = getattr(order, "delivery_job", None)
    if job and job.status in (DeliveryJob.Status.DELIVERED, DeliveryJob.Status.FAILED):
        # The attempt number makes a button from an earlier delivery single-use.
        values = ".".join(b62_encode(n) for n in (order.pk, page_number, job.attempts))
        rows.append([_button("📦 دریافت دوباره", RESEND_PREFIX + values)])
    if storefront_cfg.renewal_purchase_button_enabled and sub_win is not None and order.plan_id:
        disc_badge = (
            f" (🎁 {_number(storefront_cfg.renewal_discount_percent)}٪ تخفیف)"
            if storefront_cfg.renewal_discount_percent > 0
            else ""
        )
        rows.append([
            InlineKeyboardButton(
                text=f"🔄 تمدید سریع این اشتراک{disc_badge}",
                callback_data=f"catalog:ren:ord:{b62_encode(order.pk)}",
            )
        ])
    if _needs_support(order) and (support := _support_button()):
        rows.append([support])
    if under_warranty:
        rows.append([
            InlineKeyboardButton(
                text="🛡️ گزارش خرابی / درخواست گارانتی اکانت",
                callback_data=f"catalog:t:war:{b62_encode(order.pk)}",
            )
        ])
    if storefront_cfg.support_tickets_enabled:
        rows.append([
            InlineKeyboardButton(
                text="🎫 ثبت تیکت برای این سفارش",
                callback_data=f"catalog:t:ord:{b62_encode(order.pk)}",
            )
        ])
    rows.append([_button("↩️ فهرست خریدها", _purchase_page_link(page_number))])
    rows.append([_purchase_account_button()])
    return CatalogMenu("\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


def parse_redelivery(data):
    values = data.removeprefix(RESEND_PREFIX)
    if not re.fullmatch(r"[a-zA-Z0-9]{1,11}(\.[a-zA-Z0-9]{1,11}){2}", values):
        return None
    pk, number, attempt = (b62_decode(value) for value in values.split("."))
    if 0 < pk <= MAX_OBJECT_ID and 0 < number <= MAX_OBJECT_ID and attempt <= MAX_OBJECT_ID:
        return pk, number, attempt
    return None


def render_purchases(customer: Customer, data: str, *, notice="") -> CatalogMenu:
    orders = confirmed_purchases(customer)
    if data == PURCHASES:
        return _purchase_list(orders, 1)
    if data.startswith(PURCHASES + ":") and len(data) <= MAX_CALLBACK_BYTES:
        match data.removeprefix(PURCHASES + ":").split(":"):
            case ["page", page]:
                number = _positive_integer(page)
                if number:
                    return _purchase_list(orders, number)
            case ["detail", order_id, page]:
                pk, number = _positive_integer(order_id), _positive_integer(page)
                if pk and number:
                    order = orders.filter(pk=pk).first()
                    if order is not None:
                        return _purchase_detail(order, number, notice)
    rows = [[_button("↩️ فهرست خریدها", PURCHASES)], [_purchase_account_button()]]
    return CatalogMenu("این خرید در دسترس نیست.", InlineKeyboardMarkup(inline_keyboard=rows))


def _compact_link(kind, *values):
    # Base62 keeps two BigAutoField IDs, two page numbers and a price within 64 ASCII bytes.
    return f"catalog:{kind}" + ".".join(b62_encode(value) for value in values)


def _product_button_availability(product) -> str:
    has_supplier = getattr(product, "has_supplier_plan", False)
    has_manual = getattr(product, "has_manual_plan", False)
    if has_supplier:
        if product.available_count > 0:
            return f"{_number(product.available_count)} عدد + تحویل آنی"
        return "تحویل آنی"
    if has_manual:
        if product.available_count > 0:
            return f"{_number(product.available_count)} عدد + تحویل دستی"
        return "تحویل دستی"
    return _stock_label(product.available_count)


def _product_rows(products, origin):
    rows = []
    fx_snap = None
    for product in products:
        if product.first_plan_id == product.last_plan_id:
            usd_val = getattr(product, "plan_usd_price", None)
            if usd_val is not None:
                if fx_snap is None:
                    fx_snap = get_usd_exchange_rate_snapshot()
                eff_price = compute_toman_price_from_usd(usd_val, snapshot=fx_snap)
            else:
                eff_price = product.plan_price
            link = origin.selection(product.pk, plan_id=product.first_plan_id, price=eff_price)
        else:
            link = origin.selection(product.pk)
        rows.append([_button(f"{_shorten(product.name, 48)} · {_product_button_availability(product)}", link)])
    return rows


def _support_button(support_url: str | None = None):
    url = selectors.get_storefront_config().support_url if support_url is None else support_url
    if is_valid_telegram_support_url(url):
        return InlineKeyboardButton(text="💬 پشتیبانی", url=url)
    return None


def _contact_buttons(config: selectors.StorefrontConfig):
    buttons = []
    if is_valid_https_url(config.website_url):
        buttons.append(InlineKeyboardButton(text="🌐 سایت فروشگاه", url=config.website_url))
    if support := _support_button(config.support_url):
        buttons.append(support)
    return buttons


def _custom_button_rows(buttons: list[selectors.StorefrontButtonItem]) -> list[list[InlineKeyboardButton]]:
    rows: list[list[InlineKeyboardButton]] = []
    current_row_num: int | None = None
    bucket: list[InlineKeyboardButton] = []

    def flush():
        for idx in range(0, len(bucket), 2):
            rows.append(bucket[idx: idx + 2])
        bucket.clear()

    for item in buttons:
        label = _shorten(" ".join(item.label.split()), 48)
        rendered: InlineKeyboardButton | None = None
        if item.kind == StorefrontButton.Kind.PAGE:
            rendered = _button(label, f"{CUSTOM_BUTTON_PREFIX}{item.pk}")
        elif item.kind == StorefrontButton.Kind.URL and is_valid_https_url(item.url):
            rendered = InlineKeyboardButton(text=_button_label(label), url=item.url)
        elif item.kind == StorefrontButton.Kind.CATEGORY and item.category_id is not None:
            rendered = _button(label, StorePage(1, category_id=item.category_id).link())
        if rendered is None:
            continue
        if current_row_num is not None and item.row != current_row_num:
            flush()
        current_row_num = item.row
        bucket.append(rendered)
    if bucket:
        flush()
    return rows


def _custom_page(button_id: int) -> CatalogMenu:
    button = selectors.get_active_storefront_page(button_id)
    if button is None:
        return _unavailable("این بخش فعلاً در دسترس نیست.")
    title = _shorten(" ".join(button.label.split()), 160)
    text = _message(title, description=button.body)
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=[_navigation(HOME)]), [bold])


def _home():
    snapshot = selectors.get_home_snapshot()
    config = snapshot.config
    preview = snapshot.products
    rows = _product_rows(preview[: config.featured_limit], StorePage())
    entities = None
    if rows:
        title = "🛍️ " + _shorten(config.store_name, 150)
        body = f"{title}\n{config.tagline}\n\n{config.welcome_note}"
        text = _shorten(body, MAX_MESSAGE_LENGTH)
        entities = [MessageEntity(type="bold", offset=0, length=_text_length(title))]
    else:
        text = _shorten(config.empty_catalog_message, MAX_MESSAGE_LENGTH)
        rows.append([_button(HOME_LABEL, HOME)])
    if len(preview) > config.featured_limit:
        options = {"style": "primary"} if "style" in InlineKeyboardButton.model_fields else {}
        rows.insert(0, [InlineKeyboardButton(text=ALL_PRODUCTS, callback_data=StorePage(1).link(), **options)])
    rows.append([_button(SEARCH_LABEL, SEARCH)])
    rows.append([_button(ACCOUNT_LABEL, ACCOUNT)])
    if config.support_tickets_enabled:
        rows.append([_button("🎫 تیکت پشتیبانی", "catalog:t:home")])
    rows.extend(_custom_button_rows(snapshot.buttons))
    contacts = _contact_buttons(config)
    if contacts:
        rows.append(contacts)
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), entities)


def _product_list(page_number, category=None):
    products = selectors.storefront_products()
    if category is not None:
        products = products.filter(category_id=category.pk)
    page = _page(products, page_number)
    origin = StorePage(page.number, category.pk if category else None)
    rows = _product_rows(page.object_list, origin)
    title = category.name if category else ALL_PRODUCTS
    text = _message(title, _page_label(page)) if rows else EMPTY
    rows.extend(_pagination_rows(page, origin.link))
    rows.append([origin.search_button()])
    rows.append(_navigation(origin.link(page.number - 1) if page.number > 1 else HOME))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows))


def search_prompt(back, *, invalid=False):
    text = "نام محصول یا بخشی از آن را در همین گفت‌وگو بنویس."
    if invalid:
        text = "عبارت جست‌وجو باید بین ۱ تا ۲۰۰ نویسه باشد."
    return CatalogMenu(f"{SEARCH_LABEL}\n\n{text}", InlineKeyboardMarkup(inline_keyboard=[_navigation(back)]))


def search_results(term, search_id, number, back):
    page = _page(selectors.storefront_products(search=term), number)
    origin = StorePage(page.number, search_id=search_id)
    products = page.object_list
    rows = _product_rows(products, origin)
    full_names = []
    for index, (product, row) in enumerate(zip(products, rows), start=page.start_index()):
        button = row[0]
        if product.name not in button.text:
            marker = f"{_number(index)}. "
            full_names.append(marker + product.name)
            row[0] = button.model_copy(update={"text": marker + button.text})
    text = _message(f"نتایج جست‌وجو · {term}", _page_label(page) if rows else "محصولی با این نام پیدا نشد.",
                    "\n".join(full_names))
    rows.extend(_pagination_rows(page, origin.link))
    rows.append([origin.search_button()])
    rows.append(_navigation(origin.link(page.number - 1) if page.number > 1 else back))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows))


def expired_search():
    return CatalogMenu(
        "این جست‌وجو به پایان رسیده است. نام محصول را دوباره جست‌وجو کن.",
        InlineKeyboardMarkup(inline_keyboard=[[_button(SEARCH_LABEL, SEARCH)], [_button(HOME_LABEL, HOME)]]),
    )


def _delivery_methods(plans):
    has_supplier = any(bool(getattr(plan, "supplier_provider_id", None)) for plan in plans)
    has_manual = any(getattr(plan, "manual_fulfillment", False) for plan in plans)
    kinds = {kind for plan in plans for kind in plan.delivery_kinds}
    labels = [label for kind, label in StockUnit.Kind.choices if kind in kinds]
    if has_supplier:
        labels.append("تحویل خودکار آنی")
    if has_manual:
        labels.append("انجام توسط اپراتور")
    return "روش دریافت · " + " یا ".join(labels) + " در گفت‌وگوی خصوصی" if labels else ""


def _guide_preview(plan):
    return _shorten(" ".join(plan.activation_guide.split()), 160)


def _term_range(values, unit):
    low, high = min(values), max(values)
    span = _number(low) if low == high else f"{_number(low)} تا {_number(high)}"
    return f"{span} {unit}"


def _summary(plan, store_page, plan_page, quoted_price=None):
    back = store_page.selection(plan.product_id, plan_page) if plan_page else store_page.link()
    fx_snap = get_usd_exchange_rate_snapshot() if getattr(plan, "usd_price", None) is not None else None
    effective_toman_price = resolve_plan_toman_price(plan, snapshot=fx_snap)
    usd_cents = resolve_plan_usd_cents(plan)
    changed = quoted_price is not None and effective_toman_price != quoted_price
    title = "🧾 خلاصهٔ انتخاب"
    name_prefix = title + "\n\nمحصول · "
    guide = _guide_preview(plan)
    is_supplier = bool(getattr(plan, "supplier_provider_id", None))
    is_manual = bool(getattr(plan, "manual_fulfillment", False)) and not is_supplier
    req_input = bool(getattr(plan, "requires_customer_input", False))
    input_prompt = plan.effective_customer_input_prompt if req_input else ""
    if is_supplier:
        stock_or_mode_line = "⚡ وضعیت سفارش · فعال (تأمین و تحویل خودکار)"
    elif is_manual:
        stock_or_mode_line = "👨‍💻 وضعیت سفارش · فعال (تحویل دستی توسط اپراتور)"
    else:
        stock_or_mode_line = _stock_heading(plan.available_count)
    input_info_line = f"📝 اطلاعات لازم هنگام خرید · {input_prompt}" if req_input else ""
    if usd_cents is not None and plan.usd_price is not None:
        price_lines = (
            f"💵 قیمت دلاری (کریپتو) · {format_usd_decimal(plan.usd_price)}\n"
            f"قیمت · {_number(effective_toman_price)} {plan.PRICE_UNIT}"
        )
    else:
        price_lines = f"قیمت · {_number(effective_toman_price)} {plan.PRICE_UNIT}"
    text = _message(
        title, "محصول · " + plan.product.name,
        _shorten(" ".join(plan.product.description.split()), 200),
        f"پلن · {plan.name}\nمدت · {_number(plan.duration_days)} روز\n"
        f"{price_lines}\n{stock_or_mode_line}",
        "قیمت این پلن تغییر کرده است." if changed else "",
        input_info_line,
        _delivery_methods([plan]), f"راهنمای فعال‌سازی · {guide}" if guide else "",
    )
    bold = MessageEntity(type="bold", offset=_text_length(name_prefix), length=_text_length(plan.product.name))
    return CatalogMenu(
        text,
        InlineKeyboardMarkup(inline_keyboard=[_navigation(back)]),
        [bold],
        PlanSelection(
            plan.pk,
            effective_toman_price,
            back,
            quoted_price,
            plan.available_count,
            plan.stars_price,
            manual_fulfillment=is_manual,
            supplier_fulfillment=is_supplier,
            requires_customer_input=req_input,
            customer_input_prompt=input_prompt,
            product_id=plan.product_id,
            require_terms_acceptance=bool(getattr(plan.product, "requires_pre_purchase_terms", False)),
            account_terms_text=getattr(plan.product, "effective_account_terms", ""),
            usd_price_cents=usd_cents,
        ),
        photo=resolve_product_banner(plan.product),
    )


def _available_plans(product_id, store_page):
    plans = selectors.get_sellable_plans(product_id=product_id)
    if store_page.category_id is not None:
        plans = plans.filter(product__category_id=store_page.category_id)
    return plans


def _product(product_id, store_page, plan_page=0, *, quoted_plan_id=None, quoted_price=None):
    # Use one database snapshot for the total and every plan, including other pages.
    plans = list(_available_plans(product_id, store_page))
    if not plans:
        return _unavailable(UNAVAILABLE_PRODUCT, store_page)
    if not plan_page and len(plans) == 1:
        plan = plans[0]
        return _summary(plan, store_page, 0, quoted_price if quoted_plan_id == plan.pk else None)

    fx_snap = get_usd_exchange_rate_snapshot() if any(getattr(p, "usd_price", None) is not None for p in plans) else None
    page = Paginator(plans, PAGE_SIZE).get_page(plan_page or 1)
    rows = []
    long_choices = []
    names = [_shorten(plan.name, 28) for plan in page.object_list]
    for position, (plan, name) in enumerate(zip(page.object_list, names), start=1):
        if names.count(name) > 1:
            # Show the distinguishing suffix when long names share a prefix.
            suffix = name if name == plan.name else "…" + plan.name[-16:]
            name = f"{_number(position)}. {suffix}"
        if getattr(plan, "supplier_provider_id", None):
            plan_avail = "تحویل آنی"
        elif getattr(plan, "manual_fulfillment", False):
            plan_avail = "تحویل دستی"
        else:
            plan_avail = _stock_label(plan.available_count)
        eff_toman = resolve_plan_toman_price(plan, snapshot=fx_snap)
        usd_tag = f"{format_usd_decimal(plan.usd_price, include_persian_unit=False)} / " if getattr(plan, "usd_price", None) is not None else ""
        terms = f"{_number(plan.duration_days)} روزه · {usd_tag}{_number(eff_toman)} {plan.PRICE_UNIT} · {plan_avail}"
        label = f"{name} · {terms}"
        if _text_length(label) > 46 or name != plan.name:
            # Telegram buttons cannot wrap. Also show wide choices as wrapping message text.
            long_choices.append(f"{_shorten(plan.name, 220)}\n{terms}")
        rows.append([_button(label, store_page.selection(product_id, page.number, plan.pk, eff_toman))])
    rows.extend(_pagination_rows(page, lambda number: store_page.selection(product_id, number)))
    rows.append(_navigation(store_page.link()))
    product = plans[0].product
    total = sum(plan.available_count for plan in plans)
    any_supplier = any(bool(getattr(plan, "supplier_provider_id", None)) for plan in plans)
    any_manual = any(getattr(plan, "manual_fulfillment", False) for plan in plans)
    offered = [
        plan
        for plan in plans
        if (getattr(plan, "supplier_provider_id", None) or getattr(plan, "manual_fulfillment", False) or plan.available_count)
    ] or plans
    title = f"📦 {product.name}"
    price = _term_range([resolve_plan_toman_price(plan, snapshot=fx_snap) for plan in offered], plans[0].PRICE_UNIT)
    duration = _term_range([plan.duration_days for plan in offered], "روز")
    guides = {_guide_preview(plan) for plan in page.object_list}
    guide = ""
    if len(guides) == 1:
        common = next(iter(guides))
        if common:
            guide = f"راهنمای فعال‌سازی · {common}"
    elif any(guides):
        guide = "برای دیدن راهنمای فعال‌سازی، پلن دلخواهت را انتخاب کن."
    if any_supplier and total == 0:
        avail_heading = "⚡ نحوهٔ سفارش · فعال (تأمین و تحویل خودکار)"
    elif any_manual and total == 0:
        avail_heading = "👨‍💻 نحوهٔ سفارش · فعال (تحویل دستی توسط اپراتور)"
    elif any_supplier or any_manual:
        avail_heading = f"{_stock_heading(total)} + پلن‌های تحویل فوری/دستی"
    else:
        avail_heading = _stock_heading(total)
    text = _message(
        title, _shorten(" ".join(product.description.split()), 200),
        f"قیمت · {price}\nمدت · {duration}\n{avail_heading}",
        _delivery_methods(plans), guide, "\n\n".join(long_choices), _page_label(page),
    )
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        text,
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
        photo=resolve_product_banner(product),
    )


def _plan(plan_id, store_page, plan_page, *, product_id=None, quoted_price=None):
    plans = _available_plans(product_id, store_page)
    plan = plans.filter(pk=plan_id).first()
    if plan is None:
        if product_id is not None and not plans.exists():
            return _unavailable(UNAVAILABLE_PRODUCT, store_page)
        return _unavailable("این پلن یا محصول آن اکنون در دسترس نیست.", store_page)
    if plan_page is None:  # Older buttons did not carry their originating page.
        has_other_plans = plans.filter(product_id=plan.product_id).exclude(pk=plan.pk).exists()
        plan_page = 1 if has_other_plans else 0
    return _summary(plan, store_page, plan_page, quoted_price)


def _priced_selection(product_id, plan_id, origin, plan_page, price):
    if plan_page == 0:
        return _product(product_id, origin, quoted_plan_id=plan_id, quoted_price=price)
    return _plan(plan_id, origin, plan_page, product_id=product_id, quoted_price=price)


def _scoped_selection(payload, *, search=False):
    try:
        packed = b64decode(payload, altchars=b"-_", validate=True)
    except Base64Error:
        return None
    if len(packed) != _CATEGORY_SELECTION.size:
        return None
    category_id, product_id, plan_id, store_page, plan_page, price = _CATEGORY_SELECTION.unpack(packed)
    if not (category_id and product_id and store_page):
        return None
    if max(category_id, product_id, plan_id, store_page, plan_page) > MAX_OBJECT_ID:
        return None
    origin = StorePage(store_page, search_id=category_id) if search else StorePage(store_page, category_id)
    if plan_id == 0:
        return _product(product_id, origin, plan_page)
    return _priced_selection(product_id, plan_id, origin, plan_page, int.from_bytes(price, "big"))


def _compact_menu(payload):
    kind, fields = payload[0], payload[1:].split(".")
    if not all(field.isalnum() for field in fields):
        return None
    numbers = [b62_decode(field) for field in fields]
    if any(value > MAX_OBJECT_ID for value in numbers):
        return None
    if kind == "P" and len(numbers) == 3:
        product_id, store_page, plan_page = numbers
        if product_id:
            return _product(product_id, StorePage(store_page), plan_page)
    if kind == "S" and len(numbers) == 5:
        product_id, plan_id, store_page, plan_page, price = numbers
        if product_id and plan_id:
            return _priced_selection(product_id, plan_id, StorePage(store_page), plan_page, price)
    return None


def render_menu(data: str = "catalog:home") -> CatalogMenu:
    """Every button carries its return position. The catalog is authoritative on every click."""
    invalid = "این منو معتبر نیست. به ویترین برگردید."
    if not isinstance(data, str) or not data.isascii() or len(data) > MAX_CALLBACK_BYTES:
        return _unavailable(invalid)
    # Refresh messages whose original contact buttons sent callbacks.
    if data in (HOME, "catalog:website", "catalog:support"):
        return _home()
    if data.startswith(CUSTOM_BUTTON_PREFIX):
        button_id = _positive_integer(data[len(CUSTOM_BUTTON_PREFIX):])
        return _custom_page(button_id) if button_id else _unavailable(invalid)
    if data.startswith(CATEGORY_SELECTION_PREFIX):
        return _scoped_selection(data[len(CATEGORY_SELECTION_PREFIX):]) or _unavailable(invalid)
    if data.startswith(SEARCH_SELECTION_PREFIX):
        return _scoped_selection(data[len(SEARCH_SELECTION_PREFIX):], search=True) or _unavailable(invalid)
    if data.startswith(("catalog:P", "catalog:S")):
        return _compact_menu(data[len("catalog:"):]) or _unavailable(invalid)

    parsed = _parse_legacy(data)
    if parsed is None:
        return _unavailable(invalid)
    kind, object_id, page_number = parsed
    if kind == "category":
        category = selectors.get_sellable_categories().only("name").filter(pk=object_id).first()
        if category is None:
            return _unavailable("این دسته‌بندی اکنون در دسترس نیست.")
        return _product_list(page_number, category=category)
    if kind == "product":
        return _product(object_id, StorePage(), page_number if page_number > 1 else 0)
    if kind == "plan":
        return _plan(object_id, StorePage(), None)
    return _product_list(page_number)
