"""Safe UTF-8-BOM accounting CSV exports for Orders, CreditEntries, and WalletTopUps (zero decrypted secrets)."""

import csv
from io import StringIO
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.utils import timezone

from catalog.selectors import get_storefront_config
from .models import CreditEntry, DeliveryJob, Order, WalletTopUp


TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_DANGEROUS_PREFIXES = ("=", "+", "@", "\t", "\r", "|")


def sanitize_csv_cell(value) -> str:
    """Prevent spreadsheet formula injection while preserving plain negative numbers like -50000."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "بله" if value else "خیر"
    if isinstance(value, int):
        return str(value)
    text = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    stripped = text.lstrip(" ")
    if not stripped:
        return ""
    first = stripped[0]
    if first in _DANGEROUS_PREFIXES:
        return "'" + text
    if first == "-" and not stripped[1:].isdigit():
        return "'" + text
    return text


def _iso_tehran(dt) -> str:
    if dt is None:
        return ""
    return dt.astimezone(TEHRAN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def assert_web_csv_export_enabled() -> None:
    if not get_storefront_config().web_csv_export_enabled:
        raise PermissionDenied("خروجی CSV حسابداری در تنظیمات ویترین فروشگاه غیرفعال شده است.")


def _csv_http_response(filename_prefix: str, headers: list[str], rows: list[list]) -> HttpResponse:
    buf = StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for clean Persian rendering in Microsoft Excel
    writer = csv.writer(buf)
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    stamp = timezone.now().astimezone(TEHRAN_TZ).strftime("%Y%m%d-%H%M%S")
    response = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename_prefix}-{stamp}.csv"'
    response["Cache-Control"] = "no-store, private"
    return response


def export_orders_csv_response(queryset, *, max_rows: int = 10000) -> HttpResponse:
    """Export filtered orders for accounting without ever decrypting or exposing StockUnit ciphertexts."""
    assert_web_csv_export_enabled()
    qs = (
        queryset.select_related("customer", "settlement", "delivery_job")
        .order_by("-placed_at", "-pk")[: max(1, int(max_rows))]
    )
    headers = [
        "شماره سفارش",
        "تاریخ ثبت (تهران)",
        "وضعیت سفارش",
        "شناسه تلگرام مشتری",
        "نام مشتری",
        "نام کاربری تلگرام",
        "شماره موبایل تأییدشده",
        "محصول",
        "پلن",
        "مدت (روز)",
        "تعداد",
        "قیمت واحد (زمان سفارش)",
        "سطح VIP",
        "درصد تخفیف VIP",
        "مبلغ تخفیف VIP",
        "کد تخفیف",
        "مبلغ تخفیف کل",
        "مبلغ نهایی سفارش",
        "واحد مالی",
        "مبلغ تسویه‌شده",
        "مبلغ بازگشتی",
        "زمان تسویه",
        "مرجع تسویه",
        "نوع تحویل",
        "وضعیت تحویل",
    ]
    rows = []
    for order in qs:
        cust = order.customer
        settlement = getattr(order, "settlement", None)
        job = getattr(order, "delivery_job", None)
        if order.is_supplier_fulfillment:
            fulfill_kind = f"API تأمین‌کننده ({order.supplier_provider_name_snapshot or 'Resell'})"
            fulfill_state = order.get_supplier_fulfillment_status_display()
        elif order.is_manual_fulfillment:
            fulfill_kind = "تحویل دستی اپراتور"
            fulfill_state = order.get_manual_fulfillment_status_display()
        else:
            fulfill_kind = "انبار کد خودکار"
            fulfill_state = job.get_status_display() if isinstance(job, DeliveryJob) else "—"

        rows.append(
            [
                order.number,
                _iso_tehran(order.placed_at),
                order.get_status_display(),
                cust.telegram_id if cust else "",
                cust.display_name if cust else "",
                f"@{cust.username}" if (cust and cust.username) else "",
                cust.verified_phone_number if (cust and cust.verified_phone_number) else "",
                order.product_name,
                order.plan_name,
                order.duration_days,
                order.quantity,
                int(order.unit_price_snapshot) if order.unit_price_snapshot is not None else "",
                order.vip_tier_snapshot or "",
                order.vip_discount_percent_snapshot,
                int(order.vip_discount_amount),
                order.discount_code_text or "",
                int(order.discount_amount),
                int(order.amount),
                order.unit,
                int(settlement.amount) if settlement else 0,
                int(settlement.refunded_amount) if settlement else 0,
                _iso_tehran(settlement.settled_at) if settlement else "",
                settlement.reference if settlement else "",
                fulfill_kind,
                fulfill_state,
            ]
        )
    return _csv_http_response("orders-accounting", headers, rows)


def export_credit_entries_csv_response(queryset, *, max_rows: int = 10000) -> HttpResponse:
    """Export wallet ledger entries for financial audit."""
    assert_web_csv_export_enabled()
    qs = (
        queryset.select_related("customer", "order", "wallet_topup", "actor")
        .order_by("-created_at", "-pk")[: max(1, int(max_rows))]
    )
    headers = [
        "شناسه گردش",
        "تاریخ ثبت (تهران)",
        "شناسه تلگرام مشتری",
        "نام مشتری",
        "نام کاربری",
        "نوع گردش",
        "مبلغ گردش",
        "واحد",
        "قطعی‌شده",
        "شماره سفارش مرتبط",
        "شماره شارژ کیف‌پول",
        "ثبت‌کننده",
        "مرجع یکتا",
        "توضیح",
    ]
    rows = []
    for entry in qs:
        cust = entry.customer
        rows.append(
            [
                entry.pk,
                _iso_tehran(entry.created_at),
                cust.telegram_id if cust else "",
                cust.display_name if cust else "اپراتور تلگرام",
                f"@{cust.username}" if (cust and cust.username) else "",
                entry.get_kind_display(),
                int(entry.amount),
                entry.unit,
                entry.confirmed,
                entry.order.number if entry.order_id else "",
                entry.wallet_topup.number if entry.wallet_topup_id else "",
                entry.actor.get_username() if entry.actor_id else "سیستم",
                entry.reference,
                entry.note,
            ]
        )
    return _csv_http_response("wallet-ledger", headers, rows)


def export_wallet_topups_csv_response(queryset, *, max_rows: int = 10000) -> HttpResponse:
    """Export gateway/Stars/C2C wallet top-up transactions for reconciliation."""
    assert_web_csv_export_enabled()
    qs = (
        queryset.select_related("customer")
        .order_by("-created_at", "-pk")[: max(1, int(max_rows))]
    )
    headers = [
        "شماره تراکنش شارژ",
        "تاریخ ایجاد (تهران)",
        "وضعیت",
        "جزئیات فنی",
        "شناسه تلگرام مشتری",
        "نام مشتری",
        "مبلغ شارژ کیف‌پول",
        "واحد اعتبار",
        "کانال پرداخت",
        "درگاه / روش",
        "محیط",
        "مبلغ درگاه",
        "واحد درگاه",
        "مرجع درگاه",
        "مرجع تراکنش",
        "شماره پیگیری بانکی",
        "زمان تسویه (تهران)",
    ]
    rows = []
    for topup in qs:
        cust = topup.customer
        rows.append(
            [
                topup.number,
                _iso_tehran(topup.created_at),
                topup.get_status_display(),
                topup.reason,
                cust.telegram_id if cust else "",
                cust.display_name if cust else "",
                int(topup.credit_amount),
                topup.credit_unit,
                topup.get_channel_display(),
                topup.provider,
                topup.environment,
                int(topup.expected_amount),
                topup.expected_unit,
                topup.provider_reference,
                topup.transaction_reference,
                topup.bank_reference,
                _iso_tehran(topup.settled_at),
            ]
        )
    return _csv_http_response("wallet-topups", headers, rows)
