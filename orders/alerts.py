"""Shared automated operational alert engine and lease-fenced Telegram group outbox."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import re
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Now
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit, TOMAN_UNIT, USD_CENTS_UNIT
from catalog.selectors import LOW_STOCK_LIMIT, low_stock_plans
from .exchange_rates import format_money_amount, resolve_plan_toman_price
from .models import (
    AdminAlertEvent,
    AdminAlertSettings,
    CreditEntry,
    Customer,
    Order,
    PaymentReceipt,
    WalletTopUp,
)
from .reporting import format_persian_amount


ALERT_LEASE_SECONDS = 120
MAX_LOW_STOCK_THRESHOLD = 10000
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

_PROVIDER_LABELS = {
    "zibal": "درگاه آنلاین زیبال",
    "zarinpal": "درگاه آنلاین زرین‌پال",
    "telegram_stars": "تلگرام استارز (Telegram Stars)",
    "card_to_card": "کارت‌به‌کارت بانکی (تأیید اپراتور)",
    "cryptobot": "کریپتوبات تلگرام (@CryptoBot)",
    "ccpayment": "درگاه کریپتوی CCPayment",
}


@dataclass(frozen=True, slots=True)
class AlertRuntimeConfig:
    enabled: bool
    target_chat_id: int | None
    target_chat_title: str
    notify_successful_purchase: bool
    notify_wallet_topup: bool
    notify_low_stock: bool
    low_stock_threshold: int
    auto_backup_enabled: bool = False
    auto_backup_interval_hours: int = 24
    backup_target_chat_id: int | None = None
    backup_encrypt_archive: bool = True
    auto_health_report_enabled: bool = True
    last_auto_backup_at: object = None


@dataclass(frozen=True, slots=True)
class AdminAlertLease:
    event_id: int
    token: UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class AdminAlertPayload:
    event_id: int
    chat_id: int
    text: str


def get_alert_runtime_config() -> AlertRuntimeConfig:
    row = AdminAlertSettings.objects.filter(pk=1).first()
    if row is None:
        return AlertRuntimeConfig(
            enabled=False,
            target_chat_id=None,
            target_chat_title="",
            notify_successful_purchase=True,
            notify_wallet_topup=True,
            notify_low_stock=True,
            low_stock_threshold=LOW_STOCK_LIMIT,
            auto_backup_enabled=False,
            auto_backup_interval_hours=24,
            backup_target_chat_id=None,
            backup_encrypt_archive=True,
            auto_health_report_enabled=True,
            last_auto_backup_at=None,
        )
    return AlertRuntimeConfig(
        enabled=row.enabled,
        target_chat_id=row.target_chat_id,
        target_chat_title=row.target_chat_title,
        notify_successful_purchase=row.notify_successful_purchase,
        notify_wallet_topup=row.notify_wallet_topup,
        notify_low_stock=row.notify_low_stock,
        low_stock_threshold=row.low_stock_threshold,
        auto_backup_enabled=row.auto_backup_enabled,
        auto_backup_interval_hours=row.auto_backup_interval_hours,
        backup_target_chat_id=row.backup_target_chat_id,
        backup_encrypt_archive=row.backup_encrypt_archive,
        auto_health_report_enabled=row.auto_health_report_enabled,
        last_auto_backup_at=row.last_auto_backup_at,
    )


@transaction.atomic
def toggle_alert_flag(field_name: str) -> AdminAlertSettings:
    allowed = {
        "enabled",
        "notify_successful_purchase",
        "notify_wallet_topup",
        "notify_low_stock",
        "auto_backup_enabled",
        "backup_encrypt_archive",
        "auto_health_report_enabled",
    }
    if field_name not in allowed:
        raise ValidationError("گزینهٔ اعلان معتبر نیست.")
    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    setattr(obj, field_name, not getattr(obj, field_name))
    obj.save(update_fields=[field_name, "updated_at"])
    return obj


@transaction.atomic
def set_low_stock_threshold(raw_value) -> AdminAlertSettings:
    if isinstance(raw_value, str):
        cleaned = raw_value.translate(_DIGIT_MAP).replace(",", "").replace("٬", "").strip()
        if not re.fullmatch(r"[0-9]{1,5}", cleaned):
            raise ValidationError("عدد آستانهٔ موجودی اندک باید یک عدد صحیح بین ۰ تا ۱۰٬۰۰۰ باشد.")
        val = int(cleaned)
    elif isinstance(raw_value, int) and not isinstance(raw_value, bool):
        val = raw_value
    else:
        raise ValidationError("عدد آستانهٔ موجودی اندک معتبر نیست.")

    if not 0 <= val <= MAX_LOW_STOCK_THRESHOLD:
        raise ValidationError("عدد آستانهٔ موجودی اندک باید بین ۰ تا ۱۰٬۰۰۰ باشد.")

    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    obj.low_stock_threshold = val
    obj.save(update_fields=["low_stock_threshold", "updated_at"])
    return obj


@transaction.atomic
def bind_alert_target_chat(*, chat_id: int, chat_title: str = "", enable: bool = True) -> AdminAlertSettings:
    if not isinstance(chat_id, int) or isinstance(chat_id, bool) or chat_id == 0:
        raise ValidationError("شناسهٔ عددی گروه معتبر نیست.")
    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    obj.target_chat_id = chat_id
    obj.target_chat_title = " ".join((chat_title or "").split())[:200]
    if enable:
        obj.enabled = True
    obj.save(update_fields=["target_chat_id", "target_chat_title", "enabled", "updated_at"])
    return obj


@transaction.atomic
def set_alert_target_chat_from_input(raw_value: str) -> AdminAlertSettings:
    cleaned = (raw_value or "").translate(_DIGIT_MAP).replace(" ", "").strip()
    if not re.fullmatch(r"-?[1-9][0-9]{4,19}", cleaned):
        raise ValidationError("شناسهٔ عددی گروه معتبر نیست (نمونهٔ گروه: -1001234567890).")
    chat_id = int(cleaned)
    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    if obj.target_chat_id != chat_id:
        obj.target_chat_title = ""
    obj.target_chat_id = chat_id
    obj.save(update_fields=["target_chat_id", "target_chat_title", "updated_at"])
    return obj


@transaction.atomic
def set_backup_interval_hours(raw_value) -> AdminAlertSettings:
    if isinstance(raw_value, str):
        cleaned = raw_value.translate(_DIGIT_MAP).replace(",", "").replace("٬", "").strip()
        if not re.fullmatch(r"[0-9]{1,3}", cleaned):
            raise ValidationError("فاصلهٔ زمانی بکاپ خودکار باید عددی بین ۱ تا ۱۶۸ ساعت باشد.")
        val = int(cleaned)
    elif isinstance(raw_value, int) and not isinstance(raw_value, bool):
        val = raw_value
    else:
        raise ValidationError("فاصلهٔ زمانی بکاپ خودکار معتبر نیست.")
    if not 1 <= val <= 168:
        raise ValidationError("فاصلهٔ زمانی بکاپ خودکار باید بین ۱ تا ۱۶۸ ساعت باشد.")
    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    obj.auto_backup_interval_hours = val
    obj.save(update_fields=["auto_backup_interval_hours", "updated_at"])
    return obj


@transaction.atomic
def set_backup_target_chat_from_input(raw_value: str | None) -> AdminAlertSettings:
    cleaned = (raw_value or "").translate(_DIGIT_MAP).replace(" ", "").strip()
    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    if not cleaned or cleaned in ("0", "-", "پیشفرض", "پیش‌فرض", "default", "clear"):
        obj.backup_target_chat_id = None
        obj.save(update_fields=["backup_target_chat_id", "updated_at"])
        return obj
    if not re.fullmatch(r"-?[1-9][0-9]{4,19}", cleaned):
        raise ValidationError("شناسهٔ عددی گفت‌وگو یا کانال خصوصی بکاپ معتبر نیست (یا برای بازگشت به ادمین اصلی 0 بفرستید).")
    obj.backup_target_chat_id = int(cleaned)
    obj.save(update_fields=["backup_target_chat_id", "updated_at"])
    return obj


@transaction.atomic
def mark_auto_backup_completed(*, when=None) -> None:
    stamp = when or timezone.now()
    obj, _ = AdminAlertSettings.objects.select_for_update().get_or_create(pk=1)
    obj.last_auto_backup_at = stamp
    obj.save(update_fields=["last_auto_backup_at", "updated_at"])


def _customer_badge(customer: Customer) -> str:
    name = " ".join(customer.display_name.split()) or "بدون نام"
    uname = f"@{customer.username} · " if customer.username else ""
    return f"{name} ({uname}{customer.telegram_id})"


def _payment_method_label(order: Order, receipt: PaymentReceipt) -> str:
    if receipt.provider in _PROVIDER_LABELS:
        base = _PROVIDER_LABELS[receipt.provider]
        if receipt.provider == "telegram_stars":
            return f"{base} ({format_persian_amount(int(receipt.settled_amount))} ⭐)"
        return base
    if (receipt.reference or "").startswith("wallet-order:"):
        if order.amount == 0:
            if order.vip_discount_amount > 0 and not order.discount_code_text:
                return "رایگان با تخفیف ۱۰۰٪ VIP / اختصاصی"
            return "رایگان با کد تخفیف ۱۰۰٪"
        return "کیف‌پول دلاری فروشگاه" if order.unit == USD_CENTS_UNIT else "کیف‌پول فروشگاه"
    if order.amount == 0:
        return "رایگان"
    return "ثبت سیستمی / آزمایشی"


def enqueue_purchase_and_stock_alerts(*, order: Order, receipt: PaymentReceipt) -> None:
    """Atomically enqueue purchase & low-stock group alerts inside the confirmed sale transaction."""
    cfg = get_alert_runtime_config()
    if not cfg.enabled or not cfg.target_chat_id:
        return

    remaining_available: int | None = None
    plan_obj: ProductPlan | None = None
    if order.plan_id is not None:
        plan_obj = (
            ProductPlan.objects.select_related("product__category")
            .filter(pk=order.plan_id)
            .first()
        )
        if not order.is_manual_fulfillment and not order.is_supplier_fulfillment:
            remaining_available = StockUnit.objects.filter(
                plan_id=order.plan_id,
                status=StockUnit.Status.AVAILABLE,
            ).count()

    if cfg.notify_successful_purchase:
        customer = order.customer if "customer" in order._state.fields_cache else Customer.objects.get(pk=order.customer_id)
        if order.is_supplier_fulfillment:
            heading = "🌐 خرید موفق جدید (فروش مجدد از API تأمین‌کننده)"
        elif order.is_manual_fulfillment:
            heading = "👨‍💻 خرید جدید (تحویل دستی — منتظر اقدام اپراتور)"
        else:
            heading = "🟢 خرید موفق جدید در فروشگاه"
        qty_suffix = f" × {format_persian_amount(order.quantity)} عدد" if order.quantity > 1 else ""
        lines = [
            heading,
            f"شمارهٔ سفارش · {order.number}",
            f"مشتری · {_customer_badge(customer)}",
            f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())} ({format_persian_amount(order.duration_days)} روز){qty_suffix}",
            f"مبلغ نهایی · {format_money_amount(order.amount, order.unit)}",
        ]
        if order.discount_amount > 0:
            coupon_part_amt = max(Decimal(0), order.discount_amount - order.vip_discount_amount)
            if order.vip_discount_amount > 0 and coupon_part_amt > 0:
                lines.append(
                    f"تخفیف اعمال‌شده · کل {format_money_amount(order.discount_amount, order.unit)} "
                    f"(VIP {format_persian_amount(order.vip_discount_percent_snapshot)}٪: "
                    f"{format_money_amount(order.vip_discount_amount, order.unit)} + کد {order.discount_code_text}: "
                    f"{format_money_amount(coupon_part_amt, order.unit)})"
                )
            elif order.vip_discount_amount > 0:
                lines.append(
                    f"تخفیف اعمال‌شده · {format_money_amount(order.vip_discount_amount, order.unit)} "
                    f"(تخفیف خودکار VIP / اختصاصی {format_persian_amount(order.vip_discount_percent_snapshot)}٪)"
                )
            else:
                code_part = f" (کد {order.discount_code_text})" if order.discount_code_text else ""
                lines.append(f"تخفیف اعمال‌شده · {format_money_amount(order.discount_amount, order.unit)}{code_part}")
        lines.append(f"روش پرداخت · {_payment_method_label(order, receipt)}")
        if order.is_supplier_fulfillment:
            sup_lbl = order.supplier_provider_name_snapshot or "API خارجی"
            srv_lbl = order.supplier_service_id_snapshot or "—"
            lines.append(f"نوع تحویل · 🌐 تأمین خودکار از API («{sup_lbl}» · سرویس: {srv_lbl})")
            if order.supplier_cost_amount_snapshot is not None and order.unit == TOMAN_UNIT:
                est_profit = order.amount - order.supplier_cost_amount_snapshot
                lines.append(f"💰 سود ناخالص تخمینی · {format_persian_amount(est_profit)} {TOMAN_UNIT}")
            if order.customer_input:
                lines.append(f"📝 مشخصات ارسالی مشتری · {order.customer_input}")
        elif order.is_manual_fulfillment:
            lines.append("نوع تحویل · تحویل دستی توسط اپراتور")
            if order.customer_input:
                lines.append(f"📝 مشخصات ارسالی مشتری · {order.customer_input}")
        elif remaining_available is not None:
            lines.append(f"📦 موجودی آزاد باقی‌ماندهٔ این پلن · {format_persian_amount(remaining_available)} عدد")

        AdminAlertEvent.objects.get_or_create(
            dedup_key=f"purchase:{order.pk}",
            defaults={
                "kind": AdminAlertEvent.Kind.PURCHASE,
                "chat_id": cfg.target_chat_id,
                "text": "\n".join(lines),
                "order": order,
                "plan": plan_obj,
            },
        )

    if (
        cfg.notify_low_stock
        and not order.is_manual_fulfillment
        and not order.is_supplier_fulfillment
        and remaining_available is not None
        and plan_obj is not None
        and not plan_obj.is_on_demand_fulfillment
        and plan_obj.is_active
        and plan_obj.product.is_active
        and plan_obj.product.category.is_active
        and remaining_available <= cfg.low_stock_threshold
    ):
        if remaining_available == 0:
            heading = "🚨 هشدار اتمام موجودی محصول!"
            stock_line = "📦 موجودی آزاد فعلی · ۰ عدد (ناموجود شد!)"
        else:
            heading = "⚠️ هشدار موجودی اندک محصول"
            stock_line = f"📦 موجودی آزاد باقی‌مانده · {format_persian_amount(remaining_available)} عدد"

        low_lines = [
            heading,
            f"دسته‌بندی · {' '.join(plan_obj.product.category.name.split())}",
            f"محصول · {' '.join(plan_obj.product.name.split())}",
            f"پلن · {' '.join(plan_obj.name.split())} ({format_persian_amount(resolve_plan_toman_price(plan_obj))} {TOMAN_UNIT})",
            stock_line,
            f"حد آستانهٔ تنظیم‌شده در پنل · {format_persian_amount(cfg.low_stock_threshold)} عدد",
        ]
        AdminAlertEvent.objects.get_or_create(
            dedup_key=f"low_stock:order:{order.pk}:plan:{plan_obj.pk}:avail:{remaining_available}",
            defaults={
                "kind": AdminAlertEvent.Kind.LOW_STOCK,
                "chat_id": cfg.target_chat_id,
                "text": "\n".join(low_lines),
                "order": order,
                "plan": plan_obj,
            },
        )


def enqueue_wallet_topup_alert(*, topup: WalletTopUp, new_balance: Decimal) -> None:
    """Atomically enqueue a group alert when a customer's gateway wallet top-up is confirmed."""
    cfg = get_alert_runtime_config()
    if not cfg.enabled or not cfg.target_chat_id or not cfg.notify_wallet_topup:
        return

    customer = topup.customer if "customer" in topup._state.fields_cache else Customer.objects.get(pk=topup.customer_id)
    method = _PROVIDER_LABELS.get(topup.provider, topup.provider)
    if topup.provider == "telegram_stars":
        method = f"{method} ({format_persian_amount(int(topup.expected_amount))} ⭐)"

    wallet_kind = "کیف‌پول دلاری" if topup.credit_unit == USD_CENTS_UNIT else "کیف‌پول"
    lines = [
        f"💳 شارژ موفق {wallet_kind} مشتری",
        f"شمارهٔ تراکنش · {topup.number}",
        f"مشتری · {_customer_badge(customer)}",
        f"مبلغ شارژ · {format_money_amount(topup.credit_amount, topup.credit_unit)}",
        f"روش پرداخت · {method}",
        f"👛 اعتبار فعلی {wallet_kind} مشتری · {format_money_amount(new_balance, topup.credit_unit)}",
    ]
    AdminAlertEvent.objects.get_or_create(
        dedup_key=f"topup:{topup.pk}",
        defaults={
            "kind": AdminAlertEvent.Kind.WALLET_TOPUP,
            "chat_id": cfg.target_chat_id,
            "text": "\n".join(lines),
            "wallet_topup": topup,
        },
    )


def enqueue_manual_wallet_topup_alert(*, entry: CreditEntry, customer: Customer, new_balance: Decimal, actor) -> None:
    """Atomically enqueue a group alert when staff manually adds credit to a customer's wallet."""
    if actor is None or entry.amount <= 0:
        return
    cfg = get_alert_runtime_config()
    if not cfg.enabled or not cfg.target_chat_id or not cfg.notify_wallet_topup:
        return

    wallet_kind = "کیف‌پول دلاری" if entry.unit == USD_CENTS_UNIT else "کیف‌پول"
    lines = [
        f"💳 افزایش دستی اعتبار {wallet_kind} توسط مدیر",
        f"مشتری · {_customer_badge(customer)}",
        f"مبلغ افزوده‌شده · {format_money_amount(entry.amount, entry.unit)}",
        f"ثبت‌کننده · {actor.get_username()}",
        f"توضیح · {entry.note}",
        f"👛 اعتبار فعلی {wallet_kind} مشتری · {format_money_amount(new_balance, entry.unit)}",
    ]
    AdminAlertEvent.objects.get_or_create(
        dedup_key=f"manual_topup:{entry.pk}",
        defaults={
            "kind": AdminAlertEvent.Kind.WALLET_TOPUP,
            "chat_id": cfg.target_chat_id,
            "text": "\n".join(lines),
        },
    )


@transaction.atomic
def enqueue_test_group_alert() -> AdminAlertEvent:
    cfg = get_alert_runtime_config()
    if not cfg.target_chat_id:
        raise ValidationError("ابتدا شناسهٔ عددی گروه تلگرام را ثبت کنید (یا دستور /bind_alerts را داخل گروه بفرستید).")

    low_count = low_stock_plans(threshold=cfg.low_stock_threshold).count()
    state_txt = "فعال 🟢" if cfg.enabled else "غیرفعال 🔴"
    lines = [
        "🧪 پیام آزمایشی اتصال سیستم اعلان خودکار",
        f"وضعیت کل اعلان‌ها · {state_txt}",
        f"اعلان خرید موفق · {'فعال ✅' if cfg.notify_successful_purchase else 'غیرفعال ❌'}",
        f"اعلان شارژ کیف‌پول · {'فعال ✅' if cfg.notify_wallet_topup else 'غیرفعال ❌'}",
        f"اعلان موجودی اندک · {'فعال ✅' if cfg.notify_low_stock else 'غیرفعال ❌'} (حد آستانه: {format_persian_amount(cfg.low_stock_threshold)} عدد)",
        f"📦 تعداد پلن‌های دارای موجودی اندک در این لحظه · {format_persian_amount(low_count)} پلن",
    ]
    return AdminAlertEvent.objects.create(
        kind=AdminAlertEvent.Kind.TEST,
        dedup_key=f"test:{uuid4().hex}",
        chat_id=cfg.target_chat_id,
        text="\n".join(lines),
    )


# ---------------------------------------------------------------------------
# Lease-Fenced Outbox Claim / Load / Finish / Fail
# ---------------------------------------------------------------------------


@transaction.atomic
def claim_admin_alert() -> AdminAlertLease | None:
    ready = Q(status=AdminAlertEvent.Status.PENDING, available_at__lte=Now())
    expired = Q(status=AdminAlertEvent.Status.PROCESSING, lease_until__lte=Now())
    ev = (
        AdminAlertEvent.objects.select_for_update(skip_locked=True)
        .filter(ready | expired)
        .order_by("available_at", "id")
        .first()
    )
    if ev is None:
        return None
    if ev.status == AdminAlertEvent.Status.PROCESSING:
        ev.automatic_retries += 1
    ev.status = AdminAlertEvent.Status.PROCESSING
    ev.attempts += 1
    ev.lease_token = uuid4()
    ev.lease_until = Now() + timedelta(seconds=ALERT_LEASE_SECONDS)
    ev.save(update_fields=["status", "attempts", "lease_token", "lease_until", "automatic_retries"])
    return AdminAlertLease(ev.pk, ev.lease_token, ev.attempts)


def _current_alert_lease(lease: AdminAlertLease):
    return AdminAlertEvent.objects.filter(
        pk=lease.event_id,
        status=AdminAlertEvent.Status.PROCESSING,
        lease_token=lease.token,
        lease_until__gt=Now(),
    )


def load_admin_alert(lease: AdminAlertLease) -> AdminAlertPayload | None:
    ev = _current_alert_lease(lease).only("id", "chat_id", "text").first()
    if ev is None:
        return None
    return AdminAlertPayload(event_id=ev.pk, chat_id=ev.chat_id, text=ev.text)


def finish_admin_alert(lease: AdminAlertLease, telegram_message_id: int) -> bool:
    if not isinstance(telegram_message_id, int) or isinstance(telegram_message_id, bool) or telegram_message_id <= 0:
        raise ValueError("Invalid Telegram message ID.")
    return bool(
        _current_alert_lease(lease).update(
            status=AdminAlertEvent.Status.DELIVERED,
            delivered_at=Now(),
            telegram_message_id=telegram_message_id,
            lease_token=None,
            lease_until=None,
            last_error="",
            last_error_at=None,
        )
    )


def fail_admin_alert(
    lease: AdminAlertLease,
    reason: str,
    *,
    retry_after: int | None = None,
) -> bool:
    error = reason if reason in AdminAlertEvent.Error.values else AdminAlertEvent.Error.INVALID_RESPONSE
    changes = {
        "last_error": error,
        "last_error_at": Now(),
        "lease_token": None,
        "lease_until": None,
    }
    if retry_after is None:
        changes["status"] = AdminAlertEvent.Status.FAILED
    else:
        changes["status"] = AdminAlertEvent.Status.PENDING
        changes["available_at"] = Now() + timedelta(seconds=max(1, retry_after))
        changes["automatic_retries"] = F("automatic_retries") + 1
    return bool(_current_alert_lease(lease).update(**changes))
