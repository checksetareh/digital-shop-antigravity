from decimal import Decimal
import re

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .validators import (
    extract_public_username_from_join_url,
    is_valid_https_url,
    is_valid_telegram_chat_reference,
    is_valid_telegram_join_url,
    is_valid_telegram_support_url,
    normalize_telegram_chat_reference,
    normalize_telegram_join_url,
)


TOMAN_UNIT = "تومان"
USD_CENTS_UNIT = "سنت دلار"
USD_DISPLAY_UNIT = "دلار"
DEFAULT_STOREFRONT_TAGLINE = "اشتراک‌های هوش مصنوعی و محصولات دیجیتال"
DEFAULT_STOREFRONT_WELCOME = "برای دیدن قیمت و مدت، محصول دلخواهت را انتخاب کن."
DEFAULT_EMPTY_CATALOG_MESSAGE = "فعلاً محصولی برای نمایش نداریم"
DEFAULT_CUSTOMER_INPUT_PROMPT = "لطفاً ایمیل، آیدی یا مشخصات اکانت خود را جهت فعال‌سازی وارد کنید:"
DEFAULT_FORCED_JOIN_MESSAGE = (
    "برای استفاده از امکانات ربات، ابتدا در کانال‌ها و گروه‌های زیر عضو شوید "
    "و سپس دکمهٔ «✅ عضو شدم / بررسی عضویت» را بزنید."
)
DEFAULT_BULK_PRESET_QUANTITIES = "1, 3, 5, 10"
DEFAULT_BULK_MAX_QUANTITY = 100
MAX_BULK_ORDER_LIMIT = 500
DEFAULT_RENEWAL_DAYS_BEFORE = 3
MAX_RENEWAL_DAYS_BEFORE = 30
DEFAULT_MAX_ACTIVE_RESERVATIONS = 3
MAX_ACTIVE_RESERVATIONS_LIMIT = 20
DEFAULT_BOT_RATE_LIMIT_PER_WINDOW = 20
DEFAULT_MAINTENANCE_MESSAGE = (
    "🛠️ ربات هم‌اکنون در حال بروزرسانی فنی است و تا دقایقی دیگر فعال می‌شود. از شکیبایی شما سپاسگزاریم."
)
DEFAULT_SALES_PAUSE_MESSAGE = (
    "⏸️ ثبت سفارش و شارژ جدید موقتاً به دلیل بروزرسانی انبار و قیمت‌ها متوقف است. لطفاً دقایقی دیگر مراجعه فرمایید."
)
DEFAULT_SUPPORT_FAQ_INTRO = (
    "💡 پیش از ثبت تیکت، لطفاً سؤالات پرتکرار زیر را بررسی کنید؛ "
    "پاسخ بسیاری از مشکلات رایج در لحظه در همین بخش قرار دارد:"
)
DEFAULT_SUPPORT_FAQ_MAX_ITEMS = 8
MAX_SUPPORT_FAQ_ITEMS_LIMIT = 25
_DISCOUNT_CODE_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_DISCOUNT_CODE_STRIP = " \t\r\n\v\f\u00a0\u200c"
DISCOUNT_CODE_REGEX = r"^[A-Z0-9_-]{3,40}$"
_DISCOUNT_CODE_PATTERN = re.compile(DISCOUNT_CODE_REGEX)


def parse_bulk_preset_quantities(
    raw: str | None,
    *,
    max_quantity: int = DEFAULT_BULK_MAX_QUANTITY,
    strict: bool = False,
) -> tuple[int, ...]:
    cap = max(1, min(int(max_quantity or DEFAULT_BULK_MAX_QUANTITY), MAX_BULK_ORDER_LIMIT))
    normalized = (raw or "").translate(_DISCOUNT_CODE_DIGITS).strip()
    if not normalized:
        if strict:
            raise ValidationError("حداقل یک عدد پیشنهادی برای انتخاب تعداد وارد کنید (مثلاً: 1, 3, 5, 10).")
        return tuple(n for n in (1, 3, 5, 10) if n <= cap) or (1,)

    tokens = [tok for tok in re.split(r"[,،\s]+", normalized) if tok]
    parsed: set[int] = {1}
    for tok in tokens:
        if not tok.isascii() or not tok.isdecimal():
            if strict:
                raise ValidationError(f"مقدار «{tok}» عدد صحیح مثبت معتبری نیست.")
            continue
        val = int(tok)
        if not 1 <= val <= cap:
            if strict:
                raise ValidationError(
                    f"عدد پیشنهادی {val} باید بین ۱ تا سقف مجاز سفارش ({cap}) باشد."
                )
            continue
        parsed.add(val)

    ordered = tuple(sorted(parsed))
    if strict and len(ordered) > 8:
        raise ValidationError("حداکثر ۸ دکمهٔ آماده برای تعداد قابل تعریف است.")
    return ordered[:8]


def format_bulk_preset_quantities(nums: tuple[int, ...] | list[int]) -> str:
    return ", ".join(str(int(n)) for n in nums)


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
            models.Q(
                products__is_active=True,
                products__plans__is_active=True,
                products__plans__supplier_provider__isnull=True,
            )
            | models.Q(
                products__is_active=True,
                products__plans__is_active=True,
                products__plans__supplier_provider__is_active=True,
            )
        ).distinct()


class ProductQuerySet(CatalogQuerySet):
    def sellable(self):
        return self.active().filter(category__is_active=True).filter(
            models.Q(plans__is_active=True, plans__supplier_provider__isnull=True)
            | models.Q(plans__is_active=True, plans__supplier_provider__is_active=True)
        ).distinct()


class ProductPlanQuerySet(CatalogQuerySet):
    def sellable(self):
        return self.active().filter(
            product__is_active=True, product__category__is_active=True
        ).exclude(
            models.Exists(
                SupplierProvider.objects.filter(
                    pk=models.OuterRef("supplier_provider_id"),
                    is_active=False,
                )
            )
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
    banner_image = models.ImageField(
        "تصویر / بنر اختصاصی محصول (آپلود فایل — اختیاری)",
        upload_to="products/banners/%Y/%m/",
        max_length=255,
        blank=True,
        null=True,
        help_text="اختیاری؛ تصویر یا بنر اختصاصی محصول برای نمایش در ویترین ربات تلگرام (حداکثر ۸ مگابایت).",
    )
    banner_url = models.CharField(
        "لینک مستقیم تصویر/بنر محصول (HTTPS — اختیاری)",
        max_length=500,
        blank=True,
        default="",
        db_default="",
        help_text="اختیاری؛ در صورتی که فایل آپلود نکرده‌اید می‌توانید لینک مستقیم HTTPS تصویر محصول را وارد کنید.",
    )
    telegram_banner_file_id = models.CharField(
        "شناسهٔ تصویر تلگرام (ثبت‌شده از ربات)",
        max_length=255,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    require_terms_acceptance = models.BooleanField(
        "الزام تأیید قوانین اکانت پیش از خرید (اختیاری — ویژه اکانت‌های حساس)",
        default=False,
        db_default=False,
        help_text=(
            "فقط برای اکانت‌های حساس فعال کنید؛ در صورت فعال‌بودن، پیش از نمایش دکمه‌های پرداخت، "
            "قوانین زیر به مشتری نمایش داده می‌شود و تا دکمهٔ تأیید را نزند درگاه پرداخت باز نمی‌شود."
        ),
    )
    account_terms_text = models.TextField(
        "متن قوانین مهم استفاده از اکانت (نمایش پیش از خرید)",
        max_length=1200,
        blank=True,
        default="",
        db_default="",
        help_text="نمونه: «تغییر رمز، ایمیل یا پروفایل اکانت اشتراکی باعث ابطال فوری گارانتی می‌شود.»",
    )

    objects = ProductQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "محصول"
        verbose_name_plural = "محصولات"

    @property
    def has_banner(self) -> bool:
        return bool(
            self.banner_image
            or (self.telegram_banner_file_id or "").strip()
            or (self.banner_url or "").strip()
        )

    @property
    def effective_account_terms(self) -> str:
        return (self.account_terms_text or "").strip()

    @property
    def requires_pre_purchase_terms(self) -> bool:
        return bool(self.require_terms_acceptance and self.effective_account_terms)

    def clean(self):
        super().clean()
        self.banner_url = (self.banner_url or "").strip()
        self.telegram_banner_file_id = (self.telegram_banner_file_id or "").strip()
        self.account_terms_text = (self.account_terms_text or "").strip()
        if self.banner_url and not is_valid_https_url(self.banner_url):
            raise ValidationError({"banner_url": "لینک تصویر بنر باید یک نشانی معتبر با پیشوند https:// باشد."})
        if self.banner_image and getattr(self.banner_image, "size", 0) > 8 * 1024 * 1024:
            raise ValidationError({"banner_image": "حجم تصویر بنر محصول نباید بیشتر از ۸ مگابایت باشد."})
        if self.require_terms_acceptance and not self.account_terms_text:
            raise ValidationError(
                {
                    "account_terms_text": (
                        "هنگام فعال‌سازی «الزام تأیید قوانین اکانت پیش از خرید»، وارد کردن متن قوانین الزامی است."
                    )
                }
            )

    def __str__(self):
        return self.name


class SupplierProvider(CatalogRecord):
    """External Telegram bot / upstream API supplier configuration for automated reselling."""

    class AuthScheme(models.TextChoices):
        BEARER = "bearer", "هدر Authorization: Bearer <TOKEN>"
        X_API_KEY = "x_api_key", "هدر X-API-Key: <TOKEN>"
        TOKEN_HEADER = "token_header", "هدر Authorization: Token <TOKEN>"
        BODY_KEY = "body_key", "ارسال کلید در بدنهٔ درخواست (api_key / key)"

    class HealthStatus(models.TextChoices):
        UNKNOWN = "unknown", "بررسی‌نشده"
        OK = "ok", "متصل و آماده"
        ERROR = "error", "خطا در اتصال"

    name = models.CharField("نام تأمین‌کننده / ربات مرجع", max_length=150)
    slug = models.SlugField("شناسه متنی", max_length=160, unique=True, allow_unicode=True)
    bot_username = models.CharField(
        "یوزرنیم ربات تلگرام مرجع (اختیاری)",
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text="اختیاری؛ مانند @UpstreamShopBot جهت مستندسازی و دسترسی سریع مدیر.",
    )
    adapter_key = models.CharField(
        "نوع آداپتور / پروتکل API",
        max_length=48,
        default="generic_json_rest",
        db_default="generic_json_rest",
        help_text="آداپتور ارتباطی با API تأمین‌کننده (قابل توسعه برای هر ربات جدید).",
    )
    base_url = models.CharField(
        "نشانی پایهٔ API تأمین‌کننده (HTTPS)",
        max_length=500,
        blank=True,
        default="",
        db_default="",
        help_text="نشانی کامل HTTPS وب‌سرویس ربات تأمین‌کننده؛ مانند https://api.supplierbot.example/v1",
    )
    auth_scheme = models.CharField(
        "روش ارسال کلید احراز هویت",
        max_length=24,
        choices=AuthScheme,
        default=AuthScheme.BEARER,
        db_default="bearer",
    )
    api_key_ciphertext = models.TextField(
        "کلید رمزنگاری‌شدهٔ API",
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    api_key_hint = models.CharField(
        "نمای کلید API",
        max_length=24,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    timeout_seconds = models.PositiveSmallIntegerField(
        "مهلت پاسخ‌گویی API (ثانیه)",
        default=15,
        db_default=15,
        validators=[MinValueValidator(3), MaxValueValidator(60)],
    )
    max_auto_retries = models.PositiveSmallIntegerField(
        "حداکثر تلاش مجدد خودکار در خطاهای موقت",
        default=3,
        db_default=3,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
    )
    fallback_to_manual_on_error = models.BooleanField(
        "انتقال خودکار به صف اپراتور (/manual) در صورت خطای API",
        default=True,
        db_default=True,
        help_text=(
            "در صورت فعال‌بودن، اگر API ربات تأمین‌کننده قطع باشد یا شارژ حساب شما نزد تأمین‌کننده کافی نباشد، "
            "سفارش پرداخت‌شدهٔ مشتری گم نمی‌شود و به صف تحویل دستی اپراتور منتقل می‌گردد."
        ),
    )
    adapter_config = models.JSONField(
        "تنظیمات سفارشی آداپتور (JSON)",
        default=dict,
        blank=True,
        help_text=(
            "اختیاری؛ مانند {\"balance_path\": \"/balance\", \"order_path\": \"/orders\", "
            "\"delivery_fields\": [\"data.code\"]}."
        ),
    )
    last_known_balance = models.DecimalField(
        "آخرین موجودی استعلام‌شده",
        max_digits=18,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
    )
    balance_currency = models.CharField(
        "واحد مالی تأمین‌کننده",
        max_length=24,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    last_health_status = models.CharField(
        "وضعیت آخرین بررسی اتصال",
        max_length=16,
        choices=HealthStatus,
        default=HealthStatus.UNKNOWN,
        db_default="unknown",
        editable=False,
    )
    last_health_message = models.CharField(
        "پیام آخرین بررسی اتصال",
        max_length=300,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    last_checked_at = models.DateTimeField("زمان آخرین بررسی اتصال", null=True, blank=True, editable=False)

    objects = CatalogQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "تأمین‌کنندهٔ API (فروش مجدد)"
        verbose_name_plural = "تأمین‌کنندگان API (فروش مجدد)"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(timeout_seconds__gte=3, timeout_seconds__lte=60),
                name="catalog_supplier_timeout_range",
            ),
            models.CheckConstraint(
                condition=models.Q(max_auto_retries__gte=1, max_auto_retries__lte=10),
                name="catalog_supplier_retries_range",
            ),
        ]

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key_ciphertext)

    def set_api_key(self, raw_key: str) -> None:
        from .stock_crypto import mask_api_key_hint, seal_supplier_secret

        cleaned = (raw_key or "").strip()
        if not cleaned:
            self.api_key_ciphertext = ""
            self.api_key_hint = ""
            return
        self.api_key_ciphertext = seal_supplier_secret(cleaned)
        self.api_key_hint = mask_api_key_hint(cleaned)

    def get_api_key(self) -> str:
        from .stock_crypto import open_supplier_secret

        return open_supplier_secret(self.api_key_ciphertext)

    def clean(self):
        from orders.supplier_adapters import get_supplier_adapter, validate_supplier_https_base_url

        super().clean()
        self.name = " ".join((self.name or "").split())
        self.adapter_key = (self.adapter_key or "").strip()
        self.base_url = (self.base_url or "").strip().rstrip("/")
        raw_bot = (self.bot_username or "").strip()
        if raw_bot.startswith("https://t.me/"):
            raw_bot = "@" + raw_bot[len("https://t.me/"):].strip("/")
        elif raw_bot and not raw_bot.startswith("@"):
            raw_bot = "@" + raw_bot
        self.bot_username = raw_bot
        if self.adapter_config in (None, ""):
            self.adapter_config = {}

        errors = {}
        if not self.name:
            errors["name"] = "نام تأمین‌کننده الزامی است."
        if self.bot_username and not re.fullmatch(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$", self.bot_username):
            errors["bot_username"] = "یوزرنیم ربات باید معتبر باشد (مانند @SupplierBot)."

        adapter = get_supplier_adapter(self.adapter_key)
        if adapter is None:
            errors["adapter_key"] = "نوع آداپتور انتخاب‌شده معتبر نیست."
        elif adapter.requires_base_url:
            try:
                self.base_url = validate_supplier_https_base_url(self.base_url)
            except ValidationError as exc:
                errors["base_url"] = " ".join(exc.messages)
        elif self.base_url:
            try:
                self.base_url = validate_supplier_https_base_url(self.base_url)
            except ValidationError as exc:
                errors["base_url"] = " ".join(exc.messages)

        if not isinstance(self.adapter_config, dict):
            errors["adapter_config"] = "تنظیمات سفارشی آداپتور باید یک شیء JSON (مانند {}) باشد."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        suffix = f" ({self.bot_username})" if self.bot_username else ""
        return f"{self.name}{suffix}"


class ProductPlan(CatalogRecord):
    PRICE_UNIT = TOMAN_UNIT

    product = models.ForeignKey(
        Product,
        verbose_name="محصول",
        on_delete=models.PROTECT,
        related_name="plans",
    )
    name = models.CharField("نام پلن", max_length=150)
    usd_price = models.DecimalField(
        f"قیمت پایه به {USD_DISPLAY_UNIT} ($ USD)",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text=(
            "در صورت ثبت قیمت دلاری (مثلاً 4.99 یا 10)، پرداخت‌های کریپتو و کیف‌پول دلاری دقیقاً با همین مبلغ دلاری انجام می‌شوند "
            "و قیمت تومانی پلن به‌طور خودکار بر اساس «نرخ لحظه‌ای دلار × ضریب درصدی پنل» (مثلاً ۱۰۵٪ یا ۱۱۰٪) محاسبه می‌گردد."
        ),
    )
    price = models.DecimalField(
        f"قیمت ({PRICE_UNIT})",
        max_digits=12,
        decimal_places=0,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="اگر قیمت پایهٔ دلاری بالا ثبت شود، قیمت تومانی در فروشگاه به‌صورت لحظه‌ای از نرخ دلار محاسبه می‌شود.",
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
    manual_fulfillment = models.BooleanField(
        "تحویل دستی توسط اپراتور (بدون نیاز به انبار کد)",
        default=False,
        db_default=False,
        help_text=(
            "با فعال‌سازی، این پلن نیازی به ثبت «واحد موجودی» ندارد و پس از پرداخت مشتری، سفارش در صف «انجام توسط اپراتور» "
            "در پنل وب و ربات قرار می‌گیرد."
        ),
    )
    requires_customer_input = models.BooleanField(
        "دریافت اطلاعات اکانت از مشتری هنگام خرید",
        default=False,
        db_default=False,
        help_text=(
            "با فعال‌سازی، ربات پیش از پرداخت از مشتری می‌خواهد مشخصات اکانت خود (مانند ایمیل، نام کاربری یا شماره) را وارد کند."
        ),
    )
    customer_input_prompt = models.CharField(
        "متن درخواستی از مشتری هنگام خرید",
        max_length=300,
        blank=True,
        default="",
        db_default="",
        help_text=(
            f"اختیاری؛ راهنمایی که هنگام دریافت اطلاعات به مشتری نمایش داده می‌شود (پیش‌فرض: {DEFAULT_CUSTOMER_INPUT_PROMPT})."
        ),
    )
    supplier_provider = models.ForeignKey(
        SupplierProvider,
        verbose_name="تأمین‌کنندهٔ API خارجی (فروش مجدد / Resell)",
        on_delete=models.PROTECT,
        related_name="plans",
        null=True,
        blank=True,
        help_text="در صورت انتخاب، این پلن نیازی به انبار کد داخلی ندارد و پس از پرداخت مشتری به‌طور خودکار از API این تأمین‌کننده خریداری و تحویل می‌شود.",
    )
    supplier_service_id = models.CharField(
        "شناسهٔ سرویس / محصول در API تأمین‌کننده",
        max_length=160,
        blank=True,
        default="",
        db_default="",
        help_text="کد یا شناسهٔ دقیق محصول در ربات/پنل تأمین‌کننده (هنگام انتخاب تأمین‌کننده الزامی است).",
    )
    supplier_cost_price = models.DecimalField(
        f"قیمت خرید از تأمین‌کننده ({PRICE_UNIT})",
        max_digits=12,
        decimal_places=0,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="اختیاری؛ جهت ثبت بهای تمام‌شده و محاسبهٔ سود ناخالص فروش مجدد در پنل.",
    )
    supplier_extra_params = models.JSONField(
        "پارامترهای اضافی ثابت ارسالی به API",
        default=dict,
        blank=True,
        help_text="اختیاری؛ پارامترهای ثابتی که برای این پلن به درخواست ثبت سفارش API اضافه می‌شوند (مانند {\"region\": \"TR\"}).",
    )

    objects = ProductPlanQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        verbose_name = "پلن محصول"
        verbose_name_plural = "پلن‌های محصول"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(price__gte=0), name="catalog_plan_price_nonnegative"
            ),
            models.CheckConstraint(
                condition=models.Q(usd_price__isnull=True) | models.Q(usd_price__gte=0),
                name="catalog_plan_usd_price_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(duration_days__gte=1),
                name="catalog_plan_duration_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(stars_price__isnull=True) | models.Q(stars_price__gte=1),
                name="catalog_plan_stars_positive",
            ),
            models.CheckConstraint(
                condition=~models.Q(
                    requires_customer_input=True,
                    manual_fulfillment=False,
                    supplier_provider__isnull=True,
                ),
                name="catalog_plan_input_requires_non_stock_mode",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(supplier_provider__isnull=True, supplier_service_id="")
                    | models.Q(
                        supplier_provider__isnull=False,
                        supplier_service_id__regex=r"\S",
                        manual_fulfillment=False,
                    )
                ),
                name="catalog_plan_supplier_service_consistent",
            ),
            models.CheckConstraint(
                condition=models.Q(supplier_cost_price__isnull=True) | models.Q(supplier_cost_price__gte=0),
                name="catalog_plan_supplier_cost_nonnegative",
            ),
        ]

    @property
    def is_supplier_fulfillment(self) -> bool:
        return bool(self.supplier_provider_id)

    @property
    def is_on_demand_fulfillment(self) -> bool:
        return bool(self.manual_fulfillment or self.supplier_provider_id)

    @property
    def effective_customer_input_prompt(self) -> str:
        return (self.customer_input_prompt or "").strip() or DEFAULT_CUSTOMER_INPUT_PROMPT

    def clean(self):
        super().clean()
        self.customer_input_prompt = " ".join((self.customer_input_prompt or "").split())
        self.supplier_service_id = (self.supplier_service_id or "").strip()
        if self.supplier_extra_params in (None, ""):
            self.supplier_extra_params = {}
        errors = {}
        if not isinstance(self.supplier_extra_params, dict):
            errors["supplier_extra_params"] = "پارامترهای اضافی API باید یک شیء JSON معتبر (مانند {}) باشد."
        if self.supplier_provider_id:
            self.manual_fulfillment = False
            if not self.supplier_service_id:
                errors["supplier_service_id"] = "برای پلن متصل به تأمین‌کنندهٔ API، وارد کردن شناسهٔ سرویس الزامی است."
        else:
            self.supplier_service_id = ""
            if self.requires_customer_input:
                self.manual_fulfillment = True
        if errors:
            raise ValidationError(errors)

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
    order = models.ForeignKey(
        "orders.Order", on_delete=models.PROTECT, related_name="stock_units",
        null=True, blank=True, editable=False, verbose_name="سفارش",
    )

    class Meta:
        verbose_name = "واحد موجودی"
        verbose_name_plural = "واحدهای موجودی"
        indexes = [
            models.Index(fields=["plan", "status"], name="catalog_stock_plan_status"),
            models.Index(fields=["order", "status"], name="catalog_stock_order_status"),
        ]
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
    forced_join_enabled = models.BooleanField(
        "فعال‌بودن عضویت اجباری کانال و گروه",
        default=True,
        db_default=True,
        help_text="در صورت فعال‌بودن و وجود حداقل یک کانال یا گروه فعال در فهرست عضویت اجباری، کاربران پیش از استفاده از ربات باید عضو آن‌ها شوند.",
    )
    forced_join_message = models.TextField(
        "متن پیام عضویت اجباری",
        max_length=1000,
        blank=True,
        default="",
        help_text=f"اختیاری؛ پیش‌فرض: {DEFAULT_FORCED_JOIN_MESSAGE}",
    )
    bulk_purchase_enabled = models.BooleanField(
        "فعال‌بودن خرید تعدادی در یک سفارش واحد (Bulk Quantity)",
        default=True,
        db_default=True,
        help_text="با فعال‌سازی، مشتری می‌تواند چند عدد از یک محصول/پلن را یک‌جا انتخاب و در یک تراکنش پرداخت کند (تحویل فایل txt برای بیش از ۱ عدد).",
    )
    bulk_preset_quantities = models.CharField(
        "اعداد ثابت انتخاب سریع تعداد",
        max_length=120,
        default=DEFAULT_BULK_PRESET_QUANTITIES,
        db_default="1, 3, 5, 10",
        help_text="اعداد صحیح مثبت با جداکنندهٔ کاما (مثلاً: 1, 3, 5, 10). عدد ۱ همیشه خودکار در فهرست قرار دارد.",
    )
    bulk_custom_quantity_enabled = models.BooleanField(
        "امکان ثبت عدد دلخواه به صورت تایپ توسط کاربر",
        default=True,
        db_default=True,
        help_text="در صورت فعال‌بودن، مشتری علاوه بر دکمه‌های ثابت می‌تواند تعداد دلخواه خود را تایپ کند.",
    )
    bulk_max_quantity = models.PositiveSmallIntegerField(
        "حداکثر تعداد مجاز در یک سفارش",
        default=DEFAULT_BULK_MAX_QUANTITY,
        db_default=100,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_BULK_ORDER_LIMIT)],
        help_text="سقف تعداد مجاز برای خرید یک‌جا در یک سفارش واحد (بین ۱ تا ۵۰۰ عدد).",
    )
    renewal_reminders_enabled = models.BooleanField(
        "فعال‌بودن ارسال خودکار پیام یادآوری انقضای اشتراک",
        default=False,
        db_default=False,
        help_text="با فعال‌سازی، پیش از پایان مدت اشتراک سفارش‌های قطعی، پیام یادآوری با دکمهٔ تمدید سریع برای مشتری در تلگرام ارسال می‌شود.",
    )
    renewal_days_before = models.PositiveSmallIntegerField(
        "چند روز پیش از پایان اعتبار اشتراک یادآوری ارسال شود؟",
        default=DEFAULT_RENEWAL_DAYS_BEFORE,
        db_default=3,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_RENEWAL_DAYS_BEFORE)],
        help_text="بین ۱ تا ۳۰ روز پیش از پایان مدت پلن خریداری‌شده (پیش‌فرض: ۳ روز).",
    )
    renewal_notify_on_expiry_day = models.BooleanField(
        "ارسال یادآور دوم در روز پایان اعتبار اشتراک",
        default=True,
        db_default=True,
        help_text="در صورت فعال‌بودن یادآور انقضا، اگر مشتری تا زمان سررسید اشتراک را تمدید نکرده باشد، یک اعلان پایان اعتبار نیز ارسال می‌شود.",
    )
    renewal_purchase_button_enabled = models.BooleanField(
        "نمایش تاریخ انقضا و دکمهٔ «🔄 تمدید سریع اشتراک» در خریدهای من",
        default=False,
        db_default=False,
        help_text=(
            "با فعال‌سازی، در جزئیات خریدهای مشتری وضعیت اعتبار اشتراک و دکمهٔ تمدید یک‌کلیکه نمایش داده می‌شود. "
            "برای پنهان‌کردن کامل گزینهٔ تمدید از دید کاربران در ربات، کافی است این گزینه را غیرفعال کنید."
        ),
    )
    renewal_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف تشویقی تمدید سریع (۰ = بدون تخفیف اضافه)",
        default=0,
        db_default=0,
        validators=[MaxValueValidator(100)],
        help_text="اختیاری (۰ تا ۱۰۰)؛ در صورت بزرگ‌تر بودن از صفر، هنگام تمدید از طریق دکمهٔ تمدید سریع این درصد تخفیف (یا سقف بالاتر بین VIP و تمدید) اعمال می‌شود.",
    )
    warranty_claims_enabled = models.BooleanField(
        "نمایش دکمهٔ «🛡️ درخواست گارانتی / گزارش خرابی اکانت» در خریدهای مشتری",
        default=True,
        db_default=True,
        help_text="در صورت فعال‌بودن تیکت پشتیبانی و این گزینه، برای سفارش‌های در مهلت گارانتی دکمهٔ اختصاصی ثبت درخواست گارانتی نمایش داده می‌شود.",
    )
    warranty_auto_replace_enabled = models.BooleanField(
        "فعال‌بودن دکمهٔ «🔄 تعویض یک‌کلیکه با اکانت سالم از انبار» برای اپراتور",
        default=True,
        db_default=True,
        help_text="امکان تخصیص و ارسال آنی اکانت سالم جایگزین از انبار کد در صفحهٔ تیکت و سفارش (بدون ثبت درآمد تکراری).",
    )
    persistent_menu_keyboard_enabled = models.BooleanField(
        "فعال‌بودن کیبورد ثابت میان‌بر در پایین صفحهٔ ربات",
        default=False,
        db_default=False,
        help_text="نمایش نوار دکمه‌های ثابت پایین صفحهٔ چت (🛍️ ویترین محصولات، 👤 حساب من، 🧾 خریدهای من و...) برای دسترسی سریع.",
    )
    persistent_menu_show_purchases = models.BooleanField(
        "نمایش دکمهٔ «🧾 خریدهای من» در کیبورد ثابت پایین",
        default=True,
        db_default=True,
    )
    persistent_menu_show_admin_shortcut = models.BooleanField(
        "نمایش دکمهٔ «⚙️ پنل مدیریت» در کیبورد ثابت پایین (ویژهٔ ادمین‌ها)",
        default=True,
        db_default=True,
    )
    telegram_commands_menu_enabled = models.BooleanField(
        "فعال‌بودن فهرست رسمی دستورات تلگرام (دکمهٔ آبی Menu)",
        default=True,
        db_default=True,
        help_text="ثبت خودکار دستورات ربات (/start، /wallet و دستورات مدیریتی برای ادمین‌ها) در منوی رسمی تلگرام.",
    )
    web_csv_export_enabled = models.BooleanField(
        "فعال‌بودن خروجی CSV حسابداری (سفارش‌ها، کیف‌پول و شارژها) در پنل وب",
        default=True,
        db_default=True,
        help_text="امکان دانلود فایل CSV حسابداری امن (بدون اطلاعات محرمانهٔ اکانت‌ها) از فهرست سفارش‌ها، گردش‌های کیف‌پول و شارژها در پنل جنگو.",
    )
    max_active_reservations_enabled = models.BooleanField(
        "فعال‌بودن سقف رزرو باز هم‌زمان برای هر کاربر (ضدقفل انبار)",
        default=True,
        db_default=True,
        help_text="جلوگیری از قفل‌شدن موجودی انبار توسط کاربران یا رقبایی که چندین رزرو پی‌درپی بدون پرداخت ایجاد می‌کنند.",
    )
    max_active_reservations_per_customer = models.PositiveSmallIntegerField(
        "حداکثر تعداد سفارشِ در انتظار پرداخت هم‌زمان برای هر مشتری",
        default=DEFAULT_MAX_ACTIVE_RESERVATIONS,
        db_default=3,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_ACTIVE_RESERVATIONS_LIMIT)],
        help_text="بین ۱ تا ۲۰ رزرو فعال هم‌زمان برای هر کاربر (پیش‌فرض: ۳ سفارش).",
    )
    bot_rate_limit_enabled = models.BooleanField(
        "فعال‌بودن محدودیت نرخ پیام و کلیک ضداسپم در ربات",
        default=False,
        db_default=False,
        help_text="جلوگیری از ارسال رگباری درخواست به ربات توسط اسپمرها (مدیران و اپراتورهای ربات معاف هستند).",
    )
    bot_rate_limit_per_window = models.PositiveSmallIntegerField(
        "سقف درخواست مجاز هر کاربر در هر ۱۰ ثانیه",
        default=DEFAULT_BOT_RATE_LIMIT_PER_WINDOW,
        db_default=20,
        validators=[MinValueValidator(5), MaxValueValidator(120)],
        help_text="بین ۵ تا ۱۲۰ کلیک یا پیام در بازهٔ ۱۰ ثانیه‌ای (پیش‌فرض: ۲۰ درخواست).",
    )
    maintenance_mode_enabled = models.BooleanField(
        "فعال‌بودن حالت تعمیرات ربات (Maintenance Mode)",
        default=False,
        db_default=False,
        help_text="با فعال‌سازی، ربات برای کاربران عادی موقتاً بسته شده و پیام تعمیرات نمایش داده می‌شود؛ مدیران و اپراتورها همچنان دسترسی کامل دارند.",
    )
    maintenance_message = models.TextField(
        "متن پیام حالت تعمیرات ربات",
        max_length=800,
        blank=True,
        default="",
        db_default="",
        help_text=f"اختیاری؛ پیش‌فرض: {DEFAULT_MAINTENANCE_MESSAGE}",
    )
    sales_paused_enabled = models.BooleanField(
        "توقف موقت ثبت سفارش و شارژ جدید (Emergency Sales Pause)",
        default=False,
        db_default=False,
        help_text="ویترین، خریدهای قبلی و تیکت‌ها باز می‌مانند اما شروع خرید یا شارژ جدید موقتاً با پیام زیر متوقف می‌شود.",
    )
    sales_pause_message = models.TextField(
        "متن پیام توقف موقت فروش",
        max_length=800,
        blank=True,
        default="",
        db_default="",
        help_text=f"اختیاری؛ پیش‌فرض: {DEFAULT_SALES_PAUSE_MESSAGE}",
    )
    deep_linking_enabled = models.BooleanField(
        "فعال‌بودن لینک مستقیم خرید محصولات و پلن‌ها (Deep-Link کانال)",
        default=True,
        db_default=True,
        help_text="امکان باز شدن مستقیم صفحهٔ خرید هر محصول یا پلن از طریق لینک‌های کانال (مانند ?start=prod_12 یا ?start=plan_25).",
    )
    inline_mode_enabled = models.BooleanField(
        "فعال‌بودن جست‌وجو و اشتراک‌گذاری اینلاین محصولات (@BotUsername)",
        default=True,
        db_default=True,
        help_text="امکان جست‌وجو و ارسال کارت معرفی محصولات در چت‌ها و گروه‌ها با تایپ @نام‌کاربری‌ربات.",
    )
    support_faq_enabled = models.BooleanField(
        "فعال‌بودن نمایش سؤالات پرتکرار تعاملی پیش از ثبت تیکت",
        default=True,
        db_default=True,
        help_text=(
            "در صورت فعال‌بودن و وجود حداقل یک سؤال پرتکرار فعال، پیش از ثبت تیکت جدید فهرست راهنمای فوری به مشتری نمایش داده می‌شود "
            "و دکمهٔ مستقیم ادامه و ثبت تیکت نیز در دسترس است."
        ),
    )
    support_faq_intro_text = models.TextField(
        "متن راهنمای بالای صفحهٔ سؤالات پرتکرار",
        max_length=800,
        blank=True,
        default="",
        db_default="",
        help_text=f"اختیاری؛ پیش‌فرض: {DEFAULT_SUPPORT_FAQ_INTRO}",
    )
    support_faq_max_items = models.PositiveSmallIntegerField(
        "حداکثر تعداد سؤالات پرتکرار نمایشی در ربات",
        default=DEFAULT_SUPPORT_FAQ_MAX_ITEMS,
        db_default=8,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_SUPPORT_FAQ_ITEMS_LIMIT)],
        help_text="حداکثر تعداد دکمه‌های سؤالات پرتکرار فعال که در صفحهٔ راهنمای پیش از تیکت نمایش داده می‌شود (بین ۱ تا ۲۵ مورد).",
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
            models.CheckConstraint(
                condition=models.Q(bulk_max_quantity__gte=1, bulk_max_quantity__lte=MAX_BULK_ORDER_LIMIT),
                name="catalog_storefront_bulk_max_range",
            ),
            models.CheckConstraint(
                condition=models.Q(renewal_days_before__gte=1, renewal_days_before__lte=MAX_RENEWAL_DAYS_BEFORE),
                name="catalog_storefront_renewal_days_range",
            ),
            models.CheckConstraint(
                condition=models.Q(renewal_discount_percent__lte=100),
                name="catalog_storefront_renewal_disc_range",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    max_active_reservations_per_customer__gte=1,
                    max_active_reservations_per_customer__lte=MAX_ACTIVE_RESERVATIONS_LIMIT,
                ),
                name="catalog_storefront_max_res_range",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    bot_rate_limit_per_window__gte=5,
                    bot_rate_limit_per_window__lte=120,
                ),
                name="catalog_storefront_rate_lim_range",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    support_faq_max_items__gte=1,
                    support_faq_max_items__lte=MAX_SUPPORT_FAQ_ITEMS_LIMIT,
                ),
                name="catalog_storefront_faq_max_range",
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
        self.forced_join_message = (self.forced_join_message or "").strip()
        self.maintenance_message = (self.maintenance_message or "").strip()
        self.sales_pause_message = (self.sales_pause_message or "").strip()
        self.support_faq_intro_text = (self.support_faq_intro_text or "").strip()
        errors = {}
        if self.website_url and not is_valid_https_url(self.website_url):
            errors["website_url"] = "نشانی سایت باید یک لینک معتبر با پیشوند https:// باشد."
        if self.support_url and not is_valid_telegram_support_url(self.support_url):
            errors["support_url"] = "نشانی پشتیبانی باید لینک مستقیم گفت‌وگوی تلگرام به شکل https://t.me/Username باشد."
        max_qty = int(self.bulk_max_quantity or DEFAULT_BULK_MAX_QUANTITY)
        if not 1 <= max_qty <= MAX_BULK_ORDER_LIMIT:
            errors["bulk_max_quantity"] = f"سقف تعداد سفارش باید بین ۱ تا {MAX_BULK_ORDER_LIMIT} عدد باشد."
        else:
            try:
                parsed_presets = parse_bulk_preset_quantities(
                    self.bulk_preset_quantities,
                    max_quantity=max_qty,
                    strict=True,
                )
                self.bulk_preset_quantities = format_bulk_preset_quantities(parsed_presets)
            except ValidationError as exc:
                errors["bulk_preset_quantities"] = " ".join(exc.messages)
        ren_days = int(self.renewal_days_before or DEFAULT_RENEWAL_DAYS_BEFORE)
        if not 1 <= ren_days <= MAX_RENEWAL_DAYS_BEFORE:
            errors["renewal_days_before"] = f"تعداد روز یادآوری پیش از انقضا باید بین ۱ تا {MAX_RENEWAL_DAYS_BEFORE} روز باشد."
        ren_disc = int(0 if self.renewal_discount_percent is None else self.renewal_discount_percent)
        if not 0 <= ren_disc <= 100:
            errors["renewal_discount_percent"] = "درصد تخفیف تمدید سریع باید بین ۰ تا ۱۰۰ باشد."
        max_res = int(self.max_active_reservations_per_customer or DEFAULT_MAX_ACTIVE_RESERVATIONS)
        if not 1 <= max_res <= MAX_ACTIVE_RESERVATIONS_LIMIT:
            errors["max_active_reservations_per_customer"] = (
                f"سقف رزرو باز هم‌زمان باید بین ۱ تا {MAX_ACTIVE_RESERVATIONS_LIMIT} سفارش باشد."
            )
        rate_lim = int(self.bot_rate_limit_per_window or DEFAULT_BOT_RATE_LIMIT_PER_WINDOW)
        if not 5 <= rate_lim <= 120:
            errors["bot_rate_limit_per_window"] = "سقف درخواست ضداسپم در بازهٔ ۱۰ ثانیه باید بین ۵ تا ۱۲۰ باشد."
        faq_max = int(self.support_faq_max_items or DEFAULT_SUPPORT_FAQ_MAX_ITEMS)
        if not 1 <= faq_max <= MAX_SUPPORT_FAQ_ITEMS_LIMIT:
            errors["support_faq_max_items"] = (
                f"حداکثر تعداد سؤالات پرتکرار نمایشی باید بین ۱ تا {MAX_SUPPORT_FAQ_ITEMS_LIMIT} مورد باشد."
            )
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


class RequiredJoinTarget(CatalogRecord):
    """Database-managed required Telegram channels & groups verified via getChatMember."""

    class Kind(models.TextChoices):
        CHANNEL = "channel", "کانال تلگرام"
        GROUP = "group", "گروه تلگرام"

    title = models.CharField(
        "عنوان نمایشی دکمه",
        max_length=100,
        help_text="عنوانی که در دکمهٔ عضویت به کاربر نمایش داده می‌شود (مثلاً: کانال رسمی فروشگاه یا گروه مشتریان).",
    )
    kind = models.CharField(
        "نوع مقصد",
        max_length=16,
        choices=Kind,
        default=Kind.CHANNEL,
    )
    chat_reference = models.CharField(
        "شناسه یا آیدی کانال/گروه (@username یا -100...)",
        max_length=100,
        blank=True,
        help_text=(
            "برای کانال/گروه عمومی آیدی با @ (مثل @MyShopChannel) یا لینک t.me/MyShopChannel "
            "و برای کانال/گروه خصوصی شناسهٔ عددی منفی (مثل -1001234567890) را وارد کنید. "
            "ربات حتماً باید در کانال/گروه ادمین باشد."
        ),
    )
    join_url = models.CharField(
        "لینک عضویت کاربر (https://t.me/...)",
        max_length=500,
        blank=True,
        help_text=(
            "لینکی که با لمس دکمه باز می‌شود. برای کانال/گروه عمومی در صورت خالی‌بودن خودکار از روی @username ساخته می‌شود؛ "
            "برای کانال/گروه خصوصی لینک دعوت (https://t.me/+...) را وارد کنید."
        ),
    )

    objects = CatalogQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        ordering = ("sort_order", "pk")
        verbose_name = "کانال یا گروه عضویت اجباری"
        verbose_name_plural = "کانال‌ها و گروه‌های عضویت اجباری"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(title__regex=r"\S"),
                name="catalog_join_title_present",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    chat_reference__regex=r"^(@[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]|-[1-9][0-9]{3,19})$"
                ),
                name="catalog_join_chat_ref_format",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    join_url__regex=r"^https://t\.me/([A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]|(\+|joinchat/)[A-Za-z0-9_-]{4,128})$"
                ),
                name="catalog_join_url_https_tg",
            ),
        ]

    @property
    def telegram_chat_id(self) -> int | str:
        ref = (self.chat_reference or "").strip()
        if ref.startswith("-") and ref[1:].isdecimal():
            return int(ref)
        return ref

    def clean(self):
        super().clean()
        self.title = " ".join((self.title or "").split())
        raw_ref = (self.chat_reference or "").strip()
        raw_url = (self.join_url or "").strip()

        # If admin pasted a private invite link into chat_reference and left join_url empty, keep clear error.
        normalized_url = normalize_telegram_join_url(raw_url)
        normalized_ref = normalize_telegram_chat_reference(raw_ref)

        # Auto-infer public @username <-> https://t.me/username when either side is provided.
        if not normalized_ref and normalized_url:
            inferred_username = extract_public_username_from_join_url(normalized_url)
            if inferred_username:
                normalized_ref = f"@{inferred_username}"
        if not normalized_url and normalized_ref.startswith("@") and is_valid_telegram_chat_reference(normalized_ref):
            normalized_url = f"https://t.me/{normalized_ref[1:]}"

        self.chat_reference = normalized_ref
        self.join_url = normalized_url

        errors = {}
        if not self.title:
            errors["title"] = "عنوان نمایشی کانال یا گروه نمی‌تواند خالی باشد."

        if normalized_url.lower().startswith("https://t.me/c/"):
            errors["join_url"] = (
                "لینک‌های t.me/c/... فقط برای اعضای فعلی باز می‌شوند؛ "
                "لطفاً لینک دعوت (https://t.me/+...) یا لینک عمومی کانال/گروه را وارد کنید."
            )
        elif not self.join_url:
            if normalized_ref.startswith("-"):
                errors["join_url"] = (
                    "برای کانال یا گروه دارای شناسهٔ عددی، لینک عضویت کاربر (مثلاً https://t.me/+... یا https://t.me/Username) را وارد کنید."
                )
            else:
                errors["join_url"] = "لینک عضویت معتبر تلگرام (مانند https://t.me/Channel یا https://t.me/+Invite) وارد کنید."
        elif not is_valid_telegram_join_url(self.join_url):
            errors["join_url"] = (
                "لینک عضویت باید یک لینک معتبر تلگرام به شکل https://t.me/Username یا https://t.me/+InviteCode باشد."
            )

        if not self.chat_reference:
            if self.join_url and not extract_public_username_from_join_url(self.join_url):
                errors["chat_reference"] = (
                    "برای لینک دعوت خصوصی (https://t.me/+...)، شناسهٔ عددی منفی کانال یا گروه (مانند -1001234567890) الزامی است "
                    "تا ربات بتواند عضویت کاربر را بررسی کند."
                )
            else:
                errors["chat_reference"] = "شناسهٔ کانال یا گروه (@Username یا شناسهٔ عددی منفی -100...) را وارد کنید."
        elif not is_valid_telegram_chat_reference(self.chat_reference):
            errors["chat_reference"] = (
                "شناسهٔ کانال/گروه باید به شکل @Username معتبر تلگرام یا شناسهٔ عددی منفی (مانند -1001234567890) باشد."
            )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.title} ({self.chat_reference})"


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


class SupportFaqItem(CatalogRecord):
    """Database-managed interactive pre-ticket FAQ & troubleshooting item shared by web admin and bot."""

    class Scope(models.TextChoices):
        ALL = "all", "همهٔ بخش‌ها (تیکت عمومی و گارانتی)"
        GENERAL = "general", "فقط پیش از ثبت تیکت عمومی"
        WARRANTY = "warranty", "فقط پیش از ثبت درخواست گارانتی / خرابی اکانت"

    question = models.CharField(
        "عنوان سؤال / دکمه در ربات",
        max_length=160,
        help_text="متن کوتاهی که روی دکمه در ربات نمایش داده می‌شود (مثلاً: 🔑 رمز یا کد ورود کار نمی‌کند چه کنم؟).",
    )
    answer = models.TextField(
        "متن کامل پاسخ و راهنمای عیب‌یابی",
        max_length=3000,
        help_text="پاسخ و راهنمای مرحله‌به‌مرحله‌ای که با لمس دکمهٔ سؤال بلافاصله به کاربر نمایش داده می‌شود.",
    )
    scope = models.CharField(
        "محل نمایش سؤال",
        max_length=16,
        choices=Scope,
        default=Scope.ALL,
        db_default="all",
    )
    product = models.ForeignKey(
        Product,
        verbose_name="مرتبط با محصول خاص (اختیاری)",
        on_delete=models.SET_NULL,
        related_name="support_faqs",
        null=True,
        blank=True,
        help_text=(
            "اختیاری؛ در صورت انتخاب یک محصول، این سؤال هنگام ثبت درخواست گارانتی/پیگیری سفارش همان محصول نمایش داده می‌شود. "
            "در صورت خالی‌بودن، یک سؤال عمومی برای تمام محصولات است."
        ),
    )

    objects = CatalogQuerySet.as_manager()

    class Meta(CatalogRecord.Meta):
        ordering = ("sort_order", "pk")
        verbose_name = "سؤال پرتکرار پشتیبانی"
        verbose_name_plural = "سؤالات پرتکرار پشتیبانی"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(question__regex=r"\S"),
                name="catalog_faq_question_present",
            ),
            models.CheckConstraint(
                condition=models.Q(answer__regex=r"\S"),
                name="catalog_faq_answer_present",
            ),
            models.CheckConstraint(
                condition=models.Q(scope__in=["all", "general", "warranty"]),
                name="catalog_faq_scope_valid",
            ),
        ]

    def clean(self):
        super().clean()
        self.question = " ".join((self.question or "").split())
        self.answer = "\n".join(
            line.rstrip()
            for line in (self.answer or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        ).strip()
        errors = {}
        if not self.question:
            errors["question"] = "عنوان سؤال نمی‌تواند خالی باشد."
        if not self.answer:
            errors["answer"] = "متن پاسخ و راهنما نمی‌تواند خالی باشد."
        if self.scope not in self.Scope.values:
            errors["scope"] = "محل نمایش انتخاب‌شده معتبر نیست."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.question
