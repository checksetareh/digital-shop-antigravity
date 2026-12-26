"""Shared upstream supplier API health checks, leased outbox provisioning, smart operator fallback, and retry engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from time import perf_counter
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Now
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from catalog.models import ProductPlan, SupplierProvider
from catalog.stock_crypto import seal_supplier_secret
from config.operations import record_operation
from .models import Customer, CustomerNotification, DeliveryJob, Order, SupplierFulfillmentJob
from .reporting import format_persian_amount
from .supplier_adapters import (
    SupplierBalanceResult,
    SupplierConnectionConfig,
    SupplierOrderRequest,
    SupplierRemoteService,
    get_supplier_adapter,
)


LEASE_SECONDS = 120
MAX_POLL_ATTEMPTS = 60


@dataclass(frozen=True, slots=True)
class SupplierJobLease:
    order_id: int
    token: UUID
    attempts: int
    poll_attempts: int
    is_polling: bool


@dataclass(frozen=True, slots=True)
class LoadedSupplierJob:
    conn_config: SupplierConnectionConfig
    order_request: SupplierOrderRequest
    remote_order_id: str
    max_auto_retries: int
    fallback_to_manual: bool


@sensitive_variables()
def build_supplier_connection_config(provider: SupplierProvider) -> SupplierConnectionConfig:
    return SupplierConnectionConfig(
        provider_id=provider.pk,
        name=provider.name,
        adapter_key=provider.adapter_key,
        base_url=provider.base_url,
        api_key=provider.get_api_key(),
        auth_scheme=provider.auth_scheme,
        timeout_seconds=provider.timeout_seconds,
        extra_config=dict(provider.adapter_config or {}),
    )


def check_and_record_supplier_health(provider_id: int) -> tuple[SupplierProvider, SupplierBalanceResult]:
    """Run live health & balance check outside DB locks, then persist latest status on SupplierProvider."""
    provider = SupplierProvider.objects.filter(pk=provider_id).first()
    if provider is None:
        raise ValidationError("تأمین‌کنندهٔ مورد نظر یافت نشد.")
    adapter = get_supplier_adapter(provider.adapter_key)
    if adapter is None:
        res = SupplierBalanceResult(ok=False, message=f"آداپتور «{provider.adapter_key}» در سیستم ثبت نشده است.")
    else:
        cfg = build_supplier_connection_config(provider)
        res = adapter.check_health_and_balance(cfg)

    now = timezone.now()
    with transaction.atomic():
        locked = SupplierProvider.objects.select_for_update().get(pk=provider.pk)
        locked.last_health_status = (
            SupplierProvider.HealthStatus.OK if res.ok else SupplierProvider.HealthStatus.ERROR
        )
        locked.last_health_message = (res.message or "")[:300]
        locked.last_checked_at = now
        update_fields = ["last_health_status", "last_health_message", "last_checked_at", "updated_at"]
        if res.ok and res.balance is not None:
            locked.last_known_balance = res.balance
            locked.balance_currency = (res.currency or "")[:24]
            update_fields.extend(["last_known_balance", "balance_currency"])
        locked.save(update_fields=update_fields)
    return locked, res


def fetch_supplier_remote_services(provider_id: int) -> list[SupplierRemoteService]:
    """Fetch available remote services/products from an upstream supplier bot API."""
    provider = SupplierProvider.objects.filter(pk=provider_id).first()
    if provider is None:
        raise ValidationError("تأمین‌کنندهٔ مورد نظر یافت نشد.")
    adapter = get_supplier_adapter(provider.adapter_key)
    if adapter is None:
        raise ValidationError(f"آداپتور «{provider.adapter_key}» در سیستم یافت نشد.")
    cfg = build_supplier_connection_config(provider)
    return adapter.fetch_services(cfg)


def failed_or_fallback_supplier_orders():
    return (
        Order.objects.select_related("customer", "supplier_provider")
        .filter(
            status=Order.Status.CONFIRMED,
            is_supplier_fulfillment=True,
            supplier_fulfillment_status__in=(
                Order.SupplierFulfillmentStatus.FALLBACK_MANUAL,
                Order.SupplierFulfillmentStatus.FAILED,
            ),
        )
        .exclude(
            manual_fulfillment_status__in=(
                Order.ManualFulfillmentStatus.DELIVERED,
                Order.ManualFulfillmentStatus.REFUNDED,
            )
        )
        .order_by("-placed_at", "-pk")
    )


def _enqueue_supplier_issue_operator_notifications(*, order: Order, reason: str, fell_back_to_manual: bool) -> None:
    admin_ids: set[int] = {int(tid) for tid in settings.BOT_ADMIN_IDS if int(tid) > 0}
    db_admin_ids = Customer.objects.filter(is_bot_admin=True, telegram_id__gt=0).values_list(
        "telegram_id", flat=True
    )
    admin_ids.update(int(tid) for tid in db_admin_ids)
    if not admin_ids:
        return

    buyer = order.customer if "customer" in order._state.fields_cache else Customer.objects.get(pk=order.customer_id)
    buyer_label = f"{' '.join(buyer.display_name.split())}" + (f" (@{buyer.username})" if buyer.username else "")
    sup_name = order.supplier_provider_name_snapshot or "تأمین‌کنندهٔ API"
    action_hint = (
        "🔄 این سفارش به‌طور خودکار به صف «تحویل دستی اپراتور» (/manual) منتقل شد تا هیچ فروشی از دست نرود.\n"
        "می‌توانید از /manual سفارش را دستی تحویل دهید یا وجه را به کیف‌پول مشتری برگردانید؛ "
        "یا پس از رفع مشکل تأمین‌کننده، از /suppliers دکمهٔ «تلاش مجدد ارسال به API» را بزنید."
        if fell_back_to_manual
        else "⚠️ از بخش /suppliers در ربات یا پنل وب، وضعیت این سفارش را بررسی و «تلاش مجدد ارسال به API» را اجرا کنید."
    )
    qty_part = f" × {format_persian_amount(order.quantity)} عدد" if order.quantity > 1 else ""
    lines = [
        "⚠️ خطا در تأمین خودکار سفارش از API تأمین‌کننده",
        f"شمارهٔ سفارش · {order.number}",
        f"تأمین‌کننده · {sup_name} (سرویس: {order.supplier_service_id_snapshot or '—'})",
        f"مشتری · {buyer_label} [{buyer.telegram_id}]",
        f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}{qty_part}",
        f"مبلغ پرداخت‌شده · {format_persian_amount(order.amount)} {order.unit}",
        f"علت خطا · {reason}",
    ]
    if order.customer_input:
        lines.append(f"📝 مشخصات ارسالی مشتری:\n{order.customer_input}")
    lines.append(f"\n{action_hint}")
    body_text = "\n".join(lines)

    admin_customers = {
        c.telegram_id: c
        for c in Customer.objects.filter(telegram_id__in=admin_ids)
    }
    attempt_stamp = int(timezone.now().timestamp())
    for tid in sorted(admin_ids):
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:sup_err:order:{order.pk}:adm:{tid}:{attempt_stamp}",
            defaults={
                "kind": CustomerNotification.Kind.SUPPLIER_FALLBACK_OP,
                "customer": admin_customers.get(tid),
                "chat_id": tid,
                "order": order,
                "text": body_text[:3800],
            },
        )


@transaction.atomic
def claim_supplier_job() -> SupplierJobLease | None:
    ready = Q(
        status__in=[SupplierFulfillmentJob.Status.PENDING, SupplierFulfillmentJob.Status.POLLING],
        available_at__lte=Now(),
    )
    expired = Q(status=SupplierFulfillmentJob.Status.PROCESSING, lease_until__lte=Now())
    job = (
        SupplierFulfillmentJob.objects.select_for_update(skip_locked=True)
        .filter(ready | expired)
        .order_by("available_at", "order_id")
        .first()
    )
    if job is None:
        return None
    was_polling = job.status == SupplierFulfillmentJob.Status.POLLING or bool(
        Order.objects.filter(pk=job.order_id).exclude(supplier_remote_order_id="").exists()
    )
    job.status = SupplierFulfillmentJob.Status.PROCESSING
    if was_polling:
        job.poll_attempts += 1
    else:
        job.attempts += 1
    job.lease_token = uuid4()
    job.lease_until = Now() + timedelta(seconds=LEASE_SECONDS)
    job.save(update_fields=["status", "attempts", "poll_attempts", "lease_token", "lease_until"])
    return SupplierJobLease(
        order_id=job.order_id,
        token=job.lease_token,
        attempts=job.attempts,
        poll_attempts=job.poll_attempts,
        is_polling=was_polling,
    )


def _active_lease_qs(lease: SupplierJobLease):
    return SupplierFulfillmentJob.objects.filter(
        order_id=lease.order_id,
        status=SupplierFulfillmentJob.Status.PROCESSING,
        lease_token=lease.token,
        lease_until__gt=Now(),
    )


@sensitive_variables()
def load_supplier_job_context(lease: SupplierJobLease) -> LoadedSupplierJob | None:
    job = (
        _active_lease_qs(lease)
        .select_related("order__supplier_provider", "order__plan")
        .first()
    )
    if job is None:
        return None
    order = job.order
    if order.status != Order.Status.CONFIRMED or not order.is_supplier_fulfillment:
        return None
    provider = order.supplier_provider
    if provider is None:
        return None
    extra_params: dict = {}
    if order.plan_id and order.plan and isinstance(order.plan.supplier_extra_params, dict):
        extra_params = dict(order.plan.supplier_extra_params)

    conn_cfg = build_supplier_connection_config(provider)
    req = SupplierOrderRequest(
        order_number=order.number,
        idempotency_key=job.idempotency_key,
        service_id=order.supplier_service_id_snapshot or (order.plan.supplier_service_id if order.plan else ""),
        quantity=max(1, int(order.quantity or 1)),
        duration_days=order.duration_days,
        customer_input=order.customer_input,
        extra_params=extra_params,
    )
    return LoadedSupplierJob(
        conn_config=conn_cfg,
        order_request=req,
        remote_order_id=order.supplier_remote_order_id,
        max_auto_retries=provider.max_auto_retries,
        fallback_to_manual=provider.fallback_to_manual_on_error,
    )


@sensitive_variables()
@transaction.atomic
def complete_supplier_job(lease: SupplierJobLease, *, remote_order_id: str, delivery_payload: str) -> bool:
    job = _active_lease_qs(lease).select_for_update().first()
    if job is None:
        return False
    order = Order.objects.select_for_update().get(pk=lease.order_id)
    cleaned_payload = (delivery_payload or "").strip()
    if not cleaned_payload:
        return False

    order.supplier_delivery_ciphertext = seal_supplier_secret(cleaned_payload)
    if remote_order_id:
        order.supplier_remote_order_id = remote_order_id[:160]
    order.supplier_fulfillment_status = Order.SupplierFulfillmentStatus.DELIVERED
    order.supplier_last_error = ""
    order.save(
        update_fields=[
            "supplier_delivery_ciphertext",
            "supplier_remote_order_id",
            "supplier_fulfillment_status",
            "supplier_last_error",
        ]
    )

    job.status = SupplierFulfillmentJob.Status.COMPLETED
    job.completed_at = Now()
    job.lease_token = None
    job.lease_until = None
    job.last_error = ""
    job.last_error_at = None
    job.save(
        update_fields=["status", "completed_at", "lease_token", "lease_until", "last_error", "last_error_at"]
    )

    djob, created = DeliveryJob.objects.select_for_update().get_or_create(
        order=order,
        defaults={"status": DeliveryJob.Status.PENDING},
    )
    if not created and djob.status not in (DeliveryJob.Status.PROCESSING, DeliveryJob.Status.DELIVERED):
        djob.status = DeliveryJob.Status.PENDING
        djob.available_at = Now()
        djob.queued_at = Now()
        djob.save(update_fields=["status", "available_at", "queued_at"])
    return True


@transaction.atomic
def schedule_supplier_job_polling(
    lease: SupplierJobLease,
    *,
    remote_order_id: str,
    poll_after_seconds: int = 15,
) -> bool:
    job = _active_lease_qs(lease).select_for_update().first()
    if job is None:
        return False
    order = Order.objects.select_for_update().get(pk=lease.order_id)
    if remote_order_id:
        order.supplier_remote_order_id = remote_order_id[:160]
    order.supplier_fulfillment_status = Order.SupplierFulfillmentStatus.REMOTE_PROCESSING
    order.save(update_fields=["supplier_remote_order_id", "supplier_fulfillment_status"])

    delay = max(3, min(int(poll_after_seconds or 15), 180))
    job.status = SupplierFulfillmentJob.Status.POLLING
    job.available_at = Now() + timedelta(seconds=delay)
    job.lease_token = None
    job.lease_until = None
    job.save(update_fields=["status", "available_at", "lease_token", "lease_until"])
    return True


@transaction.atomic
def handle_supplier_job_failure(
    lease: SupplierJobLease,
    *,
    error_reason: str,
    is_transient: bool,
    max_retries: int,
    fallback_to_manual: bool,
    remote_order_id: str = "",
) -> str:
    job = _active_lease_qs(lease).select_for_update().first()
    if job is None:
        return "stale"
    order = Order.objects.select_for_update().select_related("customer").get(pk=lease.order_id)
    safe_reason = " ".join((error_reason or "خطای نامشخص از API تأمین‌کننده").split())[:280]
    if remote_order_id and not order.supplier_remote_order_id:
        order.supplier_remote_order_id = remote_order_id[:160]

    can_retry = is_transient and (
        (lease.is_polling and lease.poll_attempts < MAX_POLL_ATTEMPTS)
        or (not lease.is_polling and lease.attempts < max(1, int(max_retries)))
    )
    if can_retry:
        step = lease.poll_attempts if lease.is_polling else lease.attempts
        backoff_sec = min(180, 5 * (3 ** min(max(step - 1, 0), 4)))
        order.supplier_last_error = safe_reason
        order.save(update_fields=["supplier_remote_order_id", "supplier_last_error"])

        job.status = (
            SupplierFulfillmentJob.Status.POLLING
            if order.supplier_remote_order_id
            else SupplierFulfillmentJob.Status.PENDING
        )
        job.available_at = Now() + timedelta(seconds=backoff_sec)
        job.lease_token = None
        job.lease_until = None
        job.last_error = safe_reason
        job.last_error_at = Now()
        job.save(
            update_fields=["status", "available_at", "lease_token", "lease_until", "last_error", "last_error_at"]
        )
        return "retrying"

    if fallback_to_manual:
        order.is_manual_fulfillment = True
        order.manual_fulfillment_status = Order.ManualFulfillmentStatus.WAITING_OPERATOR
        order.supplier_fulfillment_status = Order.SupplierFulfillmentStatus.FALLBACK_MANUAL
        order.supplier_last_error = safe_reason
        order.save(
            update_fields=[
                "is_manual_fulfillment",
                "manual_fulfillment_status",
                "supplier_remote_order_id",
                "supplier_fulfillment_status",
                "supplier_last_error",
            ]
        )
        job.status = SupplierFulfillmentJob.Status.FALLBACK
        job.lease_token = None
        job.lease_until = None
        job.last_error = safe_reason
        job.last_error_at = Now()
        job.save(update_fields=["status", "lease_token", "lease_until", "last_error", "last_error_at"])
        _enqueue_supplier_issue_operator_notifications(
            order=order,
            reason=safe_reason,
            fell_back_to_manual=True,
        )
        return "fallback_manual"

    order.supplier_fulfillment_status = Order.SupplierFulfillmentStatus.FAILED
    order.supplier_last_error = safe_reason
    order.save(update_fields=["supplier_remote_order_id", "supplier_fulfillment_status", "supplier_last_error"])
    job.status = SupplierFulfillmentJob.Status.FAILED
    job.lease_token = None
    job.lease_until = None
    job.last_error = safe_reason
    job.last_error_at = Now()
    job.save(update_fields=["status", "lease_token", "lease_until", "last_error", "last_error_at"])
    _enqueue_supplier_issue_operator_notifications(
        order=order,
        reason=safe_reason,
        fell_back_to_manual=False,
    )
    return "failed"


@transaction.atomic
def retry_supplier_fulfillment(*, order_id: int) -> Order:
    """Re-queue a failed or manual-fallback supplier order for fresh automated API provisioning."""
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if order is None:
        raise ValidationError("سفارش مورد نظر یافت نشد.")
    if not order.is_supplier_fulfillment or order.supplier_provider_id is None:
        raise ValidationError("این سفارش مربوط به تأمین‌کنندهٔ API خارجی نیست.")
    if order.status != Order.Status.CONFIRMED:
        raise ValidationError("فقط سفارش‌های پرداخت‌شده قابل ارسال مجدد به API هستند.")
    if order.supplier_fulfillment_status == Order.SupplierFulfillmentStatus.DELIVERED:
        raise ValidationError("این سفارش قبلاً از طریق API تأمین و تحویل شده است.")
    if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.DELIVERED:
        raise ValidationError("این سفارش قبلاً به صورت دستی توسط اپراتور تحویل داده شده است.")
    if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.REFUNDED:
        raise ValidationError("وجه این سفارش قبلاً به کیف‌پول مشتری بازگردانده شده است.")

    has_remote = bool(order.supplier_remote_order_id)
    order.is_manual_fulfillment = False
    order.manual_fulfillment_status = Order.ManualFulfillmentStatus.NONE
    order.supplier_fulfillment_status = (
        Order.SupplierFulfillmentStatus.REMOTE_PROCESSING
        if has_remote
        else Order.SupplierFulfillmentStatus.QUEUED
    )
    order.supplier_last_error = ""
    order.save(
        update_fields=[
            "is_manual_fulfillment",
            "manual_fulfillment_status",
            "supplier_fulfillment_status",
            "supplier_last_error",
        ]
    )

    new_idem = f"sup-ord-{order.number}-r{uuid4().hex[:8]}"
    job, created = SupplierFulfillmentJob.objects.select_for_update().get_or_create(
        order=order,
        defaults={
            "idempotency_key": new_idem,
            "status": SupplierFulfillmentJob.Status.POLLING if has_remote else SupplierFulfillmentJob.Status.PENDING,
        },
    )
    if not created:
        if not has_remote:
            job.idempotency_key = new_idem
        job.status = SupplierFulfillmentJob.Status.POLLING if has_remote else SupplierFulfillmentJob.Status.PENDING
        job.attempts = 0
        job.poll_attempts = 0
        job.queued_at = Now()
        job.available_at = Now()
        job.lease_token = None
        job.lease_until = None
        job.last_error = ""
        job.last_error_at = None
        job.save(
            update_fields=[
                "idempotency_key",
                "status",
                "attempts",
                "poll_attempts",
                "queued_at",
                "available_at",
                "lease_token",
                "lease_until",
                "last_error",
                "last_error_at",
            ]
        )
    return order


@sensitive_variables()
def run_one_supplier_job_sync() -> tuple[str, int | None]:
    """Claim at most one pending/polling supplier job, invoke the upstream adapter outside DB locks, and commit result."""
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("Run supplier fulfillment worker outside outer database transactions.")
    started = perf_counter()
    lease = claim_supplier_job()
    if lease is None:
        return "idle", None

    try:
        loaded = load_supplier_job_context(lease)
        if loaded is None:
            outcome = handle_supplier_job_failure(
                lease,
                error_reason="اطلاعات تأمین‌کنندهٔ سفارش معتبر نیست.",
                is_transient=False,
                max_retries=1,
                fallback_to_manual=True,
            )
            record_operation("worker.supplier", started, outcome=outcome, order_id=lease.order_id)
            return outcome, lease.order_id

        adapter = get_supplier_adapter(loaded.conn_config.adapter_key)
        if adapter is None:
            outcome = handle_supplier_job_failure(
                lease,
                error_reason=f"آداپتور «{loaded.conn_config.adapter_key}» یافت نشد.",
                is_transient=False,
                max_retries=1,
                fallback_to_manual=loaded.fallback_to_manual,
            )
            record_operation("worker.supplier", started, outcome=outcome, order_id=lease.order_id)
            return outcome, lease.order_id

        if loaded.remote_order_id:
            if lease.poll_attempts > MAX_POLL_ATTEMPTS:
                outcome = handle_supplier_job_failure(
                    lease,
                    error_reason="مهلت آماده‌سازی سفارش نزد تأمین‌کننده به پایان رسید.",
                    is_transient=False,
                    max_retries=loaded.max_auto_retries,
                    fallback_to_manual=loaded.fallback_to_manual,
                    remote_order_id=loaded.remote_order_id,
                )
                record_operation("worker.supplier", started, outcome=outcome, order_id=lease.order_id)
                return outcome, lease.order_id
            result = adapter.check_order_status(loaded.conn_config, loaded.remote_order_id)
        else:
            result = adapter.place_order(loaded.conn_config, loaded.order_request)

        if result.outcome == "completed":
            saved = complete_supplier_job(
                lease,
                remote_order_id=result.remote_order_id or loaded.remote_order_id,
                delivery_payload=result.delivery_payload,
            )
            outcome = "completed" if saved else "stale"
        elif result.outcome == "processing":
            saved = schedule_supplier_job_polling(
                lease,
                remote_order_id=result.remote_order_id or loaded.remote_order_id,
                poll_after_seconds=result.poll_after_seconds,
            )
            outcome = "polling" if saved else "stale"
        else:
            outcome = handle_supplier_job_failure(
                lease,
                error_reason=result.error_reason,
                is_transient=(result.outcome == "transient_error"),
                max_retries=loaded.max_auto_retries,
                fallback_to_manual=loaded.fallback_to_manual,
                remote_order_id=result.remote_order_id or loaded.remote_order_id,
            )
    except Exception:
        record_operation("worker.supplier", started, outcome="error", order_id=lease.order_id)
        raise

    record_operation("worker.supplier", started, outcome=outcome, order_id=lease.order_id)
    return outcome, lease.order_id
