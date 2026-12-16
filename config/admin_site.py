from django.conf import settings
from django.contrib.admin import AdminSite
from django.urls import reverse

from catalog.models import ProductPlan, StockUnit
from catalog.selectors import get_storefront_config, low_stock_plans
from orders.delivery import delayed_deliveries
from orders.models import DeliveryJob, Order
from orders.selectors import due_reservations, financial_review_order_ids


class StoreAdminSite(AdminSite):
    site_header = "مدیریت فروشگاه محصولات دیجیتال"
    site_title = "فروشگاه دیجیتال"
    index_title = "مدیریت فروشگاه"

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
        return super().index(request, {**(extra_context or {}), "operation_cards": cards})
