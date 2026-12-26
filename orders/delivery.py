"""Leased delivery jobs. Network calls belong to the worker, outside these transactions."""

from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Now
from django.views.decorators.debug import sensitive_variables

from catalog.models import StockUnit
from catalog.stock_crypto import open_payload, open_supplier_secret
from .models import DeliveryJob, Order, PaymentReceipt


LEASE_SECONDS = 120
DELAY_AFTER = timedelta(minutes=5)


def delayed_deliveries(queryset=None):
    if queryset is None:
        queryset = DeliveryJob.objects.all()
    return queryset.filter(
        Q(status=DeliveryJob.Status.FAILED)
        | Q(status=DeliveryJob.Status.PROCESSING, lease_until__lte=Now())
        | Q(status=DeliveryJob.Status.PENDING, available_at__lte=Now() - DELAY_AFTER)
    )


@dataclass(frozen=True, slots=True)
class DeliveryLease:
    order_id: int
    token: UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class DeliveryData:
    chat_id: int
    number: str
    payload: str = field(repr=False)
    guide: str = field(repr=False)


class InvalidDelivery(Exception):
    """The stored sale or the delivery material cannot be used safely."""


@transaction.atomic
def claim_delivery() -> DeliveryLease | None:
    ready = Q(status=DeliveryJob.Status.PENDING, available_at__lte=Now())
    expired = Q(status=DeliveryJob.Status.PROCESSING, lease_until__lte=Now())
    job = (
        DeliveryJob.objects.select_for_update(skip_locked=True)
        .filter(ready | expired).order_by("available_at", "order_id").first()
    )
    if job is None:
        return None
    if job.status == DeliveryJob.Status.PROCESSING:
        job.automatic_retries += 1
    job.status = DeliveryJob.Status.PROCESSING
    job.attempts += 1
    job.lease_token = uuid4()
    job.lease_until = Now() + timedelta(seconds=LEASE_SECONDS)
    job.save(update_fields=["status", "attempts", "lease_token", "lease_until", "automatic_retries"])
    return DeliveryLease(job.order_id, job.lease_token, job.attempts)


def _current_attempt(lease):
    return DeliveryJob.objects.filter(
        order_id=lease.order_id, status=DeliveryJob.Status.PROCESSING,
        lease_token=lease.token, lease_until__gt=Now(),
    )


def _verified_sales(jobs):
    # Read the owner recorded by the successful payment as well as the current
    # order owner. Only a Telegram user ID can be a private destination.
    auto_stock_q = Q(
        order__is_manual_fulfillment=False,
        order__is_supplier_fulfillment=False,
        order__stock_unit__status=StockUnit.Status.SOLD,
        order__stock_unit__plan_id=F("order__plan_id"),
    )
    supplier_ready_q = Q(
        order__is_supplier_fulfillment=True,
        order__supplier_fulfillment_status=Order.SupplierFulfillmentStatus.DELIVERED,
    ) & ~Q(order__supplier_delivery_ciphertext="")
    manual_ready_q = Q(
        order__is_manual_fulfillment=True,
        order__manual_fulfillment_status=Order.ManualFulfillmentStatus.DELIVERED,
    ) & ~Q(order__manual_delivery_note="")
    has_applied_receipt = Exists(
        PaymentReceipt.objects.filter(
            order_id=OuterRef("order_id"),
            outcome=PaymentReceipt.Outcome.APPLIED,
            reported_customer_id=OuterRef("order__customer_id"),
        )
    )
    return jobs.filter(
        auto_stock_q | supplier_ready_q | manual_ready_q,
        has_applied_receipt,
        order__status=Order.Status.CONFIRMED,
        order__customer__telegram_id__gt=0,
    )


@sensitive_variables()
def load_delivery(lease: DeliveryLease) -> DeliveryData | None:
    current = _current_attempt(lease)
    row = _verified_sales(current).values_list(
        "order__customer__telegram_id",
        "order__number",
        "order__is_manual_fulfillment",
        "order__manual_fulfillment_status",
        "order__manual_delivery_note",
        "order__is_supplier_fulfillment",
        "order__supplier_fulfillment_status",
        "order__supplier_delivery_ciphertext",
        "order__plan__activation_guide",
        "order__stock_unit__ciphertext",
        "order__stock_unit__plan__activation_guide",
    ).first()
    if row is None:
        if current.exists():
            raise InvalidDelivery()
        return None
    (
        chat_id,
        number,
        is_manual,
        manual_status,
        manual_note,
        is_supplier,
        supplier_status,
        supplier_ciphertext,
        order_plan_guide,
        ciphertext,
        stock_plan_guide,
    ) = row
    if is_supplier and supplier_status == Order.SupplierFulfillmentStatus.DELIVERED and supplier_ciphertext:
        try:
            payload = open_supplier_secret(supplier_ciphertext).strip()
        except ValidationError:
            raise InvalidDelivery() from None
        if not payload:
            raise InvalidDelivery()
        return DeliveryData(chat_id, number, payload, order_plan_guide or "")
    if is_manual and manual_status == Order.ManualFulfillmentStatus.DELIVERED:
        payload = (manual_note or "").strip()
        if not payload:
            raise InvalidDelivery()
        return DeliveryData(chat_id, number, payload, order_plan_guide or "")
    if not ciphertext:
        raise InvalidDelivery()
    try:
        payload = open_payload(ciphertext)
    except ValidationError:
        raise InvalidDelivery() from None
    return DeliveryData(chat_id, number, payload, stock_plan_guide or "")


def finish_delivery(lease: DeliveryLease, message_id: int) -> bool:
    if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
        raise ValueError("Invalid Telegram message ID.")
    return bool(_current_attempt(lease).update(
        status=DeliveryJob.Status.DELIVERED, delivered_at=Now(), telegram_message_id=message_id,
        lease_token=None, lease_until=None, last_error="", last_error_at=None,
    ))


def fail_delivery(lease: DeliveryLease, reason: str, *, retry_after: int | None = None) -> bool:
    error = reason if reason in DeliveryJob.Error.values else DeliveryJob.Error.INVALID_RESPONSE
    changes = {"last_error": error, "last_error_at": Now(), "lease_token": None, "lease_until": None}
    if retry_after is None:
        changes["status"] = DeliveryJob.Status.FAILED
    else:
        changes["status"] = DeliveryJob.Status.PENDING
        changes["available_at"] = Now() + timedelta(seconds=max(1, retry_after))
        changes["automatic_retries"] = F("automatic_retries") + 1
    return bool(_current_attempt(lease).update(**changes))


@transaction.atomic
def request_redelivery(*, customer, order_id: int, expected_attempts: int, failed_only=False) -> bool:
    # Lock only the small outbox row. A second click on the same completed
    # attempt cannot reopen the job, even after a newer attempt finishes.
    statuses = [DeliveryJob.Status.FAILED]
    if not failed_only:
        statuses.append(DeliveryJob.Status.DELIVERED)
    terminal = DeliveryJob.objects.select_for_update(of=("self",)).filter(
        order_id=order_id, order__customer=customer, attempts=expected_attempts,
        status__in=statuses,
    )
    job = _verified_sales(terminal).first()
    if job is None:
        return False
    job.status = DeliveryJob.Status.PENDING
    job.available_at = Now()
    job.queued_at = Now()
    job.save(update_fields=["status", "available_at", "queued_at"])
    return True
