"""Transactional checkout. Lock the order before touching its inventory unit."""

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.utils import timezone

from catalog.models import (
    DEFAULT_CUSTOMER_INPUT_PROMPT,
    MAX_BULK_ORDER_LIMIT,
    ProductPlan,
    StockUnit,
    SupplierProvider,
    TOMAN_UNIT,
    USD_CENTS_UNIT,
)
from catalog.selectors import StorefrontConfig, get_storefront_config
from config.operations import observe
from .discounts import evaluate_discount_code, lock_discount_by_raw_code
from .exchange_rates import compute_toman_price_from_usd, get_usd_exchange_rate_snapshot
from .models import Customer, Order
from .security_guards import assert_customer_within_reservation_cap, assert_new_sales_allowed
from .selectors import due_reservations
from .vip import assert_customer_not_banned, evaluate_automatic_vip_discount


class ReservationBusy(ValidationError):
    def __init__(self):
        super().__init__("در حال پردازش، دوباره تلاش کن")


class OutOfStock(ValidationError):
    def __init__(self, *, requested: int = 1, available: int = 0):
        self.requested = requested
        self.available = available
        if requested > 1:
            super().__init__(
                f"موجودی کافی برای تعداد انتخابی وجود ندارد (درخواستی: {requested} عدد · موجودی آزاد فعلی: {available} عدد)."
            )
        else:
            super().__init__("واحد آزاد برای این پلن موجود نیست.")


def clean_order_quantity(
    quantity: int = 1,
    *,
    enforce_storefront_limit: bool = True,
    storefront_cfg: StorefrontConfig | None = None,
) -> int:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValidationError("تعداد سفارش باید عدد صحیح مثبت (حداقل ۱) باشد.")
    if quantity > MAX_BULK_ORDER_LIMIT:
        raise ValidationError(f"حداکثر تعداد مجاز در هر سفارش {MAX_BULK_ORDER_LIMIT} عدد است.")
    if quantity > 1 and enforce_storefront_limit:
        cfg = get_storefront_config() if storefront_cfg is None else storefront_cfg
        if not cfg.bulk_purchase_enabled:
            raise ValidationError("خرید تعدادی در حال حاضر غیرفعال است.")
        if quantity > cfg.bulk_max_quantity:
            raise ValidationError(f"حداکثر تعداد مجاز در یک سفارش واحد {cfg.bulk_max_quantity} عدد است.")
    return quantity


def _plan_snapshot_full(plan):
    # FOR SHARE allows other buyers to read the same plan but keeps an admin
    # price change/archive from racing the purchase across any of the rows.
    snapshot = ProductPlan.objects.sellable().filter(pk=plan.pk).order_by().values_list(
        "product__name",
        "name",
        "duration_days",
        "price",
        "product_id",
        "product__category_id",
        "manual_fulfillment",
        "requires_customer_input",
        "customer_input_prompt",
        "supplier_provider_id",
        "supplier_service_id",
        "supplier_cost_price",
        "product__require_terms_acceptance",
        "product__account_terms_text",
        "usd_price",
    )
    sql, params = snapshot.query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(sql + " FOR SHARE NOWAIT", params)
        row = cursor.fetchone()
    if row is None:
        raise ValidationError("این پلن قابل فروش نیست.")
    (
        product_name,
        plan_name,
        days,
        price,
        product_id,
        category_id,
        is_manual,
        requires_input,
        input_prompt,
        supplier_provider_id,
        supplier_service_id,
        supplier_cost_price,
        require_terms,
        account_terms_text,
        usd_price,
    ) = row
    supplier_provider_name = ""
    if supplier_provider_id is not None:
        sup_q = SupplierProvider.objects.filter(pk=supplier_provider_id, is_active=True).order_by().values_list("name")
        sup_sql, sup_params = sup_q.query.sql_with_params()
        with connection.cursor() as cursor:
            cursor.execute(sup_sql + " FOR SHARE NOWAIT", sup_params)
            sup_row = cursor.fetchone()
        if sup_row is None:
            raise ValidationError("این پلن قابل فروش نیست.")
        supplier_provider_name = sup_row[0]
    return (
        product_name,
        plan_name,
        days,
        price,
        product_id,
        category_id,
        is_manual,
        requires_input,
        input_prompt,
        supplier_provider_id,
        supplier_provider_name,
        supplier_service_id,
        supplier_cost_price,
        bool(require_terms),
        account_terms_text or "",
        usd_price,
    )


def _plan_snapshot_with_hierarchy(plan):
    return _plan_snapshot_full(plan)[:6]


def _plan_snapshot(plan):
    return _plan_snapshot_full(plan)[:4]


def clean_customer_account_input(raw_input: str | None, *, required: bool) -> str:
    cleaned = (raw_input or "").strip()
    if required and not cleaned:
        raise ValidationError("پیش از پرداخت این پلن، وارد کردن مشخصات اکانت الزامی است.")
    if len(cleaned) > 1500:
        raise ValidationError("طول مشخصات واردشده بیش از حد مجاز (۱٬۵۰۰ نویسه) است.")
    return cleaned


def validate_pre_purchase_terms_acceptance(
    *,
    required: bool,
    terms_text: str | None,
    terms_accepted: bool,
    now=None,
) -> tuple:
    """Enforce optional per-product pre-purchase terms checkbox and return immutable snapshot values."""
    cleaned_terms = (terms_text or "").strip()
    if not (required and cleaned_terms):
        return None, ""
    if not terms_accepted:
        raise ValidationError(
            "پیش از خرید این محصول، مطالعه و تأیید «قوانین مهم استفاده از اکانت» الزامی است."
        )
    return (timezone.now() if now is None else now), cleaned_terms[:1200]


@contextmanager
def _short_transaction():
    # Bound waits for an existing order/customer too. Respect a tighter site
    # timeout and restore the caller's setting when using a nested savepoint.
    nested = connection.in_atomic_block
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'lock_timeout'")
            previous_ms = cursor.fetchone()[0]
            limit_wait = previous_ms == 0 or previous_ms > 2000
            if limit_wait:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
            yield
            if nested and limit_wait:
                cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{previous_ms}ms"])
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) in {"55P03", "40P01"}:
            raise ReservationBusy() from exc
        raise


@observe("checkout.reserve", expected=(ValidationError,))
@_short_transaction()
def start_purchase(
    *,
    customer,
    plan,
    attempt_key,
    quantity: int = 1,
    discount_code: str | None = None,
    customer_input: str = "",
    terms_accepted: bool = False,
    currency_unit: str = TOMAN_UNIT,
):
    if not isinstance(attempt_key, str) or not attempt_key.strip() or len(attempt_key) > 128:
        raise ValidationError("کلید تلاش خرید نامعتبر است.")
    if currency_unit not in (TOMAN_UNIT, USD_CENTS_UNIT):
        raise ValidationError("واحد ارزی سفارش معتبر نیست.")
    qty = clean_order_quantity(quantity)
    # Serialize first insertion of an attempt, including before an order row exists.
    locked_customer = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
    order = Order.objects.select_for_update().filter(customer=locked_customer, attempt_key=attempt_key).first()
    if order is not None:
        if order.plan_id != plan.pk:
            raise ValidationError("این تلاش خرید برای پلن دیگری ثبت شده است.")
        return _release(order, "expire")
    assert_customer_not_banned(locked_customer)
    storefront_cfg = get_storefront_config()
    assert_new_sales_allowed(storefront_cfg=storefront_cfg)
    assert_customer_within_reservation_cap(locked_customer, storefront_cfg=storefront_cfg)
    locked_discount = lock_discount_by_raw_code(discount_code) if discount_code else None
    (
        product_name,
        plan_name,
        days,
        price,
        product_id,
        category_id,
        is_manual,
        requires_input,
        input_prompt,
        supplier_provider_id,
        supplier_provider_name,
        supplier_service_id,
        supplier_cost_price,
        require_terms,
        account_terms_text,
        usd_price,
    ) = _plan_snapshot_full(plan)
    is_supplier = supplier_provider_id is not None
    if is_supplier:
        is_manual = False
    cleaned_input = clean_customer_account_input(customer_input, required=bool(requires_input))
    prompt_snap = ((input_prompt or "").strip() or DEFAULT_CUSTOMER_INPUT_PROMPT) if requires_input else ""
    now_ts = timezone.now()
    terms_ts, terms_snap = validate_pre_purchase_terms_acceptance(
        required=bool(require_terms),
        terms_text=account_terms_text,
        terms_accepted=bool(terms_accepted),
        now=now_ts,
    )

    fx_rate_snapshot = None
    if currency_unit == USD_CENTS_UNIT:
        if usd_price is None:
            raise ValidationError("برای این پلن قیمت دلاری تعریف نشده است.")
        fx_snap = get_usd_exchange_rate_snapshot(allow_network=False)
        fx_rate_snapshot = fx_snap.base_rate_toman
        effective_unit_price = Decimal(
            int((Decimal(usd_price).quantize(Decimal("0.01")) * Decimal(100)).to_integral_value())
        )
    elif usd_price is not None:
        fx_snap = get_usd_exchange_rate_snapshot(allow_network=False)
        fx_rate_snapshot = fx_snap.base_rate_toman
        effective_unit_price = compute_toman_price_from_usd(usd_price, snapshot=fx_snap)
    else:
        effective_unit_price = price

    gross_price = effective_unit_price * qty
    vip_quote = evaluate_automatic_vip_discount(customer=locked_customer, base_price=gross_price)
    final_amount = vip_quote.price_after_vip
    coupon_discount_amount = 0
    applied_discount = None
    applied_code_text = ""
    if discount_code:
        quote = evaluate_discount_code(
            raw_code=discount_code,
            customer=locked_customer,
            plan_id=plan.pk,
            product_id=product_id,
            category_id=category_id,
            base_price=gross_price,
            locked_discount=locked_discount,
            vip_quote=vip_quote,
            currency_unit=currency_unit,
            fx_base_rate_toman=fx_rate_snapshot,
        )
        final_amount = quote.final_price
        coupon_discount_amount = quote.discount_amount
        applied_discount = quote.discount
        applied_code_text = quote.code
    discount_amount = vip_quote.discount_amount + coupon_discount_amount
    total_supplier_cost = (supplier_cost_price * qty) if (is_supplier and supplier_cost_price is not None) else None
    order = Order.objects.create(
        customer=locked_customer, plan=plan, attempt_key=attempt_key, number=uuid4().hex,
        product_name=product_name, plan_name=plan_name, duration_days=days,
        quantity=qty, unit_price_snapshot=effective_unit_price,
        exchange_rate_toman_snapshot=fx_rate_snapshot,
        amount=final_amount, discount_amount=discount_amount,
        discount_code=applied_discount, discount_code_text=applied_code_text,
        vip_tier_snapshot=vip_quote.source_key,
        vip_discount_percent_snapshot=vip_quote.percent,
        vip_discount_amount=vip_quote.discount_amount,
        is_manual_fulfillment=bool(is_manual),
        is_supplier_fulfillment=bool(is_supplier),
        supplier_provider_id=supplier_provider_id,
        supplier_provider_name_snapshot=(supplier_provider_name or "") if is_supplier else "",
        supplier_service_id_snapshot=(supplier_service_id or "") if is_supplier else "",
        supplier_cost_amount_snapshot=total_supplier_cost,
        customer_input=cleaned_input,
        customer_input_prompt_snapshot=prompt_snap,
        terms_accepted_at=terms_ts,
        accepted_terms_snapshot=terms_snap,
        unit=currency_unit,
        reserved_until=now_ts + timedelta(minutes=settings.RESERVATION_TTL_MINUTES),
    )
    if not is_manual and not is_supplier:
        free = StockUnit.objects.filter(plan=plan, status=StockUnit.Status.AVAILABLE)
        units = list(free.select_for_update(skip_locked=True).only("pk").order_by("pk")[:qty])
        if len(units) < qty:
            if free.count() >= qty:  # visible under MVCC but locked by another transaction
                raise ReservationBusy()
            raise OutOfStock(requested=qty, available=len(units))
        StockUnit.objects.filter(pk__in=[u.pk for u in units]).update(
            order=order,
            status=StockUnit.Status.RESERVED,
        )
    return order


def _release(order, action):
    if not order.attempt_key or order.status != Order.Status.PENDING:
        return order
    if action == "unpaid":
        if not order.payment_unknown:
            return order
        if order.payment_receipts.exists():
            raise ValidationError("برای این سفارش رسید مالی ثبت شده است؛ بررسی مالی لازم است.")
    elif order.payment_unknown:
        if action == "cancel":
            raise ValidationError("وضعیت پرداخت نیازمند استعلام است.")
        return order
    if action == "expire" and order.reserved_until > timezone.now():
        return order
    unit_ids = list(
        StockUnit.objects.select_for_update()
        .filter(order=order, status=StockUnit.Status.RESERVED)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if unit_ids:
        StockUnit.objects.filter(pk__in=unit_ids).update(
            order=None,
            status=StockUnit.Status.AVAILABLE,
        )
    order.status = Order.Status.EXPIRED if order.reserved_until <= timezone.now() else Order.Status.CANCELLED
    order.payment_unknown = False
    order.save(update_fields=["status", "payment_unknown"])
    return order


@_short_transaction()
def expire_purchase(order_id):
    return _release(Order.objects.select_for_update().get(pk=order_id), "expire")


def expire_due_reservations(limit=200):
    due = due_reservations().order_by("reserved_until", "pk")
    ids = list(due.values_list("pk", flat=True)[:limit])
    busy = 0
    for order_id in ids:
        try:
            expire_purchase(order_id)
        except ReservationBusy:
            busy += 1
    return len(ids) - busy, busy


@_short_transaction()
def cancel_purchase(*, customer, order_id):
    return _release(Order.objects.select_for_update().get(pk=order_id, customer=customer), "cancel")


@transaction.atomic
def mark_payment_unknown(*, order_id):
    order = Order.objects.select_for_update().get(pk=order_id)
    if (order.status != Order.Status.PENDING or not order.reserved_until
            or order.reserved_until <= timezone.now()):
        raise ValidationError("رزرو فعالی برای شروع پرداخت وجود ندارد.")
    if not order.payment_unknown:
        order.payment_unknown = True
        order.save(update_fields=["payment_unknown"])
    return order


@transaction.atomic
def resolve_unpaid(*, order_id):
    """Only a definitive negative server-side inquiry permits release."""
    order = Order.objects.select_for_update().get(pk=order_id)
    if order.payment_attempts.exclude(status="failed").exists():
        raise ValidationError("تلاش پرداخت باید از طریق استعلام همان ارائه‌دهنده تعیین تکلیف شود.")
    return _release(order, "unpaid")
