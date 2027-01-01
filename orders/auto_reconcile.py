"""Server-side non-destructive auto-reconciliation for pending Zibal & Zarinpal transactions."""

from datetime import timedelta

from django.db import connection
from django.db.models import Q
from django.utils import timezone

from .crypto_gateways import (
    CRYPTO_PROVIDERS,
    adapter_for_crypto_attempt,
    has_applied_usd_topup_credit,
    reconcile_crypto_wallet_topup,
)
from .gateways import GatewayRuntimeConfig, adapter_for_web_attempt, get_gateway_runtime_config
from .models import Order, PaymentAttempt, WalletTopUp
from .payment_adapters import GatewayResult
from .payment_attempts import RETRYABLE_VERIFY_REASONS, has_applied_verification, reconcile_attempt
from .wallet_topups import RETRYABLE_TOPUP_REASONS, has_applied_topup_credit, reconcile_toman_wallet_topup


WEB_SHAPARAK_PROVIDERS = ("zibal", "zarinpal")
AUTO_RECONCILE_PROVIDERS = WEB_SHAPARAK_PROVIDERS + CRYPTO_PROVIDERS
BACKGROUND_TOPUP_LOOKBACK = timedelta(hours=6)
BACKGROUND_MIN_AGE = timedelta(seconds=15)


class SafeAutoReconcileAdapter:
    """Wrap a web gateway adapter so unpaid or transient-error auto-polls never kill an active payment link."""

    def __init__(self, base_adapter):
        self._base = base_adapter
        self.verify_stored_reference = getattr(base_adapter, "verify_stored_reference", True)
        self.channel = base_adapter.channel
        self.provider = base_adapter.provider
        self.environment = base_adapter.environment
        self.merchant_account = base_adapter.merchant_account
        self.unit = base_adapter.unit

    def quote(self, order: Order) -> int:
        return self._base.quote(order)

    def require_order(self, order: Order) -> None:
        self._base.require_order(order)

    def create(self, attempt: PaymentAttempt) -> str:
        return self._base.create(attempt)

    def checkout_url(self, attempt: PaymentAttempt) -> str | None:
        return self._base.checkout_url(attempt)

    def inquire(self, attempt: PaymentAttempt) -> GatewayResult:
        result = self._base.inquire(attempt)
        if result.status in (
            "paid",
            "already_verified",
            "verify_identity_mismatch",
            "invalid_verify_response",
        ):
            return result
        return GatewayResult(
            "pending",
            order_id=attempt.order_id,
            attempt_id=attempt.pk,
            provider_reference=attempt.provider_reference or "",
        )


def auto_reconcile_order_if_needed(
    order_id: int,
    *,
    cfg: GatewayRuntimeConfig | None = None,
) -> Order | None:
    """Actively inquire Zibal/Zarinpal if auto-reconcile is enabled and the order has an open web attempt."""
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("Run server-side gateway auto-reconciliation outside a database transaction.")
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    order = Order.objects.select_related("customer").filter(pk=order_id).first()
    if order is None or not cfg.auto_reconcile_enabled or order.status != Order.Status.PENDING:
        return order

    open_attempt = (
        PaymentAttempt.objects.select_related("order")
        .filter(
            order_id=order.pk,
            provider__in=AUTO_RECONCILE_PROVIDERS,
        )
        .exclude(provider_reference__isnull=True)
        .exclude(provider_reference="")
        .filter(
            Q(status=PaymentAttempt.Status.PENDING)
            | Q(status=PaymentAttempt.Status.REVIEW, reason__in=RETRYABLE_VERIFY_REASONS)
        )
        .order_by("-pk")
        .first()
    )
    if open_attempt is None or has_applied_verification(open_attempt):
        return order

    base_adapter = (
        adapter_for_crypto_attempt(open_attempt, cfg)
        if open_attempt.provider in CRYPTO_PROVIDERS
        else adapter_for_web_attempt(open_attempt, cfg)
    )
    reconcile_attempt(attempt_id=open_attempt.pk, adapter=SafeAutoReconcileAdapter(base_adapter))
    return Order.objects.select_related("customer").filter(pk=order_id).first()


def auto_reconcile_topup_if_needed(
    topup_id: int,
    *,
    cfg: GatewayRuntimeConfig | None = None,
) -> WalletTopUp | None:
    """Actively inquire Zibal/Zarinpal/CryptoBot/CCPayment for a pending wallet top-up when auto-reconcile is enabled."""
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("Run server-side wallet top-up auto-reconciliation outside a database transaction.")
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    topup = WalletTopUp.objects.select_related("customer").filter(pk=topup_id).first()
    if topup is None or not cfg.auto_reconcile_enabled:
        return topup
    if has_applied_topup_credit(topup) or has_applied_usd_topup_credit(topup):
        return topup
    if topup.provider not in AUTO_RECONCILE_PROVIDERS or not topup.provider_reference:
        return topup
    retryable_review = topup.status == WalletTopUp.Status.REVIEW and topup.reason in RETRYABLE_TOPUP_REASONS
    if topup.status != WalletTopUp.Status.PENDING and not retryable_review:
        return topup

    if topup.provider in CRYPTO_PROVIDERS:
        updated, _ = reconcile_crypto_wallet_topup(topup_id=topup.pk, non_destructive_unpaid=True)
        return updated
    updated, _ = reconcile_toman_wallet_topup(topup_id=topup.pk, non_destructive_unpaid=True)
    return updated


def reconcile_due_pending_web_transactions(
    *,
    order_limit: int = 25,
    topup_limit: int = 25,
    now=None,
) -> dict[str, int]:
    """Settle closed-tab Shaparak payments in background workers before reservation expiry."""
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("Run batch web payment auto-reconciliation outside a database transaction.")
    stats = {
        "orders_checked": 0,
        "orders_confirmed": 0,
        "topups_checked": 0,
        "topups_confirmed": 0,
    }
    cfg = get_gateway_runtime_config()
    if not cfg.auto_reconcile_enabled:
        return stats

    ref_now = now or timezone.now()
    age_cutoff = ref_now - BACKGROUND_MIN_AGE

    candidate_order_ids = list(
        Order.objects.filter(
            status=Order.Status.PENDING,
            payment_attempts__provider__in=AUTO_RECONCILE_PROVIDERS,
        )
        .filter(
            Q(attempt_key__startswith="web-toman:")
            | Q(attempt_key__startswith="crypto-cryptobot:")
            | Q(attempt_key__startswith="crypto-ccpayment:")
        )
        .exclude(payment_attempts__provider_reference__isnull=True)
        .exclude(payment_attempts__provider_reference="")
        .filter(
            Q(reserved_until__lte=ref_now) | Q(placed_at__lte=age_cutoff),
            Q(payment_attempts__status=PaymentAttempt.Status.PENDING)
            | Q(payment_attempts__status=PaymentAttempt.Status.REVIEW, payment_attempts__reason__in=RETRYABLE_VERIFY_REASONS),
        )
        .order_by("reserved_until", "pk")
        .values_list("pk", flat=True)
        .distinct()[: max(1, int(order_limit))]
    )
    for oid in candidate_order_ids:
        stats["orders_checked"] += 1
        refreshed = auto_reconcile_order_if_needed(oid, cfg=cfg)
        if refreshed is not None and refreshed.status == Order.Status.CONFIRMED:
            stats["orders_confirmed"] += 1

    topup_since = ref_now - BACKGROUND_TOPUP_LOOKBACK
    candidate_topup_ids = list(
        WalletTopUp.objects.filter(
            provider__in=AUTO_RECONCILE_PROVIDERS,
            created_at__gte=topup_since,
            created_at__lte=age_cutoff,
        )
        .exclude(provider_reference__isnull=True)
        .exclude(provider_reference="")
        .filter(
            Q(status=WalletTopUp.Status.PENDING)
            | Q(status=WalletTopUp.Status.REVIEW, reason__in=RETRYABLE_TOPUP_REASONS)
        )
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)[: max(1, int(topup_limit))]
    )
    for tid in candidate_topup_ids:
        stats["topups_checked"] += 1
        refreshed_topup = auto_reconcile_topup_if_needed(tid, cfg=cfg)
        if refreshed_topup is not None and (
            has_applied_topup_credit(refreshed_topup) or has_applied_usd_topup_credit(refreshed_topup)
        ):
            stats["topups_confirmed"] += 1

    return stats
