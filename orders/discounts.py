"""Shared discount code evaluation, quota accounting, and whole-Toman pricing."""

from dataclasses import dataclass
from decimal import Decimal
import re

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from catalog.models import (
    DISCOUNT_CODE_REGEX,
    DiscountCode,
    ProductPlan,
    TOMAN_UNIT,
    USD_CENTS_UNIT,
    normalize_discount_code,
)
from .exchange_rates import format_usd_cents, get_usd_exchange_rate_snapshot, resolve_plan_toman_price
from .models import Customer, Order
from .vip import AutomaticVipQuote, evaluate_automatic_vip_discount


_CODE_PATTERN = re.compile(DISCOUNT_CODE_REGEX)
_PERSIAN_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


def _format_toman(amount: Decimal | int) -> str:
    return format(int(amount), ",d").translate(_PERSIAN_DIGITS)


@dataclass(frozen=True, slots=True)
class DiscountQuote:
    discount: DiscountCode
    code: str
    base_price: Decimal
    discount_amount: Decimal
    final_price: Decimal


def active_discount_orders_q(now=None) -> Q:
    """Orders that currently hold or permanently consumed a discount usage slot."""
    current = timezone.now() if now is None else now
    return (
        Q(status=Order.Status.CONFIRMED)
        | Q(status=Order.Status.PENDING, payment_unknown=True)
        | Q(status=Order.Status.PENDING, reserved_until__gt=current)
    )


def _toman_to_usd_cents(toman_val: Decimal | int, fx_base_rate_toman: Decimal | None) -> int:
    toman_dec = Decimal(toman_val)
    if toman_dec <= 0:
        return 0
    rate = fx_base_rate_toman or get_usd_exchange_rate_snapshot(allow_network=False).base_rate_toman
    return max(1, int(((toman_dec * Decimal(100)) / Decimal(rate)).to_integral_value()))


def compute_discount_amount(
    discount: DiscountCode,
    base_price: Decimal,
    *,
    currency_unit: str = TOMAN_UNIT,
    fx_base_rate_toman: Decimal | None = None,
) -> Decimal:
    whole_base = int(base_price)
    if whole_base <= 0:
        return Decimal(0)
    if discount.kind == DiscountCode.Kind.PERCENT:
        raw = (whole_base * int(discount.value)) // 100
        if discount.max_discount_amount is not None:
            cap = (
                _toman_to_usd_cents(discount.max_discount_amount, fx_base_rate_toman)
                if currency_unit == USD_CENTS_UNIT
                else int(discount.max_discount_amount)
            )
            raw = min(raw, cap)
        return Decimal(min(whole_base, raw))
    fixed_val = (
        _toman_to_usd_cents(discount.value, fx_base_rate_toman)
        if currency_unit == USD_CENTS_UNIT
        else int(discount.value)
    )
    return Decimal(min(whole_base, fixed_val))


def lock_discount_by_raw_code(raw_code: str) -> DiscountCode | None:
    """Acquire the DiscountCode row lock in deterministic order before plan/stock locks."""
    code = normalize_discount_code(raw_code)
    if not _CODE_PATTERN.fullmatch(code):
        raise ValidationError("فرمت کد تخفیف واردشده معتبر نیست.")
    return DiscountCode.objects.select_for_update().filter(code=code).first()


def evaluate_discount_code(
    *,
    raw_code: str,
    customer: Customer | None,
    plan_id: int,
    product_id: int,
    category_id: int,
    base_price: Decimal,
    locked_discount: DiscountCode | None = None,
    vip_quote: AutomaticVipQuote | None = None,
    currency_unit: str = TOMAN_UNIT,
    fx_base_rate_toman: Decimal | None = None,
    lock: bool = False,
    now=None,
) -> DiscountQuote:
    code = normalize_discount_code(raw_code)
    if not _CODE_PATTERN.fullmatch(code):
        raise ValidationError("فرمت کد تخفیف واردشده معتبر نیست.")
    if base_price <= 0:
        raise ValidationError("این پلن رایگان است و نیازی به کد تخفیف ندارد.")

    current = timezone.now() if now is None else now
    effective_vip = (
        evaluate_automatic_vip_discount(customer=customer, base_price=base_price, now=current)
        if vip_quote is None
        else vip_quote
    )
    if effective_vip.discount_amount > 0 and not effective_vip.allow_stacking_with_coupon:
        raise ValidationError(
            "روی حساب شما تخفیف خودکار VIP فعال است و طبق تنظیمات فروشگاه با کد تخفیف تجمیع نمی‌شود."
        )
    price_after_vip = effective_vip.price_after_vip
    if price_after_vip <= 0:
        raise ValidationError("این سفارش با تخفیف ۱۰۰٪ حساب کاربری شما رایگان شده و نیازی به کد تخفیف ندارد.")

    if locked_discount is not None:
        discount = locked_discount if locked_discount.code == code else None
    else:
        qs = DiscountCode.objects.filter(code=code)
        if lock:
            qs = qs.select_for_update()
        discount = qs.first()

    if discount is None or not discount.is_active:
        raise ValidationError("کد تخفیف واردشده معتبر یا فعال نیست.")

    if discount.starts_at and current < discount.starts_at:
        raise ValidationError("زمان استفاده از این کد تخفیف هنوز شروع نشده است.")
    if discount.expires_at and current >= discount.expires_at:
        raise ValidationError("مهلت استفاده از این کد تخفیف به پایان رسیده است.")

    if (
        (discount.category_id and discount.category_id != category_id)
        or (discount.product_id and discount.product_id != product_id)
        or (discount.plan_id and discount.plan_id != plan_id)
    ):
        raise ValidationError("این کد تخفیف شامل این محصول یا پلن نمی‌شود.")

    if currency_unit == USD_CENTS_UNIT:
        min_required = _toman_to_usd_cents(discount.min_order_amount, fx_base_rate_toman)
        if min_required > 0 and base_price < min_required:
            raise ValidationError(
                f"این کد تخفیف فقط برای سفارش‌های حداقل {format_usd_cents(min_required)} فعال است."
            )
    elif base_price < discount.min_order_amount:
        minimum = _format_toman(discount.min_order_amount)
        raise ValidationError(f"این کد تخفیف فقط برای پلن‌های حداقل {minimum} {TOMAN_UNIT} فعال است.")

    if discount.allowed_customer_id is not None:
        if customer is None or customer.pk != discount.allowed_customer_id:
            raise ValidationError("این کد تخفیف برای حساب کاربری شما صادر نشده است.")

    active_orders = active_discount_orders_q(current)
    if discount.first_purchase_only:
        if customer is None:
            raise ValidationError("برای استفاده از کد خرید اول، ابتدا در گفت‌وگوی خصوصی وارد حساب خود شوید.")
        if Order.objects.filter(customer=customer).filter(active_orders).exists():
            raise ValidationError("این کد تخفیف مخصوص اولین خرید است.")

    code_uses = Order.objects.filter(discount_code=discount).filter(active_orders)
    if discount.max_total_uses is not None and code_uses.count() >= discount.max_total_uses:
        raise ValidationError("ظرفیت استفاده از این کد تخفیف تکمیل شده است.")
    if discount.max_uses_per_customer is not None and customer is not None:
        if code_uses.filter(customer=customer).count() >= discount.max_uses_per_customer:
            raise ValidationError("شما قبلاً به سقف مجاز از این کد تخفیف استفاده کرده‌اید.")

    discount_amount = compute_discount_amount(
        discount,
        price_after_vip,
        currency_unit=currency_unit,
        fx_base_rate_toman=fx_base_rate_toman,
    )
    if discount_amount <= 0:
        raise ValidationError("مقدار تخفیف روی این پلن صفر است.")

    return DiscountQuote(
        discount=discount,
        code=discount.code,
        base_price=base_price,
        discount_amount=discount_amount,
        final_price=price_after_vip - discount_amount,
    )


def preview_discount_for_plan(
    *,
    raw_code: str,
    customer: Customer | None,
    plan_id: int,
    quantity: int = 1,
    currency_unit: str = TOMAN_UNIT,
) -> DiscountQuote:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValidationError("تعداد انتخابی معتبر نیست.")
    plan = (
        ProductPlan.objects.sellable()
        .select_related("product")
        .only("id", "price", "usd_price", "product_id", "product__category_id")
        .filter(pk=plan_id)
        .first()
    )
    if plan is None:
        raise ValidationError("این پلن در حال حاضر قابل فروش نیست.")
    if currency_unit == USD_CENTS_UNIT and plan.usd_price is not None:
        unit_price = Decimal(int((Decimal(plan.usd_price).quantize(Decimal("0.01")) * Decimal(100)).to_integral_value()))
    else:
        unit_price = resolve_plan_toman_price(plan)
        currency_unit = TOMAN_UNIT
    return evaluate_discount_code(
        raw_code=raw_code,
        customer=customer,
        plan_id=plan.pk,
        product_id=plan.product_id,
        category_id=plan.product.category_id,
        base_price=unit_price * quantity,
        currency_unit=currency_unit,
        lock=False,
    )
