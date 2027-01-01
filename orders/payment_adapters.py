"""Server-side payment adapter contract and the in-memory test provider."""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from django.core.exceptions import ValidationError

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from .models import Order, PaymentAttempt


def quote_amount(amount, source_unit, gateway_unit, *, stars_price=None):
    if source_unit not in (TOMAN_UNIT, USD_CENTS_UNIT) or type(amount) not in (int, Decimal):
        raise ValidationError("مبنای قیمت باید مبلغ صحیح سفارش به تومان باشد.")
    if isinstance(amount, Decimal) and not amount.is_finite():
        raise ValidationError("مبلغ سفارش نامعتبر است.")
    if amount < 0 or amount != int(amount):
        raise ValidationError("مبلغ سفارش نامعتبر است.")
    if source_unit == USD_CENTS_UNIT:
        if gateway_unit == USD_CENTS_UNIT:
            return int(amount)
        raise ValidationError("برای این واحد، قیمت معتبر درگاه تعیین نشده است.")
    if gateway_unit == TOMAN_UNIT:
        return int(amount)
    if gateway_unit == "ریال":
        return int(amount) * 10
    if gateway_unit == "XTR" and type(stars_price) is int and stars_price > 0:
        return stars_price
    raise ValidationError("برای این واحد، قیمت معتبر درگاه تعیین نشده است.")


@dataclass(frozen=True)
class GatewayResult:
    """Verified provider response. Unknown/pending can be inquired again with the same attempt."""
    status: str
    order_id: int
    attempt_id: int
    provider_reference: str
    transaction_reference: str = ""
    amount: int | None = None
    unit: str = ""
    settled_at: datetime | None = None
    bank_reference: str = ""


class CreationRejected(Exception):
    """The provider definitively rejected this request before issuing a transaction."""


class CreationUncertain(Exception):
    """The provider may have created a checkout. Do not issue a replacement."""

    def __init__(self, reason):
        safe_reasons = ("create_timeout", "create_transport_error", "invalid_create_response")
        self.reason = reason if reason in safe_reasons else "invalid_create_response"
        super().__init__(self.reason)


class PaymentAdapter(Protocol):
    channel: str
    provider: str
    environment: str
    merchant_account: str
    unit: str

    def quote(self, order: Order) -> int: ...
    def create(self, attempt: PaymentAttempt) -> str: ...
    def inquire(self, attempt: PaymentAttempt) -> GatewayResult: ...


class FakeAdapter:
    provider = "fake"
    environment = "test"

    def __init__(self, unit=TOMAN_UNIT, merchant_account="demo", stars_price=None):
        self.unit = unit
        self.channel = "telegram" if unit == "XTR" else "web"
        self.merchant_account = merchant_account
        self.stars_price = stars_price
        self._results = {}

    def quote(self, order):
        return quote_amount(order.amount, order.unit, self.unit, stars_price=self.stars_price)

    def create(self, attempt):
        reference = f"authority-{attempt.pk}"
        self._results.setdefault(
            attempt.pk, GatewayResult("pending", attempt.order_id, attempt.pk, reference),
        )
        return reference

    def inquire(self, attempt):
        pending = GatewayResult("pending", attempt.order_id, attempt.pk, attempt.provider_reference or "")
        return self._results.get(attempt.pk, pending)

    def record_failure(self, attempt):
        """Simulate a definitive, server-verified cancellation at the test provider."""
        self._results[attempt.pk] = GatewayResult(
            "failed", attempt.order_id, attempt.pk, attempt.provider_reference or f"authority-{attempt.pk}",
        )

    def record_payment(self, attempt):
        # Explicit development fixture. No browser or bot handler calls this.
        result = replace(
            self.inquire(attempt), status="paid",
            provider_reference=attempt.provider_reference or f"authority-{attempt.pk}",
            transaction_reference=f"charge-{attempt.pk}", amount=int(attempt.expected_amount),
            unit=attempt.expected_unit, settled_at=attempt.created_at,
        )
        self._results[attempt.pk] = result
        return result
