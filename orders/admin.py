from django.contrib import admin, messages
from django.contrib.admin.views.main import ChangeList
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import formats, timezone
from django.utils.html import format_html

from .admin_filters import DueReservationFilter, OrderPeriodProductFilter
from .delivery import delayed_deliveries, request_redelivery
from .models import DeliveryJob, Order, PaymentAttempt, PaymentReceipt
from .selectors import financial_review_order_ids, order_financial_summary, with_payment_state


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


class OrderChangeList(ChangeList):
    def get_filters_params(self, params=None):
        lookups = super().get_filters_params(params)
        lookups.pop("summary", None)
        return lookups


@admin.register(Order)
class OrderAdmin(SalesReadOnlyAdmin):
    list_display = ("number", "product_name", "order_amount", "status", "delivery_state", "placed_at")
    list_filter = ("status", OrderPeriodProductFilter, FinancialReviewFilter, DueReservationFilter)
    search_fields = ("number__exact",)
    ordering = ("-pk",)
    list_per_page = 50
    show_full_result_count = False
    search_help_text = "شمارهٔ کامل سفارش را وارد کنید."
    show_facets = admin.ShowFacets.NEVER
    fieldsets = (
        ("سفارش", {"fields": ("number", "placed_at", "status", "product_name", "plan_name", "duration_days",
                              "order_amount", "discount_amount")}),
        ("رزرو", {"fields": ("reservation_state", "reserved_until")}),
        ("پرداخت", {"fields": ("payment_state", "settlement_info", "review_info")}),
        ("تحویل", {"fields": ("delivery_state", "delivery_info")}),
    )
    readonly_fields = tuple(field for _, section in fieldsets for field in section["fields"])

    def get_queryset(self, request):
        return with_payment_state(super().get_queryset(request))

    def get_changelist(self, request, **kwargs):
        return OrderChangeList

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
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

    @admin.display(description="مبلغ سفارش", ordering="amount")
    def order_amount(self, obj):
        return f"{display_amount(obj.amount)} {obj.unit}"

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
            return (f"{local_datetime(settlement.settled_at)} · پرداخت‌شده {display_amount(settlement.amount)} {obj.unit}"
                    f" · بازگشتی {display_amount(settlement.refunded_amount)} {obj.unit}")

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
        job = getattr(obj, "delivery_job", None)
        return job.get_status_display() if job else "کار تحویل ثبت نشده"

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

