"""Shared Card-to-Card (کارت‌به‌کارت) payment engine: smart rotation, daily caps, receipt upload, and 1-click operator review."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import re
from secrets import choice as secret_choice
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, DecimalField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from catalog.models import ProductPlan, TOMAN_UNIT, normalize_discount_code
from catalog.selectors import get_storefront_config
from config.operations import observe
from .bot_permissions import SCOPE_C2C_REVIEW, authorized_chat_ids_for_scope
from .exchange_rates import resolve_plan_toman_price
from .gateways import get_gateway_runtime_config
from .models import (
    CardToCardSubmission,
    Customer,
    CustomerNotification,
    DestinationBankCard,
    Order,
    PaymentAttempt,
    PaymentGatewaySettings,
    PaymentReceipt,
    WalletTopUp,
    normalize_bank_card_number,
    normalize_sheba_number,
)
from .payments import VerifiedPayment, _record_verified
from .reporting import format_persian_amount
from .reservations import _release, cancel_purchase, clean_customer_account_input, clean_order_quantity, start_purchase
from .security_guards import assert_new_sales_allowed
from .vip import assert_customer_not_banned
from .wallet import WalletDisabled, confirmed_toman_balance
from .wallet_topups import TOPUP_REUSE_TTL, _apply_paid_wallet_topup, clean_topup_toman_amount


_ZERO = Decimal(0)
_DEC_FIELD = DecimalField(max_digits=24, decimal_places=0)
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

ROTATION_LABELS = {
    PaymentGatewaySettings.CardRotationMode.ROUND_ROBIN: "🔄 چرخش متوازن بین کارت‌ها (Round-Robin)",
    PaymentGatewaySettings.CardRotationMode.PRIORITY: "📶 ترتیب اولویت و سرریز سقف روزانه",
    PaymentGatewaySettings.CardRotationMode.RANDOM: "🎲 انتخاب تصادفی بین کارت‌های مجاز",
}


@dataclass(frozen=True, slots=True)
class C2CReviewResult:
    submission: CardToCardSubmission
    changed: bool
    new_wallet_balance: Decimal | None = None


def _c2c_environment() -> str:
    return "live" if settings.SHOP_ENVIRONMENT == "production" else "sandbox"


def local_day_start(now: datetime | None = None) -> datetime:
    ref = timezone.now() if now is None else now
    tz = timezone.get_current_timezone()
    local_today = timezone.localdate(ref)
    return timezone.make_aware(datetime.combine(local_today, time.min), tz)


def cards_with_today_usage(qs=None, *, now: datetime | None = None):
    """Annotate DestinationBankCard rows with today's submitted + approved Toman total and count (no Cartesian joins)."""
    base_qs = DestinationBankCard.objects.all() if qs is None else qs
    today_start = local_day_start(now)
    counted_statuses = (
        CardToCardSubmission.Status.PENDING_REVIEW,
        CardToCardSubmission.Status.APPROVED,
    )
    today_filter = Q(submitted_at__gte=today_start) | Q(submitted_at__isnull=True, created_at__gte=today_start)

    used_sq = (
        CardToCardSubmission.objects.filter(
            destination_card_id=OuterRef("pk"),
            status__in=counted_statuses,
        )
        .filter(today_filter)
        .order_by()
        .values("destination_card_id")
        .annotate(total=Sum("amount_toman"))
        .values("total")
    )
    cnt_sq = (
        CardToCardSubmission.objects.filter(
            destination_card_id=OuterRef("pk"),
            status__in=counted_statuses,
        )
        .filter(today_filter)
        .order_by()
        .values("destination_card_id")
        .annotate(cnt=Count("pk"))
        .values("cnt")
    )
    return base_qs.annotate(
        today_used_toman=Coalesce(Subquery(used_sq), _ZERO, output_field=_DEC_FIELD),
        today_tx_count=Coalesce(Subquery(cnt_sq), 0),
    )


def card_remaining_daily_capacity(card: DestinationBankCard) -> Decimal | None:
    """Return remaining Toman capacity today, or None when daily_limit_toman == 0 (unlimited)."""
    limit = Decimal(card.daily_limit_toman or 0)
    if limit <= 0:
        return None
    used = Decimal(getattr(card, "today_used_toman", 0) or 0)
    return max(_ZERO, limit - used)


def is_card_eligible_for_amount(card: DestinationBankCard, amount_toman: int | Decimal) -> bool:
    if not card.is_active or card.archived_at is not None:
        return False
    rem = card_remaining_daily_capacity(card)
    if rem is None:
        return True
    return rem >= Decimal(amount_toman)


def has_eligible_card_to_card_card(
    amount_toman: int | Decimal = 1,
    *,
    cfg=None,
) -> bool:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if not cfg.card_to_card_enabled:
        return False
    needed = max(Decimal(1), Decimal(amount_toman))
    active_cards = list(cards_with_today_usage(DestinationBankCard.objects.active()).order_by("sort_order", "pk"))
    return any(is_card_eligible_for_amount(c, needed) for c in active_cards)


def pending_c2c_submissions_queryset():
    return (
        CardToCardSubmission.objects.select_related("customer", "order", "wallet_topup", "destination_card")
        .filter(status=CardToCardSubmission.Status.PENDING_REVIEW)
        .order_by("submitted_at", "pk")
    )


def authorized_c2c_operator_chat_ids() -> list[int]:
    return authorized_chat_ids_for_scope(SCOPE_C2C_REVIEW)


def select_destination_card_for_amount(
    amount_toman: int | Decimal,
    *,
    rotation_mode: str | None = None,
    selector=secret_choice,
) -> DestinationBankCard:
    """Pick the best active destination bank card according to daily limit & rotation strategy."""
    needed = Decimal(amount_toman)
    if needed <= 0:
        raise ValidationError("مبلغ کارت‌به‌کارت باید بزرگ‌تر از صفر باشد.")

    active_cards = list(cards_with_today_usage(DestinationBankCard.objects.active()).order_by("sort_order", "pk"))
    if not active_cards:
        raise ValidationError("در حال حاضر شماره‌کارت فعالی برای پرداخت کارت‌به‌کارت ثبت نشده است.")

    eligible = [c for c in active_cards if is_card_eligible_for_amount(c, needed)]
    if not eligible:
        raise ValidationError(
            "ظرفیت دریافت روزانهٔ شماره‌کارت‌های بانکی برای این مبلغ تکمیل شده است. "
            "لطفاً از سایر روش‌های پرداخت استفاده کنید یا با پشتیبانی تماس بگیرید."
        )

    mode = rotation_mode or get_gateway_runtime_config().card_to_card_rotation_mode
    if mode == PaymentGatewaySettings.CardRotationMode.PRIORITY:
        chosen = eligible[0]
    elif mode == PaymentGatewaySettings.CardRotationMode.RANDOM:
        chosen = selector(eligible) if len(eligible) > 1 else eligible[0]
    else:
        # Round-Robin: cards never assigned come first, then oldest last_assigned_at, then sort_order, pk.
        epoch = datetime(1970, 1, 1, tzinfo=timezone.get_current_timezone())
        eligible.sort(
            key=lambda c: (
                c.last_assigned_at is not None,
                c.last_assigned_at or epoch,
                c.sort_order,
                c.pk,
            )
        )
        chosen = eligible[0]

    locked = DestinationBankCard.objects.select_for_update().get(pk=chosen.pk)
    locked.last_assigned_at = timezone.now()
    locked.save(update_fields=["last_assigned_at", "updated_at"])
    # Preserve annotated metrics on returned instance for immediate UI display if needed.
    locked.today_used_toman = getattr(chosen, "today_used_toman", _ZERO)
    locked.today_tx_count = getattr(chosen, "today_tx_count", 0)
    return locked


def _parse_non_negative_toman(raw_value, *, field_label: str) -> Decimal:
    if isinstance(raw_value, Decimal):
        val = raw_value
    elif isinstance(raw_value, int) and not isinstance(raw_value, bool):
        val = Decimal(raw_value)
    elif isinstance(raw_value, str):
        cleaned = raw_value.translate(_DIGIT_MAP)
        for sep in (",", "٬", "،", "_", " ", "\u200c"):
            cleaned = cleaned.replace(sep, "")
        cleaned = cleaned.strip()
        if not cleaned:
            val = _ZERO
        elif not re.fullmatch(r"[0-9]{1,15}", cleaned):
            raise ValidationError(f"{field_label} باید یک عدد صحیح نامنفی به تومان باشد (۰ برای نامحدود).")
        else:
            val = Decimal(cleaned)
    else:
        raise ValidationError(f"{field_label} معتبر نیست.")
    if val < 0 or val > Decimal("999999999999999"):
        raise ValidationError(f"{field_label} خارج از بازهٔ مجاز است.")
    return val


@transaction.atomic
def create_destination_bank_card(
    *,
    card_number: str,
    bank_name: str,
    holder_name: str,
    daily_limit_toman=0,
    sheba_number: str = "",
    sort_order: int = 0,
) -> DestinationBankCard:
    norm_card = normalize_bank_card_number(card_number)
    limit_val = _parse_non_negative_toman(daily_limit_toman, field_label="سقف روزانه")
    existing = DestinationBankCard.objects.select_for_update().filter(card_number=norm_card).first()
    if existing is not None:
        if existing.archived_at is not None:
            existing.bank_name = bank_name
            existing.holder_name = holder_name
            existing.daily_limit_toman = limit_val
            existing.sheba_number = normalize_sheba_number(sheba_number)
            existing.sort_order = max(0, int(sort_order or 0))
            existing.archived_at = None
            existing.is_active = True
            existing.full_clean()
            existing.save()
            return existing
        raise ValidationError("این شماره کارت قبلاً در سیستم ثبت شده است.")

    card = DestinationBankCard(
        bank_name=bank_name,
        card_number=norm_card,
        sheba_number=sheba_number,
        holder_name=holder_name,
        daily_limit_toman=limit_val,
        sort_order=max(0, int(sort_order or 0)),
        is_active=True,
    )
    card.full_clean()
    card.save()
    return card


@transaction.atomic
def toggle_destination_bank_card(card_id: int) -> DestinationBankCard:
    card = DestinationBankCard.objects.select_for_update().filter(pk=card_id).first()
    if card is None:
        raise ValidationError("شماره کارت مورد نظر یافت نشد.")
    if card.archived_at is not None:
        card.archived_at = None
        card.is_active = True
    else:
        card.is_active = not card.is_active
    card.save(update_fields=["is_active", "archived_at", "updated_at"])
    return card


@transaction.atomic
def update_destination_card_daily_limit(card_id: int, raw_limit) -> DestinationBankCard:
    card = DestinationBankCard.objects.select_for_update().filter(pk=card_id).first()
    if card is None:
        raise ValidationError("شماره کارت مورد نظر یافت نشد.")
    card.daily_limit_toman = _parse_non_negative_toman(raw_limit, field_label="سقف دریافت روزانه")
    card.full_clean()
    card.save(update_fields=["daily_limit_toman", "updated_at"])
    return card


@transaction.atomic
def archive_destination_bank_card(card_id: int) -> DestinationBankCard:
    card = DestinationBankCard.objects.select_for_update().filter(pk=card_id).first()
    if card is None:
        raise ValidationError("شماره کارت مورد نظر یافت نشد.")
    card.is_active = False
    card.archived_at = timezone.now()
    card.save(update_fields=["is_active", "archived_at", "updated_at"])
    return card


@transaction.atomic
def restore_destination_bank_card(card_id: int) -> DestinationBankCard:
    card = DestinationBankCard.objects.select_for_update().filter(pk=card_id).first()
    if card is None:
        raise ValidationError("شماره کارت مورد نظر یافت نشد.")
    card.archived_at = None
    card.is_active = True
    card.save(update_fields=["is_active", "archived_at", "updated_at"])
    return card


@transaction.atomic
def cycle_card_to_card_rotation_mode() -> PaymentGatewaySettings:
    order_modes = [
        PaymentGatewaySettings.CardRotationMode.ROUND_ROBIN,
        PaymentGatewaySettings.CardRotationMode.PRIORITY,
        PaymentGatewaySettings.CardRotationMode.RANDOM,
    ]
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    try:
        idx = order_modes.index(obj.card_to_card_rotation_mode)
    except ValueError:
        idx = -1
    obj.card_to_card_rotation_mode = order_modes[(idx + 1) % len(order_modes)]
    obj.save(update_fields=["card_to_card_rotation_mode", "updated_at"])
    return obj


@transaction.atomic
def set_card_to_card_instructions(raw_text: str) -> PaymentGatewaySettings:
    cleaned = (raw_text or "").strip()
    if cleaned in ("-", "حذف", "خالی", "none", "clear"):
        cleaned = ""
    if len(cleaned) > 500:
        raise ValidationError("متن راهنمای کارت‌به‌کارت حداکثر ۵۰۰ نویسه می‌تواند باشد.")
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    obj.card_to_card_instructions = cleaned
    obj.save(update_fields=["card_to_card_instructions", "updated_at"])
    return obj


@observe("checkout.c2c.order_start", expected=(ValidationError,))
@transaction.atomic
def start_order_card_to_card_checkout(
    *,
    customer: Customer,
    plan_id: int,
    quoted_price: int | Decimal | None = None,
    quantity: int = 1,
    discount_code: str | None = None,
    customer_input: str = "",
    terms_accepted: bool = False,
    selector=secret_choice,
) -> CardToCardSubmission:
    """Atomically reserve inventory and assign an eligible destination card for Card-to-Card order payment."""
    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    assert_new_sales_allowed()

    cfg = get_gateway_runtime_config()
    if not cfg.card_to_card_enabled:
        raise ValidationError("روش پرداخت کارت‌به‌کارت در حال حاضر غیرفعال است.")

    qty = clean_order_quantity(quantity)
    plan = ProductPlan.objects.sellable().select_related("product").filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("این پلن در حال حاضر قابل خرید نیست.")
    live_toman_price = resolve_plan_toman_price(plan)
    if quoted_price is not None and live_toman_price != Decimal(quoted_price):
        raise ValidationError("قیمت این پلن تغییر کرده است. لطفاً دوباره جزئیات پلن را مشاهده کنید.")

    cleaned_input = clean_customer_account_input(customer_input, required=plan.requires_customer_input)
    from .reservations import validate_pre_purchase_terms_acceptance

    validate_pre_purchase_terms_acceptance(
        required=plan.product.require_terms_acceptance,
        terms_text=plan.product.account_terms_text,
        terms_accepted=bool(terms_accepted),
    )
    normalized_code = normalize_discount_code(discount_code) if discount_code else ""
    now = timezone.now()

    reusable = (
        CardToCardSubmission.objects.select_related("order", "destination_card", "customer")
        .filter(
            customer=fresh_customer,
            target_kind=CardToCardSubmission.TargetKind.ORDER,
            status=CardToCardSubmission.Status.AWAITING_RECEIPT,
            order__plan_id=plan.pk,
            order__quantity=qty,
            order__unit_price_snapshot=live_toman_price,
            order__discount_code_text=normalized_code,
            order__customer_input=cleaned_input,
            order__status=Order.Status.PENDING,
            order__payment_unknown=False,
            order__reserved_until__gt=now + timedelta(minutes=2),
            destination_card__is_active=True,
            destination_card__archived_at__isnull=True,
        )
        .order_by("-pk")
        .first()
    )
    if reusable is not None:
        from .phone_verification import assert_customer_phone_verified_for_payment

        assert_customer_phone_verified_for_payment(
            customer=fresh_customer,
            channel_kind="card_to_card",
            amount_toman=reusable.amount_toman,
            cfg=cfg,
        )
        return reusable

    from .phone_verification import assert_customer_phone_verified_for_payment, estimate_plan_payable_toman

    payable_toman = estimate_plan_payable_toman(
        customer=fresh_customer,
        plan=plan,
        quantity=qty,
        discount_code=normalized_code or None,
    )
    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="card_to_card",
        amount_toman=payable_toman,
        cfg=cfg,
    )

    order = start_purchase(
        customer=fresh_customer,
        plan=plan,
        attempt_key=f"c2c-{uuid4().hex}",
        quantity=qty,
        discount_code=normalized_code or None,
        customer_input=cleaned_input,
        terms_accepted=terms_accepted,
    )
    if order.amount <= 0:
        raise ValidationError("سفارش رایگان نیاز به کارت‌به‌کارت ندارد؛ از دکمهٔ دریافت رایگان استفاده کنید.")

    card = select_destination_card_for_amount(
        order.amount,
        rotation_mode=cfg.card_to_card_rotation_mode,
        selector=selector,
    )
    submission = CardToCardSubmission.objects.create(
        number=f"C2C-{uuid4().hex[:10].upper()}",
        customer=fresh_customer,
        target_kind=CardToCardSubmission.TargetKind.ORDER,
        order=order,
        destination_card=card,
        card_number_snapshot=card.card_number,
        bank_name_snapshot=card.bank_name,
        holder_name_snapshot=card.holder_name,
        sheba_number_snapshot=card.sheba_number,
        amount_toman=order.amount,
        status=CardToCardSubmission.Status.AWAITING_RECEIPT,
    )
    submission.customer = fresh_customer
    submission.order = order
    submission.destination_card = card
    return submission


@observe("wallet.topup.c2c_start", expected=(ValidationError,))
@transaction.atomic
def start_topup_card_to_card_checkout(
    *,
    customer: Customer,
    amount,
    selector=secret_choice,
) -> CardToCardSubmission:
    """Create or reuse a Card-to-Card wallet top-up request with smart destination card assignment."""
    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    storefront_cfg = get_storefront_config()
    assert_new_sales_allowed(storefront_cfg=storefront_cfg)

    if not storefront_cfg.store_credit_enabled:
        raise WalletDisabled()
    cfg = get_gateway_runtime_config()
    if not cfg.card_to_card_enabled:
        raise ValidationError("شارژ کیف‌پول از طریق کارت‌به‌کارت در حال حاضر غیرفعال است.")

    credit_amount = clean_topup_toman_amount(amount)
    from .phone_verification import assert_customer_phone_verified_for_payment

    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="card_to_card",
        amount_toman=credit_amount,
        cfg=cfg,
    )
    recent_cutoff = timezone.now() - TOPUP_REUSE_TTL

    reusable = (
        CardToCardSubmission.objects.select_related("wallet_topup", "destination_card", "customer")
        .filter(
            customer=fresh_customer,
            target_kind=CardToCardSubmission.TargetKind.TOPUP,
            status=CardToCardSubmission.Status.AWAITING_RECEIPT,
            amount_toman=credit_amount,
            created_at__gt=recent_cutoff,
            wallet_topup__status=WalletTopUp.Status.CREATED,
            destination_card__is_active=True,
            destination_card__archived_at__isnull=True,
        )
        .order_by("-pk")
        .first()
    )
    if reusable is not None:
        return reusable

    card = select_destination_card_for_amount(
        credit_amount,
        rotation_mode=cfg.card_to_card_rotation_mode,
        selector=selector,
    )
    topup = WalletTopUp.objects.create(
        customer=fresh_customer,
        number=f"WT-{uuid4().hex[:14].upper()}",
        credit_amount=credit_amount,
        credit_unit=TOMAN_UNIT,
        channel=PaymentAttempt.Channel.TELEGRAM,
        provider="card_to_card",
        environment=_c2c_environment(),
        merchant_account=f"card:{card.pk}",
        expected_amount=credit_amount,
        expected_unit=TOMAN_UNIT,
        status=WalletTopUp.Status.CREATED,
    )
    submission = CardToCardSubmission.objects.create(
        number=f"C2C-{uuid4().hex[:10].upper()}",
        customer=fresh_customer,
        target_kind=CardToCardSubmission.TargetKind.TOPUP,
        wallet_topup=topup,
        destination_card=card,
        card_number_snapshot=card.card_number,
        bank_name_snapshot=card.bank_name,
        holder_name_snapshot=card.holder_name,
        sheba_number_snapshot=card.sheba_number,
        amount_toman=credit_amount,
        status=CardToCardSubmission.Status.AWAITING_RECEIPT,
    )
    submission.customer = fresh_customer
    submission.wallet_topup = topup
    submission.destination_card = card
    return submission


@transaction.atomic
def cancel_awaiting_c2c_submission(*, customer: Customer, submission_id: int) -> CardToCardSubmission:
    """Allow buyer to cancel an unsubmitted C2C checkout and immediately release reserved stock."""
    sub = (
        CardToCardSubmission.objects.select_for_update()
        .filter(pk=submission_id, customer_id=customer.pk)
        .first()
    )
    if sub is None:
        raise ValidationError("درخواست کارت‌به‌کارت مورد نظر یافت نشد.")
    if sub.status != CardToCardSubmission.Status.AWAITING_RECEIPT:
        raise ValidationError("این درخواست پس از ارسال رسید قابل لغو مستقیم نیست و توسط اپراتور بررسی می‌شود.")

    if sub.target_kind == CardToCardSubmission.TargetKind.ORDER and sub.order_id is not None:
        order = Order.objects.select_for_update().get(pk=sub.order_id)
        if order.status == Order.Status.PENDING and not order.payment_unknown:
            cancel_purchase(customer=customer, order_id=order.pk)
    elif sub.target_kind == CardToCardSubmission.TargetKind.TOPUP and sub.wallet_topup_id is not None:
        topup = WalletTopUp.objects.select_for_update().get(pk=sub.wallet_topup_id)
        if topup.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
            topup.status = WalletTopUp.Status.FAILED
            topup.reason = "customer_cancelled"
            topup.save(update_fields=["status", "reason", "updated_at"])

    sub.status = CardToCardSubmission.Status.CANCELLED
    sub.save(update_fields=["status", "updated_at"])
    return CardToCardSubmission.objects.select_related(
        "customer", "order", "wallet_topup", "destination_card"
    ).get(pk=sub.pk)


@observe("checkout.c2c.submit_receipt", expected=(ValidationError,))
def submit_card_to_card_receipt(
    *,
    customer: Customer,
    submission_id: int,
    tracking_code: str = "",
    photo_file_id: str = "",
    customer_note: str = "",
) -> CardToCardSubmission:
    """Record buyer's receipt photo and/or tracking code and freeze order reservation until operator review."""
    clean_photo = (photo_file_id or "").strip()[:255]
    clean_tracking = " ".join((tracking_code or "").translate(_DIGIT_MAP).split())[:160]
    clean_note = (customer_note or "").strip()[:600]

    if not clean_photo and not clean_tracking:
        raise ValidationError("لطفاً عکس رسید واریز یا کد پیگیری / مشخصات تراکنش را ارسال کنید.")
    if not clean_photo and len(clean_tracking) < 4:
        raise ValidationError("کد پیگیری یا توضیح رسید باید حداقل ۴ نویسه باشد (یا تصویر رسید را ارسال کنید).")

    expired_order_error = False
    with transaction.atomic():
        locked_customer = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
        assert_customer_not_banned(locked_customer)

        sub = (
            CardToCardSubmission.objects.select_for_update()
            .filter(pk=submission_id, customer_id=locked_customer.pk)
            .first()
        )
        if sub is None:
            raise ValidationError("درخواست کارت‌به‌کارت مورد نظر یافت نشد.")
        if sub.status == CardToCardSubmission.Status.PENDING_REVIEW:
            raise ValidationError("رسید شما قبلاً دریافت شده و در صف تأیید اپراتور قرار دارد.")
        if sub.status == CardToCardSubmission.Status.APPROVED:
            raise ValidationError("این پرداخت قبلاً تأیید و تکمیل شده است.")
        if sub.status != CardToCardSubmission.Status.AWAITING_RECEIPT:
            raise ValidationError("این درخواست منقضی یا لغو شده است. لطفاً درخواست جدید ثبت کنید.")

        now = timezone.now()
        if sub.target_kind == CardToCardSubmission.TargetKind.ORDER:
            order = Order.objects.select_for_update().get(pk=sub.order_id)
            if (
                order.status != Order.Status.PENDING
                or not order.reserved_until
                or order.reserved_until <= now
                or order.payment_unknown
                or order.payment_attempts.exclude(status=PaymentAttempt.Status.FAILED).exists()
            ):
                if order.status == Order.Status.PENDING and not order.payment_unknown and order.reserved_until and order.reserved_until <= now:
                    _release(order, "expire")
                sub.status = CardToCardSubmission.Status.CANCELLED
                sub.save(update_fields=["status", "updated_at"])
                expired_order_error = True
            else:
                PaymentAttempt.objects.create(
                    order=order,
                    attempt_key=f"c2c-sub-{sub.pk}",
                    channel=PaymentAttempt.Channel.TELEGRAM,
                    provider="card_to_card",
                    environment=_c2c_environment(),
                    merchant_account=f"card:{sub.destination_card_id}",
                    expected_amount=order.amount,
                    expected_unit=TOMAN_UNIT,
                    provider_reference=sub.number,
                    status=PaymentAttempt.Status.PENDING,
                )
                order.payment_unknown = True
                order.save(update_fields=["payment_unknown"])
        else:
            topup = WalletTopUp.objects.select_for_update().get(pk=sub.wallet_topup_id)
            if topup.status not in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
                sub.status = CardToCardSubmission.Status.CANCELLED
                sub.save(update_fields=["status", "updated_at"])
                raise ValidationError("این درخواست شارژ کیف‌پول دیگر فعال نیست. لطفاً درخواست جدید ثبت کنید.")
            topup.status = WalletTopUp.Status.PENDING
            topup.provider_reference = sub.number
            topup.save(update_fields=["status", "provider_reference", "updated_at"])

        if not expired_order_error:
            sub.tracking_code = clean_tracking
            sub.receipt_photo_file_id = clean_photo
            sub.customer_note = clean_note
            sub.status = CardToCardSubmission.Status.PENDING_REVIEW
            sub.submitted_at = now
            sub.save(
                update_fields=[
                    "tracking_code",
                    "receipt_photo_file_id",
                    "customer_note",
                    "status",
                    "submitted_at",
                    "updated_at",
                ]
            )

    if expired_order_error:
        raise ValidationError("مهلت رزرو این سفارش به پایان رسیده است. لطفاً پلن را دوباره از ویترین باز کنید.")

    return CardToCardSubmission.objects.select_related(
        "customer", "order", "wallet_topup", "destination_card"
    ).get(pk=submission_id)


def _enqueue_buyer_c2c_result_notification(
    *,
    sub: CardToCardSubmission,
    approved: bool,
    order: Order | None = None,
    new_wallet_balance: Decimal | None = None,
) -> None:
    buyer = Customer.objects.get(pk=sub.customer_id)
    if not buyer.telegram_id or buyer.telegram_id <= 0:
        return

    if approved:
        if sub.target_kind == CardToCardSubmission.TargetKind.ORDER and order is not None:
            qty_part = f" × {format_persian_amount(order.quantity)} عدد" if order.quantity > 1 else ""
            if order.is_manual_fulfillment:
                follow_up = "👨‍💻 سفارش شما در صف انجام توسط اپراتور قرار گرفت و نتیجه در همین گفت‌وگو ارسال خواهد شد."
            else:
                follow_up = "📦 سفارش شما در صف تحویل خودکار قرار گرفت و محتوای خرید بلافاصله در همین گفت‌وگو ارسال می‌شود."
            text = (
                f"✅ پرداخت کارت‌به‌کارت شما تأیید شد!\n"
                f"شمارهٔ پیگیری · {sub.number}\n"
                f"شمارهٔ سفارش · {order.number}\n"
                f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}{qty_part}\n"
                f"مبلغ تأییدشده · {format_persian_amount(sub.amount_toman)} {TOMAN_UNIT}\n\n"
                f"{follow_up}"
            )
        else:
            bal_val = confirmed_toman_balance(buyer.pk) if new_wallet_balance is None else new_wallet_balance
            text = (
                f"✅ پرداخت کارت‌به‌کارت شارژ کیف‌پول شما تأیید شد!\n"
                f"شمارهٔ پیگیری · {sub.number}\n"
                f"مبلغ افزوده‌شده · {format_persian_amount(sub.amount_toman)} {TOMAN_UNIT}\n"
                f"👛 موجودی فعلی کیف‌پول · {format_persian_amount(bal_val)} {TOMAN_UNIT}"
            )
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:c2c_approved:{sub.pk}",
            defaults={
                "kind": CustomerNotification.Kind.C2C_APPROVED,
                "customer": buyer,
                "chat_id": buyer.telegram_id,
                "order": order,
                "text": text,
            },
        )
    else:
        target_label = (
            f"سفارش {order.number} ({' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())})"
            if (sub.target_kind == CardToCardSubmission.TargetKind.ORDER and order is not None)
            else f"شارژ کیف‌پول ({format_persian_amount(sub.amount_toman)} {TOMAN_UNIT})"
        )
        text = (
            f"❌ رسید پرداخت کارت‌به‌کارت شما تأیید نشد\n"
            f"شمارهٔ پیگیری · {sub.number}\n"
            f"مربوط به · {target_label}\n"
            f"مبلغ · {format_persian_amount(sub.amount_toman)} {TOMAN_UNIT}\n"
            f"📝 علت اعلام‌شده توسط اپراتور:\n{sub.rejection_reason}\n\n"
            f"💡 در صورت نیاز به پیگیری یا ارسال مجدد مدارک، می‌توانید از بخش پشتیبانی تیکت ثبت کنید."
        )
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:c2c_rejected:{sub.pk}",
            defaults={
                "kind": CustomerNotification.Kind.C2C_REJECTED,
                "customer": buyer,
                "chat_id": buyer.telegram_id,
                "order": order,
                "text": text,
            },
        )


@observe("checkout.c2c.approve", expected=(ValidationError,))
@transaction.atomic
def approve_card_to_card_submission(
    *,
    submission_id: int,
    actor_staff=None,
    actor_telegram_id: int | None = None,
) -> C2CReviewResult:
    """Idempotent 1-click operator approval for either an Order or a WalletTopUp C2C submission."""
    sub = CardToCardSubmission.objects.select_for_update().filter(pk=submission_id).first()
    if sub is None:
        raise ValidationError("رسید پرداخت کارت‌به‌کارت مورد نظر یافت نشد.")

    if sub.status == CardToCardSubmission.Status.APPROVED:
        loaded = CardToCardSubmission.objects.select_related(
            "customer", "order", "wallet_topup", "destination_card", "reviewed_by_staff"
        ).get(pk=sub.pk)
        bal = confirmed_toman_balance(sub.customer_id) if sub.target_kind == CardToCardSubmission.TargetKind.TOPUP else None
        return C2CReviewResult(submission=loaded, changed=False, new_wallet_balance=bal)

    if sub.status != CardToCardSubmission.Status.PENDING_REVIEW:
        raise ValidationError(f"این رسید در وضعیت «{sub.get_status_display()}» است و قابل تأیید نیست.")

    now = timezone.now()
    new_balance: Decimal | None = None
    settled_order: Order | None = None

    if sub.target_kind == CardToCardSubmission.TargetKind.ORDER:
        order = Order.objects.select_for_update().get(pk=sub.order_id)
        attempt = (
            order.payment_attempts.select_for_update()
            .filter(provider="card_to_card")
            .order_by("-pk")
            .first()
        )
        if attempt is None:
            raise ValidationError("رکورد تلاش پرداخت کارت‌به‌کارت برای این سفارش یافت نشد.")

        if order.status != Order.Status.CONFIRMED:
            if order.status != Order.Status.PENDING:
                raise ValidationError(f"سفارش مرتبط در وضعیت «{order.get_status_display()}» است و قابل تأیید نیست.")
            # Extend reservation window while holding the row lock so _record_verified accepts late operator reviews.
            if not order.reserved_until or order.reserved_until <= now:
                order.reserved_until = now + timedelta(minutes=5)
                order.save(update_fields=["reserved_until"])

            tx_ref = sub.number
            bank_ref = (sub.tracking_code or sub.number)[:160]
            scope = [attempt.provider, attempt.environment, attempt.merchant_account, tx_ref]
            ledger_ref = "adapter:" + sha256(json.dumps(scope, ensure_ascii=True).encode()).hexdigest()
            payment = VerifiedPayment(
                order_id=order.pk,
                customer_id=order.customer_id,
                reference=ledger_ref,
                amount=order.amount,
                unit=order.unit,
                settled_amount=Decimal(int(order.amount)),
                settled_unit=TOMAN_UNIT,
                settled_at=now,
            )
            receipt = _record_verified(
                order,
                payment,
                attempt=attempt,
                transaction_reference=tx_ref,
                bank_reference=bank_ref,
            )
            if receipt.outcome != PaymentReceipt.Outcome.APPLIED or order.status != Order.Status.CONFIRMED:
                raise ValidationError(
                    f"امکان نهایی‌سازی خودکار سفارش وجود ندارد (علت بررسی مالی: {receipt.reason or 'نامشخص'})."
                )
            attempt.status = PaymentAttempt.Status.CONFIRMED
            attempt.reason = ""
            attempt.save(update_fields=["status", "reason", "updated_at"])
        settled_order = order
    else:
        topup, new_balance = _apply_paid_wallet_topup(
            topup_id=sub.wallet_topup_id,
            customer_id=sub.customer_id,
            paid_amount=int(sub.amount_toman),
            paid_unit=TOMAN_UNIT,
            transaction_reference=sub.number,
            bank_reference=(sub.tracking_code or sub.number)[:160],
            settled_at=now,
            allow_retry_review=True,
        )
        if topup.status != WalletTopUp.Status.CONFIRMED:
            raise ValidationError(f"خطا در ثبت شارژ کیف‌پول ({topup.reason or topup.status}).")

    sub.status = CardToCardSubmission.Status.APPROVED
    sub.reviewed_at = now
    sub.reviewed_by_staff = (
        actor_staff if (actor_staff is not None and getattr(actor_staff, "is_authenticated", False)) else None
    )
    sub.reviewed_by_telegram_id = actor_telegram_id
    sub.rejection_reason = ""
    sub.save(
        update_fields=[
            "status",
            "reviewed_at",
            "reviewed_by_staff",
            "reviewed_by_telegram_id",
            "rejection_reason",
            "updated_at",
        ]
    )

    _enqueue_buyer_c2c_result_notification(
        sub=sub,
        approved=True,
        order=settled_order,
        new_wallet_balance=new_balance,
    )
    loaded = CardToCardSubmission.objects.select_related(
        "customer", "order", "wallet_topup", "destination_card", "reviewed_by_staff"
    ).get(pk=sub.pk)
    return C2CReviewResult(submission=loaded, changed=True, new_wallet_balance=new_balance)


@observe("checkout.c2c.reject", expected=(ValidationError,))
@transaction.atomic
def reject_card_to_card_submission(
    *,
    submission_id: int,
    reason: str,
    actor_staff=None,
    actor_telegram_id: int | None = None,
) -> C2CReviewResult:
    """Reject a pending C2C receipt with operator reason, release reserved stock, and notify buyer."""
    cleaned_reason = " ".join((reason or "").split())
    if len(cleaned_reason) < 2:
        raise ValidationError("لطفاً علت رد پرداخت را برای اطلاع مشتری وارد کنید (حداقل ۲ نویسه).")
    if len(cleaned_reason) > 400:
        raise ValidationError("متن علت رد پرداخت حداکثر ۴۰۰ نویسه می‌تواند باشد.")

    sub = CardToCardSubmission.objects.select_for_update().filter(pk=submission_id).first()
    if sub is None:
        raise ValidationError("رسید پرداخت کارت‌به‌کارت مورد نظر یافت نشد.")

    if sub.status == CardToCardSubmission.Status.REJECTED:
        loaded = CardToCardSubmission.objects.select_related(
            "customer", "order", "wallet_topup", "destination_card", "reviewed_by_staff"
        ).get(pk=sub.pk)
        return C2CReviewResult(submission=loaded, changed=False)

    if sub.status != CardToCardSubmission.Status.PENDING_REVIEW:
        raise ValidationError(f"این رسید در وضعیت «{sub.get_status_display()}» است و قابل رد کردن نیست.")

    now = timezone.now()
    released_order: Order | None = None

    if sub.target_kind == CardToCardSubmission.TargetKind.ORDER:
        order = Order.objects.select_for_update().get(pk=sub.order_id)
        for att in order.payment_attempts.select_for_update().filter(
            provider="card_to_card",
            status__in=(PaymentAttempt.Status.CREATED, PaymentAttempt.Status.PENDING),
        ):
            att.status = PaymentAttempt.Status.FAILED
            att.reason = "c2c_rejected"
            att.save(update_fields=["status", "reason", "updated_at"])

        if order.status == Order.Status.PENDING:
            if not order.reserved_until or order.reserved_until <= now:
                order.reserved_until = now + timedelta(minutes=1)
                order.save(update_fields=["reserved_until"])
            _release(order, "unpaid" if order.payment_unknown else "cancel")
        released_order = order
    else:
        topup = WalletTopUp.objects.select_for_update().get(pk=sub.wallet_topup_id)
        if topup.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
            topup.status = WalletTopUp.Status.FAILED
            topup.reason = "c2c_rejected"
            topup.save(update_fields=["status", "reason", "updated_at"])

    sub.status = CardToCardSubmission.Status.REJECTED
    sub.rejection_reason = cleaned_reason
    sub.reviewed_at = now
    sub.reviewed_by_staff = (
        actor_staff if (actor_staff is not None and getattr(actor_staff, "is_authenticated", False)) else None
    )
    sub.reviewed_by_telegram_id = actor_telegram_id
    sub.save(
        update_fields=[
            "status",
            "rejection_reason",
            "reviewed_at",
            "reviewed_by_staff",
            "reviewed_by_telegram_id",
            "updated_at",
        ]
    )

    _enqueue_buyer_c2c_result_notification(
        sub=sub,
        approved=False,
        order=released_order,
    )
    loaded = CardToCardSubmission.objects.select_related(
        "customer", "order", "wallet_topup", "destination_card", "reviewed_by_staff"
    ).get(pk=sub.pk)
    return C2CReviewResult(submission=loaded, changed=True)
