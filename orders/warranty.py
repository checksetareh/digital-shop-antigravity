"""Account warranty eligibility, audit trail, and atomic stock replacement (single & multi-unit safe)."""

from collections.abc import Sequence
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit
from catalog.selectors import get_storefront_config
from catalog.stock_crypto import open_payload
from config.operations import observe
from .alerts import get_alert_runtime_config
from .models import (
    AdminAlertEvent,
    CustomerNotification,
    DeliveryJob,
    Order,
    PaymentReceipt,
    SupportTicket,
    WarrantyReplacement,
)
from .renewals import SubscriptionWindow, compute_order_subscription_window, is_order_refunded
from .reporting import format_persian_amount
from .support import reply_to_support_ticket


@dataclass(frozen=True, slots=True)
class OrderWarrantyStatus:
    window: SubscriptionWindow | None
    is_under_warranty: bool
    is_stock_replaceable: bool
    available_stock_count: int
    replacements_count: int
    ineligible_reason: str = ""


@dataclass(frozen=True, slots=True)
class WarrantySoldUnitPreview:
    index: int
    unit_id: int
    kind_label: str
    preview: str


def _summarize_unit_payload(unit: StockUnit) -> str:
    try:
        raw = open_payload(unit.ciphertext)
    except Exception:
        return f"واحد #{unit.pk}"
    lines = [" ".join(line.split()) for line in (raw or "").splitlines() if line.strip()]
    if not lines:
        return f"واحد #{unit.pk}"
    summary = " | ".join(lines[:2])
    return (summary[:53] + "…") if len(summary) > 54 else summary


def list_order_sold_units_for_warranty(order: Order | None) -> list[WarrantySoldUnitPreview]:
    """Return ordered previews of all active SOLD StockUnits on `order` so operators can pick faulty unit(s)."""
    if order is None or not order.plan_id or order.is_manual_fulfillment or order.is_supplier_fulfillment:
        return []
    units = list(
        StockUnit.objects.filter(
            order_id=order.pk,
            status=StockUnit.Status.SOLD,
            plan_id=order.plan_id,
        ).order_by("pk")
    )
    return [
        WarrantySoldUnitPreview(
            index=idx,
            unit_id=u.pk,
            kind_label=u.get_kind_display(),
            preview=_summarize_unit_payload(u),
        )
        for idx, u in enumerate(units, start=1)
    ]


def inspect_order_warranty(order: Order | None, *, now=None) -> OrderWarrantyStatus:
    """Return full warranty & stock replacement eligibility snapshot for an order."""
    if order is None:
        return OrderWarrantyStatus(None, False, False, 0, 0, "سفارشی انتخاب نشده است.")
    ref_now = now or timezone.now()
    win = compute_order_subscription_window(order, now=ref_now)
    under_warranty = bool(win is not None and not win.is_expired)
    rep_count = WarrantyReplacement.objects.filter(order_id=order.pk).count()

    if order.status != Order.Status.CONFIRMED or is_order_refunded(order):
        return OrderWarrantyStatus(win, False, False, 0, rep_count, "سفارش قطعی نیست یا وجه آن بازگشت داده شده است.")
    if order.is_manual_fulfillment or order.is_supplier_fulfillment:
        return OrderWarrantyStatus(
            win,
            under_warranty,
            False,
            0,
            rep_count,
            "این سفارش از نوع تحویل دستی یا تأمین‌کنندهٔ API است (تعویض خودکار فقط برای سفارش‌های انبار کد است).",
        )
    if not order.plan_id:
        return OrderWarrantyStatus(win, under_warranty, False, 0, rep_count, "پلن سفارش مشخص نیست.")

    avail = StockUnit.objects.filter(plan_id=order.plan_id, status=StockUnit.Status.AVAILABLE).count()
    if avail < 1:
        return OrderWarrantyStatus(
            win,
            under_warranty,
            False,
            0,
            rep_count,
            "موجودی آزاد در انبار برای این پلن وجود ندارد. ابتدا انبار را شارژ کنید.",
        )
    return OrderWarrantyStatus(win, under_warranty, True, avail, rep_count, "")


def _enqueue_low_stock_after_replacement(order: Order, remaining_available: int) -> None:
    cfg = get_alert_runtime_config()
    if not cfg.enabled or not cfg.target_chat_id or not cfg.notify_low_stock:
        return
    if remaining_available > cfg.low_stock_threshold or not order.plan_id:
        return
    plan = ProductPlan.objects.select_related("product").filter(pk=order.plan_id).first()
    if plan is None:
        return
    heading = (
        "🚨 هشدار اتمام موجودی محصول (پس از تعویض گارانتی)"
        if remaining_available == 0
        else "⚠️ هشدار موجودی اندک (پس از تعویض گارانتی)"
    )
    text = (
        f"{heading}\n"
        f"محصول · {plan.product.name} — {plan.name}\n"
        f"موجودی آزاد باقی‌مانده · {format_persian_amount(remaining_available)} عدد\n"
        f"سفارش گارانتی · {order.number}"
    )
    AdminAlertEvent.objects.get_or_create(
        dedup_key=f"low_stock:warranty:{order.pk}:{remaining_available}:{timezone.now().strftime('%Y%m%d%H%M')}",
        defaults={
            "kind": AdminAlertEvent.Kind.LOW_STOCK,
            "chat_id": cfg.target_chat_id,
            "text": text,
            "order": order,
            "plan": plan,
        },
    )


@observe("orders.warranty.replace", expected=(ValidationError,))
@transaction.atomic
def issue_warranty_stock_replacements(
    *,
    order_id: int,
    target_stock_unit_ids: Sequence[int] | None = None,
    ticket_id: int | None = None,
    actor_staff=None,
    actor_telegram_id: int | None = None,
    note: str = "",
    close_ticket: bool = False,
) -> list[WarrantyReplacement]:
    """
    Atomically quarantine the selected faulty SOLD StockUnit(s) on `order` as ARCHIVED,
    allocate the exact same count of fresh AVAILABLE StockUnits as SOLD on `order` WITHOUT
    modifying OrderSettlement/revenue, re-queue DeliveryJob, and notify the customer.

    For multi-unit orders (`quantity > 1` or multiple SOLD units), `target_stock_unit_ids` MUST
    be explicitly specified so unit #1 is never silently assumed faulty by default.
    """
    storefront_cfg = get_storefront_config()
    if not storefront_cfg.warranty_auto_replace_enabled:
        raise ValidationError("قابلیت تعویض یک‌کلیکه اکانت از انبار هم‌اکنون در تنظیمات فروشگاه غیرفعال است.")

    order = (
        Order.objects.select_for_update(of=("self",))
        .select_related("customer", "settlement", "plan__product")
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        raise ValidationError("سفارش مورد نظر یافت نشد.")
    if order.status != Order.Status.CONFIRMED or is_order_refunded(order):
        raise ValidationError("تعویض گارانتی فقط برای سفارش‌های پرداخت‌شده و غیرمسترد مجاز است.")
    if order.is_manual_fulfillment or order.is_supplier_fulfillment or not order.plan_id:
        raise ValidationError("این سفارش از نوع تحویل خودکار انبار کد نیست.")

    has_verified_receipt = PaymentReceipt.objects.filter(
        order_id=order.pk,
        outcome=PaymentReceipt.Outcome.APPLIED,
        reported_customer_id=order.customer_id,
    ).exists()
    if not has_verified_receipt:
        raise ValidationError("رسید پرداخت تأییدشده برای این سفارش یافت نشد.")

    ticket: SupportTicket | None = None
    if ticket_id is not None:
        ticket = SupportTicket.objects.select_for_update().filter(pk=ticket_id).first()
        if ticket is None:
            raise ValidationError("تیکت مرتبط یافت نشد.")
        if ticket.customer_id != order.customer_id:
            raise ValidationError("این تیکت متعلق به خریدار این سفارش نیست.")

    all_sold_units = list(
        StockUnit.objects.select_for_update()
        .filter(order_id=order.pk, status=StockUnit.Status.SOLD, plan_id=order.plan_id)
        .order_by("pk")
    )
    if not all_sold_units:
        raise ValidationError("واحد موجودی فروخته‌شده‌ای روی این سفارش برای تعویض یافت نشد.")

    requested_ids: list[int] = []
    if target_stock_unit_ids is not None:
        seen_ids: set[int] = set()
        for raw_uid in target_stock_unit_ids:
            uid = int(raw_uid)
            if uid > 0 and uid not in seen_ids:
                seen_ids.add(uid)
                requested_ids.append(uid)

    is_multi_unit_order = len(all_sold_units) > 1 or int(order.quantity or 1) > 1
    if not requested_ids:
        if is_multi_unit_order:
            raise ValidationError(
                "این سفارش شامل چند اکانت/کد است؛ لطفاً مشخص کنید دقیقاً کدام واحد(های) معیوب باید تعویض شوند."
            )
        selected_old_units = [all_sold_units[0]]
    else:
        sold_by_id = {u.pk: u for u in all_sold_units}
        if any(uid not in sold_by_id for uid in requested_ids):
            raise ValidationError(
                "یکی از واحدهای انتخاب‌شده دیگر روی این سفارش فعال نیست (ممکن است قبلاً تعویض شده باشد). صفحه را بروزرسانی کنید."
            )
        selected_old_units = [sold_by_id[uid] for uid in requested_ids]

    needed = len(selected_old_units)
    new_units = list(
        StockUnit.objects.select_for_update(skip_locked=True)
        .filter(plan_id=order.plan_id, status=StockUnit.Status.AVAILABLE)
        .order_by("pk")[:needed]
    )
    if len(new_units) < needed:
        if needed == 1:
            raise ValidationError("موجودی آزاد در انبار برای این پلن وجود ندارد. لطفاً ابتدا موجودی جدید در انبار وارد کنید.")
        raise ValidationError(
            f"موجودی آزاد کافی در انبار برای تعویض {format_persian_amount(needed)} واحد وجود ندارد "
            f"(موجودی آزاد فعلی: {format_persian_amount(len(new_units))} عدد)."
        )

    cleaned_note = " ".join((note or "").split())[:500]
    staff_ref = actor_staff if (actor_staff is not None and getattr(actor_staff, "pk", None)) else None
    created_replacements: list[WarrantyReplacement] = []

    for old_unit, new_unit in zip(selected_old_units, new_units):
        old_unit.status = StockUnit.Status.ARCHIVED
        old_unit.order = None
        old_unit.save(update_fields=["status", "order"])

        new_unit.status = StockUnit.Status.SOLD
        new_unit.order = order
        new_unit.save(update_fields=["status", "order"])

        rep = WarrantyReplacement.objects.create(
            order=order,
            ticket=ticket,
            replaced_stock_unit=old_unit,
            replacement_stock_unit=new_unit,
            operator_staff=staff_ref,
            operator_telegram_id=actor_telegram_id,
            note=cleaned_note,
        )
        created_replacements.append(rep)

    now = timezone.now()
    job, _ = DeliveryJob.objects.select_for_update().get_or_create(
        order=order,
        defaults={"status": DeliveryJob.Status.PENDING, "available_at": now},
    )
    job.status = DeliveryJob.Status.PENDING
    job.available_at = now
    job.queued_at = now
    job.lease_token = None
    job.lease_until = None
    job.last_error = ""
    job.last_error_at = None
    job.save(
        update_fields=[
            "status",
            "available_at",
            "queued_at",
            "lease_token",
            "lease_until",
            "last_error",
            "last_error_at",
        ]
    )

    remaining_avail = StockUnit.objects.filter(plan_id=order.plan_id, status=StockUnit.Status.AVAILABLE).count()
    _enqueue_low_stock_after_replacement(order, remaining_avail)

    if needed == 1 and not is_multi_unit_order:
        unit_desc = "یک واحد اکانت/کد سالم جایگزین از انبار برای شما تخصیص یافت و هم‌اکنون در پیام جداگانهٔ تحویل در همین گفت‌وگو برایتان ارسال می‌شود."
    else:
        unit_desc = (
            f"تعداد {format_persian_amount(needed)} واحد معیوب از مجموع {format_persian_amount(len(all_sold_units))} واحد این سفارش "
            f"با واحدهای سالم جدید از انبار تعویض شد و بستهٔ به‌روزشدهٔ سفارش هم‌اکنون در پیام تحویل برایتان ارسال می‌شود."
        )

    if ticket is not None:
        reply_lines = [
            f"🛡️ گارانتی سفارش {order.number} فعال و اجرا شد:",
            unit_desc,
        ]
        if cleaned_note:
            reply_lines.append(f"توضیح پشتیبانی: {cleaned_note}")
        reply_to_support_ticket(
            ticket_id=ticket.pk,
            body="\n".join(reply_lines),
            author_staff=actor_staff,
            author_telegram_id=actor_telegram_id,
            close_ticket=close_ticket,
        )
    elif order.customer.telegram_id > 0:
        notif_lines = [
            f"🛡️ تعویض گارانتی سفارش {order.number}",
            f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}",
            "",
            unit_desc,
        ]
        if cleaned_note:
            notif_lines.append(f"توضیح پشتیبانی · {cleaned_note}")
        CustomerNotification.objects.create(
            kind=CustomerNotification.Kind.WARRANTY_REPLACEMENT,
            dedup_key=f"warranty-rep:{created_replacements[-1].pk}",
            customer=order.customer,
            chat_id=order.customer.telegram_id,
            order=order,
            text="\n".join(notif_lines),
        )

    return created_replacements


def issue_warranty_stock_replacement(
    *,
    order_id: int,
    target_stock_unit_id: int | None = None,
    target_stock_unit_ids: Sequence[int] | None = None,
    ticket_id: int | None = None,
    actor_staff=None,
    actor_telegram_id: int | None = None,
    note: str = "",
    close_ticket: bool = False,
) -> WarrantyReplacement:
    ids = target_stock_unit_ids
    if ids is None and target_stock_unit_id is not None:
        ids = [int(target_stock_unit_id)]
    replacements = issue_warranty_stock_replacements(
        order_id=order_id,
        target_stock_unit_ids=ids,
        ticket_id=ticket_id,
        actor_staff=actor_staff,
        actor_telegram_id=actor_telegram_id,
        note=note,
        close_ticket=close_ticket,
    )
    return replacements[-1]
