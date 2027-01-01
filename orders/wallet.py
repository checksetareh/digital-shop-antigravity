"""Transactional wallet balance adjustments and instant Toman wallet checkout."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.utils import timezone

from catalog.models import DEFAULT_CUSTOMER_INPUT_PROMPT, ProductPlan, StockUnit, TOMAN_UNIT, USD_CENTS_UNIT
from catalog.selectors import get_storefront_config
from config.operations import observe
from .alerts import enqueue_manual_wallet_topup_alert
from .discounts import evaluate_discount_code, lock_discount_by_raw_code
from .exchange_rates import compute_toman_price_from_usd, get_usd_exchange_rate_snapshot
from .models import CreditEntry, Customer, Order, PaymentReceipt
from .payments import VerifiedPayment, _record_verified
from .reservations import (
    OutOfStock,
    ReservationBusy,
    _plan_snapshot_full,
    _short_transaction,
    clean_customer_account_input,
    clean_order_quantity,
    validate_pre_purchase_terms_acceptance,
)
from .security_guards import assert_new_sales_allowed
from .vip import assert_customer_not_banned, evaluate_automatic_vip_discount, resolve_customer_vip_profile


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


def confirmed_usd_cents_balance(customer_id: int) -> int:
    bal = CreditEntry.objects.filter(
        customer_id=customer_id, confirmed=True, unit=USD_CENTS_UNIT,
    ).aggregate(balance=Sum("amount", default=Decimal(0)))["balance"]
    return int(bal)


@observe("wallet.adjust", expected=(ValidationError,))
@_short_transaction()
def adjust_customer_credit(
    *,
    customer: Customer,
    amount,
    note: str,
    reference: str,
    actor=None,
    unit: str = TOMAN_UNIT,
):
    """Atomically record a confirmed manual top-up or deduction in Toman or USD cents without allowing negative balances."""
    if unit not in (TOMAN_UNIT, USD_CENTS_UNIT):
        raise ValidationError("واحد ارزی کیف‌پول معتبر نیست.")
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
            customer.pk, cleaned_amount, unit, True,
        ):
            raise ValidationError("مرجع این رویداد قبلاً با مشخصات دیگری ثبت شده است.")
        bal = Decimal(confirmed_usd_cents_balance(customer.pk)) if unit == USD_CENTS_UNIT else confirmed_toman_balance(customer.pk)
        return existing, bal

    current_balance = (
        Decimal(confirmed_usd_cents_balance(customer.pk))
        if unit == USD_CENTS_UNIT
        else confirmed_toman_balance(customer.pk)
    )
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
        unit=unit,
        confirmed=True,
        actor=actor,
        note=cleaned_note,
        reference=cleaned_ref,
    )
    enqueue_manual_wallet_topup_alert(entry=entry, customer=customer, new_balance=new_balance, actor=actor)
    return entry, new_balance


@observe("checkout.wallet", expected=(ValidationError,))
@_short_transaction()
def purchase_with_wallet(
    *,
    customer: Customer,
    plan_id: int,
    quoted_price=None,
    attempt_key: str,
    quantity: int = 1,
    discount_code: str | None = None,
    customer_input: str = "",
    terms_accepted: bool = False,
    currency_unit: str = TOMAN_UNIT,
) -> WalletPurchaseResult:
    """Atomically debit either Toman OR USD wallet credit (strictly non-convertible), allocate stock, settle, and enqueue delivery."""
    if not isinstance(attempt_key, str) or not 0 < len(attempt_key.strip()) <= 128 or attempt_key != attempt_key.strip():
        raise ValidationError("کلید تلاش خرید نامعتبر است.")
    if currency_unit not in (TOMAN_UNIT, USD_CENTS_UNIT):
        raise ValidationError("واحد کیف‌پول انتخاب‌شده معتبر نیست.")
    storefront_cfg = get_storefront_config()
    wallet_enabled = storefront_cfg.store_credit_enabled
    qty = clean_order_quantity(quantity, storefront_cfg=storefront_cfg)

    # Hold the customer row lock across replay check, discount lock, balance read, stock allocation, and debit.
    locked_customer = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
    existing = Order.objects.select_for_update().filter(customer=locked_customer, attempt_key=attempt_key).first()
    if existing is not None:
        if existing.plan_id != plan_id:
            raise ValidationError("این تلاش خرید برای پلن دیگری ثبت شده است.")
        if existing.status == Order.Status.CONFIRMED:
            rem_bal = (
                Decimal(confirmed_usd_cents_balance(locked_customer.pk))
                if existing.unit == USD_CENTS_UNIT
                else confirmed_toman_balance(locked_customer.pk)
            )
            return WalletPurchaseResult(
                order=existing,
                remaining_balance=rem_bal,
                created=False,
            )
        raise ValidationError("این تلاش خرید دیگر معتبر نیست.")

    assert_customer_not_banned(locked_customer)
    assert_new_sales_allowed(storefront_cfg=storefront_cfg)
    if (
        not discount_code
        and not wallet_enabled
        and resolve_customer_vip_profile(locked_customer).effective_discount_percent < 100
    ):
        raise WalletDisabled()

    locked_discount = lock_discount_by_raw_code(discount_code) if discount_code else None
    plan = ProductPlan.objects.only("id").filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("این پلن قابل فروش نیست.")
    (
        product_name,
        plan_name,
        duration_days,
        base_price,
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
    terms_ts, terms_snap = validate_pre_purchase_terms_acceptance(
        required=bool(require_terms),
        terms_text=account_terms_text,
        terms_accepted=bool(terms_accepted),
    )

    fx_rate_snapshot = None
    if currency_unit == USD_CENTS_UNIT:
        if usd_price is None:
            raise ValidationError("برای این پلن قیمت دلاری تعریف نشده است؛ لطفاً پرداخت با کیف‌پول تومانی را انتخاب کنید.")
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
        effective_unit_price = base_price

    if quoted_price is not None:
        cleaned_quote = Order._meta.get_field("amount").clean(quoted_price, None)
        if cleaned_quote != effective_unit_price:
            raise PriceChanged()

    gross_price = effective_unit_price * qty
    vip_quote = evaluate_automatic_vip_discount(customer=locked_customer, base_price=gross_price)
    final_price = vip_quote.price_after_vip
    coupon_discount_amount = Decimal(0)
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
        final_price = quote.final_price
        coupon_discount_amount = quote.discount_amount
        applied_discount = quote.discount
        applied_code_text = quote.code
    discount_amount = vip_quote.discount_amount + coupon_discount_amount

    if final_price > 0 and not wallet_enabled:
        raise WalletDisabled()
    if final_price > 0:
        from .phone_verification import assert_customer_phone_verified_for_payment

        toman_for_policy = (
            ((final_price * Decimal(fx_rate_snapshot)) / Decimal(100)).quantize(Decimal("1"))
            if currency_unit == USD_CENTS_UNIT and fx_rate_snapshot
            else final_price
        )
        assert_customer_phone_verified_for_payment(
            customer=locked_customer,
            channel_kind="wallet",
            amount_toman=toman_for_policy,
        )

    if currency_unit == USD_CENTS_UNIT:
        current_balance = Decimal(confirmed_usd_cents_balance(locked_customer.pk))
        if current_balance < final_price:
            raise InsufficientCredit(
                balance=current_balance,
                required=final_price,
                message="اعتبار کیف‌پول دلاری برای این خرید کافی نیست.",
            )
    else:
        current_balance = confirmed_toman_balance(locked_customer.pk)
        if current_balance < final_price:
            raise InsufficientCredit(balance=current_balance, required=final_price)

    units: list[StockUnit] = []
    if not is_manual and not is_supplier:
        free = StockUnit.objects.filter(plan_id=plan_id, status=StockUnit.Status.AVAILABLE)
        units = list(free.select_for_update(skip_locked=True).only("pk").order_by("pk")[:qty])
        if len(units) < qty:
            if free.count() >= qty:
                raise ReservationBusy()
            raise OutOfStock(requested=qty, available=len(units))

    now = timezone.now()
    total_supplier_cost = (supplier_cost_price * qty) if (is_supplier and supplier_cost_price is not None) else None
    order = Order.objects.create(
        customer=locked_customer,
        plan_id=plan_id,
        attempt_key=attempt_key,
        number=uuid4().hex,
        product_name=product_name,
        plan_name=plan_name,
        duration_days=duration_days,
        quantity=qty,
        unit_price_snapshot=effective_unit_price,
        exchange_rate_toman_snapshot=fx_rate_snapshot,
        amount=final_price,
        discount_amount=discount_amount,
        discount_code=applied_discount,
        discount_code_text=applied_code_text,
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
        placed_at=now,
        reserved_until=now + timedelta(minutes=settings.RESERVATION_TTL_MINUTES),
    )
    if units:
        StockUnit.objects.filter(pk__in=[u.pk for u in units]).update(
            order=order,
            status=StockUnit.Status.RESERVED,
        )

    wallet_label = "کیف‌پول دلاری" if currency_unit == USD_CENTS_UNIT else "کیف‌پول"
    ledger_ref = f"wallet-order:{order.number}"
    if final_price > 0:
        CreditEntry.objects.create(
            customer=customer,
            order=order,
            kind=CreditEntry.Kind.PURCHASE,
            amount=-final_price,
            unit=currency_unit,
            confirmed=True,
            reference=ledger_ref,
            note=f"خرید با {wallet_label} · سفارش {order.number}",
        )

    receipt = _record_verified(
        order,
        VerifiedPayment(
            order_id=order.pk,
            customer_id=customer.pk,
            reference=ledger_ref,
            amount=final_price,
            unit=currency_unit,
            settled_amount=final_price,
            settled_unit=currency_unit,
            settled_at=now,
        ),
    )
    if receipt.outcome != PaymentReceipt.Outcome.APPLIED:
        raise ValidationError("ثبت تسویهٔ کیف‌پول انجام نشد.")

    remaining = current_balance - final_price
    if remaining < 0:
        raise InsufficientCredit(balance=current_balance, required=final_price)
    return WalletPurchaseResult(order=order, remaining_balance=remaining, created=True)
