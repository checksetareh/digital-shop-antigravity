"""Read confirmed history for the authenticated customer."""

from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone

from catalog.models import TOMAN_UNIT
from .models import Customer, Order, OrderSettlement, PaymentAttempt, PaymentReceipt


def due_reservations():
    return Order.objects.filter(
        status=Order.Status.PENDING, reserved_until__lte=timezone.now(), payment_unknown=False,
    )


def financial_review_order_ids():
    unknown = Order.objects.filter(payment_unknown=True).values_list("pk", flat=True)
    flagged = PaymentReceipt.objects.filter(outcome=PaymentReceipt.Outcome.REVIEW).values_list("order_id", flat=True)
    attempts = PaymentAttempt.objects.filter(
        status__in=[PaymentAttempt.Status.REVIEW, PaymentAttempt.Status.CONFIRMED],
    ).exclude(reason="").values_list("order_id", flat=True)
    return unknown.union(flagged, attempts)


def with_payment_state(orders):
    review_receipts = PaymentReceipt.objects.filter(order_id=OuterRef("pk"), outcome=PaymentReceipt.Outcome.REVIEW)
    return (
        orders.select_related("settlement", "delivery_job")
        .annotate(has_review_receipt=Exists(review_receipts))
    )


def confirmed_purchases(customer: Customer):
    orders = Order.objects.filter(customer=customer, status=Order.Status.CONFIRMED)
    return with_payment_state(orders).order_by("-placed_at", "-pk")


def order_financial_summary(orders):
    # Each ledger is summed independently. An extra receipt on an order must
    # never multiply the order value, its settlement, or a cumulative refund.
    order_ids = orders.order_by().values("pk")
    values = orders.filter(unit=TOMAN_UNIT).values("status").annotate(total=Sum("amount")).order_by("status")
    settlements = OrderSettlement.objects.filter(order_id__in=order_ids).values("order__status", "order__unit").annotate(
        paid=Sum("amount"), refunded=Sum("refunded_amount"),
    ).order_by("order__status", "order__unit")
    receipts = PaymentReceipt.objects.filter(order_id__in=order_ids).values("outcome", "settled_unit").annotate(
        total=Sum("settled_amount"),
    ).order_by("outcome", "settled_unit")
    return {"values": values, "settlements": settlements, "receipts": receipts}
