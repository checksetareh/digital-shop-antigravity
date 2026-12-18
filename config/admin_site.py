from django import forms
from django.conf import settings
from django.contrib.admin import AdminSite
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import HttpResponse, HttpResponseNotAllowed
from django.template.response import TemplateResponse
from django.urls import path, reverse

from catalog.models import ProductPlan, StockUnit, TOMAN_UNIT
from catalog.selectors import get_storefront_config, low_stock_plans
from orders.delivery import delayed_deliveries
from orders.models import DeliveryJob, Order, SupportTicket
from orders.reporting import (
    PERIOD_CHOICES,
    build_financial_dashboard_report,
    build_overview_finance_strip,
    format_persian_amount as display_amount,
    has_financial_report_permission,
    render_financial_report_csv,
    resolve_report_window,
)
from orders.selectors import due_reservations, financial_review_order_ids


class FinancialPeriodFilterForm(forms.Form):
    period = forms.ChoiceField(choices=PERIOD_CHOICES, required=False)
    date_from = forms.DateField(
        label="از تاریخ",
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    date_to = forms.DateField(
        label="تا تاریخ",
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("date_from"), cleaned.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "تاریخ پایان باید بعد از تاریخ شروع یا برابر آن باشد.")
        return cleaned


class StoreAdminSite(AdminSite):
    site_header = "مدیریت فروشگاه محصولات دیجیتال"
    site_title = "فروشگاه دیجیتال"
    index_title = "مدیریت فروشگاه"

    def get_urls(self):
        custom_urls = [
            path(
                "financial-report/",
                self.admin_view(self.financial_report_view),
                name="financial_report",
            ),
        ]
        return custom_urls + super().get_urls()

    def each_context(self, request):
        context = super().each_context(request)
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            store_name = get_storefront_config().store_name.strip() or self.site_title
        else:
            store_name = getattr(settings, "BOT_STORE_NAME", "").strip() or self.site_title
        context["site_title"] = store_name
        context["site_header"] = f"مدیریت {store_name}"
        return context

    def index(self, request, extra_context=None):
        cards = []

        def add(model, label, query, records):
            opts = model._meta
            url = reverse(f"{self.name}:{opts.app_label}_{opts.model_name}_changelist", query=query)
            cards.append({"label": label, "url": url, "count": records.count()})

        if self.get_model_admin(DeliveryJob).has_view_permission(request):
            add(DeliveryJob, "تحویل عقب‌افتاده", {"delayed": "1"}, delayed_deliveries())
        if self.get_model_admin(Order).has_view_permission(request):
            add(Order, "سفارش نیازمند بررسی", {"review": "1"}, financial_review_order_ids())
            add(Order, "رزرو سررسیدشده", {"due": "1"}, due_reservations())
        if (self.get_model_admin(ProductPlan).has_view_permission(request)
                and self.get_model_admin(StockUnit).has_view_permission(request)):
            add(ProductPlan, "موجودی کم", {"stock": "low"}, low_stock_plans())

        merged_context = {**(extra_context or {}), "operation_cards": cards}
        if self.get_model_admin(SupportTicket).has_view_permission(request):
            ticket_counts = SupportTicket.objects.aggregate(
                open_cnt=Count("pk", filter=Q(status=SupportTicket.Status.OPEN)),
                answered_cnt=Count("pk", filter=Q(status=SupportTicket.Status.ANSWERED)),
            )
            merged_context["support_banner"] = {
                "open_count": display_amount(ticket_counts["open_cnt"]),
                "open_raw": ticket_counts["open_cnt"],
                "answered_count": display_amount(ticket_counts["answered_cnt"]),
                "open_url": reverse(f"{self.name}:orders_supportticket_changelist", query={"status__exact": "open"}),
                "all_url": reverse(f"{self.name}:orders_supportticket_changelist"),
            }
        if has_financial_report_permission(request.user):
            strip = build_overview_finance_strip()
            merged_context["financial_report_url"] = reverse(f"{self.name}:financial_report")
            merged_context["finance_strip"] = {
                "today_sales": f"{display_amount(strip.today_sales_toman)} {TOMAN_UNIT}",
                "today_orders": display_amount(strip.today_orders_count),
                "month_sales": f"{display_amount(strip.month_sales_toman)} {TOMAN_UNIT}",
                "month_topups": f"{display_amount(strip.month_gateway_topups_toman)} {TOMAN_UNIT}",
                "wallet_liability": f"{display_amount(strip.wallet_liability_toman)} {TOMAN_UNIT}",
                "review_items": display_amount(strip.review_items_count),
                "has_review": strip.review_items_count > 0,
            }
        return super().index(request, merged_context)

    def financial_report_view(self, request):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not has_financial_report_permission(request.user):
            raise PermissionDenied

        form = FinancialPeriodFilterForm(request.GET or None)
        if form.is_valid():
            cleaned = form.cleaned_data
            window = resolve_report_window(
                period=cleaned.get("period") or None,
                date_from=cleaned.get("date_from"),
                date_to=cleaned.get("date_to"),
            )
        else:
            window = resolve_report_window(period="30d")

        report = build_financial_dashboard_report(window)

        if request.GET.get("export") == "csv" and form.is_valid():
            csv_body = render_financial_report_csv(report)
            suffix = window.period_key
            response = HttpResponse(csv_body, content_type="text/csv; charset=utf-8")
            response["Content-Disposition"] = f'attachment; filename="financial-report-{suffix}.csv"'
            response["Cache-Control"] = "no-store"
            return response

        base_report_url = reverse(f"{self.name}:financial_report")
        export_query = request.GET.copy()
        export_query["export"] = "csv"
        csv_export_url = f"{base_report_url}?{export_query.urlencode()}"

        period_pills = [
            {
                "key": key,
                "label": label,
                "active": window.period_key == key,
                "url": f"{base_report_url}?period={key}",
            }
            for key, label in PERIOD_CHOICES
        ]

        context = {
            **self.each_context(request),
            "title": "داشبورد گزارش‌گیری مالی و فروش",
            "filter_form": form,
            "window": window,
            "period_pills": period_pills,
            "base_report_url": base_report_url,
            "csv_export_url": csv_export_url,
            "kpis": {
                "billed_sales": f"{display_amount(report.billed_order_sales_toman)} {TOMAN_UNIT}",
                "confirmed_orders": display_amount(report.confirmed_orders_count),
                "gross_sales": f"{display_amount(report.gross_catalog_sales_toman)} {TOMAN_UNIT}",
                "total_discount": f"{display_amount(report.total_discount_toman)} {TOMAN_UNIT}",
                "discounted_orders": display_amount(report.discounted_orders_count),
                "net_settled": f"{display_amount(report.net_settled_sales_toman)} {TOMAN_UNIT}",
                "refunded_sales": f"{display_amount(report.refunded_sales_toman)} {TOMAN_UNIT}",
                "external_toman_inflow": f"{display_amount(report.total_external_toman_inflow)} {TOMAN_UNIT}",
                "external_stars_inflow": f"{display_amount(report.total_external_stars_inflow)} ⭐ (XTR)",
                "wallet_liability": f"{display_amount(report.wallet_liability_toman)} {TOMAN_UNIT}",
                "positive_wallets": display_amount(report.positive_wallet_customers_count),
            },
            "funnel": {
                "confirmed": display_amount(report.confirmed_orders_count),
                "pending": display_amount(report.pending_orders_count),
                "expired": display_amount(report.expired_orders_count),
                "cancelled": display_amount(report.cancelled_orders_count),
                "free": display_amount(report.free_orders_count),
            },
            "gateway_inflows": [
                {
                    "provider": row.provider,
                    "label": row.label,
                    "direct_count": display_amount(row.direct_orders_count),
                    "direct_toman": f"{display_amount(row.direct_toman)} {TOMAN_UNIT}",
                    "topups_count": display_amount(row.topups_count),
                    "topups_toman": f"{display_amount(row.topups_toman)} {TOMAN_UNIT}",
                    "total_count": display_amount(row.total_count),
                    "total_toman": f"{display_amount(row.total_toman)} {TOMAN_UNIT}",
                    "native_total": f"{display_amount(row.native_total)} {row.native_unit}",
                    "share_pct": row.toman_share_percent,
                    "share_label": f"{display_amount(row.toman_share_percent)}٪" if row.provider != "telegram_stars" else "مستقل (XTR)",
                }
                for row in report.gateway_inflows
            ],
            "sales_by_method": [
                {
                    "label": row.label,
                    "orders_count": display_amount(row.orders_count),
                    "order_toman": f"{display_amount(row.order_toman)} {TOMAN_UNIT}",
                    "settled_native": f"{display_amount(row.settled_native)} {row.native_unit}",
                    "share_pct": row.share_percent,
                    "share_label": f"{display_amount(row.share_percent)}٪",
                }
                for row in report.sales_by_method
            ],
            "wallet_ledger": {
                "gw_topups_toman": f"{display_amount(report.period_gateway_topups_toman)} {TOMAN_UNIT}",
                "gw_topups_count": display_amount(report.period_gateway_topups_count),
                "manual_topups_toman": f"{display_amount(report.period_manual_topups_toman)} {TOMAN_UNIT}",
                "manual_topups_count": display_amount(report.period_manual_topups_count),
                "purchases_toman": f"{display_amount(report.period_wallet_purchases_toman)} {TOMAN_UNIT}",
                "purchases_count": display_amount(report.period_wallet_purchases_count),
                "manual_deductions_toman": f"{display_amount(report.period_manual_deductions_toman)} {TOMAN_UNIT}",
                "manual_deductions_count": display_amount(report.period_manual_deductions_count),
                "refunds_toman": f"{display_amount(report.period_wallet_refunds_toman)} {TOMAN_UNIT}",
            },
            "daily_rows": [
                {
                    "day_label": row.day_label,
                    "orders_count": display_amount(row.orders_count),
                    "sales_toman": f"{display_amount(row.sales_toman)} {TOMAN_UNIT}",
                    "discount_toman": f"{display_amount(row.discount_toman)} {TOMAN_UNIT}",
                    "topups_toman": f"{display_amount(row.wallet_topups_toman)} {TOMAN_UNIT}",
                    "bar_pct": row.bar_percent,
                }
                for row in report.daily_rows
            ],
            "top_plans": [
                {
                    "product_name": row.product_name,
                    "plan_name": row.plan_name,
                    "orders_count": display_amount(row.orders_count),
                    "discount_toman": f"{display_amount(row.discount_toman)} {TOMAN_UNIT}",
                    "net_sales_toman": f"{display_amount(row.net_sales_toman)} {TOMAN_UNIT}",
                }
                for row in report.top_plans
            ],
            "top_coupons": [
                {
                    "code": row.code,
                    "orders_count": display_amount(row.orders_count),
                    "discount_toman": f"{display_amount(row.discount_toman)} {TOMAN_UNIT}",
                    "net_sales_toman": f"{display_amount(row.net_sales_toman)} {TOMAN_UNIT}",
                }
                for row in report.top_coupons
            ],
            "alerts": {
                "review_orders": display_amount(report.review_orders_count),
                "review_orders_raw": report.review_orders_count,
                "review_orders_url": reverse(f"{self.name}:orders_order_changelist", query={"review": "1"}),
                "review_attempts": display_amount(report.review_attempts_count),
                "review_attempts_raw": report.review_attempts_count,
                "review_attempts_url": reverse(
                    f"{self.name}:orders_paymentattempt_changelist", query={"status__exact": "review"}
                ),
                "review_topups": display_amount(report.review_topups_count),
                "review_topups_raw": report.review_topups_count,
                "review_topups_url": reverse(
                    f"{self.name}:orders_wallettopup_changelist", query={"status__exact": "review"}
                ),
                "review_receipts": [
                    (unit, display_amount(val)) for unit, val in report.review_receipt_totals
                ],
            },
        }
        return TemplateResponse(request, "admin/financial_report.html", context)
