"""Consume a successful payment verified by a trusted server-side gateway adapter."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import StockUnit, TOMAN_UNIT, USD_CENTS_UNIT
from config.operations import observe
from .alerts import enqueue_purchase_and_stock_alerts
from .loyalty import apply_order_loyalty_rewards
from .manual_fulfillment import enqueue_manual_order_operator_notifications
from .models import DeliveryJob, Order, OrderSettlement, PaymentReceipt, SupplierFulfillmentJob
from .payment_adapters import quote_amount
from .vip import notify_customer_if_vip_tier_upgraded


@dataclass(frozen=True)
class VerifiedPayment:
    order_id: int
    customer_id: int
    reference: str
    amount: Decimal
    unit: str
    settled_amount: Decimal
    settled_unit: str
    settled_at: datetime


class ReceiptConflict(ValidationError):
    pass


def _review_reason(order, stocks, event):
    if event["reported_customer_id"] != order.customer_id:
        return "customer_mismatch"
    if order.unit not in (TOMAN_UNIT, USD_CENTS_UNIT) or event["unit"] != order.unit or event["amount"] != order.amount:
        return "order_amount_mismatch"
    if order.status == Order.Status.CONFIRMED:
        return "already_confirmed"
    if not order.reserved_until or order.status != Order.Status.PENDING:
        return "no_active_reservation"
    if order.reserved_until <= timezone.now():
        return "reservation_expired"
    if order.is_manual_fulfillment or order.is_supplier_fulfillment:
        if stocks:
            return "reservation_mismatch"
    elif (
        len(stocks) != order.quantity
        or any(s.status != StockUnit.Status.RESERVED or s.plan_id != order.plan_id for s in stocks)
    ):
        return "reservation_mismatch"
    return ""


@observe("checkout.confirm", expected=(ValidationError,))
@transaction.atomic
def finalize_payment(payment: VerifiedPayment) -> PaymentReceipt:
    """Compatibility boundary for historical server-side toman/rial callers."""
    if not isinstance(payment, VerifiedPayment):
        raise ValidationError("ورودی باید تأیید پرداخت سمت سرور باشد.")
    order = Order.objects.select_for_update().get(pk=payment.order_id)
    if order.payment_attempts.exists():
        raise ValidationError("تأیید این سفارش باید از استعلام همان تلاش پرداخت انجام شود.")
    reason = ""
    try:
        quoted = quote_amount(order.amount, order.unit, payment.settled_unit)
    except ValidationError:
        reason = "settlement_amount_mismatch"
    else:
        if payment.settled_amount != quoted:
            reason = "settlement_amount_mismatch"
    return _record_verified(order, payment, review_reason=reason)


def _record_verified(order, payment, *, review_reason="", attempt=None, transaction_reference=None, bank_reference=""):
    """Caller holds the order lock and transaction; the outbox commits with the sale."""
    if not isinstance(payment.settled_at, datetime) or timezone.is_naive(payment.settled_at):
        raise ValidationError("زمان تسویه باید منطقهٔ زمانی داشته باشد.")
    fields = PaymentReceipt._meta
    reference = fields.get_field("reference").clean(payment.reference, None)
    if not reference.strip() or reference != reference.strip():
        raise ValidationError("مرجع تراکنش معتبر نیست.")
    event = {
        "order_id": payment.order_id,
        "reported_customer_id": payment.customer_id,
        "settled_at": payment.settled_at,
    }
    for name in ("amount", "unit", "settled_amount", "settled_unit"):
        event[name] = fields.get_field(name).clean(getattr(payment, name), None)
    if event["amount"] < 0 or event["settled_amount"] < 0:
        raise ValidationError("مبلغ پرداخت نامعتبر است.")

    if attempt is not None:
        event.update(attempt_id=attempt.pk, provider=attempt.provider, environment=attempt.environment,
                     merchant_account=attempt.merchant_account, transaction_reference=transaction_reference,
                     bank_reference=bank_reference)
    stocks = list(
        StockUnit.objects.select_for_update()
        .only("pk", "status", "plan_id")
        .filter(order=order)
        .order_by("pk")
    )
    receipt, created = PaymentReceipt.objects.get_or_create(
        reference=reference, defaults={**event, "outcome": PaymentReceipt.Outcome.REVIEW},
    )
    if not created:
        if any(getattr(receipt, name) != value for name, value in event.items()):
            raise ReceiptConflict("مرجع تراکنش قبلاً با مشخصات دیگری ثبت شده است.")
        return receipt

    reason = review_reason or _review_reason(order, stocks, event)
    if not reason:
        if OrderSettlement.objects.filter(order=order).exists():
            reason = "existing_settlement"
        else:
            _, new_settlement = OrderSettlement.objects.get_or_create(
                reference=reference,
                defaults={"order": order, "amount": order.amount, "settled_at": payment.settled_at},
            )
            if not new_settlement:
                reason = "existing_settlement_reference"
    if reason:
        receipt.reason = reason
        receipt.save(update_fields=["reason"])
        return receipt

    if order.is_supplier_fulfillment:
        order.status = Order.Status.CONFIRMED
        order.payment_unknown = False
        order.supplier_fulfillment_status = Order.SupplierFulfillmentStatus.QUEUED
        order.save(update_fields=["status", "payment_unknown", "supplier_fulfillment_status"])
        receipt.outcome = PaymentReceipt.Outcome.APPLIED
        receipt.save(update_fields=["outcome"])
        SupplierFulfillmentJob.objects.get_or_create(
            order=order,
            defaults={
                "idempotency_key": f"sup-ord-{order.number}",
                "status": SupplierFulfillmentJob.Status.PENDING,
            },
        )
    elif order.is_manual_fulfillment:
        order.status = Order.Status.CONFIRMED
        order.payment_unknown = False
        order.manual_fulfillment_status = Order.ManualFulfillmentStatus.WAITING_OPERATOR
        order.save(update_fields=["status", "payment_unknown", "manual_fulfillment_status"])
        receipt.outcome = PaymentReceipt.Outcome.APPLIED
        receipt.save(update_fields=["outcome"])
        enqueue_manual_order_operator_notifications(order=order)
    else:
        StockUnit.objects.filter(pk__in=[s.pk for s in stocks]).update(status=StockUnit.Status.SOLD)
        order.status = Order.Status.CONFIRMED
        order.payment_unknown = False
        order.save(update_fields=["status", "payment_unknown"])
        receipt.outcome = PaymentReceipt.Outcome.APPLIED
        receipt.save(update_fields=["outcome"])
        DeliveryJob.objects.create(order=order)
    apply_order_loyalty_rewards(order=order)
    notify_customer_if_vip_tier_upgraded(order=order)
    enqueue_purchase_and_stock_alerts(order=order, receipt=receipt)
    return receipt
