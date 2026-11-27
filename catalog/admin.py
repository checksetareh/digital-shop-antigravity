from django import forms
from django.contrib import admin, messages
from django.contrib.admin.exceptions import DisallowedModelAdminToField
from django.contrib.admin.options import IS_POPUP_VAR, TO_FIELD_VAR
from django.contrib.admin.utils import unquote
from django.contrib.admin.widgets import AdminIntegerFieldWidget
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404
from django.utils.html import format_html

from .models import Category, Product, ProductPlan
from .services import (
    archive_categories, archive_plans, archive_products, deletion_block_reason,
    restore_categories, restore_plans, restore_products,
)


class UnitSuffixMixin:
    template_name = "catalog/widgets/number_with_unit.html"

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["unit"] = self.unit
        return context


class PriceInput(UnitSuffixMixin, forms.NumberInput):
    unit = ProductPlan.PRICE_UNIT


class DurationInput(UnitSuffixMixin, AdminIntegerFieldWidget):
    unit = "روز"


class ProductPlanAdminForm(forms.ModelForm):
    class Meta:
        model = ProductPlan
        fields = "__all__"
        widgets = {"price": PriceInput, "duration_days": DurationInput}


class ArchiveStatusFilter(admin.SimpleListFilter):
    title = "وضعیت بایگانی"
    parameter_name = "is_active__exact"

    def lookups(self, request, model_admin):
        return (("1", "فعال"), ("0", "بایگانی‌شده"))

    def queryset(self, request, queryset):
        if self.value() in ("0", "1"):
            return queryset.filter(is_active=self.value() == "1")
        return queryset


class CatalogAdmin(admin.ModelAdmin):
    delete_confirmation_template = "admin/catalog/confirm_single_delete.html"

    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="وضعیت", ordering="is_active")
    def status_badge(self, obj):
        status = "active" if obj.is_active else "archived"
        label = "فعال" if obj.is_active else "بایگانی‌شده"
        return format_html(
            '<span class="shop-status shop-status--{}">{}</span>', status, label
        )

    @transaction.atomic
    def delete_view(self, request, object_id, extra_context=None):
        if request.method not in ("GET", "HEAD", "POST"):
            return HttpResponseNotAllowed(["GET", "HEAD", "POST"])

        context = {
            **self.admin_site.each_context(request),
            **(extra_context or {}),
            "opts": self.opts,
            "title": f"حذف دائم {self.opts.verbose_name}",
        }
        if not self.has_delete_permission(request):
            return self.delete_denied(request, context, "شما مجوز حذف این نوع رکورد را ندارید.")

        to_field = request.POST.get(TO_FIELD_VAR) or request.GET.get(TO_FIELD_VAR)
        if to_field and not self.to_field_allowed(request, to_field):
            raise DisallowedModelAdminToField("شناسهٔ انتخاب‌شده برای حذف مجاز نیست.")
        confirmed = request.method == "POST" and request.POST.get("post") == "yes"
        records = self.get_queryset(request)
        if confirmed:
            # Serialize deletion with restores and PostgreSQL foreign-key checks.
            records = records.select_for_update()
        try:
            obj = get_object_or_404(records, **{to_field or "pk": unquote(object_id)})
        except (ValidationError, ValueError, OverflowError) as exc:
            raise Http404("شناسهٔ رکورد معتبر نیست.") from exc
        if not self.has_delete_permission(request, obj):
            return self.delete_denied(request, context, "شما مجوز حذف این رکورد را ندارید.")
        context.update(
            object=obj, to_field=to_field,
            is_popup=IS_POPUP_VAR in request.GET or IS_POPUP_VAR in request.POST,
        )
        reason = deletion_block_reason(obj)
        if reason:
            return self.delete_denied(request, context, reason)
        if not confirmed:
            return self.render_delete_form(request, context)

        obj_display = str(obj)
        obj_id = obj.serializable_value(to_field or self.opts.pk.attname)
        self.log_deletions(request, [obj])
        self.delete_model(request, obj)
        return self.response_delete(request, obj_display, obj_id)

    def delete_denied(self, request, context, reason):
        response = self.render_delete_form(request, {**context, "reason": reason})
        response.status_code = 403
        return response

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
class CategoryAdmin(CatalogAdmin):
    list_display = ("name", "slug", "status_badge", "sort_order", "updated_at")
    search_fields = ("name", "slug", "description")
    list_filter = (ArchiveStatusFilter,)
    ordering = ("sort_order", "pk")
    prepopulated_fields = {"slug": ("name",)}
    fields = (
        "name", "slug", "description", "is_active", "sort_order",
        "created_at", "updated_at",
    )
    actions = ("archive_selected", "restore_selected")

    @admin.action(description="بایگانی دسته‌بندی‌های انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=False, service=archive_categories)

    @admin.action(description="بازیابی دسته‌بندی‌های انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=True, service=restore_categories)


class ProductPlanInline(admin.StackedInline):
    model = ProductPlan
    form = ProductPlanAdminForm
    extra = 0
    can_delete = False
    show_change_link = True
    fields = ("name", "price", "duration_days", "is_active", "sort_order")
    ordering = ("sort_order", "pk")


@admin.register(Product)
class ProductAdmin(CatalogAdmin):
    list_display = ("name", "category", "status_badge", "sort_order", "updated_at")
    search_fields = ("name", "slug", "description", "category__name")
    list_filter = (ArchiveStatusFilter, "category")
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
class ProductPlanAdmin(CatalogAdmin):
    form = ProductPlanAdminForm
    list_display = (
        "name", "product", "price", "duration_days", "status_badge", "sort_order",
        "updated_at",
    )
    search_fields = ("name", "product__name", "product__slug")
    list_filter = (ArchiveStatusFilter, "product", "product__category")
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
