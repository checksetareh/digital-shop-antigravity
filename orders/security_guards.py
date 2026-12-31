"""Operational security guards: maintenance mode, emergency sales pause, anti-hoarding reservation cap, and rate limit."""

import time

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.selectors import StorefrontConfig, get_storefront_config
from .bot_permissions import SCOPE_ANY_STAFF, has_bot_permission
from .models import Customer, Order
from .reporting import format_persian_amount


RATE_LIMIT_WINDOW_SECONDS = 10


class MaintenanceModeActive(ValidationError):
    """Raised when the bot is in full maintenance mode for non-staff users."""


class SalesPausedError(ValidationError):
    """Raised when new purchases and wallet top-ups are temporarily paused by admin."""


class ActiveReservationsCapReached(ValidationError):
    """Raised when a customer exceeds the maximum concurrent open pending reservations."""

    def __init__(self, *, limit: int, active_count: int):
        self.limit = limit
        self.active_count = active_count
        super().__init__(
            f"⚠️ شما هم‌اکنون {format_persian_amount(active_count)} سفارشِ در انتظار پرداخت دارید "
            f"(سقف مجاز هم‌زمان: {format_persian_amount(limit)} سفارش). "
            "لطفاً ابتدا یکی از سفارش‌های باز قبلی خود را پرداخت یا لغو کنید، یا تا پایان مهلت رزرو صبر نمایید."
        )


def assert_new_sales_allowed(*, storefront_cfg: StorefrontConfig | None = None) -> None:
    """Block starting new orders or new wallet top-ups while sales pause or maintenance mode is active."""
    cfg = get_storefront_config() if storefront_cfg is None else storefront_cfg
    if cfg.maintenance_mode_enabled:
        raise MaintenanceModeActive(cfg.maintenance_message)
    if cfg.sales_paused_enabled:
        raise SalesPausedError(cfg.sales_pause_message)


def active_customer_reservations_queryset(customer: Customer, *, now=None):
    """Return currently active, unexpired PENDING reservations holding capacity for `customer`."""
    ref_now = timezone.now() if now is None else now
    return Order.objects.filter(
        customer=customer,
        status=Order.Status.PENDING,
        reserved_until__gt=ref_now,
    ).order_by("-placed_at", "-pk")


def assert_customer_within_reservation_cap(
    customer: Customer,
    *,
    storefront_cfg: StorefrontConfig | None = None,
    now=None,
) -> None:
    """Prevent inventory hoarding by limiting simultaneous unexpired PENDING orders per customer."""
    cfg = get_storefront_config() if storefront_cfg is None else storefront_cfg
    if not cfg.max_active_reservations_enabled:
        return
    limit = max(1, int(cfg.max_active_reservations_per_customer))
    active_cnt = active_customer_reservations_queryset(customer, now=now).count()
    if active_cnt >= limit:
        raise ActiveReservationsCapReached(limit=limit, active_count=active_cnt)


@transaction.atomic
def cancel_customer_unpaid_open_reservations(customer: Customer) -> int:
    """
    Allow a customer to release their own open unpaid reservations (excluding orders with
    applied/review payment receipts or pending operator C2C review submissions) in 1 click.
    """
    from catalog.models import StockUnit
    from .models import CardToCardSubmission, PaymentAttempt

    now = timezone.now()
    open_orders = list(
        Order.objects.select_for_update()
        .filter(
            customer=customer,
            status=Order.Status.PENDING,
            reserved_until__gt=now,
        )
        .order_by("pk")
    )
    cancelled_count = 0
    for order in open_orders:
        if order.payment_receipts.exists():
            continue
        if CardToCardSubmission.objects.filter(
            order=order,
            status__in=(
                CardToCardSubmission.Status.PENDING_REVIEW,
                CardToCardSubmission.Status.APPROVED,
            ),
        ).exists():
            continue
        if order.payment_attempts.filter(
            status__in=(PaymentAttempt.Status.CONFIRMED, PaymentAttempt.Status.REVIEW)
        ).exists():
            continue

        # Safe to cancel abandoned checkout link and return reserved stock units to AVAILABLE
        order.payment_attempts.filter(
            status__in=(PaymentAttempt.Status.CREATED, PaymentAttempt.Status.PENDING)
        ).update(status=PaymentAttempt.Status.FAILED, reason="customer_cancelled", updated_at=now)
        CardToCardSubmission.objects.filter(
            order=order,
            status=CardToCardSubmission.Status.AWAITING_RECEIPT,
        ).update(status=CardToCardSubmission.Status.CANCELLED, updated_at=now)

        unit_ids = list(
            StockUnit.objects.select_for_update()
            .filter(order=order, status=StockUnit.Status.RESERVED)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if unit_ids:
            StockUnit.objects.filter(pk__in=unit_ids).update(
                order=None,
                status=StockUnit.Status.AVAILABLE,
            )
        order.status = Order.Status.CANCELLED
        order.payment_unknown = False
        order.save(update_fields=["status", "payment_unknown"])
        cancelled_count += 1

    return cancelled_count


def check_bot_user_rate_limit(
    *,
    bot_id: int,
    telegram_id: int | None,
    cfg: StorefrontConfig | None = None,
) -> tuple[bool, int]:
    """
    Check 10-second sliding-bucket anti-spam rate limit for a Telegram user.
    Returns `(allowed: bool, retry_after_seconds: int)`. Bot staff are always exempt.
    """
    if type(telegram_id) is not int or telegram_id <= 0:
        return True, 0
    cfg = get_storefront_config() if cfg is None else cfg
    if not cfg.bot_rate_limit_enabled:
        return True, 0
    if has_bot_permission(telegram_id, SCOPE_ANY_STAFF):
        return True, 0

    limit = max(5, int(cfg.bot_rate_limit_per_window))
    now_int = int(time.time())
    bucket = now_int // RATE_LIMIT_WINDOW_SECONDS
    retry_after = max(1, RATE_LIMIT_WINDOW_SECONDS - (now_int % RATE_LIMIT_WINDOW_SECONDS))
    key = f"store-rl:{bot_id}:{telegram_id}:{bucket}"

    current = cache.get(key)
    if current is None:
        cache.set(key, 1, RATE_LIMIT_WINDOW_SECONDS + 2)
        return True, 0
    new_count = int(current) + 1
    cache.set(key, new_count, RATE_LIMIT_WINDOW_SECONDS + 2)
    if new_count > limit:
        return False, retry_after
    return True, 0
