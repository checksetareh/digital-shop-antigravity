from contextlib import closing
from decimal import Decimal
from http.client import HTTPSConnection
import json
from secrets import token_hex

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.views.main import ChangeList
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import formats, timezone
from django.utils.html import format_html

from catalog.admin import PriceInput
from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from catalog.selectors import get_storefront_config
from .admin_filters import DueReservationFilter, OrderPeriodProductFilter
from .alerts import enqueue_test_group_alert, get_alert_runtime_config
from .backups import resolve_backup_target_chat_id
from .crypto_gateways import is_ccpayment_ready, is_cryptobot_ready
from .exchange_rates import (
    format_money_amount,
    format_usd_cents,
    get_usd_exchange_rate_snapshot,
    refresh_live_usd_toman_rate,
    usd_decimal_to_cents,
)
from .bot_permissions import (
    ROLE_SHORT_LABELS,
    bot_role_display_label,
    resolve_bot_staff_role,
    set_customer_bot_admin_role,
)
from .csv_exports import (
    export_credit_entries_csv_response,
    export_orders_csv_response,
    export_wallet_topups_csv_response,
)
from .broadcasts import (
    cancel_broadcast_campaign,
    count_broadcast_audience,
    pause_broadcast_campaign,
    start_or_resume_broadcast_campaign,
)
from .card_to_card import (
    ROTATION_LABELS,
    approve_card_to_card_submission,
    card_remaining_daily_capacity,
    cards_with_today_usage,
    pending_c2c_submissions_queryset,
    reject_card_to_card_submission,
)
from .delivery import delayed_deliveries, request_redelivery
from .gateways import get_gateway_runtime_config, toman_routing_status_label
from .loyalty import get_global_loyalty_stats, get_loyalty_runtime_config
from .manual_fulfillment import complete_manual_order_delivery, refund_manual_order_to_wallet
from .phone_verification import (
    clear_customer_verified_phone,
    phone_scope_label,
    phone_verification_summary_stats,
    toggle_customer_phone_exempt,
)
from .suppliers import retry_supplier_fulfillment
from .models import (
    AdminAlertEvent,
    AdminAlertSettings,
    BroadcastCampaign,
    BroadcastRecipient,
    CardToCardSubmission,
    CreditEntry,
    Customer,
    CustomerNotification,
    DeliveryJob,
    DestinationBankCard,
    LoyaltyRewardSettings,
    Order,
    PaymentAttempt,
    PaymentGatewaySettings,
    PaymentReceipt,
    StockWaitlistEntry,
    SupplierFulfillmentJob,
    SupportMessage,
    SupportNotification,
    SupportTicket,
    VipProgramSettings,
    WalletTopUp,
    WarrantyReplacement,
)
from .selectors import (
    customers_with_wallet_summary,
    financial_review_order_ids,
    order_financial_summary,
    with_payment_state,
)
from .support import close_support_ticket, reopen_support_ticket, reply_to_support_ticket
from .vip import (
    TIER_METADATA,
    active_banned_customers_q,
    ban_customer,
    get_vip_runtime_config,
    get_vip_tier_distribution_stats,
    resolve_customer_vip_profile,
    set_customer_manual_vip_tier,
    set_customer_personal_discount,
    unban_customer,
)
from .wallet import adjust_customer_credit, confirmed_toman_balance, confirmed_usd_cents_balance
from .waitlist import dispatch_back_in_stock_alerts_for_plans
from .warranty import (
    inspect_order_warranty,
    issue_warranty_stock_replacements,
    list_order_sold_units_for_warranty,
)


def display_amount(value):
    integer, _, fraction = format(value, ",f").partition(".")
    fraction = fraction.rstrip("0")
    text = integer + ("." + fraction if fraction else "")
    return text.translate(str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫"))


def local_datetime(value):
    return formats.date_format(timezone.localtime(value), "DATETIME_FORMAT")


class SalesReadOnlyAdmin(admin.ModelAdmin):
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PaymentAttempt)
class PaymentAttemptAdmin(SalesReadOnlyAdmin):
    list_display = ("order_number", "channel", "provider", "environment", "expected_amount", "expected_unit", "status")
    list_filter = ("channel", "status")
    list_select_related = ("order",)
    ordering = ("-pk",)
    search_fields = ("order__number__exact", "provider_reference__exact", "receipts__transaction_reference__exact",
                     "receipts__bank_reference__exact")
    list_per_page = 50
    fields = readonly_fields = (
        "order_number", "channel", "provider", "environment", "merchant_account", "status", "reason",
        "expected_amount", "expected_unit", "provider_reference", "charge_references", "bank_references",
        "created_at", "updated_at",
    )

    @admin.display(description="شمارهٔ سفارش")
    def order_number(self, attempt):
        return attempt.order.number

    @admin.display(description="مراجع تراکنش")
    def charge_references(self, attempt):
        return "، ".join(attempt.receipts.order_by("pk").values_list("transaction_reference", flat=True)) or "—"

    @admin.display(description="مراجع بانکی")
    def bank_references(self, attempt):
        references = attempt.receipts.exclude(bank_reference="").order_by("pk").values_list("bank_reference", flat=True)
        return "، ".join(references) or "—"


class FinancialReviewFilter(admin.SimpleListFilter):
    title = "بررسی مالی"
    parameter_name = "review"

    def lookups(self, request, model_admin):
        return (("1", "نیازمند بررسی"),)

    def queryset(self, request, queryset):
        if self.value() == "1":
            return queryset.filter(pk__in=financial_review_order_ids())
        return queryset


class ManualFulfillmentFilter(admin.SimpleListFilter):
    title = "سفارش‌های تحویل دستی"
    parameter_name = "manual"

    def lookups(self, request, model_admin):
        return (
            ("waiting", "منتظر انجام اپراتور"),
            ("delivered", "تحویل دستی انجام‌شده"),
            ("refunded", "لغو و بازگشت وجه به کیف‌پول"),
            ("all_manual", "همهٔ سفارش‌های تحویل دستی"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "waiting":
            return queryset.filter(
                status=Order.Status.CONFIRMED,
                is_manual_fulfillment=True,
                manual_fulfillment_status=Order.ManualFulfillmentStatus.WAITING_OPERATOR,
            )
        if val == "delivered":
            return queryset.filter(
                is_manual_fulfillment=True,
                manual_fulfillment_status=Order.ManualFulfillmentStatus.DELIVERED,
            )
        if val == "refunded":
            return queryset.filter(
                is_manual_fulfillment=True,
                manual_fulfillment_status=Order.ManualFulfillmentStatus.REFUNDED,
            )
        if val == "all_manual":
            return queryset.filter(is_manual_fulfillment=True)
        return queryset


class SupplierFulfillmentFilter(admin.SimpleListFilter):
    title = "سفارش‌های فروش مجدد (API تأمین‌کننده)"
    parameter_name = "supplier"

    def lookups(self, request, model_admin):
        return (
            ("active_api", "در صف / در حال آماده‌سازی نزد تأمین‌کننده"),
            ("delivered", "تأمین و تحویل‌شده از API"),
            ("issues", "خطای API / منتقل‌شده به صف اپراتور"),
            ("all_supplier", "همهٔ سفارش‌های فروش مجدد API"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "active_api":
            return queryset.filter(
                is_supplier_fulfillment=True,
                supplier_fulfillment_status__in=(
                    Order.SupplierFulfillmentStatus.QUEUED,
                    Order.SupplierFulfillmentStatus.REMOTE_PROCESSING,
                ),
            )
        if val == "delivered":
            return queryset.filter(
                is_supplier_fulfillment=True,
                supplier_fulfillment_status=Order.SupplierFulfillmentStatus.DELIVERED,
            )
        if val == "issues":
            return queryset.filter(
                is_supplier_fulfillment=True,
                supplier_fulfillment_status__in=(
                    Order.SupplierFulfillmentStatus.FALLBACK_MANUAL,
                    Order.SupplierFulfillmentStatus.FAILED,
                ),
            )
        if val == "all_supplier":
            return queryset.filter(is_supplier_fulfillment=True)
        return queryset


class OrderChangeList(ChangeList):
    def get_filters_params(self, params=None):
        lookups = super().get_filters_params(params)
        lookups.pop("summary", None)
        return lookups


@admin.register(Order)
class OrderAdmin(SalesReadOnlyAdmin):
    change_form_template = "admin/orders/order/change_form.html"
    fulfill_salt = "orders.admin.manual_fulfill"
    warranty_salt = "orders.admin.warranty_replace"
    actions = ("export_selected_orders_csv",)
    list_display = ("number", "product_name", "quantity_display", "order_amount", "status", "delivery_state", "placed_at")
    list_filter = (
        "status",
        SupplierFulfillmentFilter,
        ManualFulfillmentFilter,
        OrderPeriodProductFilter,
        FinancialReviewFilter,
        DueReservationFilter,
    )
    search_fields = ("number__exact", "discount_code_text__iexact", "customer_input__icontains", "supplier_remote_order_id__exact")
    ordering = ("-pk",)
    list_per_page = 50
    show_full_result_count = False
    search_help_text = "شمارهٔ کامل سفارش، کد تخفیف، شناسهٔ سفارش تأمین‌کننده یا مشخصات اکانت مشتری را وارد کنید."
    show_facets = admin.ShowFacets.NEVER
    fieldsets = (
        ("سفارش", {"fields": ("number", "placed_at", "status", "product_name", "plan_name", "duration_days",
                              "quantity_detail_display", "order_amount", "discount_display", "fulfillment_kind_display",
                              "customer_input_display", "accepted_terms_display")}),
        ("تأمین‌کنندهٔ API (فروش مجدد)", {"fields": ("supplier_info_display",)}),
        ("رزرو", {"fields": ("reservation_state", "reserved_until")}),
        ("پرداخت", {"fields": ("payment_state", "settlement_info", "review_info")}),
        ("تحویل", {"fields": ("delivery_state", "manual_operator_note_display", "delivery_info")}),
    )
    readonly_fields = tuple(field for _, section in fieldsets for field in section["fields"])

    def get_queryset(self, request):
        return with_payment_state(super().get_queryset(request))

    def get_changelist(self, request, **kwargs):
        return OrderChangeList

    def get_actions(self, request):
        if not self.has_view_permission(request) or not get_storefront_config().web_csv_export_enabled:
            return {}
        actions = admin.ModelAdmin.get_actions(self, request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="📥 خروجی CSV حسابداری برای سفارش‌های انتخاب‌شده", permissions=["view"])
    def export_selected_orders_csv(self, request, queryset):
        return export_orders_csv_response(queryset)

    def changelist_view(self, request, extra_context=None):
        extra = dict(extra_context or {})
        csv_ok = self.has_view_permission(request) and get_storefront_config().web_csv_export_enabled
        extra["show_csv_export_button"] = csv_ok
        if csv_ok:
            qs_str = request.GET.urlencode()
            base_csv_url = reverse("admin:orders_order_export_csv")
            extra["csv_export_url"] = f"{base_csv_url}?{qs_str}" if qs_str else base_csv_url
        response = super().changelist_view(request, extra_context=extra)
        context = getattr(response, "context_data", None)
        if context and "cl" in context and request.user.has_perms(
            ("orders.view_ordersettlement", "orders.view_paymentreceipt")
        ):
            context["show_financial_summary"] = True
            query = request.GET.copy()
            show_totals = query.pop("summary", []) == ["1"]
            if not show_totals:
                query["summary"] = "1"
            context["summary_toggle_url"] = request.path + ("?" + query.urlencode() if query else "")
            context["summary_open"] = show_totals
            if not show_totals:
                return response
            summary = order_financial_summary(context["cl"].queryset)
            context["order_totals"] = [(Order.Status(r["status"]).label, display_amount(r["total"]))
                                       for r in summary["values"]]
            context["settlement_totals"] = [
                (Order.Status(r["order__status"]).label, r["order__unit"], display_amount(r["paid"]),
                 display_amount(r["refunded"])) for r in summary["settlements"]
            ]
            context["receipt_totals"] = [
                (PaymentReceipt.Outcome(r["outcome"]).label, r["settled_unit"], display_amount(r["total"]))
                for r in summary["receipts"]
            ]
        return response

    @admin.display(description="تعداد", ordering="quantity")
    def quantity_display(self, obj):
        return f"{display_amount(obj.quantity)} عدد"

    @admin.display(description="تعداد و قیمت واحد")
    def quantity_detail_display(self, obj):
        if obj.unit_price_snapshot is not None:
            return (
                f"{display_amount(obj.quantity)} عدد "
                f"(قیمت واحد کاتالوگ در زمان سفارش: {format_money_amount(obj.unit_price_snapshot, obj.unit)})"
            )
        return f"{display_amount(obj.quantity)} عدد"

    @admin.display(description="مبلغ سفارش", ordering="amount")
    def order_amount(self, obj):
        return format_money_amount(obj.amount, obj.unit)

    @admin.display(description="تخفیف ثبت‌شده")
    def discount_display(self, obj):
        if not obj.discount_amount:
            return "—"
        if obj.vip_discount_amount > 0:
            coupon_part = max(0, obj.discount_amount - obj.vip_discount_amount)
            tier_lbl = TIER_METADATA.get(obj.vip_tier_snapshot, ("VIP", "VIP"))[1]
            if coupon_part > 0 and obj.discount_code_text:
                return (
                    f"{format_money_amount(obj.discount_amount, obj.unit)} "
                    f"(VIP {tier_lbl} {display_amount(obj.vip_discount_percent_snapshot)}٪: "
                    f"{format_money_amount(obj.vip_discount_amount, obj.unit)} + کد {obj.discount_code_text}: "
                    f"{format_money_amount(coupon_part, obj.unit)})"
                )
            return (
                f"{format_money_amount(obj.vip_discount_amount, obj.unit)} "
                f"(تخفیف خودکار {tier_lbl} · {display_amount(obj.vip_discount_percent_snapshot)}٪)"
            )
        base = format_money_amount(obj.discount_amount, obj.unit)
        if obj.discount_code_text:
            return f"{base} (کد {obj.discount_code_text})"
        return base

    @admin.display(description="وضعیت رزرو")
    def reservation_state(self, obj):
        if obj.reserved_until is None:
            return "سابقهٔ رزرو ندارد"
        if obj.status != Order.Status.PENDING:
            return "پایان‌یافته"
        if obj.payment_unknown:
            return "در انتظار استعلام پرداخت"
        return "سررسیدشده" if obj.reserved_until <= timezone.now() else "فعال"

    @admin.display(description="وضعیت پرداخت")
    def payment_state(self, obj):
        settlement = getattr(obj, "settlement", None)
        states = []
        if settlement:
            states.append(obj.purchase_status_label if settlement.refunded_amount else "پرداخت تأیید شد")
        if obj.payment_unknown:
            states.append("در انتظار استعلام")
        if obj.has_review_receipt:
            states.append("نیازمند بررسی مالی")
        return " · ".join(states) or "تسویه ثبت نشده است"

    @admin.display(description="تسویه")
    def settlement_info(self, obj):
        settlement = getattr(obj, "settlement", None)
        if settlement:
            return (
                f"{local_datetime(settlement.settled_at)} · پرداخت‌شده {format_money_amount(settlement.amount, obj.unit)}"
                f" · بازگشتی {format_money_amount(settlement.refunded_amount, obj.unit)}"
            )

    @admin.display(description="آخرین رخداد بررسی مالی")
    def review_info(self, obj):
        if obj.has_review_receipt:
            receipt = obj.payment_receipts.filter(outcome=PaymentReceipt.Outcome.REVIEW).order_by("-recorded_at", "-pk").first()
            if receipt:
                reason = {
                    "customer_mismatch": "مغایرت مالک سفارش", "order_amount_mismatch": "مغایرت مبلغ یا واحد سفارش",
                    "settlement_amount_mismatch": "مغایرت مبلغ یا واحد تسویه", "already_confirmed": "تراکنش دیگر پس از تأیید",
                    "no_active_reservation": "رزرو فعال وجود ندارد", "reservation_expired": "پایان مهلت رزرو",
                    "reservation_mismatch": "مغایرت واحد رزروشده", "existing_settlement": "تسویهٔ قبلی برای سفارش",
                    "existing_settlement_reference": "تکرار مرجع تسویه",
                }.get(receipt.reason, "رسید نیازمند بررسی")
                return f"{local_datetime(receipt.recorded_at)} · {reason}"

    @admin.display(description="وضعیت تحویل", ordering="delivery_job__status")
    def delivery_state(self, obj):
        if obj.is_manual_fulfillment and obj.manual_fulfillment_status in (
            Order.ManualFulfillmentStatus.WAITING_OPERATOR,
            Order.ManualFulfillmentStatus.REFUNDED,
        ):
            return obj.get_manual_fulfillment_status_display()
        if obj.is_supplier_fulfillment and obj.supplier_fulfillment_status in (
            Order.SupplierFulfillmentStatus.QUEUED,
            Order.SupplierFulfillmentStatus.REMOTE_PROCESSING,
            Order.SupplierFulfillmentStatus.FAILED,
        ):
            return obj.get_supplier_fulfillment_status_display()
        job = getattr(obj, "delivery_job", None)
        return job.get_status_display() if job else "کار تحویل ثبت نشده"

    @admin.display(description="نوع تحویل سفارش")
    def fulfillment_kind_display(self, obj):
        if obj.is_supplier_fulfillment:
            sup = obj.supplier_provider_name_snapshot or "API خارجی"
            if obj.is_manual_fulfillment:
                return f"🌐 فروش مجدد API ({sup}) — منتقل‌شده به صف اپراتور"
            return f"🌐 تأمین خودکار از API ({sup})"
        return "تحویل دستی توسط اپراتور" if obj.is_manual_fulfillment else "تحویل خودکار از انبار کد"

    @admin.display(description="اطلاعات تأمین‌کننده و سود فروش مجدد")
    def supplier_info_display(self, obj):
        if not obj.is_supplier_fulfillment:
            return "—"
        parts = [
            f"تأمین‌کننده: {obj.supplier_provider_name_snapshot or '—'}",
            f"سرویس: {obj.supplier_service_id_snapshot or '—'}",
            f"وضعیت API: {obj.get_supplier_fulfillment_status_display()}",
        ]
        if obj.supplier_remote_order_id:
            parts.append(f"شناسهٔ سفارش راه دور: {obj.supplier_remote_order_id}")
        if obj.supplier_cost_amount_snapshot is not None and obj.unit == TOMAN_UNIT:
            profit = obj.amount - obj.supplier_cost_amount_snapshot
            parts.append(
                f"قیمت خرید: {display_amount(obj.supplier_cost_amount_snapshot)} {TOMAN_UNIT} · "
                f"سود ناخالص: {display_amount(profit)} {TOMAN_UNIT}"
            )
        if obj.supplier_last_error:
            parts.append(f"آخرین خطای API: {obj.supplier_last_error}")
        return " | ".join(parts)

    @admin.display(description="مشخصات ارسالی مشتری")
    def customer_input_display(self, obj):
        if not obj.customer_input:
            return "—"
        if obj.customer_input_prompt_snapshot:
            return f"{obj.customer_input_prompt_snapshot}\n{obj.customer_input}"
        return obj.customer_input

    @admin.display(description="تأیید قوانین اکانت پیش از خرید")
    def accepted_terms_display(self, obj):
        if not obj.accepted_terms_snapshot:
            return "— (این محصول در زمان سفارش نیازمند تأیید قوانین نبود)"
        stamp = f" در {local_datetime(obj.terms_accepted_at)}" if obj.terms_accepted_at else ""
        return f"✅ تأییدشده توسط مشتری پیش از پرداخت{stamp}:\n«{obj.accepted_terms_snapshot}»"

    @admin.display(description="یادداشت/پیام اقدام اپراتور")
    def manual_operator_note_display(self, obj):
        if not obj.is_manual_fulfillment or not obj.manual_delivery_note:
            return "—"
        stamp = f" ({local_datetime(obj.manual_fulfilled_at)})" if obj.manual_fulfilled_at else ""
        return f"{obj.manual_delivery_note}{stamp}"

    def _can_fulfill_manual(self, request) -> bool:
        return bool(
            request.user
            and request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("orders.fulfill_manual_order")
        )

    def _can_retry_supplier(self, request) -> bool:
        return bool(
            request.user
            and request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("orders.retry_supplier_order")
        )

    def _can_replace_warranty(self, request) -> bool:
        return bool(
            request.user
            and request.user.is_active
            and request.user.is_staff
            and (
                request.user.has_perm("orders.replace_warranty_stock")
                or (
                    request.user.has_perm("orders.change_supportticket")
                    and request.user.has_perm("catalog.change_stockunit")
                )
            )
        )

    def get_urls(self):
        custom = [
            path(
                "export-csv/",
                self.admin_site.admin_view(self.export_filtered_orders_csv_view),
                name="orders_order_export_csv",
            ),
            path(
                "<int:order_id>/fulfill/",
                self.admin_site.admin_view(self.manual_fulfill_view),
                name="orders_order_fulfill",
            ),
            path(
                "<int:order_id>/retry-supplier/",
                self.admin_site.admin_view(self.retry_supplier_view),
                name="orders_order_retry_supplier",
            ),
            path(
                "<int:order_id>/warranty-replace/",
                self.admin_site.admin_view(self.warranty_replace_view),
                name="orders_order_warranty_replace",
            ),
        ]
        return custom + super().get_urls()

    def export_filtered_orders_csv_view(self, request):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not self.has_view_permission(request):
            raise PermissionDenied
        cl = self.get_changelist_instance(request)
        return export_orders_csv_response(cl.get_queryset(request))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        ctx = dict(extra_context or {})
        order = Order.objects.filter(pk=object_id).first()
        if order is not None and order.is_manual_fulfillment:
            can_act = self._can_fulfill_manual(request)
            token = (
                signing.dumps({"order": order.pk, "user": request.user.pk}, salt=self.fulfill_salt)
                if can_act
                else ""
            )
            ctx.update(
                {
                    "manual_order_obj": order,
                    "can_fulfill_manual_order": can_act,
                    "manual_fulfill_url": reverse("admin:orders_order_fulfill", args=[order.pk]),
                    "manual_fulfill_token": token,
                }
            )
        if (
            order is not None
            and order.is_supplier_fulfillment
            and order.status == Order.Status.CONFIRMED
            and order.supplier_fulfillment_status in (
                Order.SupplierFulfillmentStatus.FALLBACK_MANUAL,
                Order.SupplierFulfillmentStatus.FAILED,
            )
            and order.manual_fulfillment_status not in (
                Order.ManualFulfillmentStatus.DELIVERED,
                Order.ManualFulfillmentStatus.REFUNDED,
            )
        ):
            can_retry = self._can_retry_supplier(request)
            retry_tok = (
                signing.dumps({"order": order.pk, "user": request.user.pk}, salt="orders.admin.supplier_retry")
                if can_retry
                else ""
            )
            ctx.update(
                {
                    "supplier_retry_order_obj": order,
                    "can_retry_supplier_order": can_retry,
                    "supplier_retry_url": reverse("admin:orders_order_retry_supplier", args=[order.pk]),
                    "supplier_retry_token": retry_tok,
                }
            )
        if (
            order is not None
            and order.status == Order.Status.CONFIRMED
            and not order.is_manual_fulfillment
            and not order.is_supplier_fulfillment
            and get_storefront_config().warranty_auto_replace_enabled
        ):
            w_info = inspect_order_warranty(order)
            can_rep = self._can_replace_warranty(request) and w_info.is_stock_replaceable
            sold_units = list_order_sold_units_for_warranty(order) if can_rep else []
            w_tok = (
                signing.dumps({"order": order.pk, "user": request.user.pk}, salt=self.warranty_salt)
                if can_rep
                else ""
            )
            w_label = (
                f"🛡️ فعال ({display_amount(w_info.window.remaining_days)} روز باقی‌مانده)"
                if (w_info.window and w_info.is_under_warranty)
                else "⌛ خارج از مهلت گارانتی اولیه"
            )
            ctx["warranty_order_panel"] = {
                "warranty_status_label": w_label,
                "available_stock": display_amount(w_info.available_stock_count),
                "replacements_count": w_info.replacements_count,
                "can_replace": can_rep,
                "sold_units": sold_units,
                "is_multi_unit": len(sold_units) > 1 or int(order.quantity or 1) > 1,
                "ineligible_reason": w_info.ineligible_reason if not w_info.is_stock_replaceable else "",
                "replace_url": reverse("admin:orders_order_warranty_replace", args=[order.pk]),
                "replace_token": w_tok,
            }
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def warranty_replace_view(self, request, order_id: int):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self._can_replace_warranty(request):
            raise PermissionDenied
        order = get_object_or_404(Order, pk=order_id)
        detail_url = reverse("admin:orders_order_change", args=[order.pk])
        raw_tok = request.POST.get("warranty_token", "")
        try:
            payload = signing.loads(raw_tok, salt=self.warranty_salt, max_age=3600)
        except signing.BadSignature:
            return HttpResponseBadRequest("نشانهٔ فرم منقضی یا نامعتبر است. صفحه را دوباره باز کنید.")
        if payload.get("order") != order.pk or payload.get("user") != request.user.pk:
            raise PermissionDenied
        note = request.POST.get("warranty_note", "")
        raw_ids = [int(v) for v in request.POST.getlist("target_unit_ids") if str(v).strip().isdecimal()]
        try:
            reps = issue_warranty_stock_replacements(
                order_id=order.pk,
                target_stock_unit_ids=raw_ids or None,
                actor_staff=request.user,
                note=note,
            )
            new_ids_str = "، ".join(f"#{display_amount(r.replacement_stock_unit_id)}" for r in reps)
            self.log_change(
                request,
                order,
                f"تعویض گارانتی {len(reps)} واحد اکانت (جدید: {new_ids_str}) توسط {request.user.get_username()}",
            )
            self.message_user(
                request,
                f"تعداد {display_amount(len(reps))} واحد معیوب بایگانی شد و واحدهای سالم جدید ({new_ids_str}) در صف تحویل تلگرام مشتری قرار گرفتند.",
                level=messages.SUCCESS,
            )
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        return redirect(detail_url)

    def retry_supplier_view(self, request, order_id: int):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self._can_retry_supplier(request):
            raise PermissionDenied
        order = get_object_or_404(Order, pk=order_id)
        detail_url = reverse("admin:orders_order_change", args=[order.pk])
        raw_tok = request.POST.get("retry_token", "")
        try:
            payload = signing.loads(raw_tok, salt="orders.admin.supplier_retry", max_age=3600)
        except signing.BadSignature:
            return HttpResponseBadRequest("نشانهٔ فرم منقضی یا نامعتبر است. صفحه را دوباره باز کنید.")
        if payload.get("order") != order.pk or payload.get("user") != request.user.pk:
            return HttpResponseBadRequest("نشانهٔ فرم با این سفارش مطابقت ندارد.")

        try:
            retry_supplier_fulfillment(order_id=order.pk)
            self.message_user(
                request,
                "سفارش مجدداً در صف ارسال خودکار به API تأمین‌کننده قرار گرفت.",
                level=messages.SUCCESS,
            )
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        return redirect(detail_url)

    def manual_fulfill_view(self, request, order_id: int):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self._can_fulfill_manual(request):
            raise PermissionDenied
        order = get_object_or_404(Order, pk=order_id)
        detail_url = reverse("admin:orders_order_change", args=[order.pk])

        raw_token = request.POST.get("fulfill_token", "")
        try:
            payload = signing.loads(raw_token, salt=self.fulfill_salt, max_age=3600)
        except signing.BadSignature:
            return HttpResponseBadRequest("نشانهٔ فرم منقضی یا نامعتبر است. صفحه را دوباره باز کنید.")
        if payload.get("order") != order.pk or payload.get("user") != request.user.pk:
            return HttpResponseBadRequest("نشانهٔ فرم با این سفارش مطابقت ندارد.")

        act = request.POST.get("action", "")
        try:
            if act == "deliver":
                complete_manual_order_delivery(
                    order_id=order.pk,
                    delivery_note=request.POST.get("delivery_note", ""),
                    actor=request.user,
                )
                self.message_user(
                    request,
                    "تکمیل سفارش ثبت شد و محتوای تحویل برای ارسال به تلگرام مشتری در صف قرار گرفت.",
                    level=messages.SUCCESS,
                )
            elif act == "refund":
                refund_manual_order_to_wallet(
                    order_id=order.pk,
                    reason=request.POST.get("refund_reason", ""),
                    actor=request.user,
                )
                self.message_user(
                    request,
                    "سفارش لغو شد، مبلغ به کیف‌پول مشتری بازگردانده شد و پیام اطلاع‌رسانی برای او در صف قرار گرفت.",
                    level=messages.WARNING,
                )
            else:
                return HttpResponseBadRequest("عملیات درخواستی نامعتبر است.")
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        return redirect(detail_url)

    @admin.display(description="پیگیری تحویل")
    def delivery_info(self, obj):
        job = getattr(obj, "delivery_job", None)
        if not job:
            return
        parts = [f"تعداد تلاش · {display_amount(job.attempts)}"]
        if job.delivered_at:
            parts.append(f"آخرین تحویل · {local_datetime(job.delivered_at)}")
        if job.last_error:
            parts.append(job.get_last_error_display())
            if job.last_error_at:
                parts.append(local_datetime(job.last_error_at))
        return " — ".join(parts)


class DelayedDeliveryFilter(admin.SimpleListFilter):
    title = "زمان تحویل"
    parameter_name = "delayed"

    def lookups(self, request, model_admin):
        return (("1", "عقب‌افتاده"),)

    def queryset(self, request, queryset):
        return delayed_deliveries(queryset) if self.value() == "1" else queryset


@admin.register(DeliveryJob)
class DeliveryJobAdmin(SalesReadOnlyAdmin):
    list_display = ("order_number", "status", "attempts", "available_at", "delivered_at", "error_label")
    list_filter = ("status", DelayedDeliveryFilter)
    search_fields = ("order__number",)
    list_select_related = ("order",)
    list_per_page = 50
    ordering = ("-pk",)
    show_full_result_count = False
    fields = readonly_fields = (
        "order_number", "status", "attempts", "queued_at", "available_at", "lease_until",
        "delivered_at", "telegram_message_id", "error_label", "last_error_at",
    )
    retry_salt = "orders.admin.delivery-retry"

    def get_urls(self):
        return [
            path("<int:object_id>/retry/", self.admin_site.admin_view(self.retry_view),
                 name="orders_deliveryjob_retry"),
        ] + super().get_urls()

    def get_list_display(self, request):
        if request.user.has_perm("orders.retry_deliveryjob"):
            return ("order_number", "retry_link", *self.list_display[1:])
        return self.list_display

    @admin.display(description="اقدام")
    def retry_link(self, obj):
        if obj.status == DeliveryJob.Status.FAILED:
            url = reverse("admin:orders_deliveryjob_retry", args=[obj.pk], current_app=self.admin_site.name)
            return format_html('<a href="{}">تلاش مجدد</a>', url)
        return "—"

    def retry_view(self, request, object_id):
        if not (self.has_view_permission(request) and request.user.has_perm("orders.retry_deliveryjob")):
            raise PermissionDenied
        job = get_object_or_404(self.get_queryset(request).select_related("order"), pk=object_id)
        detail = reverse("admin:orders_deliveryjob_change", args=[job.pk], current_app=self.admin_site.name)
        if request.method == "GET":
            if job.status != DeliveryJob.Status.FAILED:
                self.message_user(request, "تلاش مجدد فقط برای تحویل ناموفق مجاز است.", messages.WARNING)
                return redirect(detail)
            token = signing.dumps([request.user.pk, job.pk, job.attempts], salt=self.retry_salt)
            return TemplateResponse(request, "admin/orders/deliveryjob/retry.html", {
                **self.admin_site.each_context(request), "title": "تأیید تلاش مجدد تحویل",
                "opts": self.opts, "number": job.order.number, "detail": detail, "token": token,
            })
        if request.method != "POST":
            return HttpResponseNotAllowed(["GET", "POST"])
        try:
            actor_id, job_id, attempt = signing.loads(request.POST.get("token", ""), salt=self.retry_salt, max_age=600)
        except signing.BadSignature:
            return HttpResponseBadRequest("تأیید معتبر نیست یا منقضی شده است. دوباره فرم را باز کنید.")
        if (actor_id, job_id) != (request.user.pk, job.pk):
            raise PermissionDenied
        with transaction.atomic():
            queued = request_redelivery(customer=job.order.customer_id, order_id=job.pk,
                                        expected_attempts=attempt, failed_only=True)
            result = "در صف ثبت شد." if queued else "ثبت نشد. وضعیت تلاش، سفارش یا واحد تحویل را بررسی کنید."
            self.log_change(request, job, f"تلاش مجدد تحویل توسط {request.user.get_username()} · {result}")
        self.message_user(request, result, messages.SUCCESS if queued else messages.WARNING)
        return redirect(detail)

    @admin.display(description="شمارهٔ سفارش", ordering="order__number")
    def order_number(self, obj):
        return obj.order.number

    @admin.display(description="علت آخرین خطا")
    def error_label(self, obj):
        return dict(DeliveryJob.Error.choices).get(obj.last_error) or "—"


class WalletAdjustmentForm(forms.Form):
    currency_unit = forms.ChoiceField(
        label="کیف‌پول هدف (غیرقابل تبدیل به یکدیگر)",
        required=False,
        choices=(
            (TOMAN_UNIT, "💳 کیف‌پول تومانی (تومان)"),
            (USD_CENTS_UNIT, "💵 کیف‌پول دلاری (دلار $ — کریپتو)"),
        ),
        initial=TOMAN_UNIT,
    )
    operation = forms.ChoiceField(
        label="نوع عملیات",
        choices=(
            ("topup", "➕ شارژ کیف‌پول (افزایش اعتبار)"),
            ("deduction", "➖ کسر دستی اعتبار از کیف‌پول"),
        ),
    )
    amount = forms.DecimalField(
        label="مبلغ تغییر",
        min_value=Decimal("0.01"),
        max_value=Decimal(10**12),
        max_digits=15,
        decimal_places=2,
        help_text="برای کیف‌پول تومانی عدد صحیح تومان (مثلاً 50000) و برای کیف‌پول دلاری مبلغ به دلار (مثلاً 10 یا 4.99) وارد کنید.",
    )
    note = forms.CharField(
        label="توضیح / شماره پیگیری",
        max_length=250,
        widget=forms.TextInput(attrs={"class": "vTextField", "autocomplete": "off"}),
        help_text="علت شارژ یا کسر اعتبار در دفتر کل مالی ثبت می‌شود.",
    )
    token = forms.CharField(widget=forms.HiddenInput)

    def clean(self):
        cleaned = super().clean()
        unit = cleaned.get("currency_unit") or TOMAN_UNIT
        cleaned["currency_unit"] = unit
        raw_amt = cleaned.get("amount")
        if raw_amt is not None:
            if unit == USD_CENTS_UNIT:
                cleaned["ledger_amount"] = usd_decimal_to_cents(raw_amt, allow_zero=False)
            else:
                if raw_amt != int(raw_amt) or int(raw_amt) < 1:
                    self.add_error("amount", "مبلغ تومانی باید یک عدد صحیح بزرگ‌تر از صفر باشد.")
                else:
                    cleaned["ledger_amount"] = int(raw_amt)
        return cleaned


class BannedCustomerFilter(admin.SimpleListFilter):
    title = "وضعیت مسدودسازی (Ban)"
    parameter_name = "ban_state"

    def lookups(self, request, model_admin):
        return (
            ("active", "🚫 مسدودهای فعال"),
            ("unbanned", "✅ کاربران آزاد (غیرمسدود)"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "active":
            return queryset.filter(active_banned_customers_q())
        if val == "unbanned":
            return queryset.exclude(active_banned_customers_q())
        return queryset


class ManualVipTierFilter(admin.SimpleListFilter):
    title = "سطح دستی VIP / همکار"
    parameter_name = "vip_tier"

    def lookups(self, request, model_admin):
        return (
            ("manual_any", "👑 همهٔ سطوح ویژهٔ دستی"),
            ("partner", "🤝 همکار / نماینده"),
            ("diamond", "💎 الماسی (دستی)"),
            ("gold", "🥇 طلایی (دستی)"),
            ("silver", "🥈 نقره‌ای (دستی)"),
            ("bronze", "🥉 برنزی (دستی)"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "manual_any":
            return queryset.exclude(manual_vip_tier__in=(Customer.ManualVipTier.AUTO, Customer.ManualVipTier.NONE))
        if val in {"partner", "diamond", "gold", "silver", "bronze"}:
            return queryset.filter(manual_vip_tier=val)
        return queryset


class PersonalDiscountFilter(admin.SimpleListFilter):
    title = "تخفیف اختصاصی مدیریت"
    parameter_name = "pdisc"

    def lookups(self, request, model_admin):
        return (
            ("active", "🎁 دارای تخفیف اختصاصی فعال"),
        )

    def queryset(self, request, queryset):
        if self.value() == "active":
            now = timezone.now()
            return queryset.filter(personal_discount_percent__gt=0).filter(
                Q(personal_discount_expires_at__isnull=True) | Q(personal_discount_expires_at__gt=now)
            )
        return queryset


class PhoneVerificationCustomerFilter(admin.SimpleListFilter):
    title = "احراز شماره موبایل"
    parameter_name = "phone_verif"

    def lookups(self, request, model_admin):
        return (
            ("verified", "📱 دارای شماره موبایل تأییدشده"),
            ("unverified", "⚠️ بدون شماره موبایل تأییدشده"),
            ("exempt", "🛡️ دارای معافیت دستی احراز موبایل"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "verified":
            return queryset.filter(verified_phone_number__isnull=False)
        if val == "unverified":
            return queryset.filter(verified_phone_number__isnull=True, phone_verification_exempt=False)
        if val == "exempt":
            return queryset.filter(phone_verification_exempt=True)
        return queryset


@admin.register(Customer)
class CustomerAdmin(SalesReadOnlyAdmin):
    list_display = ("display_name", "telegram_username", "telegram_id", "confirmed_orders", "joined_at")
    list_filter = (
        BannedCustomerFilter,
        ManualVipTierFilter,
        PersonalDiscountFilter,
        PhoneVerificationCustomerFilter,
        "is_bot_admin",
    )
    search_fields = (
        "display_name",
        "username",
        "telegram_id__exact",
        "verified_phone_number",
        "ban_reason",
        "personal_discount_note",
    )
    ordering = ("-joined_at", "-pk")
    list_per_page = 50
    show_full_result_count = False
    wallet_salt = "orders.admin.wallet-credit"
    moderate_salt = "orders.admin.customer-moderate"
    actions = ("grant_bot_admin", "revoke_bot_admin")

    def get_queryset(self, request):
        return customers_with_wallet_summary(super().get_queryset(request))

    def get_search_results(self, request, queryset, search_term):
        cleaned_term = (search_term or "").strip()
        if cleaned_term.startswith("09") and cleaned_term[1:].isdigit():
            search_term = "+98" + cleaned_term[1:]
        return super().get_search_results(request, queryset, search_term)

    def get_urls(self):
        return [
            path(
                "<int:object_id>/credit/",
                self.admin_site.admin_view(self.adjust_credit_view),
                name="orders_customer_credit",
            ),
            path(
                "<int:object_id>/moderate/",
                self.admin_site.admin_view(self.moderate_customer_view),
                name="orders_customer_moderate",
            ),
        ] + super().get_urls()

    def _can_view_wallet(self, user):
        return user.has_perm("orders.view_creditentry") or user.has_perm("orders.add_creditentry")

    def get_actions(self, request):
        if not request.user.is_superuser:
            return {}
        actions = admin.ModelAdmin.get_actions(self, request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="اعطای دسترسی پنل مدیریت داخل ربات (/admin)")
    def grant_bot_admin(self, request, queryset):
        if not request.user.is_superuser:
            raise PermissionDenied
        updated = queryset.filter(is_bot_admin=False).update(is_bot_admin=True)
        self.message_user(request, f"دسترسی مدیریت داخل ربات برای {display_amount(updated)} کاربر فعال شد.", messages.SUCCESS)

    @admin.action(description="لغو دسترسی پنل مدیریت داخل ربات (/admin)")
    def revoke_bot_admin(self, request, queryset):
        if not request.user.is_superuser:
            raise PermissionDenied
        updated = queryset.filter(is_bot_admin=True).update(is_bot_admin=False)
        self.message_user(request, f"دسترسی مدیریت داخل ربات برای {display_amount(updated)} کاربر لغو شد.", messages.SUCCESS)

    def get_list_display(self, request):
        self._cached_vip_cfg = get_vip_runtime_config()
        columns = [
            "display_name",
            "telegram_username",
            "telegram_id",
            "phone_status_badge",
            "moderation_status_badge",
            "vip_status_display",
        ]
        if self._can_view_wallet(request.user):
            columns.extend(["wallet_balance", "usd_wallet_balance"])
        columns.extend(["confirmed_orders", "net_spent_display", "bot_role_badge", "joined_at"])
        if request.user.has_perm("orders.add_creditentry"):
            columns.append("adjust_credit_action")
        if request.user.has_perm("orders.moderate_customer"):
            columns.append("moderate_customer_action")
        return tuple(columns)

    def get_fields(self, request, obj=None):
        fields = [
            "display_name", "telegram_username", "telegram_id", "phone_status_detail", "bot_role_badge",
            "moderation_status_detail", "vip_status_detail",
            "referral_code_display", "referred_by_link",
            "joined_at", "confirmed_orders", "net_spent_display",
        ]
        if self._can_view_wallet(request.user):
            fields.extend(["wallet_balance", "usd_wallet_balance"])
        if request.user.has_perm("orders.view_creditentry"):
            fields.append("ledger_link")
        if request.user.has_perm("orders.add_creditentry"):
            fields.append("adjust_credit_action")
        if request.user.has_perm("orders.moderate_customer"):
            fields.append("moderate_customer_action")
        return tuple(fields)

    def get_readonly_fields(self, request, obj=None):
        return self.get_fields(request, obj)

    @admin.display(description="کد دعوت اختصاصی")
    def referral_code_display(self, obj):
        return obj.referral_code or "—"

    @admin.display(description="معرف")
    def referred_by_link(self, obj):
        if not obj or not obj.referred_by_id:
            return "—"
        url = reverse("admin:orders_customer_change", args=[obj.referred_by_id])
        return format_html('<a href="{}">{}</a>', url, obj.referred_by.display_name)

    @admin.display(description="نام کاربری تلگرام", ordering="username")
    def telegram_username(self, obj):
        return f"@{obj.username}" if obj.username else "—"

    @admin.display(description="اعتبار کیف‌پول تومانی", ordering="confirmed_balance")
    def wallet_balance(self, obj):
        balance = getattr(obj, "confirmed_balance", None)
        if balance is None:
            balance = confirmed_toman_balance(obj.pk)
        return f"{display_amount(balance)} {TOMAN_UNIT}"

    @admin.display(description="اعتبار کیف‌پول دلاری ($)", ordering="confirmed_usd_balance")
    def usd_wallet_balance(self, obj):
        usd_cents = getattr(obj, "confirmed_usd_balance", None)
        if usd_cents is None:
            usd_cents = confirmed_usd_cents_balance(obj.pk)
        return format_usd_cents(usd_cents)

    @admin.display(description="خریدهای تأییدشده", ordering="confirmed_orders_total")
    def confirmed_orders(self, obj):
        total = getattr(obj, "confirmed_orders_total", 0)
        return display_amount(total)

    @admin.display(description="مجموع خرید خالص", ordering="net_spent_toman")
    def net_spent_display(self, obj):
        val = getattr(obj, "net_spent_toman", 0) or 0
        return f"{display_amount(val)} {TOMAN_UNIT}"

    @admin.display(description="نقش در ربات", ordering="bot_admin_role")
    def bot_role_badge(self, obj):
        role = resolve_bot_staff_role(obj.telegram_id, customer=obj)
        if not role:
            return "—"
        return ROLE_SHORT_LABELS.get(role, role)

    @admin.display(description="شماره موبایل تأییدشده", ordering="verified_phone_number")
    def phone_status_badge(self, obj):
        if obj.verified_phone_number:
            suffix = " (🛡️ معاف)" if obj.phone_verification_exempt else ""
            return format_html("<bdi>{}</bdi>{}", f"📱 {obj.verified_phone_number}", suffix)
        if obj.phone_verification_exempt:
            return "🛡️ معافیت دستی"
        return "—"

    @admin.display(description="وضعیت احراز هویت شماره موبایل")
    def phone_status_detail(self, obj):
        parts = []
        if obj.verified_phone_number:
            ts = f" (تأییدشده در {local_datetime(obj.phone_verified_at)})" if obj.phone_verified_at else ""
            parts.append(f"📱 {obj.verified_phone_number}{ts}")
        else:
            parts.append("بدون شماره موبایل تأییدشده")
        if obj.phone_verification_exempt:
            parts.append("🛡️ دارای معافیت دستی مدیریت از شرط احراز موبایل")
        return " · ".join(parts)

    @admin.display(description="وضعیت دسترسی")
    def moderation_status_badge(self, obj):
        if obj.is_currently_banned():
            if obj.banned_until is not None:
                return f"🚫 مسدود تا {local_datetime(obj.banned_until)}"
            return "🚫 مسدود دائمی"
        return "✅ آزاد"

    @admin.display(description="وضعیت مسدودیت حساب")
    def moderation_status_detail(self, obj):
        if not obj.is_currently_banned():
            return "✅ حساب آزاد و فعال است"
        kind = f"موقت تا {local_datetime(obj.banned_until)}" if obj.banned_until else "دائمی"
        reason = f" · علت: {obj.ban_reason}" if obj.ban_reason else ""
        return f"🚫 مسدود ({kind}){reason}"

    @admin.display(description="سطح VIP / تخفیف خودکار")
    def vip_status_display(self, obj):
        cfg = getattr(self, "_cached_vip_cfg", None) or get_vip_runtime_config()
        prof = resolve_customer_vip_profile(obj, cfg=cfg)
        if prof.effective_discount_percent <= 0 and prof.tier_key == "none":
            return "⚪ عادی"
        return prof.effective_source_label or prof.tier_label

    @admin.display(description="جزئیات سطح VIP و تخفیف اختصاصی")
    def vip_status_detail(self, obj):
        prof = resolve_customer_vip_profile(obj)
        parts = [f"سطح فعلی: {prof.tier_label} ({'دستی' if prof.is_manual_tier else 'خودکار'})"]
        if prof.personal_discount_percent > 0:
            exp = (
                f"موقت تا {local_datetime(prof.personal_discount_expires_at)}"
                if prof.personal_discount_expires_at
                else "دائمی"
            )
            note = f" — {prof.personal_discount_note}" if prof.personal_discount_note else ""
            parts.append(f"تخفیف اختصاصی: {display_amount(prof.personal_discount_percent)}٪ ({exp}){note}")
        parts.append(f"تخفیف خودکار مؤثر روی خریدها: {display_amount(prof.effective_discount_percent)}٪")
        if prof.remaining_to_next_tier_toman is not None:
            parts.append(
                f"مانده تا {prof.next_tier_label}: {display_amount(prof.remaining_to_next_tier_toman)} {TOMAN_UNIT}"
            )
        return " | ".join(parts)

    @admin.display(description="مدیریت VIP / مسدودسازی")
    def moderate_customer_action(self, obj):
        if not obj or not obj.pk:
            return "—"
        url = reverse("admin:orders_customer_moderate", args=[obj.pk], current_app=self.admin_site.name)
        return format_html('<a href="{}">مدیریت VIP / Ban</a>', url)

    def moderate_customer_view(self, request, object_id: int):
        if not (self.has_view_permission(request) and request.user.has_perm("orders.moderate_customer")):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        customer = get_object_or_404(self.get_queryset(request), pk=object_id)
        detail = reverse("admin:orders_customer_change", args=[customer.pk], current_app=self.admin_site.name)
        moderate_url = reverse("admin:orders_customer_moderate", args=[customer.pk], current_app=self.admin_site.name)

        if request.method == "POST":
            raw_token = request.POST.get("token", "")
            try:
                actor_id, target_id = signing.loads(raw_token, salt=self.moderate_salt, max_age=3600)
            except signing.BadSignature:
                return HttpResponseBadRequest("نشست فرم منقضی یا نامعتبر است. دوباره فرم را باز کنید.")
            if (actor_id, target_id) != (request.user.pk, customer.pk):
                raise PermissionDenied

            act = request.POST.get("action", "")
            try:
                if act == "ban":
                    ban_mode = request.POST.get("ban_mode", "permanent")
                    reason = request.POST.get("ban_reason", "")
                    dur_days = None
                    dur_hours = None
                    if ban_mode == "24h":
                        dur_hours = 24
                    elif ban_mode == "7d":
                        dur_days = 7
                    elif ban_mode == "30d":
                        dur_days = 30
                    elif ban_mode == "custom_days":
                        try:
                            dur_days = int(request.POST.get("custom_ban_days", "0").strip())
                        except ValueError:
                            raise ValidationError("تعداد روز مسدودسازی موقت باید عدد صحیح مثبت باشد.")
                        if not 1 <= dur_days <= 3650:
                            raise ValidationError("تعداد روز مسدودسازی موقت باید بین ۱ تا ۳۶۵۰ روز باشد.")
                    updated = ban_customer(
                        customer_id=customer.pk,
                        reason=reason,
                        duration_days=dur_days,
                        duration_hours=dur_hours,
                    )
                    self.log_change(request, updated, f"مسدودسازی کاربر توسط {request.user.get_username()} · علت: {updated.ban_reason or '—'}")
                    self.message_user(request, "کاربر با موفقیت مسدود شد.", messages.WARNING)
                    return redirect(moderate_url)

                if act == "unban":
                    updated = unban_customer(customer_id=customer.pk)
                    self.log_change(request, updated, f"رفع مسدودیت کاربر توسط {request.user.get_username()}")
                    self.message_user(request, "مسدودیت کاربر برطرف شد.", messages.SUCCESS)
                    return redirect(moderate_url)

                if act == "set_tier":
                    tier = request.POST.get("manual_vip_tier", Customer.ManualVipTier.AUTO)
                    updated = set_customer_manual_vip_tier(customer_id=customer.pk, tier=tier)
                    self.log_change(
                        request,
                        updated,
                        f"تغییر سطح کاربری به {updated.get_manual_vip_tier_display()} توسط {request.user.get_username()}",
                    )
                    self.message_user(request, "سطح کاربری VIP / همکار ذخیره شد.", messages.SUCCESS)
                    return redirect(moderate_url)

                if act == "set_personal_discount":
                    if request.POST.get("clear_personal") == "1":
                        updated = set_customer_personal_discount(customer_id=customer.pk, percent=0)
                        self.log_change(request, updated, f"حذف تخفیف اختصاصی توسط {request.user.get_username()}")
                        self.message_user(request, "تخفیف اختصاصی کاربر حذف شد.", messages.SUCCESS)
                        return redirect(moderate_url)
                    try:
                        pct = int(request.POST.get("personal_percent", "0").strip())
                    except ValueError:
                        raise ValidationError("درصد تخفیف اختصاصی باید عدد صحیح بین ۰ تا ۱۰۰ باشد.")
                    dur_mode = request.POST.get("personal_duration_mode", "permanent")
                    dur_days = None
                    if dur_mode == "custom_days" and pct > 0:
                        try:
                            dur_days = int(request.POST.get("personal_duration_days", "0").strip())
                        except ValueError:
                            raise ValidationError("مدت اعتبار تخفیف موقت باید عدد صحیح مثبت (بر حسب روز) باشد.")
                        if not 1 <= dur_days <= 3650:
                            raise ValidationError("مدت اعتبار تخفیف موقت باید بین ۱ تا ۳۶۵۰ روز باشد.")
                    note = request.POST.get("personal_note", "")
                    updated = set_customer_personal_discount(
                        customer_id=customer.pk,
                        percent=pct,
                        duration_days=dur_days,
                        note=note,
                    )
                    self.log_change(
                        request,
                        updated,
                        f"ثبت تخفیف اختصاصی {display_amount(pct)}٪ توسط {request.user.get_username()}",
                    )
                    self.message_user(request, "تخفیف اختصاصی کاربر ذخیره شد.", messages.SUCCESS)
                    return redirect(moderate_url)

                if act == "toggle_phone_exempt":
                    updated = toggle_customer_phone_exempt(customer.pk)
                    lbl = (
                        "فعال‌سازی معافیت دستی از احراز شماره موبایل"
                        if updated.phone_verification_exempt
                        else "لغو معافیت دستی از احراز شماره موبایل"
                    )
                    self.log_change(request, updated, f"{lbl} توسط {request.user.get_username()}")
                    self.message_user(request, f"{lbl} با موفقیت انجام شد.", messages.SUCCESS)
                    return redirect(moderate_url)

                if act == "clear_verified_phone":
                    prev_phone = customer.verified_phone_number or "—"
                    updated = clear_customer_verified_phone(customer.pk)
                    self.log_change(
                        request,
                        updated,
                        f"بازنشانی شماره موبایل تأییدشده ({prev_phone}) توسط {request.user.get_username()}",
                    )
                    self.message_user(request, "شماره موبایل تأییدشدهٔ مشتری بازنشانی (پاک) شد.", messages.WARNING)
                    return redirect(moderate_url)

                if act == "set_bot_role":
                    if not request.user.is_superuser:
                        raise PermissionDenied
                    role_choice = request.POST.get("bot_role_choice", "none")
                    if role_choice == "none":
                        updated = set_customer_bot_admin_role(
                            customer_id=customer.pk,
                            is_admin=False,
                            actor_is_web_superuser=True,
                        )
                        self.log_change(request, updated, f"لغو نقش مدیریتی ربات توسط {request.user.get_username()}")
                        self.message_user(request, "دسترسی مدیریتی/اپراتوری این کاربر در ربات لغو شد.", messages.SUCCESS)
                    else:
                        updated = set_customer_bot_admin_role(
                            customer_id=customer.pk,
                            is_admin=True,
                            role=role_choice,
                            actor_is_web_superuser=True,
                        )
                        rlbl = ROLE_SHORT_LABELS.get(updated.bot_admin_role, updated.bot_admin_role)
                        self.log_change(request, updated, f"تنظیم نقش ربات ({rlbl}) توسط {request.user.get_username()}")
                        self.message_user(request, f"نقش اپراتوری کاربر در ربات روی «{rlbl}» ذخیره شد.", messages.SUCCESS)
                    return redirect(moderate_url)

                return HttpResponseBadRequest("عملیات درخواستی معتبر نیست.")
            except ValidationError as exc:
                self.message_user(request, " ".join(exc.messages), messages.ERROR)

        customer = get_object_or_404(self.get_queryset(request), pk=object_id)
        vip_cfg = get_vip_runtime_config()
        vip_profile = resolve_customer_vip_profile(customer, cfg=vip_cfg)
        token = signing.dumps([request.user.pk, customer.pk], salt=self.moderate_salt)
        return TemplateResponse(
            request,
            "admin/orders/customer/moderate.html",
            {
                **self.admin_site.each_context(request),
                "title": f"مدیریت VIP، تخفیف اختصاصی و مسدودسازی · {customer.display_name}",
                "opts": self.opts,
                "customer": customer,
                "is_banned_now": customer.is_currently_banned(),
                "banned_until_str": local_datetime(customer.banned_until) if customer.banned_until else "",
                "vip_cfg": vip_cfg,
                "vip_profile": vip_profile,
                "net_spend_fmt": f"{display_amount(vip_profile.net_spend_toman)} {TOMAN_UNIT}",
                "personal_expires_str": (
                    local_datetime(vip_profile.personal_discount_expires_at)
                    if vip_profile.personal_discount_expires_at
                    else ""
                ),
                "tier_choices": Customer.ManualVipTier.choices,
                "bot_role_choices": Customer.BotAdminRole.choices,
                "effective_bot_role": resolve_bot_staff_role(customer.telegram_id, customer=customer),
                "effective_bot_role_label": bot_role_display_label(
                    resolve_bot_staff_role(customer.telegram_id, customer=customer)
                ),
                "is_env_bot_owner": customer.telegram_id in settings.BOT_ADMIN_IDS,
                "can_manage_bot_roles": bool(request.user.is_superuser),
                "phone_verified_at_str": (
                    local_datetime(customer.phone_verified_at) if customer.phone_verified_at else ""
                ),
                "token": token,
                "detail": detail,
            },
        )

    @admin.display(description="دفتر کل اعتبار")
    def ledger_link(self, obj):
        if not obj or not obj.pk:
            return "—"
        url = reverse("admin:orders_creditentry_changelist", query={"customer__id__exact": obj.pk})
        return format_html('<a href="{}">مشاهدهٔ گردش‌های اعتبار این مشتری</a>', url)

    @admin.display(description="عملیات کیف‌پول")
    def adjust_credit_action(self, obj):
        if not obj or not obj.pk:
            return "—"
        url = reverse("admin:orders_customer_credit", args=[obj.pk], current_app=self.admin_site.name)
        return format_html('<a href="{}">شارژ / کسر اعتبار</a>', url)

    def adjust_credit_view(self, request, object_id):
        if not (self.has_view_permission(request) and request.user.has_perm("orders.add_creditentry")):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        customer = get_object_or_404(self.get_queryset(request), pk=object_id)
        detail = reverse("admin:orders_customer_change", args=[customer.pk], current_app=self.admin_site.name)

        if request.method == "GET":
            nonce = token_hex(12)
            signed = signing.dumps([request.user.pk, customer.pk, nonce], salt=self.wallet_salt)
            form = WalletAdjustmentForm(initial={"operation": "topup", "token": signed})
        else:
            form = WalletAdjustmentForm(request.POST)
            if form.is_valid():
                raw_token = form.cleaned_data["token"]
                try:
                    actor_id, target_id, nonce = signing.loads(raw_token, salt=self.wallet_salt, max_age=900)
                except signing.BadSignature:
                    return HttpResponseBadRequest("نشست فرم منقضی یا نامعتبر است. دوباره فرم را باز کنید.")
                if (actor_id, target_id) != (request.user.pk, customer.pk) or not (
                    isinstance(nonce, str) and len(nonce) == 24 and nonce.isalnum()
                ):
                    raise PermissionDenied
                target_unit = form.cleaned_data["currency_unit"]
                signed_amount = form.cleaned_data["ledger_amount"]
                if form.cleaned_data["operation"] == "deduction":
                    signed_amount = -signed_amount
                reference = f"admin-credit:{customer.pk}:{nonce}"
                try:
                    with transaction.atomic():
                        entry, new_balance = adjust_customer_credit(
                            customer=customer,
                            amount=signed_amount,
                            note=form.cleaned_data["note"],
                            reference=reference,
                            actor=request.user,
                            unit=target_unit,
                        )
                        self.log_change(
                            request,
                            customer,
                            f"{entry.get_kind_display()} · {format_money_amount(abs(entry.amount), entry.unit)} · {entry.note}",
                        )
                except ValidationError as exc:
                    for msg in exc.messages:
                        form.add_error(None, msg)
                else:
                    self.message_user(
                        request,
                        f"{entry.get_kind_display()} به مبلغ {format_money_amount(abs(entry.amount), entry.unit)} ثبت شد. "
                        f"ماندهٔ فعلی آن کیف‌پول: {format_money_amount(new_balance, entry.unit)}.",
                        messages.SUCCESS,
                    )
                    return redirect(detail)

        return TemplateResponse(
            request,
            "admin/orders/customer/adjust_credit.html",
            {
                **self.admin_site.each_context(request),
                "title": f"شارژ و کسر اعتبار کیف‌پول · {customer.display_name}",
                "opts": self.opts,
                "customer": customer,
                "current_balance": f"{display_amount(confirmed_toman_balance(customer.pk))} {TOMAN_UNIT}",
                "current_usd_balance": format_usd_cents(confirmed_usd_cents_balance(customer.pk)),
                "detail": detail,
                "form": form,
            },
        )


@admin.register(CreditEntry)
class CreditEntryAdmin(SalesReadOnlyAdmin):
    change_list_template = "admin/orders/csv_export_change_list.html"
    actions = ("export_selected_credit_entries_csv",)
    list_display = (
        "id", "customer_link", "kind", "formatted_amount", "confirmed",
        "order_link", "topup_link", "note", "actor_display", "created_at",
    )
    list_filter = ("kind", "confirmed")
    search_fields = (
        "reference__exact",
        "customer__display_name",
        "customer__username",
        "customer__telegram_id__exact",
        "order__number__exact",
        "wallet_topup__number__exact",
        "note",
    )
    list_select_related = ("customer", "order", "wallet_topup", "actor")
    ordering = ("-created_at", "-pk")
    list_per_page = 50
    show_full_result_count = False
    fields = readonly_fields = (
        "id", "customer_link", "kind", "formatted_amount", "confirmed",
        "order_link", "topup_link", "note", "actor_display", "reference", "created_at",
    )

    def lookup_allowed(self, lookup, value, request=None):
        return lookup in {"customer__id__exact", "kind__exact", "confirmed__exact"} or super().lookup_allowed(
            lookup, value, request,
        )

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        if obj.customer_id is None:
            return "اپراتور تلگرام"
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        return format_html('<a href="{}">{}</a>', url, obj.customer.display_name)

    @admin.display(description="مبلغ گردش", ordering="amount")
    def formatted_amount(self, obj):
        sign = "+" if obj.amount > 0 else ("−" if obj.amount < 0 else "")
        if obj.unit == USD_CENTS_UNIT:
            return f"{sign}{format_usd_cents(abs(obj.amount))}"
        unit = obj.unit or "—"
        return f"{sign}{display_amount(abs(obj.amount))} {unit}"

    @admin.display(description="سفارش مرتبط")
    def order_link(self, obj):
        if obj.order_id is None:
            return "—"
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.number)

    @admin.display(description="شارژ درگاهی")
    def topup_link(self, obj):
        if obj.wallet_topup_id is None:
            return "—"
        url = reverse("admin:orders_wallettopup_change", args=[obj.wallet_topup_id])
        return format_html('<a href="{}">{}</a>', url, obj.wallet_topup.number)

    @admin.display(description="ثبت‌کننده")
    def actor_display(self, obj):
        return obj.actor.get_username() if obj.actor_id else "سیستم"

    def get_actions(self, request):
        if not self.has_view_permission(request) or not get_storefront_config().web_csv_export_enabled:
            return {}
        actions = admin.ModelAdmin.get_actions(self, request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="📥 خروجی CSV حسابداری برای گردش‌های انتخاب‌شده", permissions=["view"])
    def export_selected_credit_entries_csv(self, request, queryset):
        return export_credit_entries_csv_response(queryset)

    def get_urls(self):
        return [
            path(
                "export-csv/",
                self.admin_site.admin_view(self.export_filtered_csv_view),
                name="orders_creditentry_export_csv",
            ),
        ] + super().get_urls()

    def export_filtered_csv_view(self, request):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not self.has_view_permission(request):
            raise PermissionDenied
        cl = self.get_changelist_instance(request)
        return export_credit_entries_csv_response(cl.get_queryset(request))

    def changelist_view(self, request, extra_context=None):
        extra = dict(extra_context or {})
        csv_ok = self.has_view_permission(request) and get_storefront_config().web_csv_export_enabled
        extra["show_csv_export_button"] = csv_ok
        if csv_ok:
            qs_str = request.GET.urlencode()
            base_url = reverse("admin:orders_creditentry_export_csv")
            extra["csv_export_url"] = f"{base_url}?{qs_str}" if qs_str else base_url
        return super().changelist_view(request, extra_context=extra)


@admin.register(WalletTopUp)
class WalletTopUpAdmin(SalesReadOnlyAdmin):
    change_list_template = "admin/orders/csv_export_change_list.html"
    actions = ("export_selected_topups_csv",)
    list_display = (
        "number", "customer_link", "formatted_credit_amount", "channel",
        "provider", "environment", "formatted_gateway_amount", "status", "created_at",
    )
    list_filter = ("status", "channel", "provider")
    list_select_related = ("customer", "credit_entry")
    ordering = ("-pk",)
    search_fields = (
        "number__exact",
        "provider_reference__exact",
        "transaction_reference__exact",
        "bank_reference__exact",
        "customer__telegram_id__exact",
        "customer__display_name",
    )
    list_per_page = 50
    show_full_result_count = False
    fields = readonly_fields = (
        "number", "customer_link", "status", "reason",
        "formatted_credit_amount", "channel", "provider", "environment", "merchant_account",
        "formatted_gateway_amount", "provider_reference", "transaction_reference", "bank_reference",
        "credit_entry_link", "settled_at", "created_at", "updated_at",
    )

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        if obj.customer_id is None:
            return "اپراتور تلگرام"
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        return format_html('<a href="{}">{}</a>', url, obj.customer.display_name)

    @admin.display(description="مبلغ شارژ کیف‌پول", ordering="credit_amount")
    def formatted_credit_amount(self, obj):
        return format_money_amount(obj.credit_amount, obj.credit_unit)

    @admin.display(description="مبلغ درگاه", ordering="expected_amount")
    def formatted_gateway_amount(self, obj):
        return format_money_amount(obj.expected_amount, obj.expected_unit)

    @admin.display(description="سند گردش اعتبار")
    def credit_entry_link(self, obj):
        entry = getattr(obj, "credit_entry", None)
        if entry is None:
            return "—"
        url = reverse("admin:orders_creditentry_change", args=[entry.pk])
        return format_html('<a href="{}">گردش #{}</a>', url, entry.pk)

    def get_actions(self, request):
        if not self.has_view_permission(request) or not get_storefront_config().web_csv_export_enabled:
            return {}
        actions = admin.ModelAdmin.get_actions(self, request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="📥 خروجی CSV حسابداری برای تراکنش‌های شارژ انتخاب‌شده", permissions=["view"])
    def export_selected_topups_csv(self, request, queryset):
        return export_wallet_topups_csv_response(queryset)

    def get_urls(self):
        return [
            path(
                "export-csv/",
                self.admin_site.admin_view(self.export_filtered_topups_csv_view),
                name="orders_wallettopup_export_csv",
            ),
        ] + super().get_urls()

    def export_filtered_topups_csv_view(self, request):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not self.has_view_permission(request):
            raise PermissionDenied
        cl = self.get_changelist_instance(request)
        return export_wallet_topups_csv_response(cl.get_queryset(request))

    def changelist_view(self, request, extra_context=None):
        extra = dict(extra_context or {})
        csv_ok = self.has_view_permission(request) and get_storefront_config().web_csv_export_enabled
        extra["show_csv_export_button"] = csv_ok
        if csv_ok:
            qs_str = request.GET.urlencode()
            base_url = reverse("admin:orders_wallettopup_export_csv")
            extra["csv_export_url"] = f"{base_url}?{qs_str}" if qs_str else base_url
        return super().changelist_view(request, extra_context=extra)


class PaymentGatewaySettingsAdminForm(forms.ModelForm):
    new_cryptobot_api_token = forms.CharField(
        label="توکن جدید API کریپتوبات (@CryptoBot)",
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"autocomplete": "new-password", "style": "max-width: 420px;", "dir": "ltr"},
        ),
        help_text="فقط برای ثبت یا تغییر توکن وارد کنید (به‌صورت رمزنگاری‌شده ذخیره می‌شود). خالی گذاشتن یعنی حفظ توکن فعلی.",
    )
    clear_cryptobot_token = forms.BooleanField(
        label="پاک کردن توکن ذخیره‌شدهٔ CryptoBot از دیتابیس",
        required=False,
    )
    new_ccpayment_app_secret = forms.CharField(
        label="کلید محرمانهٔ جدید CCPayment (App Secret)",
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"autocomplete": "new-password", "style": "max-width: 420px;", "dir": "ltr"},
        ),
        help_text="فقط برای ثبت یا تغییر App Secret وارد کنید (به‌صورت رمزنگاری‌شده ذخیره می‌شود). خالی گذاشتن یعنی حفظ کلید فعلی.",
    )
    clear_ccpayment_secret = forms.BooleanField(
        label="پاک کردن App Secret ذخیره‌شدهٔ CCPayment از دیتابیس",
        required=False,
    )

    class Meta:
        model = PaymentGatewaySettings
        exclude = (
            "ccpayment_app_secret_ciphertext",
            "ccpayment_app_secret_hint",
            "cryptobot_api_token_ciphertext",
            "cryptobot_api_token_hint",
            "usd_toman_last_live_rate",
            "usd_toman_rate_updated_at",
        )
        widgets = {
            "phone_verification_min_toman": PriceInput,
            "usd_toman_manual_rate": PriceInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for optional_field in (
            "card_to_card_rotation_mode",
            "phone_verification_scope",
            "phone_verification_min_toman",
            "ccpayment_mode",
            "cryptobot_mode",
            "cryptobot_accepted_assets",
            "usd_rate_source",
            "usd_toman_manual_rate",
            "toman_price_rate_percent",
        ):
            if optional_field in self.fields:
                self.fields[optional_field].required = False

    def clean_card_to_card_rotation_mode(self):
        val = self.cleaned_data.get("card_to_card_rotation_mode")
        if not val:
            if self.instance and self.instance.pk and self.instance.card_to_card_rotation_mode:
                return self.instance.card_to_card_rotation_mode
            return PaymentGatewaySettings.CardRotationMode.ROUND_ROBIN
        return val

    def clean_phone_verification_scope(self):
        val = self.cleaned_data.get("phone_verification_scope")
        if not val:
            if self.instance and self.instance.pk and self.instance.phone_verification_scope:
                return self.instance.phone_verification_scope
            return PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR
        return val

    def clean_phone_verification_min_toman(self):
        val = self.cleaned_data.get("phone_verification_min_toman")
        if val is None or val == "":
            if self.instance and self.instance.pk and self.instance.phone_verification_min_toman is not None:
                return self.instance.phone_verification_min_toman
            return Decimal(0)
        return val

    def clean_ccpayment_mode(self):
        val = self.cleaned_data.get("ccpayment_mode")
        if not val:
            if self.instance and self.instance.pk and self.instance.ccpayment_mode:
                return self.instance.ccpayment_mode
            return PaymentGatewaySettings.GatewayMode.LIVE
        return val

    def clean_cryptobot_mode(self):
        val = self.cleaned_data.get("cryptobot_mode")
        if not val:
            if self.instance and self.instance.pk and self.instance.cryptobot_mode:
                return self.instance.cryptobot_mode
            return PaymentGatewaySettings.GatewayMode.LIVE
        return val

    def clean_cryptobot_accepted_assets(self):
        val = (self.cleaned_data.get("cryptobot_accepted_assets") or "").strip()
        if not val:
            if self.instance and self.instance.pk and self.instance.cryptobot_accepted_assets:
                return self.instance.cryptobot_accepted_assets
            return "USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB"
        return val

    def clean_usd_rate_source(self):
        val = self.cleaned_data.get("usd_rate_source")
        if not val:
            if self.instance and self.instance.pk and self.instance.usd_rate_source:
                return self.instance.usd_rate_source
            return PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
        return val

    def clean_usd_toman_manual_rate(self):
        val = self.cleaned_data.get("usd_toman_manual_rate")
        if val is None or val == "":
            if self.instance and self.instance.pk and self.instance.usd_toman_manual_rate:
                return self.instance.usd_toman_manual_rate
            return Decimal(90_000)
        return val

    def clean_toman_price_rate_percent(self):
        val = self.cleaned_data.get("toman_price_rate_percent")
        if val is None or val == "":
            if self.instance and self.instance.pk and self.instance.toman_price_rate_percent:
                return self.instance.toman_price_rate_percent
            return 110
        return val

    def save(self, commit=True):
        instance = super().save(commit=False)
        if self.cleaned_data.get("clear_cryptobot_token"):
            instance.set_cryptobot_api_token("")
        elif (self.cleaned_data.get("new_cryptobot_api_token") or "").strip():
            instance.set_cryptobot_api_token(self.cleaned_data["new_cryptobot_api_token"])
        if self.cleaned_data.get("clear_ccpayment_secret"):
            instance.set_ccpayment_app_secret("")
        elif (self.cleaned_data.get("new_ccpayment_app_secret") or "").strip():
            instance.set_ccpayment_app_secret(self.cleaned_data["new_ccpayment_app_secret"])
        if commit:
            instance.save()
            self.save_m2m()
        return instance


@admin.register(PaymentGatewaySettings)
class PaymentGatewaySettingsAdmin(admin.ModelAdmin):
    form = PaymentGatewaySettingsAdminForm
    readonly_fields = (
        "routing_status",
        "crypto_gateways_overview",
        "usd_fx_status_overview",
        "c2c_status_overview",
        "phone_verif_status_overview",
        "updated_at",
    )
    fieldsets = (
        ("درگاه‌های پرداخت و شارژ دلاری کریپتو (CryptoBot تلگرام و CCPayment)", {
            "fields": (
                "crypto_gateways_overview",
                "cryptobot_enabled",
                "cryptobot_mode",
                "new_cryptobot_api_token",
                "clear_cryptobot_token",
                "cryptobot_accepted_assets",
                "ccpayment_enabled",
                "ccpayment_mode",
                "ccpayment_app_id",
                "new_ccpayment_app_secret",
                "clear_ccpayment_secret",
            ),
            "description": (
                "هر یک از دو درگاه CryptoBot (@CryptoBot) و CCPayment را می‌توانید به‌طور مستقل فعال یا غیرفعال کنید. "
                "شارژ کیف‌پول از این درگاه‌ها فقط «کیف‌پول دلاری» مشتری را شارژ می‌کند."
            ),
        }),
        ("نرخ لحظه‌ای دلار به تومان و ضریب مزیت قیمتی پرداخت دلاری", {
            "fields": (
                "usd_fx_status_overview",
                "usd_rate_source",
                "usd_toman_manual_rate",
                "toman_price_rate_percent",
            ),
            "description": (
                "برای محصولاتی که «قیمت دلاری ($)» دارند، قیمت تومانی محصول از حاصل‌ضرب نرخ دلار در این درصد محاسبه می‌شود "
                "(مثلاً با ثبت ۱۱۰٪، پرداخت تومانی ۱۰٪ گران‌تر از قیمت پایهٔ دلاری خواهد بود تا مشتری تشویق به پرداخت کریپتو شود)."
            ),
        }),
        ("درگاه آنلاین تومانی (چرخش تصادفی هوشمند بین زیبال و زرین‌پال)", {
            "fields": (
                "routing_status",
                "zibal_enabled",
                "zibal_mode",
                "zarinpal_enabled",
                "zarinpal_mode",
                "auto_reconcile_enabled",
                "public_base_url",
            ),
        }),
        ("پرداخت کارت‌به‌کارت بانکی (با تأیید یک‌کلیکه اپراتور)", {
            "fields": (
                "c2c_status_overview",
                "card_to_card_enabled",
                "card_to_card_rotation_mode",
                "card_to_card_instructions",
            ),
            "description": (
                "در زمان اختلال درگاه‌های شاپرک یا بنا به سیاست فروشگاه، مشتریان می‌توانند خرید سفارش و شارژ کیف‌پول را "
                "به‌صورت کارت‌به‌کارت انجام دهند و عکس رسید یا کد پیگیری را در ربات بفرستند تا اپراتور با یک کلیک تأیید یا رد کند."
            ),
        }),
        ("احراز هویت ضدتقلب شماره موبایل (با دکمهٔ رسمی تلگرام پیش از پرداخت)", {
            "fields": (
                "phone_verif_status_overview",
                "phone_verification_enabled",
                "phone_verification_iran_only",
                "phone_verification_scope",
                "phone_verification_min_toman",
            ),
            "description": (
                "با فعال‌سازی این بخش، پیش از صدور لینک درگاه یا کارت‌به‌کارت، کاربر باید شماره موبایل واقعی اکانت تلگرام خود را "
                "یک‌بار از طریق دکمهٔ رسمی Share Contact تلگرام تأیید کند (تایپ دستی یا فوروارد مخاطب دیگران غیرقابل جعل و مسدود است)."
            ),
        }),
        ("پرداخت داخل تلگرام با Stars (XTR)", {
            "fields": ("stars_enabled", "toman_per_star", "updated_at"),
        }),
    )

    def get_urls(self):
        return [
            path(
                "refresh-usd-rate/",
                self.admin_site.admin_view(self.refresh_usd_rate_view),
                name="orders_paymentgatewaysettings_refresh_usd_rate",
            ),
        ] + super().get_urls()

    def refresh_usd_rate_view(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        fetched = refresh_live_usd_toman_rate(force_network=True)
        if fetched is not None:
            self.message_user(
                request,
                f"✅ نرخ لحظه‌ای دلار/تتر از بازار آنلاین استعلام و ذخیره شد: هر دلار = {display_amount(fetched)} {TOMAN_UNIT}.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                "⚠️ ارتباط لحظه‌ای با وب‌سرویس نرخ ارز برقرار نشد؛ سیستم از آخرین نرخ کش‌شده یا نرخ پشتیبان پنل استفاده می‌کند.",
                level=messages.WARNING,
            )
        return redirect(reverse("admin:orders_paymentgatewaysettings_changelist"))

    @admin.display(description="وضعیت درگاه‌های کریپتو")
    def crypto_gateways_overview(self, obj=None):
        cfg = get_gateway_runtime_config()
        row = obj or PaymentGatewaySettings.objects.filter(pk=1).first()
        cb_ready = is_cryptobot_ready(cfg)
        ccp_ready = is_ccpayment_ready(cfg)
        cb_hint = (row.cryptobot_api_token_hint if row else "") or ("تنظیم‌شده در .env" if settings.CRYPTOBOT_API_TOKEN else "تنظیم‌نشده")
        ccp_hint = (row.ccpayment_app_secret_hint if row else "") or ("تنظیم‌شده در .env" if settings.CCPAYMENT_APP_SECRET else "تنظیم‌نشده")
        cb_lbl = "🟢 فعال" if (cfg.cryptobot_enabled and cb_ready) else ("🟡 روشن (بدون توکن)" if cfg.cryptobot_enabled else "🔴 غیرفعال")
        ccp_lbl = "🟢 فعال" if (cfg.ccpayment_enabled and ccp_ready) else ("🟡 روشن (بدون کلید)" if cfg.ccpayment_enabled else "🔴 غیرفعال")
        base = (cfg.public_base_url or "").rstrip("/")
        wh_info = (
            f"وب‌هوک‌ها: {base}/payments/webhook/cryptobot/ · {base}/payments/webhook/ccpayment/"
            if base
            else "برای دریافت وب‌هوک آنی، دامنهٔ HTTPS عمومی را ثبت کنید (دکمهٔ استعلام در ربات هم فعال است)."
        )
        return f"CryptoBot: {cb_lbl} (توکن: {cb_hint}) | CCPayment: {ccp_lbl} (کلید: {ccp_hint}) | {wh_info}"

    @admin.display(description="نرخ دلار و ضریب قیمت تومانی")
    def usd_fx_status_overview(self, obj=None):
        snap = get_usd_exchange_rate_snapshot(allow_network=False)
        src_lbl = "📡 نرخ لحظه‌ای خودکار بازار (USDT/تومان)" if snap.source_mode == "live_auto" else "✍️ نرخ دستی ثابت پنل"
        refresh_url = reverse("admin:orders_paymentgatewaysettings_refresh_usd_rate")
        stamp = f" (آخرین بروزرسانی زنده: {local_datetime(snap.updated_at)})" if snap.updated_at else ""
        return format_html(
            "{}{} · نرخ پایهٔ ۱ دلار: <strong>{} {}</strong> · ضریب قیمت تومانی: <strong>{}٪</strong> "
            "← قیمت مؤثر هر ۱ دلار برای خرید تومانی: <strong>{} {}</strong> | "
            '<a class="button" style="padding: 3px 10px;" href="{}">🔄 استعلام و بروزرسانی نرخ لحظه‌ای دلار</a>',
            src_lbl,
            stamp,
            display_amount(snap.base_rate_toman),
            TOMAN_UNIT,
            display_amount(snap.toman_price_rate_percent),
            display_amount(snap.effective_rate_toman),
            TOMAN_UNIT,
            refresh_url,
        )

    @admin.display(description="وضعیت فعلی مسیریابی تومانی")
    def routing_status(self, obj=None):
        return toman_routing_status_label(get_gateway_runtime_config())

    @admin.display(description="وضعیت کارت‌به‌کارت و صف رسیدها")
    def c2c_status_overview(self, obj=None):
        cfg = get_gateway_runtime_config()
        active_cards = DestinationBankCard.objects.active().count()
        pending_cnt = pending_c2c_submissions_queryset().count()
        state = "🟢 فعال" if (cfg.card_to_card_enabled and active_cards > 0) else (
            "🟡 فعال (اما کارت مقصدی ثبت/فعال نشده است!)" if cfg.card_to_card_enabled else "🔴 غیرفعال"
        )
        rot = ROTATION_LABELS.get(cfg.card_to_card_rotation_mode, cfg.card_to_card_rotation_mode)
        cards_url = reverse("admin:orders_destinationbankcard_changelist")
        subs_url = reverse("admin:orders_cardtocardsubmission_changelist") + "?status__exact=pending_review"
        return format_html(
            "{} · کارت‌های فعال: {} · شیوهٔ چرخش: {} · رسیدهای منتظر تأیید: {} | "
            '<a href="{}">مدیریت شماره‌کارت‌ها</a> · <a href="{}">صف تأیید رسیدها</a>',
            state,
            display_amount(active_cards),
            rot,
            display_amount(pending_cnt),
            cards_url,
            subs_url,
        )

    @admin.display(description="وضعیت احراز هویت شماره موبایل")
    def phone_verif_status_overview(self, obj=None):
        cfg = get_gateway_runtime_config()
        stats = phone_verification_summary_stats()
        state = "🟢 فعال" if cfg.phone_verification_enabled else "🔴 غیرفعال"
        iran_lbl = "فقط موبایل ایران (+989...)" if cfg.phone_verification_iran_only else "همهٔ پیش‌شماره‌های معتبر"
        scope_lbl = phone_scope_label(cfg.phone_verification_scope)
        min_lbl = (
            f"از {display_amount(cfg.phone_verification_min_toman)} {TOMAN_UNIT} به بالا"
            if cfg.phone_verification_min_toman and cfg.phone_verification_min_toman > 0
            else "همهٔ مبالغ"
        )
        verified_url = reverse("admin:orders_customer_changelist") + "?phone_verif=verified"
        return format_html(
            "{} · دامنه: {} · شرط شماره: {} · حداقل مبلغ: {} | "
            'مشتریان تأییدشده: <a href="{}">{} نفر</a> (معافیت دستی: {} نفر)',
            state,
            scope_lbl,
            iran_lbl,
            min_lbl,
            verified_url,
            display_amount(stats["verified_count"]),
            display_amount(stats["exempt_count"]),
        )

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not PaymentGatewaySettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if PaymentGatewaySettings.objects.filter(pk=1).exists() and self.has_view_or_change_permission(request):
            return redirect(reverse("admin:orders_paymentgatewaysettings_change", args=[1]))
        if self.has_add_permission(request):
            return redirect(reverse("admin:orders_paymentgatewaysettings_add"))
        return super().changelist_view(request, extra_context)


@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):
    change_form_template = "admin/orders/supportticket/change_form.html"
    list_display = (
        "number", "status_badge", "category", "subject", "customer_link", "order_link", "last_message_at",
    )
    list_filter = ("status", "category")
    list_select_related = ("customer", "order")
    ordering = ("-last_message_at", "-pk")
    list_per_page = 50
    show_full_result_count = False
    actions = None
    search_fields = (
        "number__exact",
        "subject",
        "customer__display_name",
        "customer__username",
        "customer__telegram_id__exact",
        "order__number__exact",
    )
    fields = readonly_fields = (
        "number", "status", "category", "subject", "customer_link", "order_link",
        "last_message_at", "closed_at", "created_at", "updated_at",
    )
    reply_salt = "orders.admin.support-reply"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        if request.method == "POST":
            return False
        return super().has_change_permission(request, obj=obj)

    def _can_reply(self, request) -> bool:
        return bool(
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perms(("orders.change_supportticket", "orders.add_supportmessage"))
        )

    def _can_warranty_replace(self, request) -> bool:
        return bool(
            self._can_reply(request)
            and (
                request.user.has_perm("orders.replace_warranty_stock")
                or request.user.has_perm("catalog.change_stockunit")
            )
        )

    @admin.display(description="وضعیت", ordering="status")
    def status_badge(self, obj):
        if obj.status == SupportTicket.Status.OPEN:
            css = "shop-status shop-status--ticket-open"
        elif obj.status == SupportTicket.Status.ANSWERED:
            css = "shop-status shop-status--active"
        else:
            css = "shop-status shop-status--archived"
        return format_html('<span class="{}">{}</span>', css, obj.get_status_display())

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        if obj.customer_id is None:
            return "اپراتور تلگرام"
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        return format_html('<a href="{}">{}</a>', url, obj.customer.display_name)

    @admin.display(description="سفارش مرتبط")
    def order_link(self, obj):
        if obj.order_id is None:
            return "—"
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.number)

    def get_urls(self):
        custom = [
            path(
                "<int:ticket_id>/reply/",
                self.admin_site.admin_view(self.ticket_reply_view),
                name="orders_supportticket_reply",
            ),
            path(
                "<int:ticket_id>/attachment/<int:message_id>/",
                self.admin_site.admin_view(self.ticket_attachment_view),
                name="orders_supportticket_attachment",
            ),
        ]
        return custom + super().get_urls()

    def _sign_reply_token(self, request, ticket_id: int) -> str:
        return signing.dumps(
            {"ticket": ticket_id, "user": request.user.pk, "nonce": token_hex(8)},
            salt=self.reply_salt,
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        context = {
            **(extra_context or {}),
            "show_save": False,
            "show_save_and_continue": False,
            "show_save_and_add_another": False,
        }
        ticket = SupportTicket.objects.select_related("customer", "order").filter(pk=object_id).first()
        if ticket is not None:
            msgs = (
                ticket.messages.select_related("author_staff")
                .prefetch_related("notifications")
                .order_by("created_at", "pk")
            )
            thread_rows = []
            for m in msgs:
                if m.sender == SupportMessage.Sender.CUSTOMER:
                    author_label = f"👤 مشتری ({ticket.customer.display_name})"
                elif m.author_staff_id:
                    author_label = f"👨‍💻 پشتیبانی وب ({m.author_staff.get_username()})"
                elif m.author_telegram_id:
                    author_label = f"👨‍💻 پشتیبانی تلگرام ({m.author_telegram_id})"
                else:
                    author_label = "👨‍💻 پشتیبانی"

                notifs = list(m.notifications.all())
                notif_label = ""
                if m.sender == SupportMessage.Sender.STAFF and notifs:
                    n = notifs[0]
                    notif_label = f"وضعیت ارسال به تلگرام مشتری: {n.get_status_display()}"

                has_att = m.has_attachment
                can_render_att = bool(
                    m.attachment_image
                    or (m.attachment_telegram_file_id and settings.TELEGRAM_BOT_TOKEN)
                )
                att_url = (
                    reverse("admin:orders_supportticket_attachment", args=[ticket.pk, m.pk])
                    if has_att and can_render_att
                    else ""
                )
                thread_rows.append(
                    {
                        "is_staff": m.sender == SupportMessage.Sender.STAFF,
                        "author_label": author_label,
                        "created_at": local_datetime(m.created_at),
                        "body": m.body,
                        "notif_label": notif_label,
                        "has_attachment": has_att,
                        "attachment_can_render": can_render_att,
                        "attachment_url": att_url,
                        "attachment_unavailable_note": (
                            "📎 تصویر تلگرام ثبت شده است (برای نمایش در پنل وب، TELEGRAM_BOT_TOKEN را تنظیم کنید)."
                            if (has_att and not can_render_att)
                            else ""
                        ),
                    }
                )
            can_reply = self._can_reply(request)
            warranty_panel = None
            if (
                ticket.order_id
                and ticket.order is not None
                and get_storefront_config().warranty_auto_replace_enabled
            ):
                w_info = inspect_order_warranty(ticket.order)
                can_rep_ticket = bool(self._can_warranty_replace(request) and w_info.is_stock_replaceable)
                sold_units = list_order_sold_units_for_warranty(ticket.order) if can_rep_ticket else []
                w_lbl = (
                    f"🛡️ تحت پوشش گارانتی ({display_amount(w_info.window.remaining_days)} روز باقی‌مانده)"
                    if (w_info.window and w_info.is_under_warranty)
                    else "⌛ خارج از مهلت گارانتی اولیه"
                )
                warranty_panel = {
                    "order_number": ticket.order.number,
                    "warranty_status_label": w_lbl,
                    "available_stock": display_amount(w_info.available_stock_count),
                    "replacements_count": w_info.replacements_count,
                    "can_replace": can_rep_ticket,
                    "sold_units": sold_units,
                    "is_multi_unit": len(sold_units) > 1 or int(ticket.order.quantity or 1) > 1,
                    "ineligible_reason": w_info.ineligible_reason if not w_info.is_stock_replaceable else "",
                }
            context.update(
                {
                    "ticket_obj": ticket,
                    "thread_messages": thread_rows,
                    "can_reply_ticket": can_reply,
                    "is_ticket_closed": ticket.status == SupportTicket.Status.CLOSED,
                    "reply_url": reverse("admin:orders_supportticket_reply", args=[ticket.pk]),
                    "reply_token": self._sign_reply_token(request, ticket.pk) if can_reply else "",
                    "warranty_panel": warranty_panel,
                }
            )
        return super().change_view(request, object_id, form_url, extra_context=context)

    def ticket_reply_view(self, request, ticket_id: int):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self._can_reply(request):
            raise PermissionDenied
        ticket = get_object_or_404(SupportTicket, pk=ticket_id)
        detail_url = reverse("admin:orders_supportticket_change", args=[ticket.pk])

        raw_token = request.POST.get("reply_token", "")
        try:
            payload = signing.loads(raw_token, salt=self.reply_salt, max_age=3600)
        except signing.BadSignature:
            return HttpResponseBadRequest("نشانهٔ فرم منقضی یا نامعتبر است. صفحه را دوباره باز کنید.")
        if payload.get("ticket") != ticket.pk or payload.get("user") != request.user.pk:
            return HttpResponseBadRequest("نشانهٔ فرم با این تیکت مطابقت ندارد.")

        action = request.POST.get("action", "reply")
        try:
            if action == "close":
                close_support_ticket(ticket_id=ticket.pk)
                self.message_user(request, "تیکت پشتیبانی بسته شد.", level=messages.SUCCESS)
            elif action == "reopen":
                reopen_support_ticket(ticket_id=ticket.pk)
                self.message_user(request, "تیکت پشتیبانی دوباره بازگشایی شد.", level=messages.SUCCESS)
            elif action == "warranty_replace":
                if not self._can_warranty_replace(request):
                    raise PermissionDenied
                if not ticket.order_id:
                    raise ValidationError("این تیکت به سفارشی متصل نیست.")
                w_note = request.POST.get("warranty_note", "")
                raw_ids = [int(v) for v in request.POST.getlist("target_unit_ids") if str(v).strip().isdecimal()]
                reps = issue_warranty_stock_replacements(
                    order_id=ticket.order_id,
                    target_stock_unit_ids=raw_ids or None,
                    ticket_id=ticket.pk,
                    actor_staff=request.user,
                    note=w_note,
                )
                new_ids_str = "، ".join(f"#{display_amount(r.replacement_stock_unit_id)}" for r in reps)
                self.log_change(
                    request,
                    ticket,
                    f"تعویض گارانتی سفارش {ticket.order.number} ({len(reps)} واحد جدید: {new_ids_str})",
                )
                self.message_user(
                    request,
                    f"تعداد {display_amount(len(reps))} واحد معیوب بایگانی شد، واحدهای سالم جدید ({new_ids_str}) در صف تحویل قرار گرفتند و پاسخ گارانتی در تیکت ثبت شد.",
                    level=messages.SUCCESS,
                )
            elif action in ("reply", "reply_and_close"):
                body = request.POST.get("body", "")
                uploaded_img = request.FILES.get("attachment_image")
                reply_to_support_ticket(
                    ticket_id=ticket.pk,
                    body=body,
                    author_staff=request.user,
                    attachment_image=uploaded_img,
                    close_ticket=(action == "reply_and_close"),
                )
                msg_txt = (
                    "پاسخ شما ثبت شد، در صف ارسال تلگرام قرار گرفت و تیکت بسته شد."
                    if action == "reply_and_close"
                    else "پاسخ شما ثبت شد و برای ارسال به تلگرام مشتری در صف قرار گرفت."
                )
                self.message_user(request, msg_txt, level=messages.SUCCESS)
            else:
                return HttpResponseBadRequest("عملیات درخواستی معتبر نیست.")
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        return redirect(detail_url)

    def ticket_attachment_view(self, request, ticket_id: int, message_id: int):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        msg = get_object_or_404(SupportMessage, pk=message_id, ticket_id=ticket_id)

        if msg.attachment_image:
            try:
                with msg.attachment_image.open("rb") as fh:
                    img_bytes = fh.read(10 * 1024 * 1024 + 1)
            except OSError as exc:
                raise Http404("فایل تصویر پیوست روی دیسک یافت نشد.") from exc
            if len(img_bytes) > 10 * 1024 * 1024:
                return HttpResponseBadRequest("حجم تصویر بیش از حد مجاز است.")
            lower_name = (msg.attachment_image.name or "").lower()
            if lower_name.endswith(".png"):
                content_type, ext = "image/png", "png"
            elif lower_name.endswith(".webp"):
                content_type, ext = "image/webp", "webp"
            elif lower_name.endswith(".gif"):
                content_type, ext = "image/gif", "gif"
            else:
                content_type, ext = "image/jpeg", "jpg"
            response = HttpResponse(img_bytes, content_type=content_type)
            response["Content-Disposition"] = f'inline; filename="ticket-{ticket_id}-msg-{message_id}.{ext}"'
            response["X-Content-Type-Options"] = "nosniff"
            response["Cache-Control"] = "private, max-age=300"
            return response

        tg_fid = (msg.attachment_telegram_file_id or "").strip()
        if not tg_fid or not settings.TELEGRAM_BOT_TOKEN:
            raise Http404("تصویر پیوست در دسترس نیست.")

        token = settings.TELEGRAM_BOT_TOKEN
        try:
            with closing(HTTPSConnection("api.telegram.org", timeout=8)) as conn:
                conn.request(
                    "POST",
                    f"/bot{token}/getFile",
                    body=json.dumps({"file_id": tg_fid}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                raw = resp.read(64 * 1024)
            meta = json.loads(raw.decode("utf-8"))
            file_path = (meta.get("result") or {}).get("file_path") or ""
            if not meta.get("ok") or not file_path or ".." in file_path:
                raise Http404("فایل تصویر در تلگرام یافت نشد.")

            with closing(HTTPSConnection("api.telegram.org", timeout=12)) as conn:
                conn.request("GET", f"/file/bot{token}/{file_path.lstrip('/')}")
                img_resp = conn.getresponse()
                if img_resp.status != 200:
                    raise Http404("دانلود تصویر از تلگرام ناموفق بود.")
                img_bytes = img_resp.read(10 * 1024 * 1024 + 1)
            if len(img_bytes) > 10 * 1024 * 1024:
                return HttpResponseBadRequest("حجم تصویر بیش از حد مجاز است.")
        except Http404:
            raise
        except Exception as exc:
            raise Http404("ارتباط با سرور تلگرام برای دریافت تصویر برقرار نشد.") from exc

        lower_path = file_path.lower()
        if lower_path.endswith(".png"):
            content_type, ext = "image/png", "png"
        elif lower_path.endswith(".webp"):
            content_type, ext = "image/webp", "webp"
        elif lower_path.endswith(".gif"):
            content_type, ext = "image/gif", "gif"
        else:
            content_type, ext = "image/jpeg", "jpg"
        response = HttpResponse(img_bytes, content_type=content_type)
        response["Content-Disposition"] = f'inline; filename="ticket-{ticket_id}-msg-{message_id}.{ext}"'
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, max-age=300"
        return response


@admin.register(SupportNotification)
class SupportNotificationAdmin(SalesReadOnlyAdmin):
    list_display = (
        "id", "ticket_number", "recipient_kind", "chat_id", "status", "attempts", "delivered_at", "last_error",
    )
    list_filter = ("status", "recipient_kind")
    list_select_related = ("message__ticket",)
    ordering = ("-pk",)
    list_per_page = 50
    show_full_result_count = False
    search_fields = ("message__ticket__number__exact", "chat_id__exact")
    fields = readonly_fields = (
        "id", "ticket_number", "recipient_kind", "chat_id", "status", "attempts", "automatic_retries",
        "available_at", "delivered_at", "telegram_message_id", "last_error", "last_error_at", "created_at",
    )

    @admin.display(description="شمارهٔ تیکت")
    def ticket_number(self, obj):
        return obj.message.ticket.number


class AdminAlertSettingsAdminForm(forms.ModelForm):
    class Meta:
        model = AdminAlertSettings
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "auto_backup_interval_hours" in self.fields:
            self.fields["auto_backup_interval_hours"].required = False

    def clean_auto_backup_interval_hours(self):
        val = self.cleaned_data.get("auto_backup_interval_hours")
        if val in (None, ""):
            if self.instance and self.instance.pk and self.instance.auto_backup_interval_hours:
                return self.instance.auto_backup_interval_hours
            return 24
        return val


@admin.register(AdminAlertSettings)
class AdminAlertSettingsAdmin(admin.ModelAdmin):
    form = AdminAlertSettingsAdminForm
    change_form_template = "admin/orders/adminalertsettings/change_form.html"
    readonly_fields = ("status_overview", "backup_status_overview", "last_auto_backup_at", "updated_at")
    fieldsets = (
        ("وضعیت کلی و اتصال گروه تلگرام", {
            "fields": ("status_overview", "enabled", "target_chat_id", "target_chat_title"),
            "description": (
                "می‌توانید شناسهٔ عددی گروه تلگرام (مانند -1001234567890) را اینجا وارد کنید، یا ساده‌تر: "
                "ربات را عضو گروه مورد نظر کنید و یکی از مدیران ربات دستور /bind_alerts را داخل گروه ارسال نماید."
            ),
        }),
        ("رویدادهای فعال برای اطلاع‌رسانی در گروه", {
            "fields": ("notify_successful_purchase", "notify_wallet_topup", "notify_low_stock"),
        }),
        ("تنظیم عدد دقیق هشدار موجودی اندک محصولات", {
            "fields": ("low_stock_threshold",),
        }),
        ("بکاپ خودکار رمزنگاری‌شدهٔ دیتابیس و گزارش سلامت در تلگرام", {
            "fields": (
                "backup_status_overview",
                "auto_backup_enabled",
                "auto_backup_interval_hours",
                "backup_target_chat_id",
                "backup_encrypt_archive",
                "auto_health_report_enabled",
                "last_auto_backup_at",
                "updated_at",
            ),
            "description": (
                "در صورت فعال‌سازی، فایل پشتیبان دیتابیس با کلید سرور (Fernet-HKDF) رمزنگاری شده و همراه گزارش سلامت "
                "به چت خصوصی ادمین (یا کانال خصوصی بکاپ) ارسال می‌شود. همچنین از دستور /backup در ربات می‌توانید بکاپ فوری بگیرید."
            ),
        }),
    )

    @admin.display(description="وضعیت بکاپ خودکار تلگرام")
    def backup_status_overview(self, obj=None):
        cfg = get_alert_runtime_config()
        dest = resolve_backup_target_chat_id(cfg)
        dest_str = str(dest) if dest else "⚠️ تنظیم‌نشده"
        state = f"🟢 فعال (هر {display_amount(cfg.auto_backup_interval_hours)} ساعت)" if cfg.auto_backup_enabled else "⚪ غیرفعال (فقط دستی با /backup یا دستور CLI)"
        enc = "🔒 رمزنگاری Fernet فعال" if cfg.backup_encrypt_archive else "📦 بدون رمزنگاری بیرونی"
        return f"{state} · مقصد: {dest_str} · {enc}"

    @admin.display(description="خلاصهٔ وضعیت فعلی")
    def status_overview(self, obj=None):
        cfg = get_alert_runtime_config()
        if not cfg.target_chat_id:
            return "⚪ هنوز گروهی متصل نشده است (دستور /bind_alerts را داخل گروه بفرستید یا Chat ID وارد کنید)."
        title_part = f" ({cfg.target_chat_title})" if cfg.target_chat_title else ""
        if cfg.enabled:
            return f"🟢 فعال · متصل به گروه {cfg.target_chat_id}{title_part} · حد موجودی اندک: {display_amount(cfg.low_stock_threshold)} عدد"
        return f"🔴 غیرفعال (خاموش) · گروه ذخیره‌شده: {cfg.target_chat_id}{title_part}"

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not AdminAlertSettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def get_urls(self):
        custom = [
            path(
                "send-test/",
                self.admin_site.admin_view(self.send_test_alert_view),
                name="orders_adminalertsettings_send_test",
            ),
        ]
        return custom + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        if AdminAlertSettings.objects.filter(pk=1).exists() and self.has_view_or_change_permission(request):
            return redirect(reverse("admin:orders_adminalertsettings_change", args=[1]))
        if self.has_add_permission(request):
            return redirect(reverse("admin:orders_adminalertsettings_add"))
        return super().changelist_view(request, extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        ctx = {
            **(extra_context or {}),
            "can_send_test_alert": self.has_change_permission(request),
            "send_test_alert_url": reverse("admin:orders_adminalertsettings_send_test"),
        }
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def send_test_alert_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_change_permission(request):
            raise PermissionDenied
        try:
            enqueue_test_group_alert()
            self.message_user(
                request,
                "پیام آزمایشی در صف ارسال ثبت شد و تا چند لحظه دیگر توسط ربات در گروه منتشر می‌شود.",
                level=messages.SUCCESS,
            )
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        if AdminAlertSettings.objects.filter(pk=1).exists():
            return redirect(reverse("admin:orders_adminalertsettings_change", args=[1]))
        return redirect(reverse("admin:orders_adminalertsettings_changelist"))


@admin.register(AdminAlertEvent)
class AdminAlertEventAdmin(SalesReadOnlyAdmin):
    list_display = (
        "id", "kind", "chat_id", "status", "attempts", "order_link", "topup_link", "plan_display", "delivered_at",
    )
    list_filter = ("kind", "status")
    list_select_related = ("order", "wallet_topup", "plan__product")
    ordering = ("-pk",)
    list_per_page = 50
    show_full_result_count = False
    search_fields = ("dedup_key__exact", "chat_id__exact", "order__number__exact", "wallet_topup__number__exact")
    fields = readonly_fields = (
        "id", "kind", "dedup_key", "chat_id", "status", "attempts", "automatic_retries",
        "order_link", "topup_link", "plan_display", "text",
        "available_at", "delivered_at", "telegram_message_id", "last_error", "last_error_at", "created_at",
    )

    @admin.display(description="سفارش مرتبط")
    def order_link(self, obj):
        if obj.order_id is None:
            return "—"
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.number)

    @admin.display(description="شارژ کیف‌پول مرتبط")
    def topup_link(self, obj):
        if obj.wallet_topup_id is None:
            return "—"
        url = reverse("admin:orders_wallettopup_change", args=[obj.wallet_topup_id])
        return format_html('<a href="{}">{}</a>', url, obj.wallet_topup.number)

    @admin.display(description="پلن مرتبط")
    def plan_display(self, obj):
        if obj.plan_id is None:
            return "—"
        return f"{obj.plan.product.name} — {obj.plan.name}"


class LoyaltyRewardSettingsAdminForm(forms.ModelForm):
    class Meta:
        model = LoyaltyRewardSettings
        fields = "__all__"
        widgets = {
            "referral_max_reward_toman": PriceInput,
            "referral_min_order_toman": PriceInput,
            "invitee_welcome_credit_toman": PriceInput,
            "cashback_max_toman": PriceInput,
            "cashback_min_order_toman": PriceInput,
        }


@admin.register(LoyaltyRewardSettings)
class LoyaltyRewardSettingsAdmin(admin.ModelAdmin):
    form = LoyaltyRewardSettingsAdminForm
    readonly_fields = ("loyalty_overview", "updated_at")
    fieldsets = (
        ("خلاصهٔ عملکرد وفاداری و دعوت از دوستان", {
            "fields": ("loyalty_overview",),
        }),
        ("سیستم دعوت از دوستان (Referral)", {
            "fields": (
                "referral_enabled",
                "referral_reward_kind",
                "referral_reward_value",
                "referral_max_reward_toman",
                "referral_min_order_toman",
                "invitee_welcome_credit_toman",
            ),
            "description": (
                "در صورت فعال‌سازی، هر مشتری در «حساب من» (و با دستور /invite) لینک دعوت اختصاصی خود را دریافت می‌کند "
                "و پس از اولین خرید موفق فرد دعوت‌شده، پاداش به‌طور خودکار به کیف‌پول معرف واریز می‌شود."
            ),
        }),
        ("سیستم کش‌بک خرید به کیف‌پول (Cashback)", {
            "fields": (
                "cashback_enabled",
                "cashback_percent",
                "cashback_max_toman",
                "cashback_min_order_toman",
                "cashback_on_wallet_purchases",
                "updated_at",
            ),
        }),
    )

    @admin.display(description="آمار کل پاداش‌ها")
    def loyalty_overview(self, obj=None):
        cfg = get_loyalty_runtime_config()
        stats = get_global_loyalty_stats()
        ref_state = "🟢 فعال" if cfg.referral_enabled else "🔴 غیرفعال"
        cb_state = f"🟢 فعال ({display_amount(cfg.cashback_percent)}٪)" if cfg.cashback_enabled else "🔴 غیرفعال"
        return (
            f"دعوت از دوستان: {ref_state} · کش‌بک خرید: {cb_state} | "
            f"افراد دعوت‌شده: {display_amount(stats.total_referred_customers)} نفر "
            f"(منجر به خرید: {display_amount(stats.total_rewarded_referrals)}) | "
            f"مجموع پاداش دعوت واریزی: {display_amount(stats.total_referral_paid_toman)} {TOMAN_UNIT} · "
            f"مجموع کش‌بک واریزی: {display_amount(stats.total_cashback_paid_toman)} {TOMAN_UNIT}"
        )

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not LoyaltyRewardSettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if LoyaltyRewardSettings.objects.filter(pk=1).exists() and self.has_view_or_change_permission(request):
            return redirect(reverse("admin:orders_loyaltyrewardsettings_change", args=[1]))
        if self.has_add_permission(request):
            return redirect(reverse("admin:orders_loyaltyrewardsettings_add"))
        return super().changelist_view(request, extra_context)


@admin.register(CustomerNotification)
class CustomerNotificationAdmin(SalesReadOnlyAdmin):
    list_display = ("id", "kind", "customer_link", "chat_id", "status", "attempts", "order_link", "delivered_at")
    list_filter = ("kind", "status")
    list_select_related = ("customer", "order")
    ordering = ("-pk",)
    list_per_page = 50
    show_full_result_count = False
    search_fields = ("dedup_key__exact", "chat_id__exact", "customer__display_name", "order__number__exact")
    fields = readonly_fields = (
        "id", "kind", "dedup_key", "customer_link", "chat_id", "order_link",
        "status", "attempts", "automatic_retries", "text",
        "available_at", "delivered_at", "telegram_message_id", "last_error", "last_error_at", "created_at",
    )

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        if obj.customer_id is None:
            return "اپراتور تلگرام"
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        return format_html('<a href="{}">{}</a>', url, obj.customer.display_name)

    @admin.display(description="سفارش مرتبط")
    def order_link(self, obj):
        if obj.order_id is None:
            return "—"
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.number)


@admin.register(BroadcastCampaign)
class BroadcastCampaignAdmin(admin.ModelAdmin):
    change_form_template = "admin/orders/broadcastcampaign/change_form.html"
    list_display = (
        "id",
        "title",
        "audience_summary",
        "status",
        "progress_summary",
        "created_at",
        "started_at",
    )
    list_filter = ("status", "audience", "button_kind")
    list_select_related = ("target_product", "created_by")
    autocomplete_fields = ("target_product",)
    search_fields = ("title", "body", "target_product__name")
    ordering = ("-pk",)
    list_per_page = 50
    actions = None

    editable_fields = (
        "title",
        "audience",
        "target_product",
        "body",
        "button_kind",
        "button_label",
        "button_url",
    )
    audit_readonly_fields = (
        "status",
        "total_recipients",
        "sent_count",
        "failed_count",
        "created_by",
        "created_by_telegram_id",
        "started_at",
        "completed_at",
        "created_at",
        "updated_at",
    )

    def get_fields(self, request, obj=None):
        if obj is None:
            return self.editable_fields
        return (*self.editable_fields, *self.audit_readonly_fields)

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        if obj.status != BroadcastCampaign.Status.DRAFT:
            return (*self.editable_fields, *self.audit_readonly_fields)
        return self.audit_readonly_fields

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.status == BroadcastCampaign.Status.RUNNING:
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        if not change and obj.created_by_id is None:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="جامعهٔ هدف")
    def audience_summary(self, obj):
        base = obj.get_audience_display()
        if obj.audience == BroadcastCampaign.Audience.PRODUCT_BUYERS and obj.target_product_id:
            return f"{base} ({obj.target_product.name})"
        return base

    @admin.display(description="پیشرفت ارسال")
    def progress_summary(self, obj):
        if obj.status == BroadcastCampaign.Status.DRAFT:
            return "پیش‌نویس (منتظر شروع)"
        return (
            f"موفق: {display_amount(obj.sent_count)} · "
            f"ناموفق: {display_amount(obj.failed_count)} از {display_amount(obj.total_recipients)}"
        )

    def get_urls(self):
        custom = [
            path(
                "<int:campaign_id>/action/",
                self.admin_site.admin_view(self.campaign_action_view),
                name="orders_broadcastcampaign_action",
            ),
        ]
        return custom + super().get_urls()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        ctx = dict(extra_context or {})
        campaign = BroadcastCampaign.objects.filter(pk=object_id).first()
        if campaign is not None:
            live_cnt = (
                count_broadcast_audience(
                    audience=campaign.audience,
                    target_product_id=campaign.target_product_id,
                )
                if campaign.status == BroadcastCampaign.Status.DRAFT
                else campaign.total_recipients
            )
            rem = max(0, campaign.total_recipients - campaign.sent_count - campaign.failed_count)
            ctx.update(
                {
                    "broadcast_obj": campaign,
                    "can_control_broadcast": self.has_change_permission(request),
                    "broadcast_action_url": reverse("admin:orders_broadcastcampaign_action", args=[campaign.pk]),
                    "live_audience_count": display_amount(live_cnt),
                    "total_recipients_fmt": display_amount(campaign.total_recipients),
                    "sent_count_fmt": display_amount(campaign.sent_count),
                    "failed_count_fmt": display_amount(campaign.failed_count),
                    "remaining_count_fmt": display_amount(rem),
                }
            )
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def campaign_action_view(self, request, campaign_id: int):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_change_permission(request):
            raise PermissionDenied
        campaign = get_object_or_404(BroadcastCampaign, pk=campaign_id)
        detail_url = reverse("admin:orders_broadcastcampaign_change", args=[campaign.pk])
        act = request.POST.get("action", "")
        try:
            if act == "start":
                updated = start_or_resume_broadcast_campaign(campaign.pk)
                self.message_user(
                    request,
                    f"کمپین همگانی برای {display_amount(updated.total_recipients)} کاربر در صف ارسال قرار گرفت.",
                    level=messages.SUCCESS,
                )
            elif act == "pause":
                pause_broadcast_campaign(campaign.pk)
                self.message_user(request, "ارسال کمپین به‌طور موقت متوقف شد.", level=messages.WARNING)
            elif act == "cancel":
                cancel_broadcast_campaign(campaign.pk)
                self.message_user(request, "کمپین پیام همگانی لغو شد.", level=messages.WARNING)
            else:
                return HttpResponseBadRequest("عملیات نامعتبر است.")
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        return redirect(detail_url)


@admin.register(BroadcastRecipient)
class BroadcastRecipientAdmin(SalesReadOnlyAdmin):
    list_display = ("id", "campaign_link", "customer_link", "chat_id", "status", "attempts", "delivered_at", "last_error")
    list_filter = ("status",)
    list_select_related = ("campaign", "customer")
    ordering = ("-pk",)
    list_per_page = 50
    show_full_result_count = False
    search_fields = ("campaign__title", "chat_id__exact", "customer__display_name")
    fields = readonly_fields = (
        "id", "campaign_link", "customer_link", "chat_id", "status", "attempts", "automatic_retries",
        "available_at", "delivered_at", "telegram_message_id", "last_error", "last_error_at", "created_at",
    )

    @admin.display(description="کمپین")
    def campaign_link(self, obj):
        url = reverse("admin:orders_broadcastcampaign_change", args=[obj.campaign_id])
        return format_html('<a href="{}">#{} · {}</a>', url, obj.campaign_id, obj.campaign.title)

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        if obj.customer_id is None:
            return "اپراتور تلگرام"
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        return format_html('<a href="{}">{}</a>', url, obj.customer.display_name)


@admin.register(SupplierFulfillmentJob)
class SupplierFulfillmentJobAdmin(SalesReadOnlyAdmin):
    list_display = (
        "order_number",
        "supplier_name",
        "status",
        "attempts",
        "poll_attempts",
        "remote_order_id",
        "available_at",
        "completed_at",
        "last_error",
    )
    list_filter = ("status",)
    list_select_related = ("order",)
    search_fields = ("order__number__exact", "idempotency_key__exact", "order__supplier_remote_order_id__exact")
    ordering = ("-queued_at",)
    list_per_page = 50
    show_full_result_count = False
    fields = readonly_fields = (
        "order_number",
        "supplier_name",
        "idempotency_key",
        "status",
        "attempts",
        "poll_attempts",
        "remote_order_id",
        "queued_at",
        "available_at",
        "completed_at",
        "last_error",
        "last_error_at",
    )

    @admin.display(description="سفارش")
    def order_number(self, obj):
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.number)

    @admin.display(description="تأمین‌کننده")
    def supplier_name(self, obj):
        return obj.order.supplier_provider_name_snapshot or "—"

    @admin.display(description="شناسهٔ سفارش راه دور")
    def remote_order_id(self, obj):
        return obj.order.supplier_remote_order_id or "—"


class VipProgramSettingsAdminForm(forms.ModelForm):
    class Meta:
        model = VipProgramSettings
        fields = "__all__"
        widgets = {
            "bronze_min_spend_toman": PriceInput,
            "silver_min_spend_toman": PriceInput,
            "gold_min_spend_toman": PriceInput,
            "diamond_min_spend_toman": PriceInput,
        }


@admin.register(VipProgramSettings)
class VipProgramSettingsAdmin(admin.ModelAdmin):
    form = VipProgramSettingsAdminForm
    readonly_fields = ("vip_overview", "updated_at")
    fieldsets = (
        ("وضعیت کلی و آمار لحظه‌ای سطوح کاربری", {
            "fields": ("vip_overview", "vip_tiers_enabled", "allow_stacking_with_coupon"),
            "description": (
                "در صورت فعال بودن این سیستم، مشتریان بر اساس مجموع خرید قطعی خالص خود (پس از کسر مرجوعی‌ها) "
                "به‌طور خودکار وارد یکی از ۴ سطح برنزی، نقره‌ای، طلایی یا الماسی می‌شوند و درصد تخفیف آن سطح "
                "بدون نیاز به کد تخفیف روی خریدهای بعدی آن‌ها لحاظ می‌گردد. همچنین برای هر کاربر خاص می‌توانید از صفحهٔ "
                "مشتریان سطح دستی (مثلاً همکار) یا تخفیف اختصاصی دائمی/موقت تعریف کنید."
            ),
        }),
        ("🥉 سطح ۱ — برنزی (Bronze)", {
            "fields": ("bronze_min_spend_toman", "bronze_discount_percent"),
        }),
        ("🥈 سطح ۲ — نقره‌ای (Silver)", {
            "fields": ("silver_min_spend_toman", "silver_discount_percent"),
        }),
        ("🥇 سطح ۳ — طلایی (Gold)", {
            "fields": ("gold_min_spend_toman", "gold_discount_percent"),
        }),
        ("💎 سطح ۴ — الماسی (Diamond)", {
            "fields": ("diamond_min_spend_toman", "diamond_discount_percent"),
        }),
        ("🤝 سطح همکار / نماینده فروش (اعطای دستی)", {
            "fields": ("partner_discount_percent", "updated_at"),
        }),
    )

    @admin.display(description="آمار مشتریان در سطوح مختلف")
    def vip_overview(self, obj=None):
        cfg = get_vip_runtime_config()
        stats = get_vip_tier_distribution_stats(cfg)
        state = "🟢 فعال" if cfg.vip_tiers_enabled else "🔴 غیرفعال (فقط سطوح دستی و تخفیف اختصاصی اعمال می‌شوند)"
        return (
            f"پلکان خودکار خرید: {state} | "
            f"🥉 برنزی: {display_amount(stats['bronze'])} نفر · "
            f"🥈 نقره‌ای: {display_amount(stats['silver'])} نفر · "
            f"🥇 طلایی: {display_amount(stats['gold'])} نفر · "
            f"💎 الماسی: {display_amount(stats['diamond'])} نفر | "
            f"🤝 همکار: {display_amount(stats['partner'])} نفر · "
            f"🎁 تخفیف اختصاصی فعال: {display_amount(stats['personal'])} نفر · "
            f"🚫 مسدود فعال: {display_amount(stats['banned'])} نفر"
        )

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not VipProgramSettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if VipProgramSettings.objects.filter(pk=1).exists() and self.has_view_or_change_permission(request):
            return redirect(reverse("admin:orders_vipprogramsettings_change", args=[1]))
        if self.has_add_permission(request):
            return redirect(reverse("admin:orders_vipprogramsettings_add"))
        return super().changelist_view(request, extra_context)


class DestinationCardStateFilter(admin.SimpleListFilter):
    title = "وضعیت کارت"
    parameter_name = "card_state"

    def lookups(self, request, model_admin):
        return (
            ("active", "فعال در چرخش"),
            ("paused", "متوقف موقت"),
            ("archived", "بایگانی‌شده"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "active":
            return queryset.filter(is_active=True, archived_at__isnull=True)
        if val == "paused":
            return queryset.filter(is_active=False, archived_at__isnull=True)
        if val == "archived":
            return queryset.filter(archived_at__isnull=False)
        return queryset


class DestinationBankCardAdminForm(forms.ModelForm):
    class Meta:
        model = DestinationBankCard
        fields = (
            "bank_name",
            "card_number",
            "sheba_number",
            "holder_name",
            "daily_limit_toman",
            "is_active",
            "sort_order",
        )
        widgets = {
            "daily_limit_toman": PriceInput,
        }


@admin.register(DestinationBankCard)
class DestinationBankCardAdmin(admin.ModelAdmin):
    form = DestinationBankCardAdminForm
    list_display = (
        "formatted_card",
        "bank_name",
        "holder_name",
        "state_badge",
        "today_usage_display",
        "daily_limit_display",
        "sort_order",
        "last_assigned_at",
    )
    list_filter = (DestinationCardStateFilter, "bank_name")
    search_fields = ("card_number", "bank_name", "holder_name", "sheba_number")
    ordering = ("sort_order", "pk")
    list_per_page = 50
    readonly_fields = ("today_usage_display", "remaining_capacity_display", "last_assigned_at", "archived_at", "created_at", "updated_at")
    actions = (
        "activate_selected_cards",
        "pause_selected_cards",
        "archive_selected_cards",
        "restore_selected_cards",
    )
    fieldsets = (
        ("مشخصات حساب و شماره کارت مقصد", {
            "fields": ("bank_name", "card_number", "sheba_number", "holder_name"),
        }),
        ("چرخش هوشمند و سقف دریافت روزانه", {
            "fields": (
                "is_active",
                "sort_order",
                "daily_limit_toman",
                "today_usage_display",
                "remaining_capacity_display",
                "last_assigned_at",
                "archived_at",
                "created_at",
                "updated_at",
            ),
        }),
    )

    def get_queryset(self, request):
        return cards_with_today_usage(super().get_queryset(request))

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="شماره کارت", ordering="card_number")
    def formatted_card(self, obj):
        return obj.formatted_card_number

    @admin.display(description="وضعیت")
    def state_badge(self, obj):
        if obj.archived_at is not None:
            return format_html('<span class="shop-status shop-status--archived">بایگانی‌شده</span>')
        if obj.is_active:
            rem = card_remaining_daily_capacity(obj)
            if rem is not None and rem <= 0:
                return format_html('<span class="shop-status shop-status--ticket-open">تکمیل سقف امروز</span>')
            return format_html('<span class="shop-status shop-status--active">فعال در چرخش</span>')
        return format_html('<span class="shop-status shop-status--archived">متوقف موقت</span>')

    @admin.display(description="دریافتی امروز (تأیید + در انتظار)")
    def today_usage_display(self, obj):
        if not obj or not obj.pk:
            return "—"
        used = getattr(obj, "today_used_toman", 0) or 0
        cnt = getattr(obj, "today_tx_count", 0) or 0
        return f"{display_amount(used)} {TOMAN_UNIT} ({display_amount(cnt)} تراکنش)"

    @admin.display(description="سقف روزانه", ordering="daily_limit_toman")
    def daily_limit_display(self, obj):
        if not obj.daily_limit_toman or obj.daily_limit_toman <= 0:
            return "نامحدود"
        return f"{display_amount(obj.daily_limit_toman)} {TOMAN_UNIT}"

    @admin.display(description="ظرفیت باقی‌مانده امروز")
    def remaining_capacity_display(self, obj):
        if not obj or not obj.pk:
            return "—"
        rem = card_remaining_daily_capacity(obj)
        if rem is None:
            return "نامحدود (بدون سقف روزانه)"
        return f"{display_amount(rem)} {TOMAN_UNIT}"

    @admin.action(description="فعال‌سازی کارت‌های انتخاب‌شده در چرخش", permissions=["change"])
    def activate_selected_cards(self, request, queryset):
        updated = queryset.filter(archived_at__isnull=True).update(is_active=True, updated_at=timezone.now())
        self.message_user(request, f"{display_amount(updated)} کارت در چرخش فعال شد.", level=messages.SUCCESS)

    @admin.action(description="توقف موقت کارت‌های انتخاب‌شده در چرخش", permissions=["change"])
    def pause_selected_cards(self, request, queryset):
        updated = queryset.filter(archived_at__isnull=True).update(is_active=False, updated_at=timezone.now())
        self.message_user(request, f"{display_amount(updated)} کارت به‌طور موقت از چرخش خارج شد.", level=messages.WARNING)

    @admin.action(description="بایگانی کارت‌های انتخاب‌شده", permissions=["change"])
    def archive_selected_cards(self, request, queryset):
        updated = queryset.archive()
        self.message_user(request, f"{display_amount(updated)} کارت بایگانی شد.", level=messages.WARNING)

    @admin.action(description="بازگردانی کارت‌های بایگانی‌شده", permissions=["change"])
    def restore_selected_cards(self, request, queryset):
        updated = queryset.restore()
        self.message_user(request, f"{display_amount(updated)} کارت بازگردانی و فعال شد.", level=messages.SUCCESS)


@admin.register(CardToCardSubmission)
class CardToCardSubmissionAdmin(admin.ModelAdmin):
    change_form_template = "admin/orders/cardtocardsubmission/change_form.html"
    review_salt = "orders.admin.c2c_review"
    list_display = (
        "number",
        "status_badge",
        "target_kind",
        "target_link",
        "customer_link",
        "formatted_amount",
        "card_snapshot_display",
        "receipt_summary",
        "submitted_at",
    )
    list_filter = ("status", "target_kind", "destination_card")
    list_select_related = ("customer", "order", "wallet_topup", "destination_card", "reviewed_by_staff")
    ordering = ("-submitted_at", "-pk")
    list_per_page = 50
    show_full_result_count = False
    actions = None
    search_fields = (
        "number__exact",
        "tracking_code",
        "card_number_snapshot",
        "customer__display_name",
        "customer__username",
        "customer__telegram_id__exact",
        "order__number__exact",
        "wallet_topup__number__exact",
    )
    fields = readonly_fields = (
        "number",
        "status",
        "target_kind",
        "target_link",
        "customer_link",
        "formatted_amount",
        "card_snapshot_full",
        "tracking_code_display",
        "customer_note_display",
        "receipt_photo_info",
        "submitted_at",
        "reviewed_at",
        "reviewer_display",
        "rejection_reason_display",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        if request.method == "POST":
            return False
        return super().has_change_permission(request, obj=obj)

    def _can_review(self, request) -> bool:
        return bool(
            request.user
            and request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("orders.review_card_to_card")
        )

    @admin.display(description="وضعیت", ordering="status")
    def status_badge(self, obj):
        if obj.status == CardToCardSubmission.Status.PENDING_REVIEW:
            css = "shop-status shop-status--ticket-open"
        elif obj.status == CardToCardSubmission.Status.APPROVED:
            css = "shop-status shop-status--active"
        else:
            css = "shop-status shop-status--archived"
        return format_html('<span class="{}">{}</span>', css, obj.get_status_display())

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        uname = f" (@{obj.customer.username})" if obj.customer.username else ""
        return format_html('<a href="{}">{}{} [{}]</a>', url, obj.customer.display_name, uname, obj.customer.telegram_id)

    @admin.display(description="سفارش / شارژ مرتبط")
    def target_link(self, obj):
        if obj.target_kind == CardToCardSubmission.TargetKind.ORDER and obj.order_id:
            url = reverse("admin:orders_order_change", args=[obj.order_id])
            return format_html('<a href="{}">سفارش {} ({})</a>', url, obj.order.number, obj.order.product_name)
        if obj.target_kind == CardToCardSubmission.TargetKind.TOPUP and obj.wallet_topup_id:
            url = reverse("admin:orders_wallettopup_change", args=[obj.wallet_topup_id])
            return format_html('<a href="{}">شارژ کیف‌پول {}</a>', url, obj.wallet_topup.number)
        return "—"

    @admin.display(description="مبلغ واریزی", ordering="amount_toman")
    def formatted_amount(self, obj):
        return f"{display_amount(obj.amount_toman)} {TOMAN_UNIT}"

    @admin.display(description="کارت مقصد")
    def card_snapshot_display(self, obj):
        return f"{obj.bank_name_snapshot} · {obj.formatted_card_snapshot}"

    @admin.display(description="مشخصات کامل کارت مقصد (در زمان تراکنش)")
    def card_snapshot_full(self, obj):
        sheba = f" · شبا: {obj.sheba_number_snapshot}" if obj.sheba_number_snapshot else ""
        return f"{obj.bank_name_snapshot} · {obj.formatted_card_snapshot} · به نام {obj.holder_name_snapshot}{sheba}"

    @admin.display(description="رسید ارسالی")
    def receipt_summary(self, obj):
        parts = []
        if obj.receipt_photo_file_id:
            parts.append("🖼️ عکس رسید")
        if obj.tracking_code:
            parts.append(f"🔢 کد: {obj.tracking_code[:32]}")
        return " + ".join(parts) or "—"

    @admin.display(description="کد پیگیری بانکی مشتری")
    def tracking_code_display(self, obj):
        return obj.tracking_code or "—"

    @admin.display(description="توضیح / کپشن مشتری")
    def customer_note_display(self, obj):
        return obj.customer_note or "—"

    @admin.display(description="تصویر رسید تلگرام")
    def receipt_photo_info(self, obj):
        if not obj.receipt_photo_file_id:
            return "بدون تصویر (فقط کد پیگیری متنی ارسال شده است)"
        photo_url = reverse("admin:orders_cardtocardsubmission_photo", args=[obj.pk])
        return format_html(
            '🖼️ تصویر رسید ثبت شده است (<a href="{}" target="_blank" rel="noopener">مشاهده تصویر در تب جدید</a>)',
            photo_url,
        )

    @admin.display(description="بررسی‌کننده")
    def reviewer_display(self, obj):
        if obj.reviewed_by_staff_id:
            return f"اپراتور وب ({obj.reviewed_by_staff.get_username()})"
        if obj.reviewed_by_telegram_id:
            return f"ادمین تلگرام ({obj.reviewed_by_telegram_id})"
        return "—"

    @admin.display(description="علت رد (در صورت رد شدن)")
    def rejection_reason_display(self, obj):
        return obj.rejection_reason or "—"

    def get_urls(self):
        custom = [
            path(
                "<int:submission_id>/review/",
                self.admin_site.admin_view(self.review_submission_view),
                name="orders_cardtocardsubmission_review",
            ),
            path(
                "<int:submission_id>/receipt-photo/",
                self.admin_site.admin_view(self.receipt_photo_view),
                name="orders_cardtocardsubmission_photo",
            ),
        ]
        return custom + super().get_urls()

    def _sign_review_token(self, request, submission_id: int) -> str:
        return signing.dumps(
            {"sub": submission_id, "user": request.user.pk, "nonce": token_hex(8)},
            salt=self.review_salt,
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        ctx = {
            **(extra_context or {}),
            "show_save": False,
            "show_save_and_continue": False,
            "show_save_and_add_another": False,
        }
        sub = (
            CardToCardSubmission.objects.select_related(
                "customer", "order", "wallet_topup", "destination_card", "reviewed_by_staff"
            )
            .filter(pk=object_id)
            .first()
        )
        if sub is not None:
            can_rev = self._can_review(request)
            ctx.update(
                {
                    "c2c_obj": sub,
                    "c2c_amount_fmt": f"{display_amount(sub.amount_toman)} {TOMAN_UNIT}",
                    "can_review_c2c": can_rev,
                    "c2c_is_pending": sub.status == CardToCardSubmission.Status.PENDING_REVIEW,
                    "c2c_review_url": reverse("admin:orders_cardtocardsubmission_review", args=[sub.pk]),
                    "c2c_review_token": self._sign_review_token(request, sub.pk) if can_rev else "",
                    "c2c_has_photo": bool(sub.receipt_photo_file_id and settings.TELEGRAM_BOT_TOKEN),
                    "c2c_photo_url": reverse("admin:orders_cardtocardsubmission_photo", args=[sub.pk]),
                }
            )
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def receipt_photo_view(self, request, submission_id: int):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        sub = get_object_or_404(CardToCardSubmission, pk=submission_id)
        if not sub.receipt_photo_file_id or not settings.TELEGRAM_BOT_TOKEN:
            raise Http404("تصویر رسید در دسترس نیست.")

        token = settings.TELEGRAM_BOT_TOKEN
        try:
            with closing(HTTPSConnection("api.telegram.org", timeout=8)) as conn:
                conn.request(
                    "POST",
                    f"/bot{token}/getFile",
                    body=json.dumps({"file_id": sub.receipt_photo_file_id}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                raw = resp.read(64 * 1024)
            meta = json.loads(raw.decode("utf-8"))
            file_path = (meta.get("result") or {}).get("file_path") or ""
            if not meta.get("ok") or not file_path or ".." in file_path:
                raise Http404("فایل تصویر در تلگرام یافت نشد.")

            with closing(HTTPSConnection("api.telegram.org", timeout=12)) as conn:
                conn.request("GET", f"/file/bot{token}/{file_path.lstrip('/')}")
                img_resp = conn.getresponse()
                if img_resp.status != 200:
                    raise Http404("دانلود تصویر از تلگرام ناموفق بود.")
                img_bytes = img_resp.read(10 * 1024 * 1024 + 1)
            if len(img_bytes) > 10 * 1024 * 1024:
                return HttpResponseBadRequest("حجم تصویر بیش از حد مجاز است.")
        except Http404:
            raise
        except Exception as exc:
            raise Http404("ارتباط با سرور تلگرام برای دریافت تصویر برقرار نشد.") from exc

        lower_path = file_path.lower()
        content_type = "image/png" if lower_path.endswith(".png") else (
            "image/webp" if lower_path.endswith(".webp") else "image/jpeg"
        )
        response = HttpResponse(img_bytes, content_type=content_type)
        response["Content-Disposition"] = f'inline; filename="c2c-receipt-{sub.pk}.jpg"'
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, max-age=300"
        return response

    def review_submission_view(self, request, submission_id: int):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self._can_review(request):
            raise PermissionDenied
        sub = get_object_or_404(CardToCardSubmission, pk=submission_id)
        detail_url = reverse("admin:orders_cardtocardsubmission_change", args=[sub.pk])

        raw_token = request.POST.get("review_token", "")
        try:
            payload = signing.loads(raw_token, salt=self.review_salt, max_age=3600)
        except signing.BadSignature:
            return HttpResponseBadRequest("نشانهٔ امنیتی فرم منقضی یا نامعتبر است. صفحه را دوباره بارگذاری کنید.")
        if payload.get("sub") != sub.pk or payload.get("user") != request.user.pk:
            raise PermissionDenied

        action = request.POST.get("action", "")
        try:
            if action == "approve":
                res = approve_card_to_card_submission(
                    submission_id=sub.pk,
                    actor_staff=request.user,
                )
                if res.changed:
                    self.log_change(
                        request,
                        res.submission,
                        f"تأیید یک‌کلیکه کارت‌به‌کارت توسط {request.user.get_username()}",
                    )
                    self.message_user(
                        request,
                        "✅ پرداخت کارت‌به‌کارت با موفقیت تأیید شد، سفارش/شارژ تکمیل گردید و اعلان به تلگرام مشتری ارسال شد.",
                        level=messages.SUCCESS,
                    )
                else:
                    self.message_user(request, "این رسید قبلاً تأیید شده است.", level=messages.INFO)
            elif action == "reject":
                reason = request.POST.get("rejection_reason", "")
                res = reject_card_to_card_submission(
                    submission_id=sub.pk,
                    reason=reason,
                    actor_staff=request.user,
                )
                if res.changed:
                    self.log_change(
                        request,
                        res.submission,
                        f"رد رسید کارت‌به‌کارت توسط {request.user.get_username()} · علت: {res.submission.rejection_reason}",
                    )
                    self.message_user(
                        request,
                        "❌ رسید کارت‌به‌کارت رد شد، موجودی رزروشده آزاد گردید و علت رد برای مشتری در تلگرام ارسال شد.",
                        level=messages.WARNING,
                    )
                else:
                    self.message_user(request, "این رسید قبلاً رد شده است.", level=messages.INFO)
            else:
                return HttpResponseBadRequest("عملیات درخواستی معتبر نیست.")
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)

        return redirect(detail_url)


@admin.register(StockWaitlistEntry)
class StockWaitlistEntryAdmin(admin.ModelAdmin):
    list_display = ("id", "status_badge", "customer_link", "plan_display", "created_at", "notified_at")
    list_filter = ("status", "plan__product")
    list_select_related = ("customer", "plan__product")
    search_fields = (
        "customer__display_name",
        "customer__username",
        "customer__telegram_id__exact",
        "plan__name",
        "plan__product__name",
    )
    ordering = ("-created_at", "-pk")
    list_per_page = 50
    show_full_result_count = False
    actions = ("notify_ready_waitlist_entries", "cancel_selected_waitlist_entries")
    fields = readonly_fields = (
        "id",
        "status",
        "customer_link",
        "plan_display",
        "created_at",
        "notified_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        if request.method == "POST" and obj is not None:
            return False
        return super().has_change_permission(request, obj=obj)

    @admin.display(description="وضعیت انتظار", ordering="status")
    def status_badge(self, obj):
        if obj.status == StockWaitlistEntry.Status.WAITING:
            css = "shop-status shop-status--ticket-open"
        elif obj.status == StockWaitlistEntry.Status.NOTIFIED:
            css = "shop-status shop-status--active"
        else:
            css = "shop-status shop-status--archived"
        return format_html('<span class="{}">{}</span>', css, obj.get_status_display())

    @admin.display(description="مشتری")
    def customer_link(self, obj):
        url = reverse("admin:orders_customer_change", args=[obj.customer_id])
        uname = f" (@{obj.customer.username})" if obj.customer.username else ""
        return format_html('<a href="{}">{}{} [{}]</a>', url, obj.customer.display_name, uname, obj.customer.telegram_id)

    @admin.display(description="محصول و پلن")
    def plan_display(self, obj):
        url = reverse("admin:catalog_productplan_change", args=[obj.plan_id])
        return format_html('<a href="{}">{} — {}</a>', url, obj.plan.product.name, obj.plan.name)

    @admin.action(description="🔔 ارسال اعلان موجودشدن برای پلن‌های انتخاب‌شده (در صورت موجود بودن)", permissions=["change"])
    def notify_ready_waitlist_entries(self, request, queryset):
        plan_ids = list(queryset.filter(status=StockWaitlistEntry.Status.WAITING).values_list("plan_id", flat=True).distinct())
        sent = dispatch_back_in_stock_alerts_for_plans(plan_ids)
        if sent > 0:
            self.message_user(
                request,
                f"اعلان موجود شدن برای {display_amount(sent)} مشتری در صف ارسال تلگرام ثبت شد.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                "هیچ‌یک از پلن‌های انتخابی هم‌اکنون موجودی آزاد یا مشتری در انتظار ندارند.",
                level=messages.WARNING,
            )

    @admin.action(description="❌ لغو درخواست‌های انتظار انتخاب‌شده", permissions=["change"])
    def cancel_selected_waitlist_entries(self, request, queryset):
        updated = queryset.filter(status=StockWaitlistEntry.Status.WAITING).update(
            status=StockWaitlistEntry.Status.CANCELLED,
            updated_at=timezone.now(),
        )
        self.message_user(
            request,
            f"{display_amount(updated)} درخواست انتظار لغو شد.",
            level=messages.WARNING,
        )


@admin.register(WarrantyReplacement)
class WarrantyReplacementAdmin(SalesReadOnlyAdmin):
    list_display = (
        "id",
        "order_link",
        "ticket_link",
        "replaced_unit_display",
        "replacement_unit_display",
        "operator_display",
        "note",
        "created_at",
    )
    list_select_related = ("order", "ticket", "operator_staff")
    search_fields = ("order__number__exact", "ticket__number__exact", "note")
    ordering = ("-created_at", "-pk")
    list_per_page = 50
    show_full_result_count = False
    fields = readonly_fields = (
        "id",
        "order_link",
        "ticket_link",
        "replaced_unit_display",
        "replacement_unit_display",
        "operator_display",
        "note",
        "created_at",
    )

    @admin.display(description="سفارش")
    def order_link(self, obj):
        url = reverse("admin:orders_order_change", args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.number)

    @admin.display(description="تیکت مرتبط")
    def ticket_link(self, obj):
        if not obj.ticket_id:
            return "—"
        url = reverse("admin:orders_supportticket_change", args=[obj.ticket_id])
        return format_html('<a href="{}">{}</a>', url, obj.ticket.number)

    @admin.display(description="واحد معیوب (بایگانی‌شده)")
    def replaced_unit_display(self, obj):
        return f"واحد #{obj.replaced_stock_unit_id}" if obj.replaced_stock_unit_id else "—"

    @admin.display(description="واحد سالم جایگزین")
    def replacement_unit_display(self, obj):
        return f"واحد #{obj.replacement_stock_unit_id}"

    @admin.display(description="اپراتور اقدام‌کننده")
    def operator_display(self, obj):
        if obj.operator_staff_id:
            return f"وب: {obj.operator_staff.get_username()}"
        if obj.operator_telegram_id:
            return f"تلگرام: {obj.operator_telegram_id}"
        return "سیستم"

