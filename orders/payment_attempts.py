"""Server-only orchestration. Provider I/O is outside the order/attempt row locks."""

from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from config.operations import observe
from .models import Order, PaymentAttempt, PaymentReceipt
from .payment_adapters import CreationRejected, GatewayResult, PaymentAdapter
from .payments import ReceiptConflict, VerifiedPayment, _record_verified


Status = PaymentAttempt.Status
OPEN = (Status.CREATED, Status.PENDING)


def _scope(adapter):
    return {key: getattr(adapter, key) for key in ("provider", "environment", "merchant_account", "channel")}


def _check_scope(attempt, adapter):
    if any(getattr(attempt, k) != v for k, v in _scope(adapter).items()) or attempt.expected_unit != adapter.unit:
        raise ValidationError("این تلاش به قرارداد یا حساب دیگری تعلق دارد.")


@contextmanager
def _locked(attempt):
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=attempt.order_id)
        current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
        yield order, current


def _state(attempt, status, reason=""):
    if (attempt.status, attempt.reason) != (status, reason):
        attempt.status, attempt.reason = status, reason
        attempt.save(update_fields=["status", "reason", "updated_at"])
    return attempt


def _valid_ref(value):
    return isinstance(value, str) and 0 < len(value) <= 160 and value.strip() == value


def _bind(attempt, reference):
    if not _valid_ref(reference):
        return False
    if attempt.provider_reference:
        return attempt.provider_reference == reference
    try:
        with transaction.atomic():
            attempt.provider_reference = reference
            attempt.save(update_fields=["provider_reference", "updated_at"])
    except IntegrityError as exc:
        if exc.__cause__.diag.constraint_name != "orders_attempt_scoped_authority":
            raise
        attempt.provider_reference = None
        return False
    return True


@observe("payment.start", expected=(ValidationError,))
def start_attempt(*, order_id, attempt_key, adapter: PaymentAdapter):
    if not isinstance(attempt_key, str) or not 0 < len(attempt_key) <= 128 or attempt_key != attempt_key.strip():
        raise ValidationError("کلید تلاش پرداخت معتبر نیست.")
    # An outer transaction would keep locks and an uncommitted attempt across I/O.
    with transaction.atomic(durable=True):
        order = Order.objects.select_for_update().get(pk=order_id)
        attempt = order.payment_attempts.filter(attempt_key=attempt_key).first()
        if attempt:
            _check_scope(attempt, adapter)
            return attempt
        if (order.status != Order.Status.PENDING or not order.reserved_until or order.reserved_until <= timezone.now()
                or order.payment_unknown or order.payment_attempts.exclude(status=Status.FAILED).exists()
                or order.payment_receipts.exists()):
            raise ValidationError("رزرو فعال و تعیین تکلیف تلاش قبلی برای شروع پرداخت لازم است.")
        amount = adapter.quote(order)
        if type(amount) is not int or amount < 0:
            raise ValidationError("مبلغ مورد انتظار درگاه باید عدد صحیح باشد.")
        attempt = PaymentAttempt(order=order, attempt_key=attempt_key, expected_amount=amount,
                                 expected_unit=adapter.unit, **_scope(adapter))
        attempt.full_clean(validate_constraints=False, validate_unique=False)
        attempt.save(force_insert=True)
        order.payment_unknown = True
        order.save(update_fields=["payment_unknown"])
    try:
        reference = adapter.create(attempt)
    except TimeoutError:
        return _pending(attempt, "create_timeout")
    except CreationRejected:
        with _locked(attempt) as (order, current):
            if current.status not in OPEN:
                return current
            if current.provider_reference:
                return _review(current, "conflicting_creation_result")
            return _failed(order, current, "creation_rejected")
    with _locked(attempt) as (_, current):
        if current.status not in OPEN:
            return current
        if not _bind(current, reference):
            return _state(current, Status.REVIEW, "authority_mismatch")
        return _state(current, Status.PENDING)


def _pending(attempt, reason):
    with _locked(attempt) as (_, current):
        return _state(current, Status.PENDING, reason) if current.status in OPEN else current


def _review(attempt, reason):
    status = Status.CONFIRMED if attempt.status == Status.CONFIRMED else Status.REVIEW
    return _state(attempt, status, reason)


def _failed(order, attempt, reason=""):
    _state(attempt, Status.FAILED, reason)
    order.payment_unknown = order.payment_attempts.filter(status=Status.REVIEW).exists()
    order.save(update_fields=["payment_unknown"])
    return attempt


def _record_paid(order, attempt, result):
    if (not _valid_ref(result.transaction_reference) or type(result.amount) is not int
            or not 0 <= result.amount < 10**24 or not isinstance(result.unit, str)
            or not 0 < len(result.unit.strip()) <= 32 or result.unit != result.unit.strip()
            or not isinstance(result.settled_at, datetime) or timezone.is_naive(result.settled_at)):
        return _review(attempt, "invalid_paid_result")
    reason = ""
    if result.amount != attempt.expected_amount or result.unit != attempt.expected_unit:
        reason = "settlement_amount_mismatch"
    elif attempt.status in (Status.FAILED, Status.REVIEW):
        reason = "previously_closed_attempt"
    # Preserve the raw charge ID in the scoped receipt columns, even for review.
    scope = [attempt.provider, attempt.environment, attempt.merchant_account, result.transaction_reference]
    reference = "adapter:" + sha256(json.dumps(scope, ensure_ascii=True).encode()).hexdigest()
    payment = VerifiedPayment(order.pk, order.customer_id, reference, order.amount, order.unit,
                              result.amount, result.unit, result.settled_at)
    try:
        receipt = _record_verified(order, payment, attempt=attempt, transaction_reference=result.transaction_reference,
                                   review_reason=reason)
    except ReceiptConflict:
        return _review(attempt, "transaction_conflict")
    if receipt.outcome == PaymentReceipt.Outcome.REVIEW:
        return _review(attempt, receipt.reason)
    if reason:
        return _review(attempt, reason)
    if attempt.status == Status.CONFIRMED:
        return attempt  # A replay doesn't clear a later financial review flag.
    return _state(attempt, Status.CONFIRMED)


@observe("payment.inquiry", expected=(ValidationError,))
def reconcile_attempt(*, attempt_id, adapter: PaymentAdapter):
    """A return URL may request this lookup. Its amount/status/reference are never inputs."""
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("Run provider inquiries outside a database transaction.")
    attempt = PaymentAttempt.objects.get(pk=attempt_id)
    _check_scope(attempt, adapter)
    try:
        result = adapter.inquire(attempt)
    except TimeoutError:
        return _pending(attempt, "inquiry_timeout")
    with _locked(attempt) as (order, current):
        if not isinstance(result, GatewayResult):
            return _review(current, "invalid_response")
        bound = (type(result.order_id) is int and type(result.attempt_id) is int
                 and result.order_id == order.pk and result.attempt_id == current.pk)
        if bound and result.provider_reference:
            bound = _bind(current, result.provider_reference)
        elif result.status not in ("pending", "unknown"):
            bound = False
        if result.status == "paid":
            # An unrelated charge must remain available for its actual owner's inquiry.
            if not bound:
                return _review(current, "attempt_mismatch")
            return _record_paid(order, current, result)
        if current.status not in OPEN:
            return current
        if not bound:
            return _review(current, "attempt_mismatch")
        if result.status == "failed":
            if ((result.amount is not None and (type(result.amount) is not int or result.amount != current.expected_amount))
                    or (result.unit and result.unit != current.expected_unit)):
                return _review(current, "settlement_amount_mismatch")
            return _failed(order, current)
        if result.status == "pending":
            return _state(current, Status.PENDING, "awaiting_result")
        if result.status == "unknown":
            return _state(current, Status.PENDING, "inquiry_unknown")
        return _review(current, "invalid_response")
