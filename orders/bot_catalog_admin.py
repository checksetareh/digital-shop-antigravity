"""Shared catalog, quick encrypted stock restock, price editing, and discount code services for Bot & Web Admin."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import re
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.debug import sensitive_variables

from catalog.models import (
    Category,
    DiscountCode,
    Product,
    ProductPlan,
    StockUnit,
    TOMAN_UNIT,
    normalize_discount_code,
)
from catalog.services import archive_discount_codes, archive_plans, restore_discount_codes, restore_plans
from catalog.stock import _build_stock_unit, insert_stock_codes
from catalog.validators import is_valid_https_url
from .exchange_rates import cents_to_usd_decimal, compute_toman_price_from_usd, usd_decimal_to_cents
from .models import Order, StockWaitlistEntry
from .reporting import format_persian_amount
from .waitlist import dispatch_back_in_stock_alerts_for_plan


_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
MAX_BOT_RESTOCK_LINES = 500


@dataclass(frozen=True, slots=True)
class RestockOutcome:
    plan: ProductPlan
    added_count: int
    skipped_duplicates: int
    available_after: int
    waitlist_notified_count: int


def _clean_int_token(raw_value, *, field_label: str, min_val: int = 0, max_val: int = 10**12) -> int:
    if isinstance(raw_value, int) and not isinstance(raw_value, bool):
        val = raw_value
    elif isinstance(raw_value, Decimal):
        val = int(raw_value)
    elif isinstance(raw_value, str):
        cleaned = raw_value.translate(_DIGIT_MAP)
        for sep in (",", "٬", "،", "_", " ", "\u200c"):
            cleaned = cleaned.replace(sep, "")
        cleaned = cleaned.strip()
        if not cleaned or not re.fullmatch(r"[0-9]{1,15}", cleaned):
            raise ValidationError(f"{field_label} باید یک عدد صحیح معتبر باشد.")
        val = int(cleaned)
    else:
        raise ValidationError(f"{field_label} معتبر نیست.")
    if not (min_val <= val <= max_val):
        raise ValidationError(
            f"{field_label} باید بین {format_persian_amount(min_val)} تا {format_persian_amount(max_val)} باشد."
        )
    return val


def _unique_slug(model_cls, base_title: str, prefix: str) -> str:
    candidate = slugify(base_title, allow_unicode=True)[:140].strip("-")
    if not candidate:
        candidate = f"{prefix}-{uuid4().hex[:8]}"
    slug = candidate
    idx = 2
    while model_cls.objects.filter(slug=slug).exists():
        slug = f"{candidate[:130]}-{idx}"
        idx += 1
    return slug


def plans_with_stock_and_waitlist_summary(*, only_stock_plans: bool = False, include_inactive: bool = True):
    qs = ProductPlan.objects.select_related("product__category", "supplier_provider")
    if not include_inactive:
        qs = qs.sellable()
    if only_stock_plans:
        qs = qs.filter(manual_fulfillment=False, supplier_provider__isnull=True)

    avail_sq = (
        StockUnit.objects.filter(plan_id=OuterRef("pk"), status=StockUnit.Status.AVAILABLE)
        .order_by()
        .values("plan_id")
        .annotate(c=Count("pk"))
        .values("c")
    )
    sold_sq = (
        StockUnit.objects.filter(plan_id=OuterRef("pk"), status=StockUnit.Status.SOLD)
        .order_by()
        .values("plan_id")
        .annotate(c=Count("pk"))
        .values("c")
    )
    wait_sq = (
        StockWaitlistEntry.objects.filter(plan_id=OuterRef("pk"), status=StockWaitlistEntry.Status.WAITING)
        .order_by()
        .values("plan_id")
        .annotate(c=Count("pk"))
        .values("c")
    )
    return qs.annotate(
        available_stock_cnt=Coalesce(Subquery(avail_sq), 0),
        sold_stock_cnt=Coalesce(Subquery(sold_sq), 0),
        waiting_customers_cnt=Coalesce(Subquery(wait_sq), 0),
    )


@sensitive_variables("raw_payload", "lines", "candidate_units")
@transaction.atomic
def restock_plan_from_raw_input(
    *,
    plan_id: int,
    raw_payload: str,
    kind: str = StockUnit.Kind.CODE,
    single_multiline_unit: bool = False,
) -> RestockOutcome:
    """Encrypt & bulk-insert stock units (skipping duplicates safely) and trigger back-in-stock waitlist alerts."""
    plan = ProductPlan.objects.select_related("product__category").filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    if plan.is_on_demand_fulfillment:
        raise ValidationError("این پلن از نوع تحویل دستی یا API فروش مجدد است و از انبار کد داخلی استفاده نمی‌کند.")
    if kind not in StockUnit.Kind.values:
        raise ValidationError("نوع واحد تحویل معتبر نیست.")

    text = (raw_payload or "").replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]

    if single_multiline_unit:
        stripped = text.strip()
        if not stripped:
            raise ValidationError("متن اکانت یا محتوای تحویل نمی‌تواند خالی باشد.")
        lines = [stripped]
    else:
        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        if not lines:
            raise ValidationError("هیچ خط غیرخالی (اکانت یا کد) در ورودی ارسالی یافت نشد.")
        if len(lines) > MAX_BOT_RESTOCK_LINES:
            raise ValidationError(
                f"در هر نوبت حداکثر {format_persian_amount(MAX_BOT_RESTOCK_LINES)} ردیف قابل بارگذاری است."
            )

    candidate_units: list[StockUnit] = []
    seen_fps: set[str] = set()
    skipped_duplicates = 0

    for idx, item in enumerate(lines, start=1):
        try:
            unit = _build_stock_unit(plan=plan, kind=kind, payload=item)
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            raise ValidationError(f"خطا در ردیف {format_persian_amount(idx)}: {msg}") from None
        if unit.fingerprint in seen_fps:
            skipped_duplicates += 1
            continue
        seen_fps.add(unit.fingerprint)
        candidate_units.append(unit)

    existing_fps = set(
        StockUnit.objects.filter(fingerprint__in=[u.fingerprint for u in candidate_units]).values_list(
            "fingerprint", flat=True
        )
    )
    new_units = []
    for u in candidate_units:
        if u.fingerprint in existing_fps:
            skipped_duplicates += 1
        else:
            new_units.append(u)

    if not new_units:
        raise ValidationError(
            f"همهٔ {format_persian_amount(skipped_duplicates)} مورد ارسالی تکراری هستند و قبلاً در انبار ثبت شده‌اند."
        )

    insert_stock_codes(new_units)
    notified_cnt = dispatch_back_in_stock_alerts_for_plan(plan.pk)
    avail_after = StockUnit.objects.filter(plan_id=plan.pk, status=StockUnit.Status.AVAILABLE).count()

    return RestockOutcome(
        plan=plan,
        added_count=len(new_units),
        skipped_duplicates=skipped_duplicates,
        available_after=avail_after,
        waitlist_notified_count=notified_cnt,
    )


@transaction.atomic
def update_plan_price_toman(*, plan_id: int, raw_price) -> ProductPlan:
    plan = ProductPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    new_price = _clean_int_token(raw_price, field_label=f"قیمت پلن ({TOMAN_UNIT})", min_val=0, max_val=999_999_999_999)
    plan.price = Decimal(new_price)
    plan.full_clean()
    plan.save(update_fields=["price", "updated_at"])
    return ProductPlan.objects.select_related("product__category").get(pk=plan.pk)


@transaction.atomic
def update_plan_usd_price(*, plan_id: int, raw_usd) -> ProductPlan:
    """Set or clear a plan's USD base price (and sync cached `plan.price` from live FX rate when set)."""
    plan = ProductPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    cleaned_str = str(raw_usd or "").strip()
    if cleaned_str in ("-", "0", "۰", "حذف", "تومانی", "clear", "none"):
        plan.usd_price = None
        plan.full_clean()
        plan.save(update_fields=["usd_price", "updated_at"])
    else:
        cents = usd_decimal_to_cents(raw_usd, allow_zero=False, field_label="قیمت دلاری پلن ($)")
        usd_dec = cents_to_usd_decimal(cents)
        plan.usd_price = usd_dec
        plan.price = compute_toman_price_from_usd(usd_dec)
        plan.full_clean()
        plan.save(update_fields=["usd_price", "price", "updated_at"])
    return ProductPlan.objects.select_related("product__category").get(pk=plan.pk)


@transaction.atomic
def update_plan_stars_price(*, plan_id: int, raw_stars) -> ProductPlan:
    plan = ProductPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    cleaned_str = str(raw_stars or "").strip()
    if cleaned_str in ("-", "0", "۰", "حذف", "خودکار", "auto"):
        plan.stars_price = None
    else:
        plan.stars_price = _clean_int_token(raw_stars, field_label="قیمت استارز (XTR)", min_val=1, max_val=10_000_000)
    plan.full_clean()
    plan.save(update_fields=["stars_price", "updated_at"])
    return ProductPlan.objects.select_related("product__category").get(pk=plan.pk)


@transaction.atomic
def update_plan_duration_days(*, plan_id: int, raw_days) -> ProductPlan:
    plan = ProductPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    plan.duration_days = _clean_int_token(raw_days, field_label="مدت اشتراک (روز)", min_val=1, max_val=36500)
    plan.full_clean()
    plan.save(update_fields=["duration_days", "updated_at"])
    return ProductPlan.objects.select_related("product__category").get(pk=plan.pk)


@transaction.atomic
def update_plan_activation_guide(*, plan_id: int, raw_guide: str) -> ProductPlan:
    plan = ProductPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    cleaned = (raw_guide or "").strip()
    if cleaned in ("-", "حذف", "خالی"):
        cleaned = ""
    if len(cleaned) > 3500:
        raise ValidationError("متن راهنمای فعال‌سازی حداکثر ۳٬۵۰۰ نویسه می‌تواند باشد.")
    plan.activation_guide = cleaned
    plan.save(update_fields=["activation_guide", "updated_at"])
    return ProductPlan.objects.select_related("product__category").get(pk=plan.pk)


@transaction.atomic
def set_product_telegram_banner(*, product_id: int, file_id: str) -> Product:
    product = Product.objects.select_for_update().filter(pk=product_id).first()
    if product is None:
        raise ValidationError("محصول مورد نظر یافت نشد.")
    cleaned_id = (file_id or "").strip()
    if not cleaned_id or len(cleaned_id) > 255:
        raise ValidationError("شناسهٔ تصویر تلگرام معتبر نیست.")
    product.telegram_banner_file_id = cleaned_id
    product.banner_url = ""
    if product.banner_image:
        product.banner_image = None
    product.save(update_fields=["telegram_banner_file_id", "banner_url", "banner_image", "updated_at"])
    return Product.objects.select_related("category").get(pk=product.pk)


@transaction.atomic
def set_product_banner_url(*, product_id: int, raw_url: str) -> Product:
    product = Product.objects.select_for_update().filter(pk=product_id).first()
    if product is None:
        raise ValidationError("محصول مورد نظر یافت نشد.")
    cleaned = (raw_url or "").strip()
    if cleaned in ("-", "حذف", "خالی", "clear"):
        return clear_product_banner(product_id=product.pk)
    if not is_valid_https_url(cleaned) or len(cleaned) > 500:
        raise ValidationError("لینک تصویر باید یک آدرس معتبر با پیشوند https:// باشد.")
    product.banner_url = cleaned
    product.telegram_banner_file_id = ""
    if product.banner_image:
        product.banner_image = None
    product.full_clean()
    product.save(update_fields=["banner_url", "telegram_banner_file_id", "banner_image", "updated_at"])
    return Product.objects.select_related("category").get(pk=product.pk)


@transaction.atomic
def clear_product_banner(*, product_id: int) -> Product:
    product = Product.objects.select_for_update().filter(pk=product_id).first()
    if product is None:
        raise ValidationError("محصول مورد نظر یافت نشد.")
    product.banner_image = None
    product.banner_url = ""
    product.telegram_banner_file_id = ""
    product.save(update_fields=["banner_image", "banner_url", "telegram_banner_file_id", "updated_at"])
    return Product.objects.select_related("category").get(pk=product.pk)


@transaction.atomic
def set_product_account_terms(*, product_id: int, raw_terms: str, enable_requirement: bool = True) -> Product:
    product = Product.objects.select_for_update().filter(pk=product_id).first()
    if product is None:
        raise ValidationError("محصول مورد نظر یافت نشد.")
    cleaned = (raw_terms or "").strip()
    if cleaned in ("-", "حذف", "خالی", "clear"):
        product.account_terms_text = ""
        product.require_terms_acceptance = False
    else:
        if len(cleaned) > 1200:
            raise ValidationError("متن قوانین اکانت حداکثر ۱٬۲۰۰ نویسه می‌تواند باشد.")
        product.account_terms_text = cleaned
        if enable_requirement:
            product.require_terms_acceptance = True
    product.full_clean()
    product.save(update_fields=["account_terms_text", "require_terms_acceptance", "updated_at"])
    return Product.objects.select_related("category").get(pk=product.pk)


@transaction.atomic
def toggle_product_terms_requirement(*, product_id: int) -> Product:
    product = Product.objects.select_for_update().filter(pk=product_id).first()
    if product is None:
        raise ValidationError("محصول مورد نظر یافت نشد.")
    if not product.require_terms_acceptance and not product.effective_account_terms:
        raise ValidationError("برای فعال کردن الزام تأیید قوانین، ابتدا متن قوانین اکانت را ثبت کنید.")
    product.require_terms_acceptance = not product.require_terms_acceptance
    product.full_clean()
    product.save(update_fields=["require_terms_acceptance", "updated_at"])
    return Product.objects.select_related("category").get(pk=product.pk)


@transaction.atomic
def toggle_plan_active_state(*, plan_id: int) -> tuple[ProductPlan, int]:
    plan = ProductPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("پلن مورد نظر یافت نشد.")
    notified_cnt = 0
    if plan.is_active:
        archive_plans(ProductPlan.objects.filter(pk=plan.pk))
    else:
        plan.is_active = True
        plan.save(update_fields=["is_active", "updated_at"])
        notified_cnt = dispatch_back_in_stock_alerts_for_plan(plan.pk)
    refreshed = ProductPlan.objects.select_related("product__category").get(pk=plan.pk)
    return refreshed, notified_cnt


@transaction.atomic
def create_auto_stock_plan_from_spec(raw_text: str) -> ProductPlan:
    """Create a new auto-stock Category (if needed) + Product (if needed) + ProductPlan from pipe-separated text.

    Format: نام دسته‌بندی | نام محصول | نام پلن | مدت به روز | قیمت به تومان | راهنمای فعال‌سازی (اختیاری)
    """
    sep = "|" if "|" in (raw_text or "") else "\n"
    parts = [p.strip() for p in (raw_text or "").split(sep) if p.strip()]
    if len(parts) < 5:
        raise ValidationError(
            "لطفاً حداقل ۵ بخش را با جداکنندهٔ | وارد کنید:\n"
            "نام دسته‌بندی | نام محصول | نام پلن | مدت (روز) | قیمت (تومان) | راهنما (اختیاری)"
        )
    cat_name, prod_name, plan_name, raw_days, raw_price = parts[:5]
    guide = parts[5] if len(parts) >= 6 else ""

    days = _clean_int_token(raw_days, field_label="مدت اشتراک (روز)", min_val=1, max_val=36500)
    raw_price_str = raw_price.strip()
    usd_price_val = None
    if raw_price_str.startswith("$") or raw_price_str.lower().endswith(("usd", "$")) or "." in raw_price_str.translate(_DIGIT_MAP):
        cents = usd_decimal_to_cents(raw_price_str, allow_zero=False, field_label="قیمت دلاری پلن")
        usd_price_val = cents_to_usd_decimal(cents)
        price = int(compute_toman_price_from_usd(usd_price_val))
    else:
        price = _clean_int_token(raw_price_str, field_label=f"قیمت ({TOMAN_UNIT})", min_val=0, max_val=999_999_999_999)

    category = Category.objects.filter(name__iexact=cat_name).first()
    if category is None:
        category = Category(
            name=cat_name[:150],
            slug=_unique_slug(Category, cat_name, "cat"),
            is_active=True,
        )
        category.full_clean()
        category.save()
    elif not category.is_active:
        category.is_active = True
        category.save(update_fields=["is_active", "updated_at"])

    product = Product.objects.filter(category=category, name__iexact=prod_name).first()
    if product is None:
        product = Product(
            category=category,
            name=prod_name[:200],
            slug=_unique_slug(Product, prod_name, "prod"),
            is_active=True,
        )
        product.full_clean()
        product.save()
    elif not product.is_active:
        product.is_active = True
        product.save(update_fields=["is_active", "updated_at"])

    plan = ProductPlan(
        product=product,
        name=plan_name[:150],
        duration_days=days,
        price=Decimal(price),
        usd_price=usd_price_val,
        activation_guide=guide[:3500],
        manual_fulfillment=False,
        requires_customer_input=False,
        is_active=True,
    )
    plan.full_clean()
    plan.save()
    return ProductPlan.objects.select_related("product__category").get(pk=plan.pk)


# ==============================================================================
# Shared Discount Code (Coupon) Management for Telegram Bot & Web Admin
# ==============================================================================

def coupons_with_usage_summary():
    used_sq = (
        Order.objects.filter(
            discount_code_id=OuterRef("pk"),
            status__in=(Order.Status.CONFIRMED, Order.Status.PENDING),
        )
        .order_by()
        .values("discount_code_id")
        .annotate(c=Count("pk"))
        .values("c")
    )
    return (
        DiscountCode.objects.select_related("category", "product", "plan__product")
        .annotate(used_orders_cnt=Coalesce(Subquery(used_sq), 0))
        .order_by("-is_active", "-pk")
    )


@transaction.atomic
def create_discount_code_from_spec(raw_text: str) -> DiscountCode:
    """Create a DiscountCode from concise admin spec.

    Supported formats:
      - Percent: CODE | 25% | سقف کل (۰=نامحدود) | اعتبار به روز (۰=دائمی) | سقف مبلغ تخفیف (۰=نامحدود)
      - Fixed:   CODE | 50000 | سقف کل (۰=نامحدود) | اعتبار به روز (۰=دائمی) | حداقل مبلغ خرید (۰=بدون شرط)
    """
    sep = "|" if "|" in (raw_text or "") else "\n"
    parts = [p.strip() for p in (raw_text or "").split(sep) if p.strip()]
    if len(parts) < 2:
        raise ValidationError(
            "لطفاً حداقل «کد تخفیف | مقدار تخفیف» را وارد کنید.\n"
            "• نمونه درصدی: SPRING25 | 25% | 100 | 7\n"
            "• نمونه مبلغی: GIFT50 | 50000 | 50 | 14"
        )

    code_norm = normalize_discount_code(parts[0])
    if DiscountCode.objects.filter(code=code_norm).exists():
        raise ValidationError(f"کد تخفیف «{code_norm}» قبلاً در سیستم ثبت شده است.")

    raw_val_token = parts[1].translate(_DIGIT_MAP).strip()
    is_percent = raw_val_token.endswith(("%", "٪")) or "درصد" in raw_val_token
    cleaned_val_str = (
        raw_val_token.replace("%", "").replace("٪", "").replace("درصد", "").replace("تومان", "").strip()
    )

    if is_percent:
        kind = DiscountCode.Kind.PERCENT
        val = _clean_int_token(cleaned_val_str, field_label="درصد تخفیف", min_val=1, max_val=100)
    else:
        kind = DiscountCode.Kind.FIXED
        val = _clean_int_token(cleaned_val_str, field_label=f"مبلغ تخفیف ({TOMAN_UNIT})", min_val=1, max_val=500_000_000)
        if val <= 100:
            raise ValidationError(
                "برای ساخت کد تخفیف «درصدی» علامت % بگذارید (مثلاً 20%)؛ "
                "برای تخفیف «مبلغ ثابت» مقدار را به تومان وارد کنید (مثلاً 50000)."
            )

    max_total_uses = None
    if len(parts) >= 3:
        cap_uses = _clean_int_token(parts[2], field_label="سقف کل دفعات استفاده", min_val=0, max_val=1_000_000)
        max_total_uses = cap_uses if cap_uses > 0 else None

    expires_at = None
    if len(parts) >= 4:
        valid_days = _clean_int_token(parts[3], field_label="مدت اعتبار (روز)", min_val=0, max_val=3650)
        if valid_days > 0:
            expires_at = timezone.now() + timedelta(days=valid_days)

    max_discount_amount = None
    min_order_amount = Decimal(0)
    if len(parts) >= 5:
        fifth_val = _clean_int_token(parts[4], field_label="سقف/حداقل مبلغ (تومان)", min_val=0, max_val=999_999_999)
        if fifth_val > 0:
            if kind == DiscountCode.Kind.PERCENT:
                max_discount_amount = Decimal(fifth_val)
            else:
                min_order_amount = Decimal(fifth_val)

    coupon = DiscountCode(
        code=code_norm,
        kind=kind,
        value=Decimal(val),
        max_total_uses=max_total_uses,
        expires_at=expires_at,
        max_discount_amount=max_discount_amount,
        min_order_amount=min_order_amount,
        description="ایجادشده از پنل مدیریت ربات تلگرام",
        is_active=True,
    )
    coupon.full_clean()
    coupon.save()
    return coupon


@transaction.atomic
def toggle_discount_code_active(coupon_id: int) -> DiscountCode:
    coupon = DiscountCode.objects.select_for_update().filter(pk=coupon_id).first()
    if coupon is None:
        raise ValidationError("کد تخفیف مورد نظر یافت نشد.")
    if coupon.is_active:
        archive_discount_codes(DiscountCode.objects.filter(pk=coupon.pk))
    else:
        restore_discount_codes(DiscountCode.objects.filter(pk=coupon.pk))
    return DiscountCode.objects.select_related("category", "product", "plan__product").get(pk=coupon.pk)


@transaction.atomic
def toggle_discount_first_purchase_only(coupon_id: int) -> DiscountCode:
    coupon = DiscountCode.objects.select_for_update().filter(pk=coupon_id).first()
    if coupon is None:
        raise ValidationError("کد تخفیف مورد نظر یافت نشد.")
    coupon.first_purchase_only = not coupon.first_purchase_only
    coupon.save(update_fields=["first_purchase_only", "updated_at"])
    return DiscountCode.objects.select_related("category", "product", "plan__product").get(pk=coupon.pk)


@transaction.atomic
def cycle_discount_per_customer_limit(coupon_id: int) -> DiscountCode:
    coupon = DiscountCode.objects.select_for_update().filter(pk=coupon_id).first()
    if coupon is None:
        raise ValidationError("کد تخفیف مورد نظر یافت نشد.")
    cycle_map = {None: 1, 1: 3, 3: None}
    coupon.max_uses_per_customer = cycle_map.get(coupon.max_uses_per_customer, None)
    coupon.save(update_fields=["max_uses_per_customer", "updated_at"])
    return DiscountCode.objects.select_related("category", "product", "plan__product").get(pk=coupon.pk)


@transaction.atomic
def set_discount_product_scope(coupon_id: int, product_id: int | None) -> DiscountCode:
    coupon = DiscountCode.objects.select_for_update().filter(pk=coupon_id).first()
    if coupon is None:
        raise ValidationError("کد تخفیف مورد نظر یافت نشد.")
    coupon.category = None
    coupon.plan = None
    if product_id is None:
        coupon.product = None
    else:
        prod = Product.objects.filter(pk=product_id).first()
        if prod is None:
            raise ValidationError("محصول انتخابی یافت نشد.")
        coupon.product = prod
    coupon.full_clean()
    coupon.save(update_fields=["category", "product", "plan", "updated_at"])
    return DiscountCode.objects.select_related("category", "product", "plan__product").get(pk=coupon.pk)
