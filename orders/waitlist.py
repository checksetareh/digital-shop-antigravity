"""Shared 'Notify Me When Back in Stock' (🔔 موجود شد خبرم کن!) waitlist & automated restock alert engine."""

from collections.abc import Iterable

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit, TOMAN_UNIT
from .models import Customer, CustomerNotification, StockWaitlistEntry
from .reporting import format_persian_amount
from .vip import assert_customer_not_banned


def is_customer_waiting_for_plan(*, telegram_id: int, plan_id: int) -> bool:
    if not telegram_id or telegram_id <= 0 or not plan_id:
        return False
    return StockWaitlistEntry.objects.filter(
        customer__telegram_id=telegram_id,
        plan_id=plan_id,
        status=StockWaitlistEntry.Status.WAITING,
    ).exists()


def count_waiting_for_plan(plan_id: int) -> int:
    return StockWaitlistEntry.objects.filter(
        plan_id=plan_id,
        status=StockWaitlistEntry.Status.WAITING,
    ).count()


@transaction.atomic
def subscribe_back_in_stock(*, customer: Customer, plan_id: int) -> tuple[StockWaitlistEntry | None, str]:
    """Subscribe a non-banned customer to a one-shot back-in-stock alert for an out-of-stock sellable plan."""
    locked_customer = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
    assert_customer_not_banned(locked_customer)

    plan = (
        ProductPlan.objects.sellable()
        .select_related("product__category")
        .filter(pk=plan_id)
        .first()
    )
    if plan is None:
        raise ValidationError("این پلن در حال حاضر در ویترین فعال نیست.")

    has_stock = plan.is_on_demand_fulfillment or StockUnit.objects.filter(
        plan_id=plan.pk,
        status=StockUnit.Status.AVAILABLE,
    ).exists()
    if has_stock:
        return None, "already_in_stock"

    existing = (
        StockWaitlistEntry.objects.select_for_update()
        .filter(
            customer=locked_customer,
            plan=plan,
            status=StockWaitlistEntry.Status.WAITING,
        )
        .first()
    )
    if existing is not None:
        return existing, "already_waiting"

    try:
        with transaction.atomic():
            entry = StockWaitlistEntry.objects.create(
                customer=locked_customer,
                plan=plan,
                status=StockWaitlistEntry.Status.WAITING,
            )
            return entry, "subscribed"
    except IntegrityError:
        existing = StockWaitlistEntry.objects.get(
            customer=locked_customer,
            plan=plan,
            status=StockWaitlistEntry.Status.WAITING,
        )
        return existing, "already_waiting"


@transaction.atomic
def unsubscribe_back_in_stock(*, customer: Customer, plan_id: int) -> bool:
    updated = StockWaitlistEntry.objects.filter(
        customer_id=customer.pk,
        plan_id=plan_id,
        status=StockWaitlistEntry.Status.WAITING,
    ).update(
        status=StockWaitlistEntry.Status.CANCELLED,
        updated_at=timezone.now(),
    )
    return updated > 0


@transaction.atomic
def dispatch_back_in_stock_alerts_for_plan(plan_id: int) -> int:
    """Enqueue personal Telegram back-in-stock notifications for all waiting users if plan is sellable & stocked."""
    if not StockWaitlistEntry.objects.filter(plan_id=plan_id, status=StockWaitlistEntry.Status.WAITING).exists():
        return 0

    plan = (
        ProductPlan.objects.sellable()
        .select_related("product__category")
        .filter(pk=plan_id)
        .first()
    )
    if plan is None:
        return 0

    avail_count = 0
    if not plan.is_on_demand_fulfillment:
        avail_count = StockUnit.objects.filter(
            plan_id=plan.pk,
            status=StockUnit.Status.AVAILABLE,
        ).count()
        if avail_count <= 0:
            return 0

    waiting_entries = list(
        StockWaitlistEntry.objects.select_for_update()
        .filter(plan_id=plan.pk, status=StockWaitlistEntry.Status.WAITING)
        .order_by("created_at", "pk")
    )
    if not waiting_entries:
        return 0

    customers_by_id = Customer.objects.in_bulk({e.customer_id for e in waiting_entries})
    now = timezone.now()

    stock_line = (
        f"📦 موجودی فعلی · {format_persian_amount(avail_count)} عدد\n"
        if not plan.is_on_demand_fulfillment
        else "⚡ وضعیت · آمادهٔ سفارش فوری\n"
    )
    alert_text = (
        f"🔔 مژده! محصول مورد نظر شما دوباره موجود شد!\n\n"
        f"محصول · {' '.join(plan.product.name.split())}\n"
        f"پلن · {' '.join(plan.name.split())} ({format_persian_amount(plan.duration_days)} روز)\n"
        f"قیمت فعلی · {format_persian_amount(plan.price)} {TOMAN_UNIT}\n"
        f"{stock_line}\n"
        f"⚡ ظرفیت محدود است؛ برای مشاهده و خرید فوری روی دکمهٔ زیر بزنید:"
    )

    notified_count = 0
    for entry in waiting_entries:
        cust = customers_by_id.get(entry.customer_id)
        if cust is None or not cust.telegram_id or cust.telegram_id <= 0 or cust.is_currently_banned():
            entry.status = StockWaitlistEntry.Status.CANCELLED
            entry.updated_at = now
            entry.save(update_fields=["status", "updated_at"])
            continue

        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:back_in_stock:entry:{entry.pk}",
            defaults={
                "kind": CustomerNotification.Kind.BACK_IN_STOCK,
                "customer": cust,
                "chat_id": cust.telegram_id,
                "target_plan": plan,
                "text": alert_text,
            },
        )
        entry.status = StockWaitlistEntry.Status.NOTIFIED
        entry.notified_at = now
        entry.updated_at = now
        entry.save(update_fields=["status", "notified_at", "updated_at"])
        notified_count += 1

    return notified_count


def dispatch_back_in_stock_alerts_for_plans(plan_ids: Iterable[int]) -> int:
    total = 0
    for pid in sorted({int(p) for p in plan_ids if p}):
        total += dispatch_back_in_stock_alerts_for_plan(pid)
    return total
