"""Shared manual order fulfillment, operator notifications, and 1-click refund-to-wallet engine."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Now
from django.utils import timezone

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from .bot_permissions import SCOPE_MANUAL_FULFILL, authorized_chat_ids_for_scope
from .exchange_rates import format_money_amount
from .models import CreditEntry, Customer, CustomerNotification, DeliveryJob, Order, OrderSettlement
from .reporting import format_persian_amount


def waiting_manual_orders():
    return (
        Order.objects.select_related("customer", "plan__product")
        .filter(
            status=Order.Status.CONFIRMED,
            is_manual_fulfillment=True,
            manual_fulfillment_status=Order.ManualFulfillmentStatus.WAITING_OPERATOR,
        )
        .order_by("placed_at", "pk")
    )


def enqueue_manual_order_operator_notifications(*, order: Order) -> None:
    """Notify authorized bot operators in private chat whenever a manual-fulfillment order is paid."""
    if not order.is_manual_fulfillment:
        return
    admin_ids = set(authorized_chat_ids_for_scope(SCOPE_MANUAL_FULFILL))
    if not admin_ids:
        return

    buyer = order.customer if "customer" in order._state.fields_cache else Customer.objects.get(pk=order.customer_id)
    buyer_label = f"{' '.join(buyer.display_name.split())}" + (f" (@{buyer.username})" if buyer.username else "")
    qty_line = [f"تعداد درخواستی · {format_persian_amount(order.quantity)} عدد"] if order.quantity > 1 else []
    lines = [
        "👨‍💻 سفارش جدید «تحویل دستی» آمادهٔ انجام توسط اپراتور",
        f"شمارهٔ سفارش · {order.number}",
        f"مشتری · {buyer_label} [{buyer.telegram_id}]",
        f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())} ({format_persian_amount(order.duration_days)} روز)",
        *qty_line,
        f"مبلغ پرداخت‌شده · {format_money_amount(order.amount, order.unit)}",
    ]
    if order.customer_input:
        prompt_lbl = order.customer_input_prompt_snapshot or "مشخصات ارسالی مشتری"
        lines.append(f"\n📝 {prompt_lbl}:\n{order.customer_input}")
    lines.append("\n💡 برای تحویل یا مدیریت این سفارش دستور /manual را در ربات ارسال کنید (یا وارد پنل وب شوید).")
    body_text = "\n".join(lines)

    admin_customers = {
        c.telegram_id: c
        for c in Customer.objects.filter(telegram_id__in=admin_ids)
    }
    for tid in sorted(admin_ids):
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:manual_op:order:{order.pk}:adm:{tid}",
            defaults={
                "kind": CustomerNotification.Kind.MANUAL_ORDER_OP,
                "customer": admin_customers.get(tid),
                "chat_id": tid,
                "order": order,
                "text": body_text,
            },
        )


@transaction.atomic
def complete_manual_order_delivery(*, order_id: int, delivery_note: str, actor=None) -> Order:
    """Record the operator's fulfillment details and enqueue private Telegram delivery to the buyer."""
    cleaned_note = (delivery_note or "").strip()
    if not cleaned_note:
        raise ValidationError("متن یا اطلاعات تحویل به مشتری نمی‌تواند خالی باشد.")
    if len(cleaned_note) > 3500:
        raise ValidationError("متن تحویل حداکثر می‌تواند ۳٬۵۰۰ نویسه باشد.")

    order = Order.objects.select_for_update().select_related("customer").filter(pk=order_id).first()
    if order is None:
        raise ValidationError("سفارش مورد نظر یافت نشد.")
    if not order.is_manual_fulfillment:
        raise ValidationError("این سفارش از نوع تحویل خودکار انبار است.")
    if order.status != Order.Status.CONFIRMED:
        raise ValidationError("فقط سفارش‌های پرداخت‌شده و تأییدشده قابل تحویل هستند.")
    if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.REFUNDED:
        raise ValidationError("این سفارش قبلاً لغو و وجه آن بازگردانده شده است.")

    order.manual_delivery_note = cleaned_note
    order.manual_fulfillment_status = Order.ManualFulfillmentStatus.DELIVERED
    order.manual_fulfilled_at = timezone.now()
    if actor is not None and getattr(actor, "is_authenticated", False):
        order.manual_fulfilled_by = actor
    order.save(
        update_fields=[
            "manual_delivery_note",
            "manual_fulfillment_status",
            "manual_fulfilled_at",
            "manual_fulfilled_by",
        ]
    )

    job, created = DeliveryJob.objects.select_for_update().get_or_create(
        order=order,
        defaults={"status": DeliveryJob.Status.PENDING},
    )
    if not created and job.status != DeliveryJob.Status.PROCESSING:
        job.status = DeliveryJob.Status.PENDING
        job.available_at = Now()
        job.queued_at = Now()
        job.save(update_fields=["status", "available_at", "queued_at"])
    return order


@transaction.atomic
def refund_manual_order_to_wallet(*, order_id: int, reason: str, actor=None) -> Order:
    """Cancel an unfulfilled manual order, refund its paid Toman amount to the buyer's wallet, and notify them."""
    cleaned_reason = " ".join((reason or "").split())
    if not cleaned_reason:
        raise ValidationError("لطفاً علت لغو سفارش را برای اطلاع مشتری وارد کنید.")
    if len(cleaned_reason) > 500:
        raise ValidationError("متن علت لغو حداکثر می‌تواند ۵۰۰ نویسه باشد.")

    order = Order.objects.select_for_update().select_related("customer").filter(pk=order_id).first()
    if order is None:
        raise ValidationError("سفارش مورد نظر یافت نشد.")
    if not order.is_manual_fulfillment:
        raise ValidationError("این عملیات فقط مخصوص سفارش‌های تحویل دستی است.")
    if order.status != Order.Status.CONFIRMED:
        raise ValidationError("این سفارش در وضعیت تأییدشده نیست.")
    if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.REFUNDED:
        raise ValidationError("وجه این سفارش قبلاً به کیف‌پول مشتری بازگردانده شده است.")
    if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.DELIVERED:
        raise ValidationError("این سفارش قبلاً انجام و تحویل شده است.")
    if order.unit not in (TOMAN_UNIT, USD_CENTS_UNIT):
        raise ValidationError("واحد مالی سفارش برای بازگشت به کیف‌پول معتبر نیست.")

    buyer = Customer.objects.select_for_update(no_key=True).get(pk=order.customer_id)
    settlement = OrderSettlement.objects.select_for_update().filter(order=order).first()
    refund_amount = order.amount
    if settlement is not None:
        already_refunded = settlement.refunded_amount
        refundable = max(settlement.amount - already_refunded, 0)
        refund_amount = refundable
        if refundable > 0:
            settlement.refunded_amount = settlement.amount
            settlement.save(update_fields=["refunded_amount"])

    staff_actor = actor if (actor is not None and getattr(actor, "is_authenticated", False)) else None
    if refund_amount > 0:
        CreditEntry.objects.get_or_create(
            reference=f"manual-refund:order:{order.pk}",
            defaults={
                "customer": buyer,
                "kind": CreditEntry.Kind.REFUND,
                "amount": refund_amount,
                "unit": order.unit,
                "confirmed": True,
                "order": order,
                "actor": staff_actor,
                "note": f"بازگشت وجه سفارش دستی {order.number} · {cleaned_reason[:150]}",
            },
        )

    order.manual_fulfillment_status = Order.ManualFulfillmentStatus.REFUNDED
    order.manual_delivery_note = cleaned_reason
    order.manual_fulfilled_at = timezone.now()
    if staff_actor is not None:
        order.manual_fulfilled_by = staff_actor
    order.save(
        update_fields=[
            "manual_fulfillment_status",
            "manual_delivery_note",
            "manual_fulfilled_at",
            "manual_fulfilled_by",
        ]
    )

    if buyer.telegram_id > 0:
        wallet_lbl = "کیف‌پول دلاری شما" if order.unit == USD_CENTS_UNIT else "کیف‌پول شما"
        refund_line = (
            f"مبلغ {format_money_amount(refund_amount, order.unit)} به‌طور کامل به {wallet_lbl} در ربات بازگردانده شد."
            if refund_amount > 0
            else "سفارش رایگان شما لغو شد."
        )
        CustomerNotification.objects.get_or_create(
            dedup_key=f"notif:manual_refund:order:{order.pk}",
            defaults={
                "kind": CustomerNotification.Kind.MANUAL_REFUND,
                "customer": buyer,
                "chat_id": buyer.telegram_id,
                "order": order,
                "text": (
                    f"ℹ️ لغو سفارش و بازگشت وجه به کیف‌پول\n\n"
                    f"شمارهٔ سفارش · {order.number}\n"
                    f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}\n"
                    f"علت اعلام‌شده توسط اپراتور · {cleaned_reason}\n\n"
                    f"👛 {refund_line}"
                ),
            },
        )
    return order
