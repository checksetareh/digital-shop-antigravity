from django.contrib import admin, messages
from django.db import transaction

from .models import Category, Product, ProductPlan
from .services import archive_plans, archive_products, restore_plans, restore_products


class ArchiveOnlyAdmin(admin.ModelAdmin):
    """Keep catalog records available for restoration and future order references."""

    readonly_fields = ("created_at", "updated_at")

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def change_active_status(self, request, queryset, *, active, service):
        action_label = "فعال‌سازی مجدد" if active else "بایگانی"
        with transaction.atomic():
            objects = list(queryset.filter(is_active=not active).select_for_update())
            count = service(queryset.filter(pk__in=[obj.pk for obj in objects]))
            for obj in objects:
                self.log_change(request, obj, action_label)
        self.message_user(
            request, f"{count} مورد {action_label} شد.", level=messages.SUCCESS
        )


@admin.register(Category)
class CategoryAdmin(ArchiveOnlyAdmin):
    list_display = ("name", "slug", "is_active", "sort_order", "updated_at")
    search_fields = ("name", "slug", "description")
    list_filter = ("is_active",)
    ordering = ("sort_order", "pk")
    prepopulated_fields = {"slug": ("name",)}
    fields = (
        "name", "slug", "description", "is_active", "sort_order",
        "created_at", "updated_at",
    )


class ProductPlanInline(admin.TabularInline):
    model = ProductPlan
    extra = 0
    can_delete = False
    show_change_link = True
    fields = ("name", "price", "duration_days", "is_active", "sort_order")
    ordering = ("sort_order", "pk")


@admin.register(Product)
class ProductAdmin(ArchiveOnlyAdmin):
    list_display = ("name", "category", "is_active", "sort_order", "updated_at")
    search_fields = ("name", "slug", "description", "category__name")
    list_filter = ("is_active", "category")
    list_select_related = ("category",)
    ordering = ("sort_order", "pk")
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields = ("category",)
    fields = (
        "category", "name", "slug", "description", "is_active", "sort_order",
        "created_at", "updated_at",
    )
    inlines = (ProductPlanInline,)
    actions = ("archive_selected", "restore_selected")

    @admin.action(description="بایگانی محصولات انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(
            request, queryset, active=False, service=archive_products
        )

    @admin.action(description="فعال‌سازی مجدد محصولات انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(
            request, queryset, active=True, service=restore_products
        )


@admin.register(ProductPlan)
class ProductPlanAdmin(ArchiveOnlyAdmin):
    list_display = (
        "name", "product", "price", "duration_days", "is_active", "sort_order",
        "updated_at",
    )
    search_fields = ("name", "product__name", "product__slug")
    list_filter = ("is_active", "product", "product__category")
    list_select_related = ("product",)
    ordering = ("sort_order", "pk")
    autocomplete_fields = ("product",)
    fields = (
        "product", "name", "price", "duration_days", "is_active", "sort_order",
        "created_at", "updated_at",
    )
    actions = ("archive_selected", "restore_selected")

    @admin.action(description="بایگانی پلن‌های انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(
            request, queryset, active=False, service=archive_plans
        )

    @admin.action(description="فعال‌سازی مجدد پلن‌های انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(
            request, queryset, active=True, service=restore_plans
        )
