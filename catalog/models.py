from decimal import Decimal
import re

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .validators import is_valid_https_url, is_valid_telegram_support_url


TOMAN_UNIT = "تومان"
DEFAULT_STOREFRONT_TAGLINE = "اشتراک‌های هوش مصنوعی و محصولات دیجیتال"
DEFAULT_STOREFRONT_WELCOME = "برای دیدن قیمت و مدت، محصول دلخواهت را انتخاب کن."
DEFAULT_EMPTY_CATALOG_MESSAGE = "فعلاً محصولی برای نمایش نداریم"
_DISCOUNT_CODE_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_DISCOUNT_CODE_STRIP = " \t\r\n\v\f\u00a0\u200c"
DISCOUNT_CODE_REGEX = r"^[A-Z0-9_-]{3,40}$"
_DISCOUNT_CODE_PATTERN = re.compile(DISCOUNT_CODE_REGEX)


def normalize_discount_code(raw: str) -> str:
    cleaned = (raw or "").translate(_DISCOUNT_CODE_DIGITS)
    for ch in _DISCOUNT_CODE_STRIP:
        cleaned = cleaned.replace(ch, "")
    return cleaned.upper()


class CatalogQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def archive(self):
        return self.filter(is_active=True).update(
            is_active=False, updated_at=timezone.now()
        )

    def restore(self):
        return self.filter(is_active=False).update(
            is_active=True, updated_at=timezone.now()
        )


class CategoryQuerySet(CatalogQuerySet):
    def sellable(self):
        return self.active().filter(
            products__is_active=True, products__plans__is_active=True
        ).distinct()


class ProductQuerySet(CatalogQuerySet):
    def sellable(self):
        return self.active().filter(
            category__is_active=True, plans__is_active=True
        ).distinct()


class ProductPlanQuerySet(CatalogQuerySet):
    def sellable(self):
        return self.active().filter(
            product__is_active=True, product__category__is_active=True
        )


class CatalogRecord(models.Model):
    is_active = models.BooleanField("فعال", default=True, db_index=True)
    sort_order = models.PositiveIntegerField("ترتیب نمایش", default=0)
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("زمان ویرایش", auto_now=True)

    class Meta:
        abstract = True
        ordering = ("sort_order", "pk")


class Category(CatalogRecord):
    name = models.CharField("نام دسته‌بندی", max_length=150)
    slug = models.SlugField(
        "شناسه متنی", max_length=160, unique=True, allow_unicode=True
    )
    description = models.TextField("توضیحات", blank=True)

    objects = CategoryQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "دسته‌بندی"
        verbose_name_plural = "دسته‌بندی‌ها"

    def __str__(self):
        return self.name


class Product(CatalogRecord):
    category = models.ForeignKey(
        Category,
        verbose_name="دسته‌بندی",
        on_delete=models.PROTECT,
        related_name="products",
    )
    name = models.CharField("نام محصول", max_length=200)
    slug = models.SlugField(
        "شناسه متنی", max_length=220, unique=True, allow_unicode=True
    )
    description = models.TextField("توضیحات", blank=True)

    objects = ProductQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "محصول"
        verbose_name_plural = "محصولات"

    def __str__(self):
        return self.name


class ProductPlan(CatalogRecord):
    PRICE_UNIT = TOMAN_UNIT

    product = models.ForeignKey(
        Product,
        verbose_name="محصول",
        on_delete=models.PROTECT,
        related_name="plans",
    )
    name = models.CharField("نام پلن", max_length=150)
    price = models.DecimalField(
        f"قیمت ({PRICE_UNIT})",
        max_digits=12,
        decimal_places=0,
        validators=[MinValueValidator(Decimal("0"))],
    )
    duration_days = models.PositiveIntegerField(
        "مدت اشتراک (روز)", validators=[MinValueValidator(1)]
    )
    stars_price = models.PositiveIntegerField(
        "قیمت اختصاصی استارز (XTR)",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text="اختیاری؛ در صورت خالی‌بودن و فعال‌بودن نرخ تبدیل استارز در تنظیمات درگاه‌ها، خودکار از قیمت تومانی محاسبه می‌شود.",
    )
    activation_guide = models.TextField("راهنمای مشترک فعال‌سازی", blank=True)

    objects = ProductPlanQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "پلن محصول"
        verbose_name_plural = "پلن‌های محصول"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(price__gte=0), name="catalog_plan_price_nonnegative"
            ),
            models.CheckConstraint(
                condition=models.Q(duration_days__gte=1),
                name="catalog_plan_duration_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(stars_price__isnull=True) | models.Q(stars_price__gte=1),
                name="catalog_plan_stars_positive",
            ),
        ]

    def __str__(self):
        return f"{self.product.name} — {self.name}"


class StockKeyIdentity(models.Model):
    """Pin the stock key at first use so a misconfigured worker cannot create duplicate capacity."""

    digest = models.CharField(max_length=64, editable=False)

    class Meta:
        default_permissions = ()
        constraints = [models.CheckConstraint(condition=models.Q(pk=1), name="catalog_stock_single_key")]


class StockUnit(models.Model):
    class Status(models.TextChoices):
        AVAILABLE = "available", "آزاد"
        RESERVED = "reserved", "رزروشده"
        SOLD = "sold", "فروخته‌شده"
        ARCHIVED = "archived", "بایگانی‌شده"

    class Kind(models.TextChoices):
        CODE = "code", "کد"
        TEXT = "text", "متن اختصاصی"
        LINK = "link", "لینک خصوصی"

    plan = models.ForeignKey(ProductPlan, on_delete=models.PROTECT, related_name="stock_units", verbose_name="پلن")
    kind = models.CharField("نوع تحویل", max_length=8, choices=Kind)
    status = models.CharField("وضعیت", max_length=10, choices=Status, default=Status.AVAILABLE, editable=False)
    ciphertext = models.TextField(editable=False)
    fingerprint = models.CharField(max_length=64, editable=False)
    order = models.OneToOneField(
        "orders.Order", on_delete=models.PROTECT, related_name="stock_unit",
        null=True, blank=True, editable=False, verbose_name="سفارش",
    )

    class Meta:
        verbose_name = "واحد موجودی"
        verbose_name_plural = "واحدهای موجودی"
        indexes = [models.Index(fields=["plan", "status"], name="catalog_stock_plan_status")]
        constraints = [
            models.UniqueConstraint(fields=["fingerprint"], name="catalog_stock_fingerprint_unique"),
            models.CheckConstraint(
                condition=models.Q(status__in=["available", "archived"], order__isnull=True)
                | models.Q(status__in=["reserved", "sold"], order__isnull=False),
                name="catalog_stock_status_order",
            ),
        ]

    def __str__(self):
        return f"واحد {self.pk} — {self.get_status_display()}"


class StorefrontSettings(models.Model):
    """Singleton database configuration for live storefront branding and contact links."""

    store_name = models.CharField(
        "نام فروشگاه",
        max_length=150,
        blank=True,
        help_text="در صورت خالی‌بودن، نام پیش‌فرض تنظیمات محیط اجرا نمایش داده می‌شود.",
    )
    tagline = models.CharField(
        "زیرعنوان ویترین",
        max_length=250,
        blank=True,
        help_text=f"پیش‌فرض: {DEFAULT_STOREFRONT_TAGLINE}",
    )
    welcome_note = models.TextField(
        "متن خوش‌آمد و راهنمای صفحهٔ اول",
        max_length=1000,
        blank=True,
        help_text=f"پیش‌فرض: {DEFAULT_STOREFRONT_WELCOME}",
    )
    empty_catalog_message = models.CharField(
        "پیام نبود محصول فعال",
        max_length=250,
        blank=True,
        help_text=f"پیش‌فرض: {DEFAULT_EMPTY_CATALOG_MESSAGE}",
    )
    website_url = models.CharField(
        "نشانی سایت فروشگاه",
        max_length=500,
        blank=True,
        help_text="نشانی کامل HTTPS برای نمایش دکمهٔ «🌐 سایت فروشگاه» (اختیاری).",
    )
    support_url = models.CharField(
        "نشانی پشتیبانی تلگرام",
        max_length=250,
        blank=True,
        help_text="لینک مستقیم گفت‌وگو به شکل https://t.me/Username برای دکمهٔ «💬 پشتیبانی» (اختیاری).",
    )
    featured_products_limit = models.PositiveSmallIntegerField(
        "تعداد محصولات ویژه در صفحهٔ اول",
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(8)],
        help_text="بین ۱ تا ۸ محصول اول مستقیماً در صفحهٔ خانهٔ ربات نمایش داده می‌شوند.",
    )
    store_credit_enabled = models.BooleanField(
        "نمایش اعتبار کیف‌پول در حساب مشتری",
        default=False,
        help_text="با فعال‌سازی، ماندهٔ قطعی تومانی مشتری در بخش «👤 حساب من» نمایش داده می‌شود.",
    )
    support_tickets_enabled = models.BooleanField(
        "فعال‌بودن سیستم تیکت پشتیبانی دوطرفه",
        default=False,
        db_default=False,
        help_text="با فعال‌سازی، مشتری می‌تواند از داخل ربات تیکت پشتیبانی ثبت کند و پاسخ کارشناسان را در تلگرام بگیرد.",
    )
    updated_at = models.DateTimeField("زمان ویرایش", auto_now=True)

    class Meta:
        verbose_name = "تنظیمات ویترین فروشگاه"
        verbose_name_plural = "تنظیمات ویترین فروشگاه"
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="catalog_storefront_singleton"),
            models.CheckConstraint(
                condition=models.Q(featured_products_limit__gte=1, featured_products_limit__lte=8),
                name="catalog_storefront_featured_limit_range",
            ),
        ]

    def clean(self):
        super().clean()
        self.pk = 1
        self.store_name = (self.store_name or "").strip()
        self.tagline = (self.tagline or "").strip()
        self.welcome_note = (self.welcome_note or "").strip()
        self.empty_catalog_message = (self.empty_catalog_message or "").strip()
        self.website_url = (self.website_url or "").strip()
        self.support_url = (self.support_url or "").strip()
        errors = {}
        if self.website_url and not is_valid_https_url(self.website_url):
            errors["website_url"] = "نشانی سایت باید یک لینک معتبر با پیشوند https:// باشد."
        if self.support_url and not is_valid_telegram_support_url(self.support_url):
            errors["support_url"] = "نشانی پشتیبانی باید لینک مستقیم گفت‌وگوی تلگرام به شکل https://t.me/Username باشد."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.pk = 1
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.store_name.strip() or "تنظیمات ویترین فروشگاه"


class StorefrontButton(CatalogRecord):
    """Dynamic home-menu buttons managed from Django admin without restarting the bot."""

    class Kind(models.TextChoices):
        PAGE = "page", "صفحهٔ متنی داخل ربات"
        URL = "url", "لینک وب یا کانال (HTTPS)"
        CATEGORY = "category", "میانبر دسته‌بندی کاتالوگ"

    label = models.CharField(
        "عنوان دکمه",
        max_length=80,
        help_text="متنی که روی دکمه در صفحهٔ اول ربات نمایش داده می‌شود (مثلاً: 📖 راهنمای خرید).",
    )
    kind = models.CharField("نوع عملکرد دکمه", max_length=16, choices=Kind, default=Kind.PAGE)
    row = models.PositiveSmallIntegerField(
        "شمارهٔ ردیف",
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
        help_text="دکمه‌های هم‌ردیف (حداکثر ۲ دکمه در هر سطر) کنار یکدیگر چیده می‌شوند.",
    )
    body = models.TextField(
        "متن صفحه در ربات",
        max_length=3500,
        blank=True,
        help_text="ویژهٔ نوع «صفحهٔ متنی داخل ربات».",
    )
    url = models.CharField(
        "لینک مقصد (HTTPS)",
        max_length=500,
        blank=True,
        help_text="ویژهٔ نوع «لینک وب یا کانال»؛ باید با https:// شروع شود.",
    )
    category = models.ForeignKey(
        Category,
        verbose_name="دسته‌بندی مقصد",
        on_delete=models.PROTECT,
        related_name="storefront_buttons",
        null=True,
        blank=True,
        help_text="ویژهٔ نوع «میانبر دسته‌بندی کاتالوگ».",
    )

    objects = CatalogQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        ordering = ("row", "sort_order", "pk")
        verbose_name = "دکمهٔ سفارشی ویترین"
        verbose_name_plural = "دکمه‌های سفارشی ویترین"
        constraints = [
            models.CheckConstraint(condition=models.Q(label__regex=r"\S"), name="catalog_button_label_present"),
            models.CheckConstraint(condition=models.Q(row__gte=1, row__lte=20), name="catalog_button_row_range"),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="page", body__regex=r"\S", url="", category__isnull=True)
                    | models.Q(kind="url", url__regex=r"^https://\S+$", body="", category__isnull=True)
                    | models.Q(kind="category", category__isnull=False, url="", body="")
                ),
                name="catalog_button_target_matches_kind",
            ),
        ]

    def clean(self):
        super().clean()
        self.label = (self.label or "").strip()
        self.body = (self.body or "").strip()
        self.url = (self.url or "").strip()
        errors = {}
        if not self.label:
            errors["label"] = "عنوان دکمه نمی‌تواند خالی باشد."
        if self.kind == self.Kind.PAGE:
            self.url = ""
            self.category = None
            if not self.body:
                errors["body"] = "برای دکمهٔ متنی، متن صفحه در ربات را وارد کنید."
        elif self.kind == self.Kind.URL:
            self.body = ""
            self.category = None
            if not is_valid_https_url(self.url):
                errors["url"] = "یک لینک معتبر با پیشوند https:// وارد کنید."
        elif self.kind == self.Kind.CATEGORY:
            self.url = ""
            self.body = ""
            if self.category_id is None:
                errors["category"] = "دسته‌بندی مقصد را انتخاب کنید."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.label


class DiscountCodeQuerySet(CatalogQuerySet):
    def usable_now(self, now=None):
        current = timezone.now() if now is None else now
        return self.active().filter(
            models.Q(starts_at__isnull=True) | models.Q(starts_at__lte=current),
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=current),
        )


class DiscountCode(CatalogRecord):
    """Database-managed promotional coupon shared by admin, reservations, and wallet checkout."""

    class Kind(models.TextChoices):
        PERCENT = "percent", "درصدی"
        FIXED = "fixed", "مبلغ ثابت (تومان)"

    code = models.CharField(
        "کد تخفیف",
        max_length=40,
        unique=True,
        help_text="۳ تا ۴۰ نویسه شامل حروف انگلیسی، ارقام، خط تیره (-) یا زیرخط (_).",
    )
    description = models.CharField(
        "توضیح داخلی",
        max_length=250,
        blank=True,
        help_text="یادداشت مدیریتی دربارهٔ کمپین یا علت صدور کد (برای مشتری نمایش داده نمی‌شود).",
    )
    kind = models.CharField("نوع تخفیف", max_length=16, choices=Kind, default=Kind.PERCENT)
    value = models.DecimalField(
        "مقدار تخفیف",
        max_digits=12,
        decimal_places=0,
        validators=[MinValueValidator(Decimal("1"))],
        help_text="برای نوع درصدی عددی بین ۱ تا ۱۰۰ و برای مبلغ ثابت، مبلغ به تومان.",
    )
    max_discount_amount = models.DecimalField(
        f"سقف مبلغ تخفیف ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("1"))],
        help_text="اختیاری؛ فقط برای کدهای درصدی جهت محدودکردن حداکثر تخفیف به تومان.",
    )
    min_order_amount = models.DecimalField(
        f"حداقل قیمت پلن ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="کد فقط روی پلن‌هایی با قیمت پایه مساوی یا بیشتر از این مبلغ قابل اعمال است.",
    )
    max_total_uses = models.PositiveIntegerField(
        "سقف کل دفعات استفاده",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text="در صورت خالی‌بودن، محدودیت تعداد کل ندارد.",
    )
    max_uses_per_customer = models.PositiveIntegerField(
        "سقف استفادهٔ هر مشتری",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text="در صورت خالی‌بودن، هر مشتری به تعداد نامحدود (تا سقف کل) می‌تواند استفاده کند.",
    )
    first_purchase_only = models.BooleanField(
        "فقط برای خرید اول مشتری",
        default=False,
        help_text="در صورت فعال‌بودن، فقط مشتریانی که سفارش تأییدشده یا رزرو فعالی ندارند مجازند.",
    )
    starts_at = models.DateTimeField("زمان شروع اعتبار", null=True, blank=True)
    expires_at = models.DateTimeField("زمان پایان اعتبار", null=True, blank=True)
    category = models.ForeignKey(
        Category,
        verbose_name="محدود به دسته‌بندی",
        on_delete=models.PROTECT,
        related_name="discount_codes",
        null=True,
        blank=True,
    )
    product = models.ForeignKey(
        Product,
        verbose_name="محدود به محصول",
        on_delete=models.PROTECT,
        related_name="discount_codes",
        null=True,
        blank=True,
    )
    plan = models.ForeignKey(
        ProductPlan,
        verbose_name="محدود به پلن",
        on_delete=models.PROTECT,
        related_name="discount_codes",
        null=True,
        blank=True,
    )
    allowed_customer = models.ForeignKey(
        "orders.Customer",
        verbose_name="محدود به مشتری اختصاصی",
        on_delete=models.PROTECT,
        related_name="personal_discount_codes",
        null=True,
        blank=True,
    )

    objects = DiscountCodeQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "کد تخفیف"
        verbose_name_plural = "کدهای تخفیف"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(code__regex=DISCOUNT_CODE_REGEX),
                name="catalog_discount_code_format",
            ),
            models.CheckConstraint(
                condition=models.Q(min_order_amount__gte=0),
                name="catalog_discount_min_amount_nonneg",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(kind="percent", value__gte=1, value__lte=100)
                        & (models.Q(max_discount_amount__isnull=True) | models.Q(max_discount_amount__gte=1))
                    )
                    | models.Q(kind="fixed", value__gte=1, max_discount_amount__isnull=True)
                ),
                name="catalog_discount_value_by_kind",
            ),
            models.CheckConstraint(
                condition=(
                    (models.Q(max_total_uses__isnull=True) | models.Q(max_total_uses__gte=1))
                    & (models.Q(max_uses_per_customer__isnull=True) | models.Q(max_uses_per_customer__gte=1))
                ),
                name="catalog_discount_usage_limits_pos",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(starts_at__isnull=True)
                    | models.Q(expires_at__isnull=True)
                    | models.Q(expires_at__gt=models.F("starts_at"))
                ),
                name="catalog_discount_valid_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(category__isnull=True, product__isnull=True)
                    | models.Q(category__isnull=True, plan__isnull=True)
                    | models.Q(product__isnull=True, plan__isnull=True)
                ),
                name="catalog_discount_single_catalog_scope",
            ),
        ]

    def clean(self):
        super().clean()
        self.code = normalize_discount_code(self.code)
        self.description = " ".join((self.description or "").split())
        errors = {}
        if not _DISCOUNT_CODE_PATTERN.fullmatch(self.code):
            errors["code"] = "کد تخفیف باید ۳ تا ۴۰ نویسه از حروف انگلیسی، ارقام، خط تیره (-) یا زیرخط (_) باشد."
        if self.kind == self.Kind.PERCENT:
            if self.value is not None and not (Decimal("1") <= self.value <= Decimal("100")):
                errors["value"] = "درصد تخفیف باید عددی صحیح بین ۱ تا ۱۰۰ باشد."
        elif self.kind == self.Kind.FIXED:
            self.max_discount_amount = None
            if self.value is not None and self.value < Decimal("1"):
                errors["value"] = "مبلغ تخفیف ثابت باید حداقل ۱ تومان باشد."
        if self.starts_at and self.expires_at and self.expires_at <= self.starts_at:
            errors["expires_at"] = "زمان پایان اعتبار باید پس از زمان شروع اعتبار باشد."
        scopes_selected = sum(bool(x) for x in (self.category_id, self.product_id, self.plan_id))
        if scopes_selected > 1:
            errors["plan"] = "حداکثر یکی از محدودیت‌های دسته‌بندی، محصول یا پلن قابل انتخاب است."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.code
