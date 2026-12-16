"""Transactional wallet balance adjustments and instant Toman wallet checkout."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit, TOMAN_UNIT
from catalog.selectors import get_storefront_config
from config.operations import observe
from .models import CreditEntry, Customer, Order, PaymentReceipt
from .payments import VerifiedPayment, _record_verified
from .reservations import OutOfStock, ReservationBusy, _plan_snapshot, _short_transaction


class WalletDisabled(ValidationError):
    def __init__(self):
        super().__init__("پرداخت با اعتبار کیف‌پول در حال حاضر فعال نیست.")


class PriceChanged(ValidationError):
    def __init__(self):
        super().__init__("قیمت این پلن تغییر کرده است. خلاصهٔ پلن را دوباره باز کنید.")


class InsufficientCredit(ValidationError):
    def __init__(self, *, balance: Decimal, required: Decimal, message: str | None = None):
        self.balance = balance
        self.required = required
        super().__init__(message or "اعتبار کیف‌پول برای این خرید کافی نیست.")


@dataclass(frozen=True, slots=True)
class WalletPurchaseResult:
    order: Order
    remaining_balance: Decimal
    created: bool


def confirmed_toman_balance(customer_id: int) -> Decimal:
    return CreditEntry.objects.filter(
        customer_id=customer_id, confirmed=True, unit=TOMAN_UNIT,
    ).aggregate(balance=Sum("amount", default=Decimal(0)))["balance"]


@observe("wallet.adjust", expected=(ValidationError,))
@_short_transaction()
def adjust_customer_credit(*, customer: Customer, amount, note: str, reference: str, actor=None):
    """Atomically record a confirmed manual top-up or deduction without allowing negative balances."""
    cleaned_amount = CreditEntry._meta.get_field("amount").clean(amount, None)
    if cleaned_amount == 0:
        raise ValidationError("مبلغ تغییر اعتبار نمی‌تواند صفر باشد.")
    cleaned_note = " ".join((note or "").split())
    if not cleaned_note or len(cleaned_note) > 250:
        raise ValidationError("ثبت توضیح معتبر (۱ تا ۲۵۰ نویسه) برای تغییر دستی اعتبار الزامی است.")
    cleaned_ref = CreditEntry._meta.get_field("reference").clean(reference, None).strip()
    if not cleaned_ref:
        raise ValidationError("مرجع رویداد اعتبار الزامی است.")

    # Serialize all wallet balance checks and mutations for this customer.
    Customer.objects.select_for_update(no_key=True).only("pk").get(pk=customer.pk)
    existing = CreditEntry.objects.filter(reference=cleaned_ref).first()
    if existing is not None:
        if (existing.customer_id, existing.amount, existing.unit, existing.confirmed) != (
            customer.pk, cleaned_amount, TOMAN_UNIT, True,
        ):
            raise ValidationError("مرجع این رویداد قبلاً با مشخصات دیگری ثبت شده است.")
        return existing, confirmed_toman_balance(customer.pk)

    current_balance = confirmed_toman_balance(customer.pk)
    new_balance = current_balance + cleaned_amount
    if new_balance < 0:
        raise InsufficientCredit(
            balance=current_balance,
            required=-cleaned_amount,
            message="مبلغ کسر بیش از اعتبار فعلی کیف‌پول مشتری است.",
        )

    kind = CreditEntry.Kind.TOPUP if cleaned_amount > 0 else CreditEntry.Kind.DEDUCTION
    entry = CreditEntry.objects.create(
        customer=customer,
        kind=kind,
        amount=cleaned_amount,
        unit=TOMAN_UNIT,
        confirmed=True,
        actor=actor,
        note=cleaned_note,
        reference=cleaned_ref,
    )
    return entry, new_balance


@observe("checkout.wallet", expected=(ValidationError,))
@_short_transaction()
def purchase_with_wallet(*, customer: Customer, plan_id: int, quoted_price=None, attempt_key: str) -> WalletPurchaseResult:
    """Atomically debit wallet credit, allocate a stock unit, settle the order, and enqueue delivery."""
    if not isinstance(attempt_key, str) or not 0 < len(attempt_key.strip()) <= 128 or attempt_key != attempt_key.strip():
        raise ValidationError("کلید تلاش خرید نامعتبر است.")
    if not get_storefront_config().store_credit_enabled:
        raise WalletDisabled()

    # Hold the customer row lock across replay check, balance read, stock allocation, and debit.
    Customer.objects.select_for_update(no_key=True).only("pk").get(pk=customer.pk)
    existing = Order.objects.select_for_update().filter(customer=customer, attempt_key=attempt_key).first()
    if existing is not None:
        if existing.plan_id != plan_id:
            raise ValidationError("این تلاش خرید برای پلن دیگری ثبت شده است.")
        if existing.status == Order.Status.CONFIRMED:
            return WalletPurchaseResult(
                order=existing,
                remaining_balance=confirmed_toman_balance(customer.pk),
                created=False,
            )
        raise ValidationError("این تلاش خرید دیگر معتبر نیست.")

    plan = ProductPlan.objects.only("id").filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("این پلن قابل فروش نیست.")
    product_name, plan_name, duration_days, price = _plan_snapshot(plan)
    if quoted_price is not None:
        cleaned_quote = Order._meta.get_field("amount").clean(quoted_price, None)
        if cleaned_quote != price:
            raise PriceChanged()

    current_balance = confirmed_toman_balance(customer.pk)
    if current_balance < price:
        raise InsufficientCredit(balance=current_balance, required=price)

    free = StockUnit.objects.filter(plan_id=plan_id, status=StockUnit.Status.AVAILABLE)
    unit = free.select_for_update(skip_locked=True).only("pk").order_by("pk").first()
    if unit is None:
        if free.exists():
            raise ReservationBusy()
        raise OutOfStock()

    now = timezone.now()
    order = Order.objects.create(
        customer=customer,
        plan_id=plan_id,
        attempt_key=attempt_key,
        number=uuid4().hex,
        product_name=product_name,
        plan_name=plan_name,
        duration_days=duration_days,
        amount=price,
        unit=TOMAN_UNIT,
        placed_at=now,
        reserved_until=now + timedelta(minutes=settings.RESERVATION_TTL_MINUTES),
    )
    unit.order = order
    unit.status = StockUnit.Status.RESERVED
    unit.save(update_fields=["order", "status"])

    ledger_ref = f"wallet-order:{order.number}"
    if price > 0:
        CreditEntry.objects.create(
            customer=customer,
            order=order,
            kind=CreditEntry.Kind.PURCHASE,
            amount=-price,
            unit=TOMAN_UNIT,
            confirmed=True,
            reference=ledger_ref,
            note=f"خرید با کیف‌پول · سفارش {order.number}",
        )

    receipt = _record_verified(
        order,
        VerifiedPayment(
            order_id=order.pk,
            customer_id=customer.pk,
            reference=ledger_ref,
            amount=price,
            unit=TOMAN_UNIT,
            settled_amount=price,
            settled_unit=TOMAN_UNIT,
            settled_at=now,
        ),
    )
    if receipt.outcome != PaymentReceipt.Outcome.APPLIED:
        raise ValidationError("ثبت تسویهٔ کیف‌پول انجام نشد.")

    remaining = current_balance - price
    if remaining < 0:
        raise InsufficientCredit(balance=current_balance, required=price)
    return WalletPurchaseResult(order=order, remaining_balance=remaining, created=True)
