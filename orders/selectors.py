"""Read confirmed history for the authenticated customer."""

from decimal import Decimal

from django.db.models import Count, Exists, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from .models import CardToCardSubmission, CreditEntry, Customer, Order, OrderSettlement, PaymentAttempt, PaymentReceipt
from .vip import customer_net_confirmed_spend_subquery


def due_reservations():
    return Order.objects.filter(
        status=Order.Status.PENDING, reserved_until__lte=timezone.now(), payment_unknown=False,
    )


def financial_review_order_ids():
    unknown = (
        Order.objects.filter(payment_unknown=True)
        .exclude(c2c_submissions__status=CardToCardSubmission.Status.PENDING_REVIEW)
        .values_list("pk", flat=True)
    )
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


def customers_with_wallet_summary(customers=None):
    """Annotate confirmed Toman & USD balances and confirmed order count without Cartesian joins."""
    if customers is None:
        customers = Customer.objects.all()
    balance_sq = (
        CreditEntry.objects.filter(customer_id=OuterRef("pk"), confirmed=True, unit=TOMAN_UNIT)
        .order_by()
        .values("customer_id")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    usd_balance_sq = (
        CreditEntry.objects.filter(customer_id=OuterRef("pk"), confirmed=True, unit=USD_CENTS_UNIT)
        .order_by()
        .values("customer_id")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    orders_sq = (
        Order.objects.filter(customer_id=OuterRef("pk"), status=Order.Status.CONFIRMED)
        .order_by()
        .values("customer_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return customers.annotate(
        confirmed_balance=Coalesce(Subquery(balance_sq), Decimal(0)),
        confirmed_usd_balance=Coalesce(Subquery(usd_balance_sq), Decimal(0)),
        confirmed_orders_total=Coalesce(Subquery(orders_sq), 0),
        net_spent_toman=Coalesce(Subquery(customer_net_confirmed_spend_subquery()), Decimal(0)),
    )
