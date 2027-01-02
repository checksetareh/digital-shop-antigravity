from contextlib import closing
from decimal import Decimal
from functools import wraps
from http.client import HTTPSConnection
import json
import mimetypes
from pathlib import Path
from secrets import token_hex

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.exceptions import DisallowedModelAdminToField
from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.admin.options import IS_POPUP_VAR, TO_FIELD_VAR
from django.contrib.admin.utils import unquote
from django.contrib.admin.views.main import ChangeList
from django.contrib.admin.widgets import AdminIntegerFieldWidget
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, SuspiciousOperation, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, prefetch_related_objects
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed, HttpResponseServerError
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
    DEFAULT_BULK_MAX_QUANTITY,
    DEFAULT_BULK_PRESET_QUANTITIES,
    DEFAULT_SUPPORT_FAQ_MAX_ITEMS,
    DiscountCode,
    Product,
    ProductPlan,
    RequiredJoinTarget,
    StockUnit,
    StorefrontButton,
    StorefrontSettings,
    SupplierProvider,
    SupportFaqItem,
    TOMAN_UNIT,
)
from .selectors import low_stock_plans, plans_with_stock_totals
from .stock import archive_units, insert_stock_codes, persist_stock_unit, prepare_stock_unit, preview_stock_codes, restore_units
from .stock_crypto import stock_key_identity
from .services import (
    archive_buttons, archive_categories, archive_discount_codes, archive_join_targets, archive_plans, archive_products,
    archive_supplier_providers, archive_support_faqs, deletion_block_reason, restore_buttons, restore_categories,
    restore_discount_codes, restore_join_targets, restore_plans, restore_products, restore_supplier_providers,
    restore_support_faqs,
)


class UnitSuffixMixin:
    template_name = "catalog/widgets/number_with_unit.html"

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["unit"] = self.unit
        return context


class PriceInput(UnitSuffixMixin, forms.NumberInput):
    unit = ProductPlan.PRICE_UNIT


class UsdPriceInput(UnitSuffixMixin, forms.NumberInput):
    unit = "دلار ($)"


class DurationInput(UnitSuffixMixin, AdminIntegerFieldWidget):
    unit = "روز"


class OptionalJsonObjectField(forms.CharField):
    """Form field for optional JSON object dicts that safely defaults omitted/blank values to {}."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault(
            "widget",
            forms.Textarea(attrs={"rows": 3, "dir": "ltr", "style": "font-family: monospace; max-width: 620px;"}),
        )
        super().__init__(*args, **kwargs)

    def prepare_value(self, value):
        if value in (None, "", {}):
            return ""
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, indent=2)
        return str(value)

    def clean(self, value):
        raw = super().clean(value)
        cleaned = (raw or "").strip()
        if not cleaned:
            return {}
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"ساختار JSON معتبر نیست: {exc.msg}") from None
        if not isinstance(parsed, dict):
            raise ValidationError("مقدار واردشده باید یک شیء JSON با آکولاد (مانند {\"key\": \"value\"}) باشد.")
        return parsed


class ProductPlanAdminForm(forms.ModelForm):
    supplier_extra_params = OptionalJsonObjectField(
        label="پارامترهای اضافی ثابت ارسالی به API",
        help_text="اختیاری؛ در صورت نیاز یک شیء JSON وارد کنید (مانند {\"region\": \"TR\"}) یا خالی بگذارید.",
    )

    class Meta:
        model = ProductPlan
        fields = "__all__"
        widgets = {
            "usd_price": UsdPriceInput(attrs={"step": "0.01", "min": "0"}),
            "price": PriceInput,
            "supplier_cost_price": PriceInput,
            "duration_days": DurationInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "price" in self.fields:
            self.fields["price"].required = False
            self.fields["price"].help_text = (
                "در صورت ثبت «قیمت دلاری ($)»، قیمت تومانی فروشگاه به‌صورت لحظه‌ای بر اساس نرخ ارز + درصد پنل محاسبه می‌شود "
                "و می‌توانید این فیلد را خالی بگذارید."
            )

    def clean(self):
        cleaned = super().clean()
        usd_val = cleaned.get("usd_price")
        toman_val = cleaned.get("price")
        if usd_val is not None:
            from orders.exchange_rates import compute_toman_price_from_usd

            if toman_val in (None, "") or "usd_price" in self.changed_data:
                cleaned["price"] = compute_toman_price_from_usd(usd_val)
        elif toman_val in (None, ""):
            self.add_error("price", "لطفاً قیمت دلاری ($) یا قیمت تومانی پلن را وارد کنید.")
        return cleaned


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
            records = records.select_for_update(of=("self",))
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
            objects = list(queryset.filter(is_active=not active).select_for_update(of=("self",)))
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
        "usd_price",
        "price",
        "stars_price",
        "duration_days",
        "supplier_provider",
        "supplier_service_id",
        "supplier_cost_price",
        "manual_fulfillment",
        "requires_customer_input",
        "customer_input_prompt",
        "activation_guide",
        "is_active",
        "sort_order",
    )
    ordering = ("sort_order", "pk")


class ProductMediaAndTermsFilter(admin.SimpleListFilter):
    title = "بنر و قوانین پیش از خرید"
    parameter_name = "media_terms"

    def lookups(self, request, model_admin):
        return (
            ("has_banner", "🖼️ دارای تصویر/بنر اختصاصی"),
            ("requires_terms", "📜 دارای الزام تأیید قوانین پیش از خرید"),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == "has_banner":
            return queryset.filter(
                (Q(banner_image__isnull=False) & ~Q(banner_image=""))
                | ~Q(banner_url="")
                | ~Q(telegram_banner_file_id="")
            )
        if val == "requires_terms":
            return queryset.filter(require_terms_acceptance=True).exclude(account_terms_text="")
        return queryset


class ProductAdminForm(forms.ModelForm):
    clear_telegram_banner = forms.BooleanField(
        label="حذف تصویر ثبت‌شده از داخل ربات تلگرام",
        required=False,
        help_text="اگر برای این محصول از داخل ربات تلگرام (/stock) عکس آپلود کرده‌اید، با زدن این تیک حذف می‌شود.",
    )

    class Meta:
        model = Product
        fields = "__all__"
        widgets = {
            "account_terms_text": forms.Textarea(attrs={"rows": 4}),
        }

    def save(self, commit=True):
        instance = super().save(commit=False)
        if self.cleaned_data.get("clear_telegram_banner"):
            instance.telegram_banner_file_id = ""
        elif "banner_image" in self.changed_data and instance.banner_image:
            instance.telegram_banner_file_id = ""
        if commit:
            instance.save()
            self.save_m2m()
        return instance


@admin.register(Product)
class ProductAdmin(CatalogAdmin):
    form = ProductAdminForm
    list_display = ("name", "category", "media_and_terms_badge", "status_badge", "sort_order", "updated_at")
    search_fields = ("name", "slug", "description", "account_terms_text", "category__name")
    list_filter = (ArchiveStatusFilter, ProductMediaAndTermsFilter, "category")
    list_select_related = ("category",)
    ordering = ("sort_order", "pk")
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields = ("category",)
    readonly_fields = ("banner_preview", "telegram_deep_link_display", "created_at", "updated_at")
    fieldsets = (
        ("اطلاعات اصلی محصول", {
            "fields": ("category", "name", "slug", "description", "is_active", "sort_order", "telegram_deep_link_display"),
        }),
        ("تصویر / بنر اختصاصی محصول در ویترین ربات (اختیاری)", {
            "fields": ("banner_preview", "banner_image", "banner_url", "clear_telegram_banner"),
            "description": (
                "افزودن تصویر کاملاً اختیاری است. می‌توانید فایل تصویر را آپلود کنید، لینک HTTPS بدهید "
                "یا مستقیم از داخل ربات تلگرام (/stock) عکس بفرستید."
            ),
        }),
        ("قوانین مهم استفاده از اکانت و تأیید پیش از خرید (اختیاری — ویژه اکانت‌های حساس)", {
            "fields": ("require_terms_acceptance", "account_terms_text"),
            "description": (
                "اگر «الزام تأیید قوانین اکانت پیش از خرید» را روشن نکنید، مشتری بدون هیچ مرحلهٔ اضافی خرید می‌کند. "
                "تنها برای محصولات حساسی که تشخیص می‌دهید آن را فعال نمایید."
            ),
        }),
        ("زمان‌بندی ثبت", {
            "fields": ("created_at", "updated_at"),
        }),
    )
    inlines = (ProductPlanInline,)
    actions = ("archive_selected", "restore_selected")

    def get_urls(self):
        return [
            path(
                "<int:object_id>/banner-preview/",
                self.admin_site.admin_view(self.banner_preview_view),
                name="catalog_product_banner_preview",
            ),
        ] + super().get_urls()

    @admin.display(description="لینک مستقیم خرید در ربات تلگرام")
    def telegram_deep_link_display(self, obj):
        if not obj or not obj.pk:
            return "پس از ذخیرهٔ محصول ساخته می‌شود"
        uname = (settings.TELEGRAM_BOT_USERNAME or "").strip().lstrip("@")
        if uname:
            url = f"https://t.me/{uname}?start=prod_{obj.pk}"
            return format_html('<code style="user-select: all;">{}</code>', url)
        return format_html('<code>/start prod_{}</code> (برای لینک کامل، TELEGRAM_BOT_USERNAME را در تنظیمات ثبت کنید)', obj.pk)

    @admin.display(description="بنر / قوانین")
    def media_and_terms_badge(self, obj):
        tags = []
        if obj.has_banner:
            tags.append("🖼️ بنر")
        if obj.requires_pre_purchase_terms:
            tags.append("📜 تأیید قوانین")
        return " · ".join(tags) or "—"

    @admin.display(description="پیش‌نمایش بنر فعلی")
    def banner_preview(self, obj):
        if not obj or not obj.pk or not obj.has_banner:
            return "بدون تصویر بنر (نمایش متنی استاندارد)"
        if obj.banner_image or obj.telegram_banner_file_id:
            preview_url = reverse("admin:catalog_product_banner_preview", args=[obj.pk])
            src_note = (
                f"فایل آپلودشده ({Path(obj.banner_image.name).name})"
                if obj.banner_image
                else "تصویر ثبت‌شده از داخل ربات تلگرام"
            )
            return format_html(
                '<div><img src="{}" alt="بنر محصول" style="max-height: 160px; max-width: 340px; border-radius: 8px; border: 1px solid #ddd;"><div class="help">{}</div></div>',
                preview_url,
                src_note,
            )
        return format_html(
            '<div><a href="{}" target="_blank" rel="noopener noreferrer">مشاهدهٔ لینک بنر HTTPS</a></div>',
            obj.banner_url,
        )

    def banner_preview_view(self, request, object_id: int):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        product = get_object_or_404(Product, pk=object_id)
        if product.banner_image:
            try:
                with product.banner_image.open("rb") as fh:
                    raw_bytes = fh.read(8 * 1024 * 1024 + 1)
            except OSError as exc:
                raise Http404("فایل تصویر یافت نشد.") from exc
            mime_type, _ = mimetypes.guess_type(product.banner_image.name)
            if mime_type not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                mime_type = "image/jpeg"
            resp = HttpResponse(raw_bytes[: 8 * 1024 * 1024], content_type=mime_type)
            resp["X-Content-Type-Options"] = "nosniff"
            resp["Cache-Control"] = "private, max-age=120"
            return resp

        if product.telegram_banner_file_id and settings.TELEGRAM_BOT_TOKEN:
            token = settings.TELEGRAM_BOT_TOKEN
            try:
                with closing(HTTPSConnection("api.telegram.org", timeout=8)) as conn:
                    conn.request("GET", f"/bot{token}/getFile?file_id={product.telegram_banner_file_id}")
                    meta_resp = conn.getresponse()
                    meta = json.loads(meta_resp.read(32768).decode("utf-8"))
                file_path = (meta.get("result") or {}).get("file_path") or ""
                if not meta.get("ok") or not file_path:
                    raise Http404("تصویر تلگرام در دسترس نیست.")
                with closing(HTTPSConnection("api.telegram.org", timeout=10)) as conn:
                    conn.request("GET", f"/file/bot{token}/{file_path}")
                    img_resp = conn.getresponse()
                    if img_resp.status != 200:
                        raise Http404("دانلود تصویر تلگرام ناموفق بود.")
                    img_bytes = img_resp.read(8 * 1024 * 1024)
            except (OSError, ValueError) as exc:
                raise Http404("خطا در بازیابی تصویر از تلگرام.") from exc
            resp = HttpResponse(img_bytes, content_type="image/jpeg")
            resp["X-Content-Type-Options"] = "nosniff"
            resp["Cache-Control"] = "private, max-age=300"
            return resp

        raise Http404("تصویری برای این محصول ثبت نشده است.")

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
        prefetch_related_objects(list(self.result_list), "supplier_provider")


@admin.register(ProductPlan)
class ProductPlanAdmin(CatalogAdmin):
    form = ProductPlanAdminForm
    list_display = (
        "name", "product", "usd_price_display", "live_toman_price_display", "price", "duration_days",
        "fulfillment_mode_label", "status_badge", "sort_order",
        "updated_at",
    )
    search_fields = ("name", "product__name", "product__slug", "supplier_service_id", "supplier_provider__name")
    list_filter = (
        ArchiveStatusFilter,
        LowStockFilter,
        "supplier_provider",
        "manual_fulfillment",
        "requires_customer_input",
        "product",
        "product__category",
    )
    list_per_page = 50
    list_select_related = ("product",)
    ordering = ("sort_order", "pk")
    autocomplete_fields = ("product",)
    fields = (
        "product",
        "name",
        "usd_price",
        "price",
        "stars_price",
        "duration_days",
        "supplier_provider",
        "supplier_service_id",
        "supplier_cost_price",
        "supplier_extra_params",
        "manual_fulfillment",
        "requires_customer_input",
        "customer_input_prompt",
        "activation_guide",
        "is_active",
        "sort_order",
        "telegram_deep_link_display",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("telegram_deep_link_display", "created_at", "updated_at")
    actions = ("archive_selected", "restore_selected")

    @admin.display(description="قیمت دلاری ($)", ordering="usd_price")
    def usd_price_display(self, obj):
        if obj.usd_price is None:
            return "— (فقط تومانی)"
        from orders.exchange_rates import format_usd_decimal

        return format_usd_decimal(obj.usd_price, include_persian_unit=False)

    @admin.display(description="قیمت تومانی مؤثر (لحظه‌ای)")
    def live_toman_price_display(self, obj):
        from orders.exchange_rates import resolve_plan_toman_price
        from orders.reporting import format_persian_amount

        val = resolve_plan_toman_price(obj)
        suffix = " (از نرخ دلار)" if obj.usd_price is not None else ""
        return f"{format_persian_amount(val)} {TOMAN_UNIT}{suffix}"

    @admin.display(description="لینک مستقیم خرید این پلن در کانال/ربات")
    def telegram_deep_link_display(self, obj):
        if not obj or not obj.pk:
            return "پس از ذخیرهٔ پلن ساخته می‌شود"
        uname = (settings.TELEGRAM_BOT_USERNAME or "").strip().lstrip("@")
        if uname:
            url = f"https://t.me/{uname}?start=plan_{obj.pk}"
            return format_html('<code style="user-select: all;">{}</code>', url)
        return format_html('<code>/start plan_{}</code> (برای لینک کامل، TELEGRAM_BOT_USERNAME را در تنظیمات ثبت کنید)', obj.pk)

    @admin.display(description="روش تحویل", ordering="manual_fulfillment")
    def fulfillment_mode_label(self, obj):
        if obj.supplier_provider_id:
            sup_name = obj.supplier_provider.name if obj.supplier_provider else "API"
            if obj.requires_customer_input:
                return f"🌐 API فروش مجدد ({sup_name}) + ورودی مشتری"
            return f"🌐 API فروش مجدد ({sup_name})"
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
                        from orders.waitlist import dispatch_back_in_stock_alerts_for_plan

                        notified_waiters = dispatch_back_in_stock_alerts_for_plan(batch["plan"])
                except ValidationError as exc:
                    context["errors"] = exc.messages
                except IntegrityError:
                    context["errors"] = ["ثبت انجام نشد. پلن انتخاب‌شده را بررسی کنید."]
                else:
                    cache.delete(prefix + token)
                    extra_msg = (
                        f" و اعلان موجود شدن برای {notified_waiters} مشتری منتظر در صف ارسال قرار گرفت."
                        if notified_waiters > 0
                        else ""
                    )
                    self.message_user(request, f"{len(units)} واحد آزاد ثبت شد.{extra_msg}", messages.SUCCESS)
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
        return lookup in {"plan__product__id__exact", "plan__id__exact", "status__exact", "order__id__exact"}

    def save_model(self, request, obj, form, change):
        persist_stock_unit(obj)
        from orders.waitlist import dispatch_back_in_stock_alerts_for_plan

        dispatch_back_in_stock_alerts_for_plan(obj.plan_id)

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
        plan_ids = list(queryset.filter(status=StockUnit.Status.ARCHIVED).values_list("plan_id", flat=True).distinct())
        self.update_units(request, queryset, StockUnit.Status.ARCHIVED, restore_units, "بازگردانی واحد بایگانی‌شده")
        if plan_ids:
            from orders.waitlist import dispatch_back_in_stock_alerts_for_plans

            dispatch_back_in_stock_alerts_for_plans(plan_ids)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        context = getattr(response, "context_data", None)
        if context and "cl" in context:
            totals = context["cl"].queryset.order_by().values_list("status").annotate(total=Count("pk"))
            counts = dict.fromkeys(StockUnit.Status.values, 0)
            counts.update(totals)
            context["stock_counts"] = counts
        return response


class StorefrontSettingsAdminForm(forms.ModelForm):
    class Meta:
        model = StorefrontSettings
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for optional_field in (
            "bulk_preset_quantities",
            "bulk_max_quantity",
            "renewal_days_before",
            "renewal_discount_percent",
            "max_active_reservations_per_customer",
            "bot_rate_limit_per_window",
            "support_faq_max_items",
        ):
            if optional_field in self.fields:
                self.fields[optional_field].required = False

    def clean_bulk_max_quantity(self):
        val = self.cleaned_data.get("bulk_max_quantity")
        return DEFAULT_BULK_MAX_QUANTITY if val in (None, "") else val

    def clean_bulk_preset_quantities(self):
        val = (self.cleaned_data.get("bulk_preset_quantities") or "").strip()
        return val or DEFAULT_BULK_PRESET_QUANTITIES

    def clean_renewal_days_before(self):
        val = self.cleaned_data.get("renewal_days_before")
        if val in (None, ""):
            if self.instance and self.instance.pk and self.instance.renewal_days_before:
                return self.instance.renewal_days_before
            return 3
        return val

    def clean_renewal_discount_percent(self):
        val = self.cleaned_data.get("renewal_discount_percent")
        if val in (None, ""):
            if self.instance and self.instance.pk and self.instance.renewal_discount_percent is not None:
                return self.instance.renewal_discount_percent
            return 0
        return val

    def clean_max_active_reservations_per_customer(self):
        val = self.cleaned_data.get("max_active_reservations_per_customer")
        if val in (None, ""):
            if self.instance and self.instance.pk and self.instance.max_active_reservations_per_customer:
                return self.instance.max_active_reservations_per_customer
            return 3
        return val

    def clean_bot_rate_limit_per_window(self):
        val = self.cleaned_data.get("bot_rate_limit_per_window")
        if val in (None, ""):
            if self.instance and self.instance.pk and self.instance.bot_rate_limit_per_window:
                return self.instance.bot_rate_limit_per_window
            return 20
        return val

    def clean_support_faq_max_items(self):
        val = self.cleaned_data.get("support_faq_max_items")
        if val in (None, ""):
            if self.instance and self.instance.pk and self.instance.support_faq_max_items:
                return self.instance.support_faq_max_items
            return DEFAULT_SUPPORT_FAQ_MAX_ITEMS
        return val


@admin.register(StorefrontSettings)
class StorefrontSettingsAdmin(admin.ModelAdmin):
    form = StorefrontSettingsAdminForm
    readonly_fields = ("updated_at",)
    fieldsets = (
        ("هویت و پیام‌های ویترین", {
            "fields": ("store_name", "tagline", "welcome_note", "empty_catalog_message"),
        }),
        ("چیدمان و امکانات حساب مشتری", {
            "fields": (
                "featured_products_limit",
                "store_credit_enabled",
                "support_tickets_enabled",
                "web_csv_export_enabled",
            ),
        }),
        ("کیبورد ثابت پایین ربات و منوی دستورات رسمی تلگرام", {
            "fields": (
                "persistent_menu_keyboard_enabled",
                "persistent_menu_show_purchases",
                "persistent_menu_show_admin_shortcut",
                "telegram_commands_menu_enabled",
                "deep_linking_enabled",
                "inline_mode_enabled",
            ),
            "description": (
                "کنترل نمایش نوار دکمه‌های ثابت پایین صفحهٔ گفت‌وگو، فهرست دستورات دکمهٔ آبی Menu، لینک‌های مستقیم کانال و اشتراک‌گذاری اینلاین."
            ),
        }),
        ("امنیت عملیاتی، ضدقفل انبار، ضداسپم و حالت تعمیرات / توقف فروش", {
            "fields": (
                "maintenance_mode_enabled",
                "maintenance_message",
                "sales_paused_enabled",
                "sales_pause_message",
                "max_active_reservations_enabled",
                "max_active_reservations_per_customer",
                "bot_rate_limit_enabled",
                "bot_rate_limit_per_window",
            ),
            "description": (
                "کنترل فوری توقف موقت فروش یا حالت تعمیرات با پیام اختصاصی، جلوگیری از قفل‌کردن موجودی انبار با سقف رزرو هم‌زمان و محدودیت نرخ درخواست ضداسپم."
            ),
        }),
        ("یادآور خودکار انقضای اشتراک و تمدید یک‌کلیکه", {
            "fields": (
                "renewal_reminders_enabled",
                "renewal_days_before",
                "renewal_notify_on_expiry_day",
                "renewal_purchase_button_enabled",
                "renewal_discount_percent",
            ),
            "description": (
                "مدیریت کامل ارسال پیام یادآوری پیش از پایان مدت اشتراک و نمایش دکمهٔ «🔄 تمدید سریع اشتراک» در خریدهای مشتری. "
                "اگر بخواهید قابلیت یادآوری یا دکمهٔ تمدید در ربات نمایش داده نشود، کافی است تیک مربوطه را بردارید."
            ),
        }),
        ("گارانتی اکانت و تعویض یک‌کلیکه از انبار", {
            "fields": (
                "warranty_claims_enabled",
                "warranty_auto_replace_enabled",
            ),
            "description": (
                "کنترل نمایش دکمهٔ اختصاصی درخواست گارانتی برای خریدار و دکمهٔ تعویض یک‌کلیکه با اکانت سالم از انبار برای اپراتور."
            ),
        }),
        ("سؤالات پرتکرار تعاملی پیش از ثبت تیکت (FAQ)", {
            "fields": (
                "support_faq_enabled",
                "support_faq_max_items",
                "support_faq_intro_text",
            ),
            "description": (
                "نمایش درخت عیب‌یابی و سؤالات پرتکرار پیش از باز کردن تیکت پشتیبانی و گارانتی؛ "
                "متن و تعداد سؤالات را از بخش «سؤالات پرتکرار پشتیبانی» یا دستور /faq در ربات مدیریت کنید."
            ),
        }),
        ("خرید تعدادی در یک سفارش واحد (Bulk Quantity)", {
            "fields": (
                "bulk_purchase_enabled",
                "bulk_preset_quantities",
                "bulk_custom_quantity_enabled",
                "bulk_max_quantity",
            ),
            "description": (
                "تنظیم دکمه‌های آمادهٔ انتخاب تعداد (مانند 1, 3, 5, 10) و امکان تایپ عدد دلخواه توسط خریدار در ربات. "
                "برای سفارش‌های بیش از ۱ عدد، خروجی به‌طور خودکار در قالب فایل txt تحویل داده می‌شود."
            ),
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


class SupplierProviderAdminForm(forms.ModelForm):
    adapter_key = forms.ChoiceField(label="نوع آداپتور / پروتکل API")
    adapter_config = OptionalJsonObjectField(
        label="تنظیمات سفارشی آداپتور (JSON)",
        help_text=(
            "اختیاری؛ برای آداپتور عمومی JSON/REST می‌توانید مسیرهای سفارشی مانند "
            "{\"balance_path\": \"/balance\", \"services_path\": \"/services\", \"order_path\": \"/orders\", "
            "\"status_path\": \"/orders/{order_id}\", \"delivery_fields\": [\"data.code\"]} را تعریف کنید."
        ),
    )
    new_api_key = forms.CharField(
        label="ثبت یا تغییر کلید/توکن API تأمین‌کننده",
        required=False,
        strip=True,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"autocomplete": "new-password", "class": "vTextField", "placeholder": "فقط در صورت ثبت یا تغییر توکن وارد کنید…"},
        ),
        help_text="کلید قبلی به صورت رمزنگاری‌شده در دیتابیس نگه‌داری می‌شود و در HTML صفحه نمایش داده نمی‌شود.",
    )
    clear_api_key = forms.BooleanField(
        label="پاک‌کردن کلید API فعلی",
        required=False,
    )

    class Meta:
        model = SupplierProvider
        fields = (
            "name",
            "slug",
            "bot_username",
            "adapter_key",
            "base_url",
            "auth_scheme",
            "new_api_key",
            "clear_api_key",
            "timeout_seconds",
            "max_auto_retries",
            "fallback_to_manual_on_error",
            "adapter_config",
            "is_active",
            "sort_order",
        )

    def __init__(self, *args, **kwargs):
        from orders.supplier_adapters import supplier_adapter_choices

        super().__init__(*args, **kwargs)
        self.fields["adapter_key"].choices = supplier_adapter_choices()

    def save(self, commit=True):
        instance = super().save(commit=False)
        new_key = (self.cleaned_data.get("new_api_key") or "").strip()
        if new_key:
            instance.set_api_key(new_key)
        elif self.cleaned_data.get("clear_api_key"):
            instance.set_api_key("")
        if commit:
            instance.save()
        return instance


@admin.register(SupplierProvider)
class SupplierProviderAdmin(CatalogAdmin):
    form = SupplierProviderAdminForm
    change_form_template = "admin/catalog/supplierprovider/change_form.html"
    action_salt = "catalog.admin.supplier_action"
    list_display = (
        "name",
        "bot_username_display",
        "adapter_display",
        "api_key_badge",
        "health_badge",
        "balance_display",
        "connected_plans_count",
        "status_badge",
        "sort_order",
    )
    list_filter = (ArchiveStatusFilter, "adapter_key", "last_health_status", "fallback_to_manual_on_error")
    search_fields = ("name", "slug", "bot_username", "base_url")
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("sort_order", "pk")
    readonly_fields = (
        "api_key_badge",
        "health_badge",
        "balance_display",
        "last_checked_at",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        ("مشخصات تأمین‌کننده / ربات مرجع", {
            "fields": ("name", "slug", "bot_username", "is_active", "sort_order"),
        }),
        ("پروتکل اتصال و احراز هویت رمزنگاری‌شده", {
            "fields": (
                "adapter_key",
                "base_url",
                "auth_scheme",
                "api_key_badge",
                "new_api_key",
                "clear_api_key",
            ),
        }),
        ("پایداری، تلاش مجدد و حفاظت از سفارش‌ها", {
            "fields": (
                "timeout_seconds",
                "max_auto_retries",
                "fallback_to_manual_on_error",
                "adapter_config",
            ),
        }),
        ("وضعیت سلامت و موجودی استعلام‌شده", {
            "fields": ("health_badge", "balance_display", "last_checked_at", "created_at", "updated_at"),
        }),
    )
    actions = ("archive_selected", "restore_selected")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_plans_total=Count("plans"))

    @method_decorator(sensitive_post_parameters("new_api_key"))
    def add_view(self, request, form_url="", extra_context=None):
        return super().add_view(request, form_url, extra_context)

    @method_decorator(sensitive_post_parameters("new_api_key"))
    def change_view(self, request, object_id, form_url="", extra_context=None):
        ctx = dict(extra_context or {})
        provider = SupplierProvider.objects.filter(pk=unquote(object_id)).first()
        if provider is not None:
            can_act = self.has_change_permission(request, provider)
            token = (
                signing.dumps({"provider": provider.pk, "user": request.user.pk}, salt=self.action_salt)
                if can_act
                else ""
            )
            cache_key = f"supplier-admin-services:{request.user.pk}:{provider.pk}"
            fetched = cache.get(cache_key)
            if fetched is not None:
                cache.delete(cache_key)
            ctx.update(
                {
                    "supplier_obj": provider,
                    "can_manage_supplier": can_act,
                    "supplier_action_token": token,
                    "supplier_check_health_url": reverse(
                        "admin:catalog_supplierprovider_check_health", args=[provider.pk]
                    ),
                    "supplier_fetch_services_url": reverse(
                        "admin:catalog_supplierprovider_fetch_services", args=[provider.pk]
                    ),
                    "fetched_remote_services": fetched,
                }
            )
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def get_urls(self):
        custom = [
            path(
                "<int:provider_id>/check-health/",
                self.admin_site.admin_view(self.check_health_view),
                name="catalog_supplierprovider_check_health",
            ),
            path(
                "<int:provider_id>/remote-services/",
                self.admin_site.admin_view(self.fetch_services_view),
                name="catalog_supplierprovider_fetch_services",
            ),
        ]
        return custom + super().get_urls()

    def _verify_action_post(self, request, provider_id: int) -> SupplierProvider | HttpResponseBadRequest:
        provider = get_object_or_404(SupplierProvider, pk=provider_id)
        if not self.has_change_permission(request, provider):
            raise PermissionDenied
        raw_tok = request.POST.get("supplier_token", "")
        try:
            payload = signing.loads(raw_tok, salt=self.action_salt, max_age=3600)
        except signing.BadSignature:
            return HttpResponseBadRequest("نشانهٔ فرم منقضی یا نامعتبر است. صفحه را دوباره باز کنید.")
        if payload.get("provider") != provider.pk or payload.get("user") != request.user.pk:
            return HttpResponseBadRequest("نشانهٔ فرم با این تأمین‌کننده مطابقت ندارد.")
        return provider

    def check_health_view(self, request, provider_id: int):
        from orders.suppliers import check_and_record_supplier_health

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        verified = self._verify_action_post(request, provider_id)
        if isinstance(verified, HttpResponseBadRequest):
            return verified
        detail_url = reverse("admin:catalog_supplierprovider_change", args=[verified.pk])
        try:
            _updated, res = check_and_record_supplier_health(verified.pk)
            if res.ok:
                self.message_user(request, f"✅ تست اتصال موفق بود: {res.message}", level=messages.SUCCESS)
            else:
                self.message_user(request, f"⚠️ خطا در اتصال به API تأمین‌کننده: {res.message}", level=messages.ERROR)
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), level=messages.ERROR)
        return redirect(detail_url)

    def fetch_services_view(self, request, provider_id: int):
        from orders.suppliers import fetch_supplier_remote_services

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        verified = self._verify_action_post(request, provider_id)
        if isinstance(verified, HttpResponseBadRequest):
            return verified
        detail_url = reverse("admin:catalog_supplierprovider_change", args=[verified.pk])
        try:
            services = fetch_supplier_remote_services(verified.pk)
            cache.set(f"supplier-admin-services:{request.user.pk}:{verified.pk}", services, 120)
            self.message_user(
                request,
                f"📥 تعداد {_persian_int(len(services))} سرویس از API تأمین‌کننده دریافت شد (جدول پایین صفحه).",
                level=messages.SUCCESS,
            )
        except Exception as exc:
            msg = " ".join(exc.messages) if isinstance(exc, ValidationError) else "دریافت فهرست سرویس‌ها از API ناموفق بود."
            self.message_user(request, msg, level=messages.ERROR)
        return redirect(detail_url)

    @admin.display(description="ربات مرجع")
    def bot_username_display(self, obj):
        return obj.bot_username or "—"

    @admin.display(description="آداپتور")
    def adapter_display(self, obj):
        from orders.supplier_adapters import get_supplier_adapter

        ad = get_supplier_adapter(obj.adapter_key)
        return ad.label.split("(")[0].strip() if ad else obj.adapter_key

    @admin.display(description="کلید API")
    def api_key_badge(self, obj):
        return obj.api_key_hint if obj.has_api_key else "ثبت نشده"

    @admin.display(description="سلامت اتصال")
    def health_badge(self, obj):
        if obj.last_health_status == SupplierProvider.HealthStatus.OK:
            return "🟢 متصل"
        if obj.last_health_status == SupplierProvider.HealthStatus.ERROR:
            return f"🔴 خطا ({obj.last_health_message[:40]})" if obj.last_health_message else "🔴 خطا"
        return "⚪ بررسی‌نشده"

    @admin.display(description="موجودی نزد تأمین‌کننده")
    def balance_display(self, obj):
        if obj.last_known_balance is None:
            return "—"
        bal = int(obj.last_known_balance) if obj.last_known_balance == int(obj.last_known_balance) else obj.last_known_balance
        unit = obj.balance_currency or TOMAN_UNIT
        return f"{_persian_int(int(bal)) if isinstance(bal, int) else bal} {unit}"

    @admin.display(description="پلن‌های متصل", ordering="_plans_total")
    def connected_plans_count(self, obj):
        return _persian_int(getattr(obj, "_plans_total", 0))

    @admin.action(description="بایگانی تأمین‌کنندگان انتخاب‌شده (توقف موقت فروش پلن‌های متصل)", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=False, service=archive_supplier_providers)

    @admin.action(description="فعال‌سازی مجدد تأمین‌کنندگان انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=True, service=restore_supplier_providers)


@admin.register(SupportFaqItem)
class SupportFaqItemAdmin(CatalogAdmin):
    list_display = (
        "question",
        "scope",
        "product_summary",
        "sort_order",
        "status_badge",
        "updated_at",
    )
    list_filter = (ArchiveStatusFilter, "scope", "product")
    search_fields = ("question", "answer", "product__name")
    list_select_related = ("product",)
    autocomplete_fields = ("product",)
    ordering = ("sort_order", "pk")
    fields = (
        "question",
        "answer",
        "scope",
        "product",
        "sort_order",
        "is_active",
        "created_at",
        "updated_at",
    )
    actions = ("archive_selected", "restore_selected")

    @admin.display(description="محصول مرتبط")
    def product_summary(self, obj):
        return obj.product.name if obj.product_id else "همهٔ محصولات (عمومی)"

    @admin.action(description="بایگانی سؤالات پرتکرار انتخاب‌شده", permissions=["change"])
    def archive_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=False, service=archive_support_faqs)

    @admin.action(description="فعال‌سازی مجدد سؤالات پرتکرار انتخاب‌شده", permissions=["change"])
    def restore_selected(self, request, queryset):
        self.change_active_status(request, queryset, active=True, service=restore_support_faqs)
