from functools import wraps
from secrets import token_hex

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.exceptions import DisallowedModelAdminToField
from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.admin.options import IS_POPUP_VAR, TO_FIELD_VAR
from django.contrib.admin.utils import unquote
from django.contrib.admin.views.main import ChangeList
from django.contrib.admin.widgets import AdminIntegerFieldWidget
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, SuspiciousOperation, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseNotAllowed, HttpResponseServerError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import formats, timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.debug import SafeExceptionReporterFilter
from django.views.decorators.debug import sensitive_post_parameters

from config.operations import logger

from .models import (
    Category,
    DiscountCode,
    Product,
    ProductPlan,
    RequiredJoinTarget,
    StockUnit,
    StorefrontButton,
    StorefrontSettings,
    TOMAN_UNIT,
)
from .selectors import low_stock_plans, plans_with_stock_totals
from .stock import archive_units, insert_stock_codes, persist_stock_unit, prepare_stock_unit, preview_stock_codes, restore_units
from .stock_crypto import stock_key_identity
from .services import (
    archive_buttons, archive_categories, archive_discount_codes, archive_join_targets, archive_plans, archive_products,
    deletion_block_reason, restore_buttons, restore_categories, restore_discount_codes, restore_join_targets,
    restore_plans, restore_products,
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
    fields = (
        "name",
        "price",
        "stars_price",
        "duration_days",
        "manual_fulfillment",
        "requires_customer_input",
        "customer_input_prompt",
        "activation_guide",
        "is_active",
        "sort_order",
    )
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


def can_view_stock(user):
    return user.has_perm("catalog.view_stockunit") or user.has_perm("catalog.change_stockunit")


class LowStockFilter(admin.SimpleListFilter):
    title = "موجودی قابل فروش"
    parameter_name = "stock"

    def lookups(self, request, model_admin):
        return (("low", "موجودی کم"),) if can_view_stock(request.user) else ()

    def queryset(self, request, queryset):
        if self.value() == "low":
            return queryset.filter(pk__in=low_stock_plans().values("pk"))
        return queryset


class PlanStockChangeList(ChangeList):
    def get_results(self, request):
        super().get_results(request)
        if can_view_stock(request.user):
            self.result_list = plans_with_stock_totals(self.result_list)


@admin.register(ProductPlan)
class ProductPlanAdmin(CatalogAdmin):
    form = ProductPlanAdminForm
    list_display = (
        "name", "product", "price", "duration_days", "fulfillment_mode_label", "status_badge", "sort_order",
        "updated_at",
    )
    search_fields = ("name", "product__name", "product__slug")
    list_filter = (ArchiveStatusFilter, LowStockFilter, "manual_fulfillment", "requires_customer_input", "product", "product__category")
    list_per_page = 50
    list_select_related = ("product",)
    ordering = ("sort_order", "pk")
    autocomplete_fields = ("product",)
    fields = (
        "product",
        "name",
        "price",
        "stars_price",
        "duration_days",
        "manual_fulfillment",
        "requires_customer_input",
        "customer_input_prompt",
        "activation_guide",
        "is_active",
        "sort_order",
        "created_at",
        "updated_at",
    )
    actions = ("archive_selected", "restore_selected")

    @admin.display(description="روش تحویل", ordering="manual_fulfillment")
    def fulfillment_mode_label(self, obj):
        if obj.requires_customer_input:
            return "تحویل دستی + دریافت اکانت مشتری"
        if obj.manual_fulfillment:
            return "تحویل دستی اپراتور"
        return "تحویل آنی از انبار"

    def get_changelist(self, request, **kwargs):
        return PlanStockChangeList

    def changelist_view(self, request, extra_context=None):
        if request.GET.get("stock") == "low" and not can_view_stock(request.user):
            raise PermissionDenied
        return super().changelist_view(request, extra_context)

    def get_list_display(self, request):
        columns = list(super().get_list_display(request))
        if can_view_stock(request.user):
            columns.extend(("available_units", "reserved_units", "sold_units"))
        if request.user.has_perm("catalog.add_stockunit"):
            columns.append("add_stock")
        return columns

    def stock_link(self, plan, status):
        url = reverse("admin:catalog_stockunit_changelist", query={"plan__id__exact": plan.pk, "status__exact": status})
        return format_html('<a href="{}" aria-label="{}، {}">{}</a>', url, plan.name, status.label,
                           getattr(plan, f"{status}_total"))

    @admin.display(description="آزاد")
    def available_units(self, obj):
        return self.stock_link(obj, StockUnit.Status.AVAILABLE)

    @admin.display(description="رزروشده")
    def reserved_units(self, obj):
        return self.stock_link(obj, StockUnit.Status.RESERVED)

    @admin.display(description="فروخته‌شده")
    def sold_units(self, obj):
        return self.stock_link(obj, StockUnit.Status.SOLD)

    @admin.display(description="ثبت واحد")
    def add_stock(self, obj):
        return format_html('<a href="{}">افزودن واحد</a>', reverse("admin:catalog_stockunit_add", query={"plan": obj.pk}))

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


class DeliveryTextarea(forms.Textarea):
    def format_value(self, value):
        # A rejected submission must never put the private content back into HTML.
        return None


class StockUnitAddForm(forms.ModelForm):
    payload = forms.CharField(
        label="محتوای تحویل",
        widget=DeliveryTextarea(attrs={"rows": 4, "autocomplete": "off", "spellcheck": "false"}),
        help_text="کد، متن اختصاصی یا لینک خصوصی این واحد را وارد کنید.",
    )

    class Meta:
        model = StockUnit
        fields = ("plan", "kind", "payload")
        labels = {"plan": "پلن", "kind": "نوع تحویل"}

    def clean(self):
        data = super().clean()
        if not self.errors:
            self.instance = prepare_stock_unit(plan=data["plan"], kind=data["kind"], payload=data["payload"])
        return data


class StockCodesForm(forms.Form):
    plan = forms.ModelChoiceField(label="پلن", queryset=ProductPlan.objects.select_related("product"))
    payload = forms.CharField(label="کدها، هر کد در یک ردیف", strip=False, max_length=100_000,
                              widget=DeliveryTextarea(attrs={"rows": 8, "autocomplete": "off", "spellcheck": "false"}))


class StockPlanFilter(admin.RelatedFieldListFilter):
    def field_choices(self, field, request, model_admin):
        return [(p.pk, str(p)) for p in ProductPlan.objects.select_related("product")]


class StockAddExceptionFilter(SafeExceptionReporterFilter):
    def is_active(self, request):
        return True

    def get_traceback_frame_variables(self, request, tb_frame):
        return ()


def private_stock_form(view):
    @wraps(view)
    def handle(self, request, *args, **kwargs):
        request.exception_reporter_filter = StockAddExceptionFilter()
        try:
            return view(self, request, *args, **kwargs)
        except (Http404, PermissionDenied, SuspiciousOperation):
            raise
        except Exception:
            # A driver or form exception can include the submitted code even in its message.
            logger.error("event=admin.stock_form outcome=error")
            return HttpResponseServerError("خطای داخلی در فرم موجودی. وضعیت ثبت را در پنل بررسی کنید.")
    return handle


@admin.register(StockUnit)
class StockUnitAdmin(admin.ModelAdmin):
    list_display = ("id", "status", "masked_payload")
    list_filter = ("plan__product", ("plan", StockPlanFilter), "status")
    list_per_page = 50
    ordering = ("-pk",)
    actions = ("archive_selected", "restore_selected")
    readonly_fields = ("id", "status", "related_plan", "related_order")

    @admin.display(description="محتوای تحویل")
    def masked_payload(self, obj):
        return "••••"

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "plan":
            kwargs["queryset"] = ProductPlan.objects.select_related("product")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_urls(self):
        return [path("import/", self.admin_site.admin_view(self.import_codes), name="catalog_stockunit_import")] + super().get_urls()

    @method_decorator(sensitive_post_parameters("payload"))
    @private_stock_form
    def import_codes(self, request):
        if not self.has_add_permission(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        form = StockCodesForm(request.POST if request.method == "POST" else None)
        context = {**self.admin_site.each_context(request), "title": "ثبت گروهی کد", "opts": self.opts, "form": form}
        prefix = f"stock-import:{request.user.pk}:{request.session.session_key}:"
        token = request.POST.get("confirm")
        if token is not None:
            batch = cache.get(prefix + token) if len(token) == 32 and token.isascii() and token.isalnum() else None
            if not batch:
                context["errors"] = ["پیش‌نمایش منقضی شده است. کدها را دوباره وارد کنید."]
            else:
                try:
                    if batch["key"] != stock_key_identity():
                        raise ValidationError("کلید موجودی تغییر کرده است. پیش‌نمایش تازه بسازید.")
                    units = [StockUnit(plan_id=batch["plan"], kind=StockUnit.Kind.CODE, ciphertext=sealed, fingerprint=fp)
                             for sealed, fp in batch["rows"]]
                    with transaction.atomic():
                        insert_stock_codes(units)
                        LogEntry.objects.log_actions(request.user.pk, units, ADDITION, change_message="ثبت گروهی کد")
                except ValidationError as exc:
                    context["errors"] = exc.messages
                except IntegrityError:
                    context["errors"] = ["ثبت انجام نشد. پلن انتخاب‌شده را بررسی کنید."]
                else:
                    cache.delete(prefix + token)
                    self.message_user(request, f"{len(units)} واحد آزاد ثبت شد.", messages.SUCCESS)
                    return redirect(reverse("admin:catalog_stockunit_changelist", query={"plan__id__exact": batch["plan"]}))
        elif request.method == "POST" and form.is_valid():
            plan = form.cleaned_data["plan"]
            try:
                units = preview_stock_codes(plan, form.cleaned_data["payload"])
            except ValidationError as exc:
                context["errors"] = exc.messages
            else:
                token = token_hex(16)
                cache.set(prefix + token, {"plan": plan.pk, "key": stock_key_identity(),
                                           "rows": [(unit.ciphertext, unit.fingerprint) for unit in units]}, 600)
                context.update(token=token, plan=plan, count=len(units))
        return render(request, "admin/catalog/stockunit/import.html", context)

    def get_queryset(self, request):
        return super().get_queryset(request).only("id", "status")

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("plan", "kind", "payload")
        fields = ["id", "status"]
        if request.user.has_perm("catalog.view_productplan") or request.user.has_perm("catalog.change_productplan"):
            fields.append("related_plan")
        if request.user.has_perm("orders.view_order") or request.user.has_perm("orders.change_order"):
            fields.append("related_order")
        return fields

    @admin.display(description="پلن")
    def related_plan(self, obj):
        return format_html('<a href="{}">{}</a>', reverse("admin:catalog_productplan_change", args=[obj.plan_id]), obj.plan)

    @admin.display(description="سفارش")
    def related_order(self, obj):
        if obj.order_id is not None:
            return format_html('<a href="{}">{}</a>', reverse("admin:orders_order_change", args=[obj.order_id]), obj.order.number)

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs["form"] = StockUnitAddForm
        return super().get_form(request, obj, **kwargs)

    def has_change_permission(self, request, obj=None):
        # The model-level permission is used for the two conditional actions.
        return obj is None and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False

    def lookup_allowed(self, lookup, value, request=None):
        return lookup in {"plan__product__id__exact", "plan__id__exact", "status__exact"}

    def save_model(self, request, obj, form, change):
        persist_stock_unit(obj)

    @method_decorator(sensitive_post_parameters("payload"))
    @private_stock_form
    def add_view(self, request, form_url="", extra_context=None):
        try:
            return super().add_view(request, form_url, extra_context)
        except ValidationError as exc:
            # Another transaction may have inserted the same payload after validation.
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
            return redirect(request.path)
        except IntegrityError:
            self.message_user(request, "ثبت واحد انجام نشد. پلن و وضعیت موجودی را بررسی کنید.", level=messages.ERROR)
            return redirect(request.path)

    @transaction.atomic
    def update_units(self, request, queryset, source, service, message):
        ids = list(queryset.filter(status=source).order_by("pk").select_for_update().values_list("pk", flat=True))
        eligible = StockUnit.objects.filter(pk__in=ids).only("id", "status")
        count = service(eligible)
        if count:
            LogEntry.objects.log_actions(request.user.pk, eligible, CHANGE, change_message=message)
        self.message_user(request, f"{message} · {count} واحد")

    @admin.action(description="بایگانی واحدهای آزاد", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.update_units(request, queryset, StockUnit.Status.AVAILABLE, archive_units, "بایگانی واحد آزاد")

    @admin.action(description="بازگردانی واحدهای بایگانی‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.update_units(request, queryset, StockUnit.Status.ARCHIVED, restore_units, "بازگردانی واحد بایگانی‌شده")

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        context = getattr(response, "context_data", None)
        if context and "cl" in context:
            totals = context["cl"].queryset.order_by().values_list("status").annotate(total=Count("pk"))
            counts = dict.fromkeys(StockUnit.Status.values, 0)
            counts.update(totals)
            context["stock_counts"] = counts
        return response


@admin.register(StorefrontSettings)
class StorefrontSettingsAdmin(admin.ModelAdmin):
    readonly_fields = ("updated_at",)
    fieldsets = (
        ("هویت و پیام‌های ویترین", {
            "fields": ("store_name", "tagline", "welcome_note", "empty_catalog_message"),
        }),
        ("چیدمان و امکانات حساب مشتری", {
            "fields": ("featured_products_limit", "store_credit_enabled", "support_tickets_enabled"),
        }),
        ("عضویت اجباری کانال و گروه", {
            "fields": ("forced_join_enabled", "forced_join_message"),
        }),
        ("دکمه‌های ارتباطی ثابت", {
            "fields": ("website_url", "support_url", "updated_at"),
        }),
    )

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not StorefrontSettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if StorefrontSettings.objects.filter(pk=1).exists() and self.has_view_or_change_permission(request):
            return redirect(reverse("admin:catalog_storefrontsettings_change", args=[1]))
        if self.has_add_permission(request):
            return redirect(reverse("admin:catalog_storefrontsettings_add"))
        return super().changelist_view(request, extra_context)


@admin.register(StorefrontButton)
class StorefrontButtonAdmin(CatalogAdmin):
    list_display = ("label", "kind", "destination_summary", "row", "sort_order", "status_badge", "updated_at")
    list_filter = (ArchiveStatusFilter, "kind", "row")
    search_fields = ("label", "body", "url", "category__name")
    list_select_related = ("category",)
    autocomplete_fields = ("category",)
    ordering = ("row", "sort_order", "pk")
    fields = (
        "label", "kind", "row", "sort_order", "is_active",
        "body", "url", "category", "created_at", "updated_at",
    )
    actions = ("archive_selected", "restore_selected")

    @admin.display(description="مقصد")
    def destination_summary(self, obj):
        if obj.kind == StorefrontButton.Kind.URL:
            return obj.url
        if obj.kind == StorefrontButton.Kind.CATEGORY:
            return obj.category.name if obj.category_id else "—"
        return "متن داخل ربات"

    @admin.action(description="بایگانی دکمه‌های انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=False, service=archive_buttons)

    @admin.action(description="فعال‌سازی مجدد دکمه‌های انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=True, service=restore_buttons)


@admin.register(RequiredJoinTarget)
class RequiredJoinTargetAdmin(CatalogAdmin):
    list_display = (
        "title",
        "kind",
        "chat_reference",
        "join_url_link",
        "sort_order",
        "status_badge",
        "updated_at",
    )
    list_filter = (ArchiveStatusFilter, "kind")
    search_fields = ("title", "chat_reference", "join_url")
    ordering = ("sort_order", "pk")
    fields = (
        "title",
        "kind",
        "chat_reference",
        "join_url",
        "sort_order",
        "is_active",
        "created_at",
        "updated_at",
    )
    actions = ("archive_selected", "restore_selected")

    @admin.display(description="لینک عضویت")
    def join_url_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', obj.join_url, obj.join_url)

    @admin.action(description="بایگانی کانال‌ها/گروه‌های انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=False, service=archive_join_targets)

    @admin.action(description="فعال‌سازی مجدد کانال‌ها/گروه‌های انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=True, service=restore_join_targets)


def _persian_int(value) -> str:
    return format(int(value), ",d").translate(str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬"))


class DiscountCodeAdminForm(forms.ModelForm):
    allowed_customer_telegram_id = forms.IntegerField(
        label="شناسهٔ تلگرام مشتری اختصاصی",
        required=False,
        min_value=1,
        help_text="اختیاری؛ فقط برای محدودکردن کد تخفیف به یک مشتری خاص، شناسهٔ عددی تلگرام او را وارد کنید.",
    )

    class Meta:
        model = DiscountCode
        fields = (
            "code", "description", "kind", "value", "max_discount_amount", "min_order_amount",
            "is_active", "sort_order", "max_total_uses", "max_uses_per_customer",
            "first_purchase_only", "starts_at", "expires_at", "category", "product", "plan",
        )
        widgets = {
            "max_discount_amount": PriceInput,
            "min_order_amount": PriceInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.allowed_customer_id:
            self.fields["allowed_customer_telegram_id"].initial = self.instance.allowed_customer.telegram_id

    def clean(self):
        from orders.models import Customer

        cleaned = super().clean()
        telegram_id = cleaned.get("allowed_customer_telegram_id")
        if telegram_id:
            customer = Customer.objects.filter(telegram_id=telegram_id).first()
            if customer is None:
                self.add_error(
                    "allowed_customer_telegram_id",
                    "مشتری با این شناسهٔ تلگرام یافت نشد. مشتری ابتدا باید در ربات /start بفرستد.",
                )
            else:
                self.instance.allowed_customer = customer
        else:
            self.instance.allowed_customer = None
        return cleaned


class DiscountCodeChangeList(ChangeList):
    def get_queryset(self, request):
        now = timezone.now()
        active_order_filter = (
            Q(orders__status="confirmed")
            | Q(orders__status="pending", orders__payment_unknown=True)
            | Q(orders__status="pending", orders__reserved_until__gt=now)
        )
        return super().get_queryset(request).annotate(
            active_uses_total=Count("orders", filter=active_order_filter),
        )


@admin.register(DiscountCode)
class DiscountCodeAdmin(CatalogAdmin):
    form = DiscountCodeAdminForm
    list_display = (
        "code", "discount_summary", "scope_summary", "usage_summary",
        "window_summary", "status_badge", "updated_at",
    )
    list_filter = (ArchiveStatusFilter, "kind", "first_purchase_only")
    search_fields = ("code", "description", "category__name", "product__name", "plan__name")
    list_select_related = ("category", "product", "plan", "allowed_customer")
    autocomplete_fields = ("category", "product", "plan")
    ordering = ("sort_order", "-pk")
    fieldsets = (
        ("مشخصات کد و مقدار تخفیف", {
            "fields": (
                "code", "description", "kind", "value", "max_discount_amount",
                "min_order_amount", "is_active", "sort_order",
            ),
        }),
        ("سقف مصرف و بازهٔ زمانی", {
            "fields": (
                "max_total_uses", "max_uses_per_customer", "first_purchase_only",
                "starts_at", "expires_at",
            ),
        }),
        ("محدودیت هدف (اختیاری)", {
            "fields": (
                "category", "product", "plan", "allowed_customer_telegram_id",
                "created_at", "updated_at",
            ),
        }),
    )
    actions = ("archive_selected", "restore_selected")

    def get_changelist(self, request, **kwargs):
        return DiscountCodeChangeList

    @admin.display(description="میزان تخفیف")
    def discount_summary(self, obj):
        if obj.kind == DiscountCode.Kind.PERCENT:
            base = f"{_persian_int(obj.value)}٪"
            if obj.max_discount_amount:
                return f"{base} (تا {_persian_int(obj.max_discount_amount)} {TOMAN_UNIT})"
            return base
        return f"{_persian_int(obj.value)} {TOMAN_UNIT}"

    @admin.display(description="دامنهٔ شمول")
    def scope_summary(self, obj):
        parts = []
        if obj.plan_id:
            parts.append(f"پلن: {obj.plan}")
        elif obj.product_id:
            parts.append(f"محصول: {obj.product.name}")
        elif obj.category_id:
            parts.append(f"دسته: {obj.category.name}")
        else:
            parts.append("همهٔ پلن‌ها")
        if obj.allowed_customer_id:
            parts.append("مشتری خاص")
        if obj.first_purchase_only:
            parts.append("خرید اول")
        return " · ".join(parts)

    @admin.display(description="مصرف / ظرفیت", ordering="active_uses_total")
    def usage_summary(self, obj):
        used = _persian_int(getattr(obj, "active_uses_total", 0))
        if obj.max_total_uses is None:
            return f"{used} از ∞"
        return f"{used} از {_persian_int(obj.max_total_uses)}"

    @admin.display(description="اعتبار زمانی")
    def window_summary(self, obj):
        now = timezone.now()
        if obj.starts_at and now < obj.starts_at:
            return f"از {formats.date_format(timezone.localtime(obj.starts_at), 'SHORT_DATETIME_FORMAT')}"
        if obj.expires_at:
            if now >= obj.expires_at:
                return "منقضی‌شده"
            return f"تا {formats.date_format(timezone.localtime(obj.expires_at), 'SHORT_DATETIME_FORMAT')}"
        return "بدون انقضا"

    @admin.action(description="بایگانی کدهای تخفیف انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=False, service=archive_discount_codes)

    @admin.action(description="فعال‌سازی مجدد کدهای تخفیف انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=True, service=restore_discount_codes)
