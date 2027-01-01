"""Shared customer ban moderation, 4-tier spend-based VIP ladder, and personal permanent/temporary discount engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, DecimalField, F, Func, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import formats, timezone

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from .models import Customer, CustomerNotification, Order, OrderSettlement, VipProgramSettings


_ZERO = Decimal(0)
_DEC_FIELD = DecimalField(max_digits=24, decimal_places=0)
_PERSIAN_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


def format_persian_amount(value: Decimal | int) -> str:
    return format(int(value), ",d").translate(_PERSIAN_DIGITS)

TIER_METADATA: dict[str, tuple[str, str]] = {
    "none": ("⚪ کاربر عادی", "عادی"),
    "bronze": ("🥉 سطح برنزی", "برنزی"),
    "silver": ("🥈 سطح نقره‌ای", "نقره‌ای"),
    "gold": ("🥇 سطح طلایی", "طلایی"),
    "diamond": ("💎 سطح الماسی", "الماسی"),
    "partner": ("🤝 همکار / نماینده ویژه", "همکار"),
    "personal": ("🎁 تخفیف اختصاصی مدیریت", "اختصاصی"),
}


class CustomerBannedError(ValidationError):
    """Raised whenever a currently banned customer attempts to purchase, top up, or open tickets."""


@dataclass(frozen=True, slots=True)
class VipRuntimeConfig:
    vip_tiers_enabled: bool = False
    bronze_min_spend_toman: Decimal = Decimal(1_000_000)
    bronze_discount_percent: int = 3
    silver_min_spend_toman: Decimal = Decimal(3_000_000)
    silver_discount_percent: int = 6
    gold_min_spend_toman: Decimal = Decimal(10_000_000)
    gold_discount_percent: int = 10
    diamond_min_spend_toman: Decimal = Decimal(25_000_000)
    diamond_discount_percent: int = 15
    partner_discount_percent: int = 20
    allow_stacking_with_coupon: bool = True


@dataclass(frozen=True, slots=True)
class CustomerVipProfile:
    net_spend_toman: Decimal
    tier_key: str  # "none" | "bronze" | "silver" | "gold" | "diamond" | "partner"
    tier_label: str
    is_manual_tier: bool
    tier_discount_percent: int
    personal_discount_percent: int
    personal_discount_expires_at: datetime | None
    personal_discount_note: str
    effective_discount_percent: int
    effective_source_key: str  # tier_key or "personal" or ""
    effective_source_label: str
    next_tier_key: str
    next_tier_label: str
    next_tier_percent: int
    remaining_to_next_tier_toman: Decimal | None
    allow_stacking_with_coupon: bool


@dataclass(frozen=True, slots=True)
class AutomaticVipQuote:
    source_key: str
    source_label: str
    percent: int
    base_price: Decimal
    discount_amount: Decimal
    price_after_vip: Decimal
    allow_stacking_with_coupon: bool


def get_vip_runtime_config() -> VipRuntimeConfig:
    row = VipProgramSettings.objects.filter(pk=1).first()
    if row is None:
        return VipRuntimeConfig()
    return VipRuntimeConfig(
        vip_tiers_enabled=bool(row.vip_tiers_enabled),
        bronze_min_spend_toman=Decimal(row.bronze_min_spend_toman),
        bronze_discount_percent=int(row.bronze_discount_percent),
        silver_min_spend_toman=Decimal(row.silver_min_spend_toman),
        silver_discount_percent=int(row.silver_discount_percent),
        gold_min_spend_toman=Decimal(row.gold_min_spend_toman),
        gold_discount_percent=int(row.gold_discount_percent),
        diamond_min_spend_toman=Decimal(row.diamond_min_spend_toman),
        diamond_discount_percent=int(row.diamond_discount_percent),
        partner_discount_percent=int(row.partner_discount_percent),
        allow_stacking_with_coupon=bool(row.allow_stacking_with_coupon),
    )


def get_or_create_vip_settings_for_update() -> VipProgramSettings:
    obj = VipProgramSettings.objects.select_for_update().filter(pk=1).first()
    if obj is None:
        try:
            with transaction.atomic():
                obj = VipProgramSettings.objects.create(pk=1)
        except IntegrityError:
            pass
        obj = VipProgramSettings.objects.select_for_update().get(pk=1)
    return obj


def active_banned_customers_q(now=None) -> Q:
    current = timezone.now() if now is None else now
    admin_ids = [int(tid) for tid in settings.BOT_ADMIN_IDS if int(tid) > 0]
    q = Q(is_banned=True) & (Q(banned_until__isnull=True) | Q(banned_until__gt=current))
    if admin_ids:
        q &= ~Q(telegram_id__in=admin_ids)
    return q


def format_customer_ban_message(customer: Customer, *, now=None) -> str:
    current = timezone.now() if now is None else now
    if not customer.is_currently_banned(now=current):
        return ""
    lines = ["🚫 دسترسی حساب کاربری شما به این فروشگاه مسدود شده است."]
    if customer.ban_reason:
        lines.append(f"علت اعلام‌شده · {customer.ban_reason}")
    if customer.banned_until is not None:
        until_str = formats.date_format(timezone.localtime(customer.banned_until), "DATETIME_FORMAT")
        lines.append(f"مدت مسدودیت · موقت تا {until_str}")
    else:
        lines.append("نوع مسدودیت · دائمی")
    lines.append("\nدر صورت نیاز به پیگیری، با پشتیبانی فروشگاه تماس بگیرید.")
    return "\n".join(lines)


def assert_customer_not_banned(customer: Customer | None, *, now=None) -> None:
    if customer is None:
        return
    msg = format_customer_ban_message(customer, now=now)
    if msg:
        raise CustomerBannedError(msg)


def get_customer_ban_notice_by_telegram_id(telegram_id: int) -> str:
    if type(telegram_id) is not int or telegram_id <= 0 or telegram_id in settings.BOT_ADMIN_IDS:
        return ""
    customer = (
        Customer.objects.only("id", "telegram_id", "is_banned", "ban_reason", "banned_until")
        .filter(telegram_id=telegram_id, is_banned=True)
        .first()
    )
    if customer is None:
        return ""
    return format_customer_ban_message(customer)


def _net_order_toman_expr(refunded_sq):
    net_native = F("amount") - Coalesce(Subquery(refunded_sq), _ZERO, output_field=_DEC_FIELD)
    fx_rate = Coalesce(F("exchange_rate_toman_snapshot"), Value(Decimal(90_000)), output_field=_DEC_FIELD)
    usd_to_toman = Func(
        (net_native * fx_rate) / Value(Decimal(100)),
        Value(0),
        function="ROUND",
        output_field=_DEC_FIELD,
    )
    return Case(
        When(unit=USD_CENTS_UNIT, then=usd_to_toman),
        default=net_native,
        output_field=_DEC_FIELD,
    )


def customer_net_confirmed_spend_subquery():
    """Correlated Subquery returning net confirmed Toman spend (including USD orders converted at snapshot FX) for OuterRef('pk')."""
    refunded_sq = (
        OrderSettlement.objects.filter(order_id=OuterRef("pk"))
        .values("refunded_amount")[:1]
    )
    return (
        Order.objects.filter(
            customer_id=OuterRef("pk"),
            status=Order.Status.CONFIRMED,
            unit__in=(TOMAN_UNIT, USD_CENTS_UNIT),
        )
        .order_by()
        .values("customer_id")
        .annotate(
            net_total=Sum(
                _net_order_toman_expr(refunded_sq),
                output_field=_DEC_FIELD,
            )
        )
        .values("net_total")
    )


def get_customer_net_confirmed_spend_toman(customer_id: int) -> Decimal:
    refunded_sq = (
        OrderSettlement.objects.filter(order_id=OuterRef("pk"))
        .values("refunded_amount")[:1]
    )
    agg = Order.objects.filter(
        customer_id=customer_id,
        status=Order.Status.CONFIRMED,
        unit__in=(TOMAN_UNIT, USD_CENTS_UNIT),
    ).aggregate(
        net=Coalesce(
            Sum(
                _net_order_toman_expr(refunded_sq),
                output_field=_DEC_FIELD,
            ),
            _ZERO,
            output_field=_DEC_FIELD,
        )
    )
    return max(_ZERO, Decimal(agg["net"] or 0))


def _tier_ladder(cfg: VipRuntimeConfig) -> tuple[tuple[str, Decimal, int], ...]:
    return (
        ("bronze", cfg.bronze_min_spend_toman, cfg.bronze_discount_percent),
        ("silver", cfg.silver_min_spend_toman, cfg.silver_discount_percent),
        ("gold", cfg.gold_min_spend_toman, cfg.gold_discount_percent),
        ("diamond", cfg.diamond_min_spend_toman, cfg.diamond_discount_percent),
    )


def _percent_for_manual_tier(tier_key: str, cfg: VipRuntimeConfig) -> int:
    return {
        "none": 0,
        "bronze": cfg.bronze_discount_percent,
        "silver": cfg.silver_discount_percent,
        "gold": cfg.gold_discount_percent,
        "diamond": cfg.diamond_discount_percent,
        "partner": cfg.partner_discount_percent,
    }.get(tier_key, 0)


def resolve_customer_vip_profile(
    customer: Customer,
    *,
    cfg: VipRuntimeConfig | None = None,
    precomputed_net_spend: Decimal | None = None,
    now=None,
) -> CustomerVipProfile:
    current = timezone.now() if now is None else now
    runtime = get_vip_runtime_config() if cfg is None else cfg
    net_spend = (
        max(_ZERO, Decimal(precomputed_net_spend))
        if precomputed_net_spend is not None
        else (
            max(_ZERO, Decimal(getattr(customer, "net_spent_toman")))
            if getattr(customer, "net_spent_toman", None) is not None
            else get_customer_net_confirmed_spend_toman(customer.pk)
        )
    )

    ladder = _tier_ladder(runtime)
    manual_mode = customer.manual_vip_tier or Customer.ManualVipTier.AUTO
    is_manual_tier = manual_mode != Customer.ManualVipTier.AUTO
    next_tier_key = ""
    next_tier_label = ""
    next_tier_percent = 0
    remaining_to_next: Decimal | None = None

    if is_manual_tier:
        tier_key = manual_mode if manual_mode in TIER_METADATA else "none"
        tier_pct = _percent_for_manual_tier(tier_key, runtime)
    elif runtime.vip_tiers_enabled:
        tier_key = "none"
        tier_pct = 0
        for key, threshold, pct in ladder:
            if net_spend >= threshold:
                tier_key = key
                tier_pct = pct
            else:
                next_tier_key = key
                next_tier_label = TIER_METADATA[key][0]
                next_tier_percent = pct
                remaining_to_next = max(_ZERO, threshold - net_spend)
                break
    else:
        tier_key = "none"
        tier_pct = 0

    tier_label = TIER_METADATA.get(tier_key, TIER_METADATA["none"])[0]

    # Personal permanent or temporary discount
    raw_personal_pct = int(customer.personal_discount_percent or 0)
    exp = customer.personal_discount_expires_at
    if raw_personal_pct > 0 and (exp is None or exp > current):
        active_personal_pct = min(100, raw_personal_pct)
        active_exp = exp
        active_note = customer.personal_discount_note or ""
    else:
        active_personal_pct = 0
        active_exp = None
        active_note = ""

    if active_personal_pct > tier_pct:
        eff_pct = active_personal_pct
        eff_key = "personal"
        if active_exp is not None:
            exp_date = formats.date_format(timezone.localdate(active_exp), "j F Y")
            eff_lbl = f"🎁 تخفیف اختصاصی شما ({eff_pct}٪ · موقت تا {exp_date})"
        else:
            eff_lbl = f"🎁 تخفیف اختصاصی دائمی شما ({eff_pct}٪)"
    elif tier_pct > 0:
        eff_pct = tier_pct
        eff_key = tier_key
        eff_lbl = f"{tier_label} ({eff_pct}٪)"
    else:
        eff_pct = 0
        eff_key = ""
        eff_lbl = ""

    return CustomerVipProfile(
        net_spend_toman=net_spend,
        tier_key=tier_key,
        tier_label=tier_label,
        is_manual_tier=is_manual_tier,
        tier_discount_percent=tier_pct,
        personal_discount_percent=active_personal_pct,
        personal_discount_expires_at=active_exp,
        personal_discount_note=active_note,
        effective_discount_percent=eff_pct,
        effective_source_key=eff_key,
        effective_source_label=eff_lbl,
        next_tier_key=next_tier_key,
        next_tier_label=next_tier_label,
        next_tier_percent=next_tier_percent,
        remaining_to_next_tier_toman=remaining_to_next,
        allow_stacking_with_coupon=runtime.allow_stacking_with_coupon,
    )


def evaluate_automatic_vip_discount(
    *,
    customer: Customer | None,
    base_price: Decimal,
    cfg: VipRuntimeConfig | None = None,
    now=None,
) -> AutomaticVipQuote:
    whole_base = max(0, int(base_price))
    runtime = get_vip_runtime_config() if cfg is None else cfg
    if customer is None or whole_base <= 0:
        return AutomaticVipQuote(
            source_key="",
            source_label="",
            percent=0,
            base_price=Decimal(whole_base),
            discount_amount=_ZERO,
            price_after_vip=Decimal(whole_base),
            allow_stacking_with_coupon=runtime.allow_stacking_with_coupon,
        )

    profile = resolve_customer_vip_profile(customer, cfg=runtime, now=now)
    if profile.effective_discount_percent <= 0:
        return AutomaticVipQuote(
            source_key="",
            source_label="",
            percent=0,
            base_price=Decimal(whole_base),
            discount_amount=_ZERO,
            price_after_vip=Decimal(whole_base),
            allow_stacking_with_coupon=profile.allow_stacking_with_coupon,
        )

    disc = Decimal(min(whole_base, (whole_base * profile.effective_discount_percent) // 100))
    return AutomaticVipQuote(
        source_key=profile.effective_source_key,
        source_label=profile.effective_source_label,
        percent=profile.effective_discount_percent,
        base_price=Decimal(whole_base),
        discount_amount=disc,
        price_after_vip=Decimal(whole_base) - disc,
        allow_stacking_with_coupon=profile.allow_stacking_with_coupon,
    )


def notify_customer_if_vip_tier_upgraded(*, order: Order) -> None:
    """Enqueue a celebratory push notification when a confirmed order promotes an AUTO-tier buyer to a higher VIP tier."""
    if order.status != Order.Status.CONFIRMED or order.unit not in (TOMAN_UNIT, USD_CENTS_UNIT) or order.amount <= 0:
        return
    cfg = get_vip_runtime_config()
    if not cfg.vip_tiers_enabled:
        return

    buyer = order.customer if "customer" in order._state.fields_cache else Customer.objects.get(pk=order.customer_id)
    if buyer.telegram_id <= 0 or buyer.manual_vip_tier != Customer.ManualVipTier.AUTO:
        return

    new_spend = get_customer_net_confirmed_spend_toman(buyer.pk)
    if order.unit == USD_CENTS_UNIT:
        fx = Decimal(order.exchange_rate_toman_snapshot or 90_000)
        order_toman_val = ((Decimal(order.amount) * fx) / Decimal(100)).quantize(Decimal("1"))
    else:
        order_toman_val = Decimal(order.amount)
    previous_spend = max(_ZERO, new_spend - order_toman_val)

    old_profile = resolve_customer_vip_profile(buyer, cfg=cfg, precomputed_net_spend=previous_spend)
    new_profile = resolve_customer_vip_profile(buyer, cfg=cfg, precomputed_net_spend=new_spend)

    tier_rank = {"none": 0, "bronze": 1, "silver": 2, "gold": 3, "diamond": 4}
    if tier_rank.get(new_profile.tier_key, 0) <= tier_rank.get(old_profile.tier_key, 0):
        return

    CustomerNotification.objects.get_or_create(
        dedup_key=f"notif:vip_up:cust:{buyer.pk}:tier:{new_profile.tier_key}",
        defaults={
            "kind": CustomerNotification.Kind.VIP_TIER_UPGRADE,
            "customer": buyer,
            "chat_id": buyer.telegram_id,
            "order": order,
            "text": (
                f"🎉 تبریک! ارتقای سطح کاربری به «{new_profile.tier_label}»\n\n"
                f"با ثبت این خرید، مجموع خریدهای قطعی شما در فروشگاه به "
                f"{format_persian_amount(new_spend)} {TOMAN_UNIT} رسید.\n"
                f"👑 از این پس در تمام خریدهای بعدی، «{format_persian_amount(new_profile.tier_discount_percent)}٪ تخفیف خودکار» "
                f"بدون نیاز به وارد کردن کد تخفیف روی حساب شما اعمال می‌شود!"
            ),
        },
    )


def get_vip_tier_distribution_stats(cfg: VipRuntimeConfig | None = None) -> dict[str, int]:
    """Return customer counts across active tiers, personal discounts, and banned accounts."""
    runtime = get_vip_runtime_config() if cfg is None else cfg
    now = timezone.now()
    banned_cnt = Customer.objects.filter(active_banned_customers_q(now)).count()
    personal_cnt = Customer.objects.filter(
        personal_discount_percent__gt=0,
    ).filter(
        Q(personal_discount_expires_at__isnull=True) | Q(personal_discount_expires_at__gt=now)
    ).count()
    partner_cnt = Customer.objects.filter(manual_vip_tier=Customer.ManualVipTier.PARTNER).count()

    annotated = Customer.objects.annotate(
        net_spent=Coalesce(Subquery(customer_net_confirmed_spend_subquery()), _ZERO, output_field=_DEC_FIELD)
    )
    diamond_q = Q(manual_vip_tier="diamond") | (
        Q(manual_vip_tier="auto", net_spent__gte=runtime.diamond_min_spend_toman)
        if runtime.vip_tiers_enabled
        else Q(pk__in=[])
    )
    gold_q = Q(manual_vip_tier="gold") | (
        Q(
            manual_vip_tier="auto",
            net_spent__gte=runtime.gold_min_spend_toman,
            net_spent__lt=runtime.diamond_min_spend_toman,
        )
        if runtime.vip_tiers_enabled
        else Q(pk__in=[])
    )
    silver_q = Q(manual_vip_tier="silver") | (
        Q(
            manual_vip_tier="auto",
            net_spent__gte=runtime.silver_min_spend_toman,
            net_spent__lt=runtime.gold_min_spend_toman,
        )
        if runtime.vip_tiers_enabled
        else Q(pk__in=[])
    )
    bronze_q = Q(manual_vip_tier="bronze") | (
        Q(
            manual_vip_tier="auto",
            net_spent__gte=runtime.bronze_min_spend_toman,
            net_spent__lt=runtime.silver_min_spend_toman,
        )
        if runtime.vip_tiers_enabled
        else Q(pk__in=[])
    )
    agg = annotated.aggregate(
        bronze=Count("pk", filter=bronze_q),
        silver=Count("pk", filter=silver_q),
        gold=Count("pk", filter=gold_q),
        diamond=Count("pk", filter=diamond_q),
    )
    return {
        "bronze": agg["bronze"],
        "silver": agg["silver"],
        "gold": agg["gold"],
        "diamond": agg["diamond"],
        "partner": partner_cnt,
        "personal": personal_cnt,
        "banned": banned_cnt,
    }


@transaction.atomic
def ban_customer(
    *,
    customer_id: int,
    reason: str = "",
    duration_days: int | None = None,
    duration_hours: int | None = None,
    notify_user: bool = True,
) -> Customer:
    customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if customer is None:
        raise ValidationError("کاربر مورد نظر یافت نشد.")
    if customer.telegram_id in settings.BOT_ADMIN_IDS:
        raise ValidationError("مسدود کردن مدیر اصلی ربات (BOT_ADMIN_IDS) مجاز نیست.")
    if customer.is_bot_admin:
        raise ValidationError("ابتدا دسترسی مدیریت ربات را از این کاربر لغو کنید.")

    cleaned_reason = " ".join((reason or "").split())[:300]
    now = timezone.now()
    until_dt = None
    if duration_days is not None and int(duration_days) > 0:
        until_dt = now + timedelta(days=int(duration_days))
    elif duration_hours is not None and int(duration_hours) > 0:
        until_dt = now + timedelta(hours=int(duration_hours))

    customer.is_banned = True
    customer.ban_reason = cleaned_reason
    customer.banned_until = until_dt
    customer.banned_at = now
    customer.save(update_fields=["is_banned", "ban_reason", "banned_until", "banned_at"])

    if notify_user and customer.telegram_id > 0:
        stamp = int(now.timestamp())
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:ban:{customer.pk}:{stamp}",
            defaults={
                "kind": CustomerNotification.Kind.ACCOUNT_MODERATION,
                "customer": customer,
                "chat_id": customer.telegram_id,
                "text": format_customer_ban_message(customer, now=now),
            },
        )
    return customer


@transaction.atomic
def unban_customer(*, customer_id: int, notify_user: bool = True) -> Customer:
    customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if customer is None:
        raise ValidationError("کاربر مورد نظر یافت نشد.")
    was_banned = customer.is_banned
    customer.is_banned = False
    customer.ban_reason = ""
    customer.banned_until = None
    customer.banned_at = None
    customer.save(update_fields=["is_banned", "ban_reason", "banned_until", "banned_at"])

    if was_banned and notify_user and customer.telegram_id > 0:
        stamp = int(timezone.now().timestamp())
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:unban:{customer.pk}:{stamp}",
            defaults={
                "kind": CustomerNotification.Kind.ACCOUNT_MODERATION,
                "customer": customer,
                "chat_id": customer.telegram_id,
                "text": "✅ محدودیت دسترسی حساب کاربری شما برطرف شد و اکنون می‌توانید از خدمات فروشگاه استفاده کنید.",
            },
        )
    return customer


@transaction.atomic
def set_customer_manual_vip_tier(
    *,
    customer_id: int,
    tier: str,
    notify_user: bool = True,
) -> Customer:
    valid_choices = {choice for choice, _ in Customer.ManualVipTier.choices}
    if tier not in valid_choices:
        raise ValidationError("سطح کاربری انتخاب‌شده معتبر نیست.")
    customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if customer is None:
        raise ValidationError("کاربر مورد نظر یافت نشد.")

    prev = customer.manual_vip_tier
    customer.manual_vip_tier = tier
    customer.save(update_fields=["manual_vip_tier"])

    if notify_user and prev != tier and tier not in ("auto", "none") and customer.telegram_id > 0:
        cfg = get_vip_runtime_config()
        pct = _percent_for_manual_tier(tier, cfg)
        lbl = TIER_METADATA.get(tier, ("VIP", "VIP"))[0]
        stamp = int(timezone.now().timestamp())
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:manual_vip:{customer.pk}:{tier}:{stamp}",
            defaults={
                "kind": CustomerNotification.Kind.VIP_PERSONAL_GRANT,
                "customer": customer,
                "chat_id": customer.telegram_id,
                "text": (
                    f"👑 سطح کاربری ویژه برای حساب شما فعال شد!\n\n"
                    f"سطح جدید حساب شما · {lbl}\n"
                    f"میزان تخفیف خودکار روی خریدها · {format_persian_amount(pct)}٪"
                ),
            },
        )
    return customer


@transaction.atomic
def set_customer_personal_discount(
    *,
    customer_id: int,
    percent: int,
    duration_days: int | None = None,
    note: str = "",
    notify_user: bool = True,
) -> Customer:
    if not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100:
        raise ValidationError("درصد تخفیف اختصاصی باید عددی صحیح بین ۰ تا ۱۰۰ باشد.")
    customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if customer is None:
        raise ValidationError("کاربر مورد نظر یافت نشد.")

    now = timezone.now()
    if percent == 0:
        customer.personal_discount_percent = 0
        customer.personal_discount_expires_at = None
        customer.personal_discount_note = ""
        customer.save(
            update_fields=[
                "personal_discount_percent",
                "personal_discount_expires_at",
                "personal_discount_note",
            ]
        )
        return customer

    expires_at = None
    if duration_days is not None and int(duration_days) > 0:
        expires_at = now + timedelta(days=int(duration_days))

    cleaned_note = " ".join((note or "").split())[:200]
    customer.personal_discount_percent = percent
    customer.personal_discount_expires_at = expires_at
    customer.personal_discount_note = cleaned_note
    customer.save(
        update_fields=[
            "personal_discount_percent",
            "personal_discount_expires_at",
            "personal_discount_note",
        ]
    )

    if notify_user and customer.telegram_id > 0:
        stamp = int(now.timestamp())
        duration_line = (
            f"موقت تا {formats.date_format(timezone.localdate(expires_at), 'j F Y')} ({format_persian_amount(int(duration_days))} روز)"
            if expires_at is not None and duration_days
            else "دائمی"
        )
        note_line = f"\nتوضیح · {cleaned_note}" if cleaned_note else ""
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:pdisc:{customer.pk}:{percent}:{stamp}",
            defaults={
                "kind": CustomerNotification.Kind.VIP_PERSONAL_GRANT,
                "customer": customer,
                "chat_id": customer.telegram_id,
                "text": (
                    f"🎁 تخفیف اختصاصی برای حساب کاربری شما فعال شد!\n\n"
                    f"میزان تخفیف خودکار · {format_persian_amount(percent)}٪ روی خریدها\n"
                    f"مدت اعتبار · {duration_line}{note_line}\n\n"
                    f"این تخفیف بدون نیاز به وارد کردن کد، به‌طور خودکار هنگام مشاهده و خرید محصولات لحاظ می‌شود."
                ),
            },
        )
    return customer
