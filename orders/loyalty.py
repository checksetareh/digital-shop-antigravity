"""Shared customer referral attribution, first-purchase referral bonus, cashback, and reward outbox."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import re
from secrets import choice
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, F, Q, Sum
from django.db.models.functions import Coalesce, Now
from django.utils import timezone

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from .exchange_rates import convert_usd_cents_to_toman_equivalent, format_usd_cents
from .models import CreditEntry, Customer, CustomerNotification, LoyaltyRewardSettings, Order
from .reporting import format_persian_amount
from .services import get_or_update_customer


REWARD_NOTIF_LEASE_SECONDS = 120
_REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_REF_CODE_PATTERN = re.compile(r"^[A-Z0-9]{4,24}$")
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩,٬_", "01234567890123456789   ")
_ZERO = Decimal(0)
_DEC_FIELD = DecimalField(max_digits=24, decimal_places=0)


@dataclass(frozen=True, slots=True)
class LoyaltyRuntimeConfig:
    referral_enabled: bool
    referral_reward_kind: str
    referral_reward_value: Decimal
    referral_max_reward_toman: Decimal | None
    referral_min_order_toman: Decimal
    invitee_welcome_credit_toman: Decimal
    cashback_enabled: bool
    cashback_percent: int
    cashback_max_toman: Decimal | None
    cashback_min_order_toman: Decimal
    cashback_on_wallet_purchases: bool


@dataclass(frozen=True, slots=True)
class CustomerReferralStats:
    referral_code: str
    invited_count: int
    rewarded_count: int
    total_referral_earned_toman: Decimal
    total_cashback_earned_toman: Decimal


@dataclass(frozen=True, slots=True)
class GlobalLoyaltyStats:
    total_referred_customers: int
    total_rewarded_referrals: int
    total_referral_paid_toman: Decimal
    total_cashback_paid_toman: Decimal


@dataclass(frozen=True, slots=True)
class CustomerNotifLease:
    notif_id: int
    token: UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class CustomerNotifPayload:
    notif_id: int
    chat_id: int
    text: str
    kind: str = ""
    target_plan_id: int | None = None
    order_id: int | None = None


def get_loyalty_runtime_config() -> LoyaltyRuntimeConfig:
    row = LoyaltyRewardSettings.objects.filter(pk=1).first()
    if row is None:
        return LoyaltyRuntimeConfig(
            referral_enabled=False,
            referral_reward_kind=LoyaltyRewardSettings.RewardKind.PERCENT,
            referral_reward_value=Decimal(10),
            referral_max_reward_toman=None,
            referral_min_order_toman=Decimal(1000),
            invitee_welcome_credit_toman=Decimal(0),
            cashback_enabled=False,
            cashback_percent=5,
            cashback_max_toman=None,
            cashback_min_order_toman=Decimal(1000),
            cashback_on_wallet_purchases=False,
        )
    return LoyaltyRuntimeConfig(
        referral_enabled=row.referral_enabled,
        referral_reward_kind=row.referral_reward_kind,
        referral_reward_value=row.referral_reward_value,
        referral_max_reward_toman=row.referral_max_reward_toman,
        referral_min_order_toman=row.referral_min_order_toman,
        invitee_welcome_credit_toman=row.invitee_welcome_credit_toman,
        cashback_enabled=row.cashback_enabled,
        cashback_percent=int(row.cashback_percent),
        cashback_max_toman=row.cashback_max_toman,
        cashback_min_order_toman=row.cashback_min_order_toman,
        cashback_on_wallet_purchases=row.cashback_on_wallet_purchases,
    )


def _get_or_create_loyalty_singleton_for_update() -> LoyaltyRewardSettings:
    obj = LoyaltyRewardSettings.objects.select_for_update().filter(pk=1).first()
    if obj is None:
        try:
            with transaction.atomic():
                obj = LoyaltyRewardSettings.objects.create(pk=1)
        except IntegrityError:
            pass
        obj = LoyaltyRewardSettings.objects.select_for_update().get(pk=1)
    return obj


@transaction.atomic
def toggle_loyalty_flag(field_name: str) -> LoyaltyRewardSettings:
    allowed = {"referral_enabled", "cashback_enabled", "cashback_on_wallet_purchases"}
    if field_name not in allowed:
        raise ValueError(f"Unsupported loyalty toggle field: {field_name}")
    obj = _get_or_create_loyalty_singleton_for_update()
    setattr(obj, field_name, not getattr(obj, field_name))
    obj.save(update_fields=[field_name, "updated_at"])
    return obj


@transaction.atomic
def switch_referral_reward_kind() -> LoyaltyRewardSettings:
    obj = _get_or_create_loyalty_singleton_for_update()
    if obj.referral_reward_kind == LoyaltyRewardSettings.RewardKind.PERCENT:
        obj.referral_reward_kind = LoyaltyRewardSettings.RewardKind.FIXED
        if obj.referral_reward_value <= 100:
            obj.referral_reward_value = Decimal(20000)
        obj.referral_max_reward_toman = None
    else:
        obj.referral_reward_kind = LoyaltyRewardSettings.RewardKind.PERCENT
        if obj.referral_reward_value > 100:
            obj.referral_reward_value = Decimal(10)
    obj.full_clean()
    obj.save(update_fields=["referral_reward_kind", "referral_reward_value", "referral_max_reward_toman", "updated_at"])
    return obj


def _parse_nonneg_int(raw: str, *, field_label: str) -> int:
    cleaned = "".join((raw or "").translate(_DIGIT_MAP).split())
    if not cleaned or not cleaned.isdecimal():
        raise ValidationError(f"لطفاً برای {field_label} یک عدد صحیح معتبر وارد کنید.")
    return int(cleaned)


@transaction.atomic
def update_loyalty_numeric_setting(field_name: str, raw_value: str) -> LoyaltyRewardSettings:
    obj = _get_or_create_loyalty_singleton_for_update()
    if field_name == "referral_reward_value":
        val = _parse_nonneg_int(raw_value, field_label="مقدار پاداش معرف")
        if obj.referral_reward_kind == LoyaltyRewardSettings.RewardKind.PERCENT and not (1 <= val <= 100):
            raise ValidationError("در حالت درصدی، درصد پاداش معرف باید بین ۱ تا ۱۰۰ باشد.")
        if val < 1:
            raise ValidationError("مقدار پاداش معرف باید حداقل ۱ باشد.")
        obj.referral_reward_value = Decimal(val)
    elif field_name == "referral_min_order_toman":
        val = _parse_nonneg_int(raw_value, field_label="حداقل مبلغ خرید")
        obj.referral_min_order_toman = Decimal(val)
    elif field_name == "invitee_welcome_credit_toman":
        val = _parse_nonneg_int(raw_value, field_label="هدیهٔ خوش‌آمد دوست دعوت‌شده")
        obj.invitee_welcome_credit_toman = Decimal(val)
    elif field_name == "cashback_percent":
        val = _parse_nonneg_int(raw_value, field_label="درصد کش‌بک خرید")
        if not (1 <= val <= 100):
            raise ValidationError("درصد کش‌بک خرید باید عددی صحیح بین ۱ تا ۱۰۰ باشد.")
        obj.cashback_percent = val
    elif field_name == "cashback_min_order_toman":
        val = _parse_nonneg_int(raw_value, field_label="حداقل مبلغ سفارش کش‌بک")
        obj.cashback_min_order_toman = Decimal(val)
    else:
        raise ValueError(f"Unsupported loyalty numeric field: {field_name}")
    obj.full_clean()
    obj.save()
    return obj


def ensure_customer_referral_code(customer: Customer) -> str:
    if customer.referral_code:
        return customer.referral_code
    for _ in range(12):
        candidate = "".join(choice(_REF_ALPHABET) for _ in range(9))
        try:
            with transaction.atomic():
                updated = Customer.objects.filter(pk=customer.pk, referral_code__isnull=True).update(
                    referral_code=candidate
                )
                if updated:
                    customer.referral_code = candidate
                    return candidate
                existing = Customer.objects.values_list("referral_code", flat=True).get(pk=customer.pk)
                if existing:
                    customer.referral_code = existing
                    return existing
        except IntegrityError:
            continue
    raise ValidationError("ساخت کد دعوت اختصاصی انجام نشد؛ دوباره تلاش کنید.")


def parse_start_referral_code(message_text: str | None) -> str:
    parts = (message_text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        return ""
    arg = parts[1].strip()
    if not arg.lower().startswith("ref_"):
        return ""
    code = arg[4:].strip().upper()
    return code if _REF_CODE_PATTERN.fullmatch(code) else ""


def bind_customer_referrer_from_start(
    *,
    telegram_id: int,
    display_name: str,
    username: str | None,
    raw_ref_code: str,
) -> tuple[Customer, bool]:
    """Bind referrer safely even before Forced Join verification completes."""
    cleaned_code = (raw_ref_code or "").strip().upper()
    if not _REF_CODE_PATTERN.fullmatch(cleaned_code):
        customer = get_or_update_customer(telegram_id=telegram_id, display_name=display_name, username=username)
        return customer, False

    cfg = get_loyalty_runtime_config()
    if not cfg.referral_enabled:
        customer = get_or_update_customer(telegram_id=telegram_id, display_name=display_name, username=username)
        return customer, False

    with transaction.atomic():
        customer = get_or_update_customer(telegram_id=telegram_id, display_name=display_name, username=username)
        locked = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
        if locked.referred_by_id is not None:
            return locked, False
        referrer = (
            Customer.objects.filter(referral_code__iexact=cleaned_code)
            .exclude(pk=locked.pk)
            .only("id", "referred_by_id")
            .first()
        )
        if referrer is None or referrer.referred_by_id == locked.pk:
            return locked, False
        if Order.objects.filter(customer_id=locked.pk, status=Order.Status.CONFIRMED).exists():
            return locked, False

        locked.referred_by = referrer
        locked.referred_at = timezone.now()
        locked.save(update_fields=["referred_by", "referred_at"])
        return locked, True


def apply_order_loyalty_rewards(*, order: Order) -> None:
    """Atomically credit purchase cashback (in order's native wallet unit!) and first-purchase referral rewards."""
    if order.unit not in (TOMAN_UNIT, USD_CENTS_UNIT):
        return
    cfg = get_loyalty_runtime_config()
    if not cfg.cashback_enabled and not cfg.referral_enabled:
        return

    is_usd_order = order.unit == USD_CENTS_UNIT
    order_toman_equiv = (
        convert_usd_cents_to_toman_equivalent(order.amount, base_rate_toman=order.exchange_rate_toman_snapshot)
        if is_usd_order
        else order.amount
    )

    # 1. Purchase Cashback to Buyer (credited into USD wallet for USD orders, Toman wallet for Toman orders!)
    if cfg.cashback_enabled and order.amount > 0 and order_toman_equiv >= cfg.cashback_min_order_toman:
        paid_by_wallet = CreditEntry.objects.filter(order=order, kind=CreditEntry.Kind.PURCHASE).exists()
        if (not paid_by_wallet) or cfg.cashback_on_wallet_purchases:
            cb_amount = (order.amount * Decimal(cfg.cashback_percent)) // Decimal(100)
            if not is_usd_order and cfg.cashback_max_toman is not None and cb_amount > cfg.cashback_max_toman:
                cb_amount = cfg.cashback_max_toman
            elif is_usd_order and cfg.cashback_max_toman is not None:
                fx_rate = Decimal(order.exchange_rate_toman_snapshot or 90_000)
                max_cents = max(Decimal(1), ((cfg.cashback_max_toman * Decimal(100)) / fx_rate).to_integral_value())
                if cb_amount > max_cents:
                    cb_amount = max_cents
            if cb_amount > 0:
                buyer_for_cb = Customer.objects.select_for_update(no_key=True).get(pk=order.customer_id)
                _, cb_created = CreditEntry.objects.get_or_create(
                    reference=f"cashback:order:{order.pk}",
                    defaults={
                        "customer": buyer_for_cb,
                        "kind": CreditEntry.Kind.TOPUP,
                        "amount": cb_amount,
                        "unit": order.unit,
                        "confirmed": True,
                        "order": order,
                        "note": f"کش‌بک خرید سفارش {order.number}",
                    },
                )
                if cb_created and buyer_for_cb.telegram_id > 0:
                    cb_fmt = (
                        f"{format_usd_cents(cb_amount)} به کیف‌پول دلاری شما"
                        if is_usd_order
                        else f"مبلغ {format_persian_amount(cb_amount)} {TOMAN_UNIT} به اعتبار کیف‌پول شما"
                    )
                    CustomerNotification.objects.get_or_create(
                        dedup_key=f"notif:cashback:order:{order.pk}",
                        defaults={
                            "kind": CustomerNotification.Kind.CASHBACK,
                            "customer": buyer_for_cb,
                            "chat_id": buyer_for_cb.telegram_id,
                            "order": order,
                            "text": (
                                f"🎉 هدیهٔ کش‌بک خرید به کیف‌پول شما واریز شد!\n\n"
                                f"بابت خرید «{' '.join(order.product_name.split())}»، "
                                f"{cb_fmt} افزوده شد."
                            ),
                        },
                    )

    # 2. First-Purchase Referral Bonus to Referrer (+ Optional Welcome Bonus to Invitee)
    if cfg.referral_enabled:
        buyer = Customer.objects.select_for_update(no_key=True).get(pk=order.customer_id)
        if buyer.referred_by_id is not None and buyer.referral_rewarded_order_id is None:
            has_prior_confirmed = (
                Order.objects.filter(customer_id=buyer.pk, status=Order.Status.CONFIRMED)
                .exclude(pk=order.pk)
                .exists()
            )
            qualifies_amount = order_toman_equiv >= cfg.referral_min_order_toman and (
                order_toman_equiv > 0 or cfg.referral_min_order_toman == 0
            )
            if not has_prior_confirmed and qualifies_amount:
                if cfg.referral_reward_kind == LoyaltyRewardSettings.RewardKind.FIXED:
                    ref_bonus = cfg.referral_reward_value
                else:
                    ref_bonus = (order_toman_equiv * cfg.referral_reward_value) // Decimal(100)
                    if cfg.referral_max_reward_toman is not None and ref_bonus > cfg.referral_max_reward_toman:
                        ref_bonus = cfg.referral_max_reward_toman

                referrer = Customer.objects.select_for_update(no_key=True).get(pk=buyer.referred_by_id)
                buyer.referral_rewarded_order = order
                buyer.save(update_fields=["referral_rewarded_order"])

                if ref_bonus > 0:
                    _, ref_created = CreditEntry.objects.get_or_create(
                        reference=f"referral:referrer:order:{order.pk}",
                        defaults={
                            "customer": referrer,
                            "kind": CreditEntry.Kind.TOPUP,
                            "amount": ref_bonus,
                            "unit": TOMAN_UNIT,
                            "confirmed": True,
                            "order": order,
                            "note": f"پاداش معرفی دوست · سفارش {order.number}",
                        },
                    )
                    if ref_created and referrer.telegram_id > 0:
                        CustomerNotification.objects.get_or_create(
                            dedup_key=f"notif:ref_bonus:order:{order.pk}",
                            defaults={
                                "kind": CustomerNotification.Kind.REFERRAL_BONUS,
                                "customer": referrer,
                                "chat_id": referrer.telegram_id,
                                "order": order,
                                "text": (
                                    f"🎁 پاداش دعوت از دوست به کیف‌پول شما واریز شد!\n\n"
                                    f"یکی از دوستان دعوت‌شدهٔ شما اولین خرید خود را انجام داد و مبلغ "
                                    f"{format_persian_amount(ref_bonus)} {TOMAN_UNIT} به کیف‌پول شما افزوده شد."
                                ),
                            },
                        )

                if cfg.invitee_welcome_credit_toman > 0:
                    _, inv_created = CreditEntry.objects.get_or_create(
                        reference=f"referral:invitee:order:{order.pk}",
                        defaults={
                            "customer": buyer,
                            "kind": CreditEntry.Kind.TOPUP,
                            "amount": cfg.invitee_welcome_credit_toman,
                            "unit": TOMAN_UNIT,
                            "confirmed": True,
                            "order": order,
                            "note": f"هدیهٔ خوش‌آمد دعوت · سفارش {order.number}",
                        },
                    )
                    if inv_created and buyer.telegram_id > 0:
                        CustomerNotification.objects.get_or_create(
                            dedup_key=f"notif:inv_bonus:order:{order.pk}",
                            defaults={
                                "kind": CustomerNotification.Kind.INVITEE_BONUS,
                                "customer": buyer,
                                "chat_id": buyer.telegram_id,
                                "order": order,
                                "text": (
                                    f"🎁 هدیهٔ خوش‌آمد دعوت!\n\n"
                                    f"به‌خاطر اولین خرید شما از طریق لینک دعوت، مبلغ "
                                    f"{format_persian_amount(cfg.invitee_welcome_credit_toman)} {TOMAN_UNIT} "
                                    f"به کیف‌پول شما هدیه داده شد."
                                ),
                            },
                        )


def get_customer_referral_stats(customer: Customer) -> CustomerReferralStats:
    code = ensure_customer_referral_code(customer)
    ref_agg = Customer.objects.filter(referred_by_id=customer.pk).aggregate(
        invited=Count("pk"),
        rewarded=Count("pk", filter=Q(referral_rewarded_order__isnull=False)),
    )
    earn_agg = CreditEntry.objects.filter(customer_id=customer.pk, confirmed=True, unit=TOMAN_UNIT).aggregate(
        ref_earned=Coalesce(
            Sum("amount", filter=Q(reference__startswith="referral:")),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        cb_earned=Coalesce(
            Sum("amount", filter=Q(reference__startswith="cashback:order:")),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
    )
    return CustomerReferralStats(
        referral_code=code,
        invited_count=ref_agg["invited"],
        rewarded_count=ref_agg["rewarded"],
        total_referral_earned_toman=earn_agg["ref_earned"],
        total_cashback_earned_toman=earn_agg["cb_earned"],
    )


def get_global_loyalty_stats() -> GlobalLoyaltyStats:
    cust_agg = Customer.objects.filter(referred_by__isnull=False).aggregate(
        referred=Count("pk"),
        rewarded=Count("pk", filter=Q(referral_rewarded_order__isnull=False)),
    )
    cred_agg = CreditEntry.objects.filter(confirmed=True, unit=TOMAN_UNIT).aggregate(
        ref_paid=Coalesce(
            Sum("amount", filter=Q(reference__startswith="referral:")),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        cb_paid=Coalesce(
            Sum("amount", filter=Q(reference__startswith="cashback:order:")),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
    )
    return GlobalLoyaltyStats(
        total_referred_customers=cust_agg["referred"],
        total_rewarded_referrals=cust_agg["rewarded"],
        total_referral_paid_toman=cred_agg["ref_paid"],
        total_cashback_paid_toman=cred_agg["cb_paid"],
    )


# ---------------------------------------------------------------------------
# Lease-Fenced Outbox for Personal Reward Notifications
# ---------------------------------------------------------------------------


@transaction.atomic
def claim_customer_notification() -> CustomerNotifLease | None:
    ready = Q(status=CustomerNotification.Status.PENDING, available_at__lte=Now())
    expired = Q(status=CustomerNotification.Status.PROCESSING, lease_until__lte=Now())
    ev = (
        CustomerNotification.objects.select_for_update(skip_locked=True)
        .filter(ready | expired)
        .order_by("available_at", "id")
        .first()
    )
    if ev is None:
        return None
    if ev.status == CustomerNotification.Status.PROCESSING:
        ev.automatic_retries += 1
    ev.status = CustomerNotification.Status.PROCESSING
    ev.attempts += 1
    ev.lease_token = uuid4()
    ev.lease_until = Now() + timedelta(seconds=REWARD_NOTIF_LEASE_SECONDS)
    ev.save(update_fields=["status", "attempts", "lease_token", "lease_until", "automatic_retries"])
    return CustomerNotifLease(ev.pk, ev.lease_token, ev.attempts)


def _current_customer_notif_lease(lease: CustomerNotifLease):
    return CustomerNotification.objects.filter(
        pk=lease.notif_id,
        status=CustomerNotification.Status.PROCESSING,
        lease_token=lease.token,
        lease_until__gt=Now(),
    )


def load_customer_notification(lease: CustomerNotifLease) -> CustomerNotifPayload | None:
    ev = _current_customer_notif_lease(lease).only("id", "chat_id", "text", "kind", "target_plan_id", "order_id").first()
    if ev is None:
        return None
    return CustomerNotifPayload(
        notif_id=ev.pk,
        chat_id=ev.chat_id,
        text=ev.text,
        kind=ev.kind,
        target_plan_id=ev.target_plan_id,
        order_id=ev.order_id,
    )


def finish_customer_notification(lease: CustomerNotifLease, telegram_message_id: int) -> bool:
    if not isinstance(telegram_message_id, int) or isinstance(telegram_message_id, bool) or telegram_message_id <= 0:
        raise ValueError("Invalid Telegram message ID.")
    return bool(
        _current_customer_notif_lease(lease).update(
            status=CustomerNotification.Status.DELIVERED,
            delivered_at=Now(),
            telegram_message_id=telegram_message_id,
            lease_token=None,
            lease_until=None,
            last_error="",
            last_error_at=None,
        )
    )


def fail_customer_notification(
    lease: CustomerNotifLease,
    reason: str,
    *,
    retry_after: int | None = None,
) -> bool:
    error = reason if reason in CustomerNotification.Error.values else CustomerNotification.Error.INVALID_RESPONSE
    changes = {
        "last_error": error,
        "last_error_at": Now(),
        "lease_token": None,
        "lease_until": None,
    }
    if retry_after is None:
        changes["status"] = CustomerNotification.Status.FAILED
    else:
        changes["status"] = CustomerNotification.Status.PENDING
        changes["available_at"] = Now() + timedelta(seconds=max(1, retry_after))
        changes["automatic_retries"] = F("automatic_retries") + 1
    return bool(_current_customer_notif_lease(lease).update(**changes))
