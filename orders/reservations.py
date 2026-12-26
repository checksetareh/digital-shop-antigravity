"""Transactional checkout. Lock the order before touching its inventory unit."""

from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.utils import timezone

from catalog.models import DEFAULT_CUSTOMER_INPUT_PROMPT, ProductPlan, StockUnit, SupplierProvider
from config.operations import observe
from .discounts import evaluate_discount_code, lock_discount_by_raw_code
from .models import Customer, Order
from .selectors import due_reservations
from .vip import assert_customer_not_banned, evaluate_automatic_vip_discount


class ReservationBusy(ValidationError):
    def __init__(self):
        super().__init__("در حال پردازش، دوباره تلاش کن")


class OutOfStock(ValidationError):
    def __init__(self):
        super().__init__("واحد آزاد برای این پلن موجود نیست.")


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
    discount_code: str | None = None,
    customer_input: str = "",
):
    if not isinstance(attempt_key, str) or not attempt_key.strip() or len(attempt_key) > 128:
        raise ValidationError("کلید تلاش خرید نامعتبر است.")
    # Serialize first insertion of an attempt, including before an order row exists.
    locked_customer = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
    order = Order.objects.select_for_update().filter(customer=locked_customer, attempt_key=attempt_key).first()
    if order is not None:
        if order.plan_id != plan.pk:
            raise ValidationError("این تلاش خرید برای پلن دیگری ثبت شده است.")
        return _release(order, "expire")
    assert_customer_not_banned(locked_customer)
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
    ) = _plan_snapshot_full(plan)
    is_supplier = supplier_provider_id is not None
    if is_supplier:
        is_manual = False
    cleaned_input = clean_customer_account_input(customer_input, required=bool(requires_input))
    prompt_snap = ((input_prompt or "").strip() or DEFAULT_CUSTOMER_INPUT_PROMPT) if requires_input else ""
    vip_quote = evaluate_automatic_vip_discount(customer=locked_customer, base_price=price)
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
            base_price=price,
            locked_discount=locked_discount,
            vip_quote=vip_quote,
        )
        final_amount = quote.final_price
        coupon_discount_amount = quote.discount_amount
        applied_discount = quote.discount
        applied_code_text = quote.code
    discount_amount = vip_quote.discount_amount + coupon_discount_amount
    order = Order.objects.create(
        customer=locked_customer, plan=plan, attempt_key=attempt_key, number=uuid4().hex,
        product_name=product_name, plan_name=plan_name, duration_days=days,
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
        supplier_cost_amount_snapshot=supplier_cost_price if is_supplier else None,
        customer_input=cleaned_input,
        customer_input_prompt_snapshot=prompt_snap,
        unit=ProductPlan.PRICE_UNIT,
        reserved_until=timezone.now() + timedelta(minutes=settings.RESERVATION_TTL_MINUTES),
    )
    if not is_manual and not is_supplier:
        free = StockUnit.objects.filter(plan=plan, status=StockUnit.Status.AVAILABLE)
        unit = free.select_for_update(skip_locked=True).only("pk").order_by("pk").first()
        if unit is None:
            if free.exists():  # visible under MVCC but locked by another transaction
                raise ReservationBusy()
            raise OutOfStock()
        unit.order = order
        unit.status = StockUnit.Status.RESERVED
        unit.save(update_fields=["order", "status"])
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
    unit = StockUnit.objects.select_for_update().only("pk").filter(
        order=order, status=StockUnit.Status.RESERVED,
    ).first()
    if unit is not None:
        unit.order = None
        unit.status = StockUnit.Status.AVAILABLE
        unit.save(update_fields=["order", "status"])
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
