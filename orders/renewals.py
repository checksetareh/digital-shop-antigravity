"""Subscription expiry window calculation, automated renewal reminder outbox, and 1-click renewal coupons."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from catalog.models import DEFAULT_RENEWAL_DAYS_BEFORE, DiscountCode, ProductPlan
from catalog.selectors import get_storefront_config
from .models import Customer, CustomerNotification, Order
from .reporting import format_persian_amount
from .vip import active_banned_customers_q


RECENT_EXPIRY_LOOKBACK = timedelta(hours=48)
TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


@dataclass(frozen=True, slots=True)
class SubscriptionWindow:
    starts_at: datetime
    expires_at: datetime
    remaining_seconds: int
    remaining_days: int
    is_expired: bool
    is_expiring_soon: bool


def _fa_date(dt: datetime) -> str:
    local_dt = dt.astimezone(TEHRAN_TZ)
    return local_dt.strftime("%Y/%m/%d ساعت %H:%M").translate(_PERSIAN_DIGITS)


def is_order_refunded(order: Order) -> bool:
    if order.is_manual_fulfillment and order.manual_fulfillment_status == Order.ManualFulfillmentStatus.REFUNDED:
        return True
    settlement = getattr(order, "settlement", None)
    if settlement is not None and order.amount > 0 and settlement.refunded_amount >= order.amount:
        return True
    return False


def compute_order_subscription_window(
    order: Order,
    *,
    now: datetime | None = None,
    days_before: int = DEFAULT_RENEWAL_DAYS_BEFORE,
) -> SubscriptionWindow | None:
    """Compute subscription start & expiry timestamps for a confirmed non-refunded order."""
    if order.status != Order.Status.CONFIRMED or is_order_refunded(order):
        return None
    duration = int(order.duration_days or 0)
    if duration < 1:
        return None

    ref_now = now or timezone.now()
    settlement = getattr(order, "settlement", None)
    starts_at = (
        settlement.settled_at
        if (settlement is not None and getattr(settlement, "settled_at", None) is not None)
        else order.placed_at
    )
    if starts_at is None:
        return None

    expires_at = starts_at + timedelta(days=duration)
    delta_sec = int((expires_at - ref_now).total_seconds())
    is_expired = delta_sec <= 0
    rem_days = max(0, (delta_sec + 86399) // 86400) if not is_expired else 0
    soon_cutoff = ref_now + timedelta(days=max(1, int(days_before)))
    is_expiring_soon = (not is_expired) and (expires_at <= soon_cutoff)
    return SubscriptionWindow(
        starts_at=starts_at,
        expires_at=expires_at,
        remaining_seconds=delta_sec,
        remaining_days=rem_days,
        is_expired=is_expired,
        is_expiring_soon=is_expiring_soon,
    )


def has_newer_confirmed_renewal(order: Order) -> bool:
    """Return True if the customer already placed a newer confirmed non-refunded order for the same plan."""
    if not order.plan_id or not order.customer_id:
        return False
    return (
        Order.objects.filter(
            customer_id=order.customer_id,
            plan_id=order.plan_id,
            status=Order.Status.CONFIRMED,
        )
        .filter(Q(placed_at__gt=order.placed_at) | Q(placed_at=order.placed_at, pk__gt=order.pk))
        .exclude(
            is_manual_fulfillment=True,
            manual_fulfillment_status=Order.ManualFulfillmentStatus.REFUNDED,
        )
        .exclude(amount__gt=0, settlement__refunded_amount__gte=F("amount"))
        .exists()
    )


@transaction.atomic
def prepare_renewal_coupon_for_order(
    order: Order,
    *,
    discount_percent: int,
    now: datetime | None = None,
) -> DiscountCode | None:
    """Mint or refresh a single-use customer+plan-scoped renewal coupon when incentive discount > 0."""
    pct = int(discount_percent or 0)
    if pct <= 0 or pct > 100 or not order.plan_id or not order.customer_id:
        return None
    if order.status != Order.Status.CONFIRMED or is_order_refunded(order) or has_newer_confirmed_renewal(order):
        return None

    ref_now = now or timezone.now()
    code_str = f"RENEW-{order.pk}"
    existing = DiscountCode.objects.select_for_update().filter(code=code_str).first()
    if existing is not None:
        already_used = (
            Order.objects.filter(discount_code=existing)
            .filter(
                Q(status=Order.Status.CONFIRMED)
                | Q(status=Order.Status.PENDING, payment_unknown=True)
                | Q(status=Order.Status.PENDING, reserved_until__gt=ref_now)
            )
            .exists()
        )
        if already_used:
            return None
        existing.kind = DiscountCode.Kind.PERCENT
        existing.value = Decimal(pct)
        existing.is_active = True
        existing.plan_id = order.plan_id
        existing.allowed_customer_id = order.customer_id
        existing.max_total_uses = 1
        existing.max_uses_per_customer = 1
        existing.expires_at = ref_now + timedelta(days=7)
        existing.save(
            update_fields=[
                "kind",
                "value",
                "is_active",
                "plan",
                "allowed_customer",
                "max_total_uses",
                "max_uses_per_customer",
                "expires_at",
                "updated_at",
            ]
        )
        return existing

    return DiscountCode.objects.create(
        code=code_str,
        description=f"تخفیف تشویقی تمدید سریع سفارش {order.number}",
        kind=DiscountCode.Kind.PERCENT,
        value=Decimal(pct),
        is_active=True,
        max_total_uses=1,
        max_uses_per_customer=1,
        plan_id=order.plan_id,
        allowed_customer_id=order.customer_id,
        starts_at=ref_now - timedelta(minutes=1),
        expires_at=ref_now + timedelta(days=7),
    )


def enqueue_due_subscription_renewal_reminders(
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> dict[str, int]:
    """Enqueue deduplicated pre-expiry and expiry-day subscription renewal reminders when enabled."""
    stats = {"soon_enqueued": 0, "expired_enqueued": 0}
    cfg = get_storefront_config()
    if not cfg.renewal_reminders_enabled:
        return stats

    ref_now = now or timezone.now()
    sellable_plan_ids = set(ProductPlan.objects.sellable().values_list("pk", flat=True))
    if not sellable_plan_ids:
        return stats

    newer_same_plan = (
        Order.objects.filter(
            customer_id=OuterRef("customer_id"),
            plan_id=OuterRef("plan_id"),
            status=Order.Status.CONFIRMED,
        )
        .filter(Q(placed_at__gt=OuterRef("placed_at")) | Q(placed_at=OuterRef("placed_at"), pk__gt=OuterRef("pk")))
        .exclude(
            is_manual_fulfillment=True,
            manual_fulfillment_status=Order.ManualFulfillmentStatus.REFUNDED,
        )
        .exclude(amount__gt=0, settlement__refunded_amount__gte=F("amount"))
    )

    # Only inspect confirmed orders placed within a bounded horizon (max plan duration + 48h).
    # Individual window math filters precisely via compute_order_subscription_window.
    candidates = list(
        Order.objects.select_related("customer", "settlement", "plan__product")
        .filter(
            status=Order.Status.CONFIRMED,
            plan_id__in=sellable_plan_ids,
            customer__telegram_id__gt=0,
            duration_days__gte=1,
        )
        .exclude(customer__in=Customer.objects.filter(active_banned_customers_q(ref_now)))
        .exclude(
            is_manual_fulfillment=True,
            manual_fulfillment_status=Order.ManualFulfillmentStatus.REFUNDED,
        )
        .exclude(amount__gt=0, settlement__refunded_amount__gte=F("amount"))
        .annotate(has_newer=Exists(newer_same_plan))
        .filter(has_newer=False)
        .order_by("-placed_at", "-pk")[: max(50, int(limit) * 4)]
    )

    discount_line = (
        f"\n🎁 در صورت تمدید از طریق دکمهٔ زیر، {format_persian_amount(cfg.renewal_discount_percent)}٪ تخفیف ویژهٔ تمدید سریع به‌صورت خودکار اعمال می‌شود!"
        if cfg.renewal_discount_percent > 0
        else ""
    )

    processed = 0
    for order in candidates:
        if processed >= limit:
            break
        win = compute_order_subscription_window(
            order,
            now=ref_now,
            days_before=cfg.renewal_days_before,
        )
        if win is None:
            continue

        prod_title = f"{' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}"
        if win.is_expiring_soon:
            rem_label = (
                "کمتر از ۲۴ ساعت"
                if win.remaining_days <= 1
                else f"حدود {format_persian_amount(win.remaining_days)} روز"
            )
            text = (
                f"⏰ یادآوری پایان اعتبار اشتراک شما\n\n"
                f"محصول · {prod_title}\n"
                f"شمارهٔ سفارش · {order.number}\n"
                f"زمان پایان اعتبار · {_fa_date(win.expires_at)} ({rem_label} باقی‌مانده)\n\n"
                f"برای جلوگیری از قطع سرویس، می‌توانید تنها با یک کلیک اشتراک خود را تمدید کنید."
                f"{discount_line}"
            )
            _, created = CustomerNotification.objects.get_or_create(
                dedup_key=f"sub-rem:soon:order:{order.pk}",
                defaults={
                    "kind": CustomerNotification.Kind.SUBSCRIPTION_EXPIRY_SOON,
                    "customer": order.customer,
                    "chat_id": order.customer.telegram_id,
                    "order": order,
                    "target_plan_id": order.plan_id,
                    "text": text,
                },
            )
            if created:
                stats["soon_enqueued"] += 1
                processed += 1
        elif (
            cfg.renewal_notify_on_expiry_day
            and win.is_expired
            and (ref_now - win.expires_at) <= RECENT_EXPIRY_LOOKBACK
        ):
            text = (
                f"⌛ مدت اشتراک شما به پایان رسید\n\n"
                f"محصول · {prod_title}\n"
                f"شمارهٔ سفارش قبلی · {order.number}\n"
                f"زمان پایان اعتبار · {_fa_date(win.expires_at)}\n\n"
                f"در صورت تمایل به ادامهٔ استفاده، با دکمهٔ زیر می‌توانید بلافاصله اشتراک جدید دریافت کنید."
                f"{discount_line}"
            )
            _, created = CustomerNotification.objects.get_or_create(
                dedup_key=f"sub-rem:exp:order:{order.pk}",
                defaults={
                    "kind": CustomerNotification.Kind.SUBSCRIPTION_EXPIRED,
                    "customer": order.customer,
                    "chat_id": order.customer.telegram_id,
                    "order": order,
                    "target_plan_id": order.plan_id,
                    "text": text,
                },
            )
            if created:
                stats["expired_enqueued"] += 1
                processed += 1

    return stats


def get_renewal_summary_stats() -> dict[str, int]:
    qs = CustomerNotification.objects.filter(
        kind__in=(
            CustomerNotification.Kind.SUBSCRIPTION_EXPIRY_SOON,
            CustomerNotification.Kind.SUBSCRIPTION_EXPIRED,
        )
    )
    return {
        "total_reminders": qs.count(),
        "delivered_reminders": qs.filter(status=CustomerNotification.Status.DELIVERED).count(),
        "pending_reminders": qs.filter(status=CustomerNotification.Status.PENDING).count(),
    }
