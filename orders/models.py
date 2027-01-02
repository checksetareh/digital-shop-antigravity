"""Customer accounts, credit ledger, historical orders and settlements."""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Now
from django.utils import timezone

from catalog.models import DISCOUNT_CODE_REGEX, TOMAN_UNIT, USD_CENTS_UNIT
from catalog.validators import is_valid_https_url


class Customer(models.Model):
    class ManualVipTier(models.TextChoices):
        AUTO = "auto", "محاسبهٔ خودکار بر اساس مجموع خرید"
        NONE = "none", "عادی (بدون تخفیف سطح)"
        BRONZE = "bronze", "🥉 سطح برنزی (تنظیم دستی)"
        SILVER = "silver", "🥈 سطح نقره‌ای (تنظیم دستی)"
        GOLD = "gold", "🥇 سطح طلایی (تنظیم دستی)"
        DIAMOND = "diamond", "💎 سطح الماسی (تنظیم دستی)"
        PARTNER = "partner", "🤝 همکار / نماینده ویژه"

    class BotAdminRole(models.TextChoices):
        FULL_ADMIN = "full_admin", "👑 مدیر کامل ربات (همهٔ بخش‌ها)"
        OPS_ALL = "ops_all", "👨‍💻 اپراتور عملیات روزانه (تیکت + سفارش دستی + تأیید کارت‌به‌کارت)"
        SUPPORT_OP = "support_op", "🎧 پشتیبان تیکت، گارانتی و سفارش‌های تحویل دستی"
        C2C_OP = "c2c_op", "💳 اپراتور تأیید رسیدهای کارت‌به‌کارت"
        STOCK_MGR = "stock_mgr", "📦 مسئول انبار، محصولات و قیمت‌ها"

    telegram_id = models.BigIntegerField("شناسهٔ تلگرام", unique=True)
    display_name = models.CharField("نام نمایشی", max_length=256)
    username = models.CharField("نام کاربری تلگرام", max_length=64, blank=True)
    is_bot_admin = models.BooleanField(
        "مدیر / اپراتور پنل ربات در تلگرام",
        default=False,
        db_default=False,
        help_text="با فعال‌سازی، این کاربر طبق نقش انتخاب‌شده در فیلد زیر به بخش‌های مجاز پنل /admin داخل ربات دسترسی خواهد داشت.",
    )
    bot_admin_role = models.CharField(
        "نقش مدیریتی / اپراتوری داخل ربات",
        max_length=20,
        choices=BotAdminRole,
        default=BotAdminRole.FULL_ADMIN,
        db_default="full_admin",
        help_text="تفکیک دقیق سطح دسترسی داخل ربات تلگرام (مثلاً پشتیبان تیکت یا اپراتور کارت‌به‌کارت بدون دسترسی به گزارش مالی و بکاپ).",
    )
    is_banned = models.BooleanField(
        "مسدودشده (Ban)",
        default=False,
        db_default=False,
        help_text="در صورت فعال‌بودن (و نرسیدن زمان پایان مسدودیت)، دسترسی کاربر به خرید و بخش‌های ربات مسدود می‌شود.",
    )
    ban_reason = models.CharField(
        "علت مسدودسازی",
        max_length=300,
        blank=True,
        default="",
        db_default="",
    )
    banned_until = models.DateTimeField(
        "مسدود تا زمان (خالی = مسدودیت دائمی)",
        null=True,
        blank=True,
    )
    banned_at = models.DateTimeField("زمان ثبت مسدودسازی", null=True, blank=True)
    manual_vip_tier = models.CharField(
        "سطح کاربری VIP / همکار",
        max_length=16,
        choices=ManualVipTier,
        default=ManualVipTier.AUTO,
        db_default="auto",
    )
    personal_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف اختصاصی کاربر (۰ = غیرفعال)",
        default=0,
        db_default=0,
        validators=[MaxValueValidator(100)],
    )
    personal_discount_expires_at = models.DateTimeField(
        "انقضای تخفیف اختصاصی (خالی = دائمی)",
        null=True,
        blank=True,
    )
    personal_discount_note = models.CharField(
        "توضیح تخفیف اختصاصی",
        max_length=200,
        blank=True,
        default="",
        db_default="",
    )
    referral_code = models.CharField(
        "کد دعوت اختصاصی",
        max_length=24,
        unique=True,
        null=True,
        blank=True,
    )
    referred_by = models.ForeignKey(
        "self",
        verbose_name="معرف",
        on_delete=models.PROTECT,
        related_name="referrals",
        null=True,
        blank=True,
    )
    referred_at = models.DateTimeField("زمان ثبت معرف", null=True, blank=True)
    referral_rewarded_order = models.ForeignKey(
        "orders.Order",
        verbose_name="سفارش مشمول پاداش معرف",
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
    )
    verified_phone_number = models.CharField(
        "شماره موبایل تأییدشده (تلگرام)",
        max_length=20,
        unique=True,
        null=True,
        blank=True,
        help_text="شماره موبایل تأییدشده از طریق دکمهٔ رسمی Share Contact تلگرام (به فرم استاندارد +989...).",
    )
    phone_verified_at = models.DateTimeField(
        "زمان تأیید شماره موبایل",
        null=True,
        blank=True,
    )
    phone_verification_exempt = models.BooleanField(
        "معاف از شرط احراز شماره موبایل (تأیید دستی مدیریت)",
        default=False,
        db_default=False,
        help_text="در صورت فعال‌بودن، این مشتری بدون نیاز به ارسال شماره موبایل ایرانی می‌تواند از درگاه‌ها خرید کند.",
    )
    joined_at = models.DateTimeField("زمان اولین عضویت", auto_now_add=True)

    class Meta:
        verbose_name = "مشتری"
        verbose_name_plural = "مشتریان"
        permissions = [
            ("moderate_customer", "مدیریت مسدودسازی (Ban)، سطح VIP و تخفیف اختصاصی مشتریان"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(referred_by__isnull=True) | ~models.Q(referred_by=models.F("pk")),
                name="orders_customer_no_self_referral",
            ),
            models.CheckConstraint(
                condition=models.Q(personal_discount_percent__lte=100),
                name="orders_customer_personal_disc_range",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    manual_vip_tier__in=["auto", "none", "bronze", "silver", "gold", "diamond", "partner"]
                ),
                name="orders_customer_vip_tier_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    bot_admin_role__in=["full_admin", "ops_all", "support_op", "c2c_op", "stock_mgr"]
                ),
                name="orders_customer_bot_role_valid",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(verified_phone_number__isnull=True)
                    | models.Q(verified_phone_number__regex=r"^\+[1-9][0-9]{7,15}$")
                ),
                name="orders_customer_verified_phone_e164",
            ),
        ]

    @property
    def masked_verified_phone(self) -> str:
        p = self.verified_phone_number or ""
        if len(p) >= 10:
            return f"{p[:6]}•••{p[-4:]}"
        return p

    def is_currently_banned(self, *, now=None) -> bool:
        if not self.is_banned or self.telegram_id in settings.BOT_ADMIN_IDS:
            return False
        current = timezone.now() if now is None else now
        return self.banned_until is None or self.banned_until > current


class WholeAmountField(models.DecimalField):
    """Validate literal ORM writes before PostgreSQL can round a numeric(p, 0)."""

    def to_python(self, value):
        if isinstance(value, float):
            # DecimalField normally rounds floats to max_digits on conversion.
            value = Decimal.from_float(value)
        amount = super().to_python(value)
        if amount is None:
            return None
        whole = amount.to_integral_value()
        if whole != amount:
            raise ValidationError("مبلغ باید عدد صحیح باشد.")
        self.run_validators(whole)
        return whole


class CreditEntry(models.Model):
    TOMAN = TOMAN_UNIT
    USD_CENTS = USD_CENTS_UNIT

    class Kind(models.TextChoices):
        TOPUP = "topup", "شارژ کیف‌پول"
        DEDUCTION = "deduction", "کسر دستی اعتبار"
        PURCHASE = "purchase", "خرید با کیف‌پول"
        REFUND = "refund", "بازگشت اعتبار سفارش"
        MANUAL = "manual", "ثبت سیستمی"

    customer = models.ForeignKey(
        Customer, verbose_name="مشتری", on_delete=models.PROTECT, related_name="credit_entries",
    )
    kind = models.CharField(
        "نوع گردش", max_length=24, choices=Kind, default=Kind.MANUAL, db_default="manual",
    )
    amount = WholeAmountField("مبلغ تغییر", max_digits=18, decimal_places=0)
    unit = models.CharField("واحد", max_length=32, blank=True)
    confirmed = models.BooleanField("قطعی", default=False)
    order = models.ForeignKey(
        "orders.Order",
        verbose_name="سفارش مرتبط",
        on_delete=models.PROTECT,
        related_name="credit_entries",
        null=True,
        blank=True,
    )
    wallet_topup = models.OneToOneField(
        "orders.WalletTopUp",
        verbose_name="شارژ درگاهی مرتبط",
        on_delete=models.PROTECT,
        related_name="credit_entry",
        null=True,
        blank=True,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="ثبت‌کننده",
        on_delete=models.PROTECT,
        related_name="recorded_credit_entries",
        null=True,
        blank=True,
    )
    note = models.CharField("توضیح", max_length=250, blank=True, default="", db_default="")
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)
    reference = models.CharField("مرجع رویداد", max_length=160, unique=True)

    class Meta:
        verbose_name = "گردش اعتبار"
        verbose_name_plural = "گردش‌های اعتبار"
        indexes = [
            models.Index(fields=["customer", "-created_at", "-id"], name="orders_credit_customer_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=~models.Q(reference=""), name="orders_credit_reference_nonempty"),
            models.CheckConstraint(
                condition=models.Q(kind__in=["topup", "deduction", "purchase", "refund", "manual"]),
                name="orders_credit_kind_valid",
            ),
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(kind="purchase", order__isnull=False),
                name="orders_one_wallet_debit_per_order",
            ),
        ]

    def __str__(self):
        if self.unit == USD_CENTS_UNIT and self.amount is not None:
            usd_val = (Decimal(self.amount) / Decimal(100)).quantize(Decimal("0.01"))
            return f"{self.get_kind_display()} · ${usd_val}"
        return f"{self.get_kind_display()} · {self.amount} {self.unit}"


class Order(models.Model):
    """An order as recorded by the sales system, independent of the current catalog."""

    class Status(models.TextChoices):
        PENDING = "pending", "در انتظار پرداخت"
        CONFIRMED = "confirmed", "تأییدشده"
        CANCELLED = "cancelled", "لغوشده"
        EXPIRED = "expired", "منقضی"

    class ManualFulfillmentStatus(models.TextChoices):
        NONE = "none", "تحویل خودکار از انبار"
        WAITING_OPERATOR = "waiting", "منتظر انجام توسط اپراتور"
        DELIVERED = "delivered", "انجام و ارسال شد"
        REFUNDED = "refunded", "لغو و بازگشت وجه به کیف‌پول"

    class SupplierFulfillmentStatus(models.TextChoices):
        NONE = "none", "غیرمرتبط"
        QUEUED = "queued", "در صف ارسال به API تأمین‌کننده"
        REMOTE_PROCESSING = "processing", "ثبت‌شده نزد تأمین‌کننده (در حال آماده‌سازی)"
        DELIVERED = "delivered", "تأمین‌شده از API تأمین‌کننده"
        FALLBACK_MANUAL = "fallback_manual", "خطای API — منتقل‌شده به صف اپراتور"
        FAILED = "failed", "خطای تأمین API (نیازمند بررسی)"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="orders", verbose_name="مشتری")
    plan = models.ForeignKey("catalog.ProductPlan", on_delete=models.PROTECT, null=True, blank=True)
    attempt_key = models.CharField(max_length=128, null=True, blank=True)
    reserved_until = models.DateTimeField(null=True, blank=True)
    payment_unknown = models.BooleanField(default=False)
    number = models.CharField("شمارهٔ سفارش", max_length=80, unique=True)
    product_name = models.CharField("نام محصول در زمان سفارش", max_length=200)
    plan_name = models.CharField("نام پلن در زمان سفارش", max_length=150)
    duration_days = models.PositiveIntegerField("مدت سفارش (روز)", validators=[MinValueValidator(1)])
    quantity = models.PositiveIntegerField(
        "تعداد واحد در سفارش",
        default=1,
        db_default=1,
        validators=[MinValueValidator(1), MaxValueValidator(500)],
    )
    unit_price_snapshot = WholeAmountField(
        "قیمت واحد کاتالوگ در زمان سفارش",
        max_digits=18,
        decimal_places=0,
        null=True,
        blank=True,
    )
    exchange_rate_toman_snapshot = WholeAmountField(
        "نرخ پایهٔ دلار به تومان در زمان سفارش",
        max_digits=12,
        decimal_places=0,
        null=True,
        blank=True,
    )
    placed_at = models.DateTimeField("زمان سفارش", default=timezone.now)
    unit = models.CharField("واحد مبلغ سفارش", max_length=32)
    amount = WholeAmountField("مبلغ سفارش پس از تخفیف", max_digits=18, decimal_places=0)
    discount_amount = WholeAmountField("تخفیف ثبت‌شده", max_digits=18, decimal_places=0, default=0)
    discount_code = models.ForeignKey(
        "catalog.DiscountCode",
        verbose_name="کد تخفیف",
        on_delete=models.PROTECT,
        related_name="orders",
        null=True,
        blank=True,
    )
    discount_code_text = models.CharField("کد تخفیف ثبت‌شده", max_length=40, blank=True, default="", db_default="")
    vip_tier_snapshot = models.CharField(
        "سطح VIP / تخفیف خودکار در زمان سفارش",
        max_length=32,
        blank=True,
        default="",
        db_default="",
    )
    vip_discount_percent_snapshot = models.PositiveSmallIntegerField(
        "درصد تخفیف خودکار VIP در زمان سفارش",
        default=0,
        db_default=0,
        validators=[MaxValueValidator(100)],
    )
    vip_discount_amount = WholeAmountField(
        "مبلغ تخفیف خودکار VIP / اختصاصی",
        max_digits=18,
        decimal_places=0,
        default=0,
        db_default=0,
    )
    is_manual_fulfillment = models.BooleanField(
        "تحویل دستی اپراتور",
        default=False,
        db_default=False,
    )
    customer_input_prompt_snapshot = models.CharField(
        "عنوان اطلاعات درخواستی در زمان سفارش",
        max_length=300,
        blank=True,
        default="",
        db_default="",
    )
    customer_input = models.TextField(
        "اطلاعات اکانت ارسالی مشتری",
        max_length=1500,
        blank=True,
        default="",
        db_default="",
    )
    terms_accepted_at = models.DateTimeField(
        "زمان تأیید قوانین اکانت پیش از خرید",
        null=True,
        blank=True,
    )
    accepted_terms_snapshot = models.TextField(
        "متن قوانین تأییدشدهٔ محصول در زمان سفارش",
        max_length=1200,
        blank=True,
        default="",
        db_default="",
    )
    manual_fulfillment_status = models.CharField(
        "وضعیت تحویل دستی",
        max_length=16,
        choices=ManualFulfillmentStatus,
        default=ManualFulfillmentStatus.NONE,
        db_default="none",
    )
    manual_delivery_note = models.TextField(
        "پیام تحویل / علت لغو اپراتور",
        max_length=3500,
        blank=True,
        default="",
        db_default="",
    )
    manual_fulfilled_at = models.DateTimeField("زمان اقدام اپراتور", null=True, blank=True)
    manual_fulfilled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="اپراتور اقدام‌کننده",
        on_delete=models.PROTECT,
        related_name="fulfilled_manual_orders",
        null=True,
        blank=True,
    )
    is_supplier_fulfillment = models.BooleanField(
        "تأمین خودکار از API خارجی (فروش مجدد)",
        default=False,
        db_default=False,
    )
    supplier_provider = models.ForeignKey(
        "catalog.SupplierProvider",
        verbose_name="تأمین‌کنندهٔ API",
        on_delete=models.PROTECT,
        related_name="orders",
        null=True,
        blank=True,
    )
    supplier_provider_name_snapshot = models.CharField(
        "نام تأمین‌کننده در زمان سفارش",
        max_length=150,
        blank=True,
        default="",
        db_default="",
    )
    supplier_service_id_snapshot = models.CharField(
        "شناسهٔ سرویس تأمین‌کننده در زمان سفارش",
        max_length=160,
        blank=True,
        default="",
        db_default="",
    )
    supplier_cost_amount_snapshot = WholeAmountField(
        "قیمت خرید از تأمین‌کننده در زمان سفارش",
        max_digits=18,
        decimal_places=0,
        null=True,
        blank=True,
    )
    supplier_fulfillment_status = models.CharField(
        "وضعیت تأمین API",
        max_length=20,
        choices=SupplierFulfillmentStatus,
        default=SupplierFulfillmentStatus.NONE,
        db_default="none",
    )
    supplier_remote_order_id = models.CharField(
        "شناسهٔ سفارش نزد تأمین‌کننده",
        max_length=160,
        blank=True,
        default="",
        db_default="",
    )
    supplier_delivery_ciphertext = models.TextField(
        "محتوای تحویل رمزنگاری‌شدهٔ دریافتی از API",
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    supplier_last_error = models.CharField(
        "آخرین خطای API تأمین‌کننده",
        max_length=300,
        blank=True,
        default="",
        db_default="",
    )
    status = models.CharField("وضعیت سفارش", max_length=16, choices=Status, default=Status.PENDING)

    class Meta:
        verbose_name = "سفارش"
        verbose_name_plural = "سفارش‌ها"
        permissions = [
            ("fulfill_manual_order", "تکمیل یا بازگشت وجه سفارش‌های تحویل دستی"),
            ("retry_supplier_order", "تلاش مجدد ارسال سفارش به API تأمین‌کننده"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(number__regex=r"\S", unit__regex=r"\S", product_name__regex=r"\S", plan_name__regex=r"\S"),
                name="orders_snapshot_text_present",
            ),
            models.CheckConstraint(condition=models.Q(duration_days__gte=1), name="orders_duration_positive"),
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=500),
                name="orders_quantity_range",
            ),
            models.CheckConstraint(
                condition=models.Q(unit_price_snapshot__isnull=True) | models.Q(unit_price_snapshot__gte=0),
                name="orders_unit_price_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(amount__gte=0, discount_amount__gte=0), name="orders_amounts_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "confirmed", "cancelled", "expired"]), name="orders_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_manual_fulfillment=False, manual_fulfillment_status="none")
                    | models.Q(
                        is_manual_fulfillment=True,
                        manual_fulfillment_status__in=["none", "waiting", "delivered", "refunded"],
                    )
                ),
                name="orders_manual_status_consistent",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_supplier_fulfillment=False, supplier_fulfillment_status="none")
                    | models.Q(
                        is_supplier_fulfillment=True,
                        supplier_fulfillment_status__in=[
                            "none",
                            "queued",
                            "processing",
                            "delivered",
                            "fallback_manual",
                            "failed",
                        ],
                    )
                ),
                name="orders_supplier_status_consistent",
            ),
            models.UniqueConstraint(fields=["customer", "attempt_key"], name="orders_unique_purchase_attempt"),
            models.CheckConstraint(
                condition=(
                    models.Q(plan__isnull=True, attempt_key__isnull=True, reserved_until__isnull=True)
                    | models.Q(plan__isnull=False, attempt_key__isnull=False, reserved_until__isnull=False)
                ),
                name="orders_reservation_fields_together",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(discount_code__isnull=True, discount_code_text="", discount_amount=0)
                    | models.Q(
                        discount_code__isnull=False,
                        discount_code_text__regex=DISCOUNT_CODE_REGEX,
                        discount_amount__gt=0,
                    )
                    | models.Q(discount_code__isnull=True, discount_code_text="", discount_amount__gt=0)
                ),
                name="orders_discount_fields_consistent",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    vip_discount_amount__gte=0,
                    vip_discount_amount__lte=models.F("discount_amount"),
                    vip_discount_percent_snapshot__lte=100,
                ),
                name="orders_vip_discount_within_total",
            ),
        ]
        indexes = [
            models.Index(fields=["reserved_until"], condition=models.Q(status="pending", payment_unknown=False),
                         name="orders_expiry_scan_idx"),
            models.Index(
                fields=["customer", "-placed_at", "-id"], condition=models.Q(status="confirmed"),
                name="orders_confirmed_history_idx",
            ),
            models.Index(
                fields=["discount_code", "customer", "status"],
                condition=models.Q(discount_code__isnull=False),
                name="orders_discount_usage_idx",
            ),
            models.Index(
                fields=["manual_fulfillment_status", "placed_at"],
                condition=models.Q(is_manual_fulfillment=True, status="confirmed"),
                name="orders_manual_queue_idx",
            ),
        ]

    @property
    def purchase_status_label(self):
        settlement = getattr(self, "settlement", None)
        if settlement is not None and settlement.refunded_amount > 0:
            if settlement.refunded_amount == settlement.amount:
                return "بازگشت کامل وجه"
            return "بازگشت بخشی از وجه"
        return self.get_status_display()


class OrderSettlement(models.Model):
    """Verified settlement and cumulative refund, both in the order's recorded unit."""

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="settlement", verbose_name="سفارش")
    reference = models.CharField("مرجع تسویه", max_length=160, unique=True)
    settled_at = models.DateTimeField("زمان تسویه")
    amount = WholeAmountField("مبلغ پرداخت‌شده", max_digits=18, decimal_places=0)
    refunded_amount = WholeAmountField("مبلغ بازگشت وجه", max_digits=18, decimal_places=0, default=0)

    class Meta:
        verbose_name = "تسویهٔ سفارش"
        verbose_name_plural = "تسویه‌های سفارش"
        constraints = [
            models.CheckConstraint(condition=models.Q(reference__regex=r"\S"), name="orders_settlement_ref_present"),
            models.CheckConstraint(
                condition=models.Q(refunded_amount__gte=0, refunded_amount__lte=models.F("amount")),
                name="orders_refund_within_settled",
            ),
        ]


class PaymentAttempt(models.Model):
    """One checkout with one merchant account. An authority can precede the charge ID."""

    class Channel(models.TextChoices):
        WEB = "web", "فروشگاه وب"
        TELEGRAM = "telegram", "تلگرام"

    class Status(models.TextChoices):
        CREATED = "created", "ایجادشده"
        PENDING = "pending", "در انتظار نتیجه"
        CONFIRMED = "confirmed", "تأییدشده"
        FAILED = "failed", "شکست قطعی"
        REVIEW = "review", "نیازمند بررسی"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payment_attempts")
    attempt_key = models.CharField("کلید تلاش", max_length=128)
    channel = models.CharField("کانال", max_length=16, choices=Channel)
    provider = models.CharField("ارائه‌دهنده", max_length=32)
    environment = models.CharField("محیط", max_length=32)
    merchant_account = models.CharField("نام داخلی حساب پذیرنده", max_length=128)
    expected_amount = WholeAmountField("مبلغ مورد انتظار درگاه", max_digits=24, decimal_places=0)
    expected_unit = models.CharField("واحد مورد انتظار درگاه", max_length=32)
    provider_reference = models.CharField("شناسهٔ درخواست درگاه", max_length=160, null=True, blank=True)
    checkout_url = models.CharField(
        "لینک مستقیم صفحهٔ پرداخت درگاه",
        max_length=600,
        blank=True,
        default="",
        db_default="",
    )
    status = models.CharField("وضعیت تلاش", max_length=16, choices=Status, default=Status.CREATED)
    reason = models.CharField("علت وضعیت", max_length=64, blank=True, default="")
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        verbose_name = "تلاش پرداخت"
        verbose_name_plural = "تلاش‌های پرداخت"
        constraints = [
            models.UniqueConstraint(fields=["order", "attempt_key"], name="orders_attempt_key_per_order"),
            models.UniqueConstraint(
                fields=["order"], condition=models.Q(status__in=["created", "pending"]),
                name="orders_one_open_attempt",
            ),
            models.UniqueConstraint(
                fields=["provider", "environment", "merchant_account", "provider_reference"],
                condition=models.Q(provider_reference__isnull=False), name="orders_attempt_scoped_authority",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    attempt_key__regex=r"\S", provider__regex=r"\S", environment__regex=r"\S",
                    merchant_account__regex=r"\S", expected_unit__regex=r"\S", expected_amount__gte=0,
                    channel__in=["web", "telegram"], status__in=["created", "pending", "confirmed", "failed", "review"],
                ) & (models.Q(provider_reference__isnull=True) | models.Q(provider_reference__regex=r"\S")),
                name="orders_attempt_valid_fields",
            ),
        ]


class PaymentReceipt(models.Model):
    """Verified provider event, including funds requiring financial reconciliation."""

    class Outcome(models.TextChoices):
        APPLIED = "applied", "ثبت فروش"
        REVIEW = "review", "نیازمند بررسی مالی"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payment_receipts")
    # Older receipts have only the globally unique shop ledger reference.
    # New receipts also retain the original identifiers for provider reconciliation.
    attempt = models.ForeignKey(PaymentAttempt, on_delete=models.PROTECT, null=True, blank=True, related_name="receipts")
    provider = models.CharField(max_length=32, blank=True, default="", db_default="")
    environment = models.CharField(max_length=32, blank=True, default="", db_default="")
    merchant_account = models.CharField(max_length=128, blank=True, default="", db_default="")
    transaction_reference = models.CharField(max_length=160, null=True, blank=True)
    bank_reference = models.CharField("مرجع بانکی", max_length=160, blank=True, default="", db_default="")
    reported_customer_id = models.BigIntegerField()
    reference = models.CharField(max_length=160, unique=True)
    amount = WholeAmountField(max_digits=18, decimal_places=0)
    unit = models.CharField(max_length=32)
    settled_amount = models.DecimalField(max_digits=32, decimal_places=8)
    settled_unit = models.CharField(max_length=32)
    settled_at = models.DateTimeField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    outcome = models.CharField(max_length=8, choices=Outcome)
    reason = models.CharField(max_length=160, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "environment", "merchant_account", "transaction_reference"],
                condition=models.Q(transaction_reference__isnull=False), name="orders_receipt_scoped_charge",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(attempt__isnull=True, transaction_reference__isnull=True,
                             provider="", environment="", merchant_account="")
                    | models.Q(attempt__isnull=False, transaction_reference__isnull=False,
                               transaction_reference__regex=r"\S", provider__regex=r"\S",
                               environment__regex=r"\S", merchant_account__regex=r"\S")
                ),
                name="orders_receipt_scope_together",
            ),
        ]


class DeliveryError(models.TextChoices):
    NETWORK = "network", "اختلال شبکه"
    RATE_LIMITED = "rate_limited", "محدودیت موقت تلگرام"
    TELEGRAM_SERVER = "telegram_server", "اختلال سرور تلگرام"
    FORBIDDEN = "forbidden", "ارسال به خریدار مسدود است"
    INVALID_DESTINATION = "invalid_destination", "گفت‌وگوی خصوصی در دسترس نیست"
    INVALID_DELIVERY = "invalid_delivery", "اطلاعات سفارش یا واحد تحویل نیازمند بررسی است"
    TELEGRAM_REJECTED = "telegram_rejected", "تلگرام ارسال را رد کرد"
    INVALID_RESPONSE = "invalid_response", "پاسخ تحویل معتبر نیست"
    FILE_TOO_LARGE = "file_too_large", "اندازهٔ محتوای تحویل بیش از حد مجاز است"


class DeliveryJob(models.Model):
    """Transactional delivery outbox. The worker resolves the sold unit using the order."""

    class Status(models.TextChoices):
        PENDING = "pending", "در انتظار تحویل"
        PROCESSING = "processing", "در حال ارسال"
        DELIVERED = "delivered", "تحویل شد"
        FAILED = "failed", "نیاز به پیگیری"

    Error = DeliveryError
    order = models.OneToOneField(
        Order, primary_key=True, on_delete=models.PROTECT, related_name="delivery_job", verbose_name="سفارش",
    )
    status = models.CharField("وضعیت", max_length=16, choices=Status, default=Status.PENDING)
    attempts = models.PositiveBigIntegerField("تعداد تلاش‌ها", default=0)
    automatic_retries = models.PositiveBigIntegerField("تکرارهای خودکار", default=0, db_default=0)
    queued_at = models.DateTimeField("شروع چرخهٔ تحویل", db_default=Now(), null=True, editable=False)
    available_at = models.DateTimeField("زمان مجاز شروع تلاش", default=timezone.now)
    lease_token = models.UUIDField("شناسهٔ تلاش جاری", null=True, editable=False)
    lease_until = models.DateTimeField("مهلت تلاش جاری", null=True, editable=False)
    delivered_at = models.DateTimeField("زمان آخرین تحویل موفق", null=True, editable=False)
    telegram_message_id = models.PositiveBigIntegerField("شناسهٔ آخرین پیام تحویل", null=True, editable=False)
    last_error = models.CharField("علت آخرین خطا", max_length=32, choices=DeliveryError, blank=True)
    last_error_at = models.DateTimeField("زمان آخرین خطا", null=True, editable=False)

    class Meta:
        verbose_name = "کار تحویل"
        verbose_name_plural = "کارهای تحویل"
        permissions = [("retry_deliveryjob", "تلاش مجدد برای تحویل ناموفق")]
        indexes = [
            models.Index(fields=["available_at", "order"], condition=models.Q(status="pending"),
                         name="orders_delivery_ready_idx"),
            models.Index(fields=["lease_until"], condition=models.Q(status="processing"),
                         name="orders_delivery_lease_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status="processing", lease_token__isnull=False, lease_until__isnull=False)
                | models.Q(status__in=["pending", "delivered", "failed"], lease_token__isnull=True, lease_until__isnull=True),
                name="orders_delivery_lease_state",
            ),
            models.CheckConstraint(
                condition=(~models.Q(status="delivered") & models.Q(delivered_at__isnull=True, telegram_message_id__isnull=True))
                | models.Q(delivered_at__isnull=False, telegram_message_id__isnull=False, telegram_message_id__gt=0),
                name="orders_delivery_message_state",
            ),
            models.CheckConstraint(condition=models.Q(last_error__in=["", *DeliveryError.values]),
                                   name="orders_delivery_safe_error"),
        ]

    def __str__(self):
        return f"تحویل سفارش {self.order_id}"


class PaymentGatewaySettings(models.Model):
    """Singleton database control for Toman gateways (Zibal / Zarinpal), Stars, and Card-to-Card."""

    class GatewayMode(models.TextChoices):
        SANDBOX = "sandbox", "آزمایشی (Sandbox)"
        LIVE = "live", "واقعی (Live)"

    class CardRotationMode(models.TextChoices):
        ROUND_ROBIN = "round_robin", "چرخش متوازن بین کارت‌ها (Round-Robin)"
        PRIORITY = "priority", "بر اساس ترتیب اولویت و سرریز سقف روزانه"
        RANDOM = "random", "انتخاب تصادفی بین کارت‌های مجاز"

    class UsdRateSource(models.TextChoices):
        LIVE_AUTO = "live_auto", "استعلام خودکار لحظه‌ای از بازار آنلاین (نوبیتکس / والکس + نرخ پشتیبان)"
        MANUAL = "manual", "نرخ دستی ثابت تعیین‌شده در پنل"

    class PhoneVerificationScope(models.TextChoices):
        FIAT_IRR = "fiat_irr", "پرداخت‌های بانکی ریالی/تومانی (درگاه آنلاین + کارت‌به‌کارت — پیشنهادی ضدتقلب)"
        ALL_PAYMENTS = "all_payments", "همهٔ روش‌های پرداخت (درگاه تومانی، کارت‌به‌کارت، کیف‌پول و استارز)"
        GATEWAY_ONLY = "gateway_only", "فقط درگاه آنلاین شاپرک (زیبال و زرین‌پال)"
        C2C_ONLY = "c2c_only", "فقط پرداخت کارت‌به‌کارت"

    zibal_enabled = models.BooleanField(
        "فعال‌بودن درگاه زیبال",
        default=False,
        help_text="در صورت فعال‌بودن هم‌زمان زیبال و زرین‌پال، سیستم به‌طور تصادفی بین این دو سوییچ می‌کند.",
    )
    zibal_mode = models.CharField(
        "حالت درگاه زیبال",
        max_length=16,
        choices=GatewayMode,
        default=GatewayMode.SANDBOX,
    )
    zarinpal_enabled = models.BooleanField(
        "فعال‌بودن درگاه زرین‌پال",
        default=False,
        help_text="اگر یکی از دو درگاه زیبال یا زرین‌پال غیرفعال باشد، همهٔ پرداخت‌های تومانی به درگاه فعال دیگر هدایت می‌شوند.",
    )
    zarinpal_mode = models.CharField(
        "حالت درگاه زرین‌پال",
        max_length=16,
        choices=GatewayMode,
        default=GatewayMode.SANDBOX,
    )
    stars_enabled = models.BooleanField(
        "فعال‌بودن پرداخت Telegram Stars",
        default=False,
        help_text="نمایش دکمهٔ پرداخت استارز (XTR) داخل تلگرام برای پلن‌های دارای قیمت استارز یا نرخ تبدیل.",
    )
    toman_per_star = models.PositiveIntegerField(
        "نرخ هر ۱ استارز به تومان",
        default=0,
        help_text="اگر بزرگ‌تر از صفر باشد (مثلاً ۱۵۰۰)، برای پلن‌های فاقد قیمت اختصاصی استارز به‌طور خودکار معادل استارز محاسبه می‌شود.",
    )
    card_to_card_enabled = models.BooleanField(
        "فعال‌بودن پرداخت کارت‌به‌کارت (با تأیید اپراتور)",
        default=False,
        db_default=False,
        help_text="نمایش دکمهٔ پرداخت کارت‌به‌کارت برای خرید سفارش و شارژ کیف‌پول (بسیار کاربردی هنگام اختلال درگاه‌های شاپرک).",
    )
    card_to_card_rotation_mode = models.CharField(
        "شیوهٔ چرخش و انتخاب شماره کارت مقصد",
        max_length=16,
        choices=CardRotationMode,
        default=CardRotationMode.ROUND_ROBIN,
        db_default="round_robin",
        help_text="کارت‌هایی که سقف دریافت روزانهٔ آن‌ها پر شده باشد به‌طور خودکار از چرخش امروز کنار گذاشته می‌شوند.",
    )
    card_to_card_instructions = models.CharField(
        "توضیحات تکمیلی کارت‌به‌کارت برای مشتری (اختیاری)",
        max_length=500,
        blank=True,
        default="",
        db_default="",
        help_text="متن اختیاری که زیر مشخصات کارت مقصد به مشتری نمایش داده می‌شود.",
    )
    phone_verification_enabled = models.BooleanField(
        "فعال‌بودن احراز هویت شماره موبایل با دکمهٔ رسمی تلگرام پیش از پرداخت",
        default=False,
        db_default=False,
        help_text="جلوگیری از خرید با اکانت‌های جعلی و کارت‌های سرقتی/فیشینگ از طریق دریافت یک‌بارهٔ شمارهٔ واقعی اکانت تلگرام کاربر.",
    )
    phone_verification_iran_only = models.BooleanField(
        "الزام شماره موبایل ایران (+989...) و مسدودسازی شماره‌های مجازی خارجی",
        default=True,
        db_default=True,
        help_text="در صورت فعال‌بودن، فقط شماره‌های موبایل اپراتورهای ایران (+989...) پذیرفته می‌شوند.",
    )
    phone_verification_scope = models.CharField(
        "روش‌های پرداخت مشمول احراز شماره موبایل",
        max_length=24,
        choices=PhoneVerificationScope,
        default=PhoneVerificationScope.FIAT_IRR,
        db_default="fiat_irr",
    )
    phone_verification_min_toman = WholeAmountField(
        f"حداقل مبلغ تراکنش برای الزام احراز موبایل ({TOMAN_UNIT})",
        max_digits=15,
        decimal_places=0,
        default=0,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="۰ یعنی برای همهٔ مبالغ؛ در صورت تعیین عدد (مثلاً ۲۰۰٬۰۰۰ تومان)، فقط تراکنش‌های مساوی یا بیشتر از آن مبلغ مشمول می‌شوند.",
    )
    public_base_url = models.CharField(
        "نشانی پایهٔ HTTPS بازگشت از درگاه",
        max_length=500,
        blank=True,
        help_text="نمونه: https://shop.example.com (اختیاری در محیط توسعهٔ آزمایشی؛ در حالت واقعی الزامی است).",
    )
    auto_reconcile_enabled = models.BooleanField(
        "استعلام خودکار سرور برای تراکنش‌های معلق شاپرک (زیبال و زرین‌پال)",
        default=True,
        db_default=True,
        help_text=(
            "در صورت فعال‌بودن، اگر مشتری در شاپرک پرداخت کند اما پیش از بازگشت مرورگر تب را ببندد یا اینترنتش قطع شود، "
            "سرور به‌طور خودکار (هنگام لمس بررسی وضعیت و پیش از انقضای رزرو) پرداخت را از درگاه استعلام و تکمیل می‌کند."
        ),
    )
    ccpayment_enabled = models.BooleanField(
        "فعال‌بودن درگاه کریپتویی CCPayment",
        default=False,
        db_default=False,
        help_text="امکان پرداخت مستقیم سفارش‌ها و شارژ کیف‌پول دلاری از طریق صفحهٔ پرداخت کریپتوی CCPayment.",
    )
    ccpayment_mode = models.CharField(
        "حالت درگاه CCPayment",
        max_length=16,
        choices=GatewayMode,
        default=GatewayMode.LIVE,
        db_default="live",
    )
    ccpayment_app_id = models.CharField(
        "App ID درگاه CCPayment",
        max_length=128,
        blank=True,
        default="",
        db_default="",
        help_text="شناسهٔ اپلیکیشن CCPayment (یا تنظیم از طریق متغیر CCPAYMENT_APP_ID در .env).",
    )
    ccpayment_app_secret_ciphertext = models.TextField(
        "App Secret رمزنگاری‌شدهٔ CCPayment",
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    ccpayment_app_secret_hint = models.CharField(
        "نمای کلید CCPayment",
        max_length=24,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    cryptobot_enabled = models.BooleanField(
        "فعال‌بودن درگاه کریپتوبات تلگرام (@CryptoBot)",
        default=False,
        db_default=False,
        help_text="امکان پرداخت مستقیم سفارش‌ها و شارژ کیف‌پول دلاری داخل تلگرام از طریق Crypto Pay API (@CryptoBot).",
    )
    cryptobot_mode = models.CharField(
        "حالت درگاه CryptoBot",
        max_length=16,
        choices=GatewayMode,
        default=GatewayMode.LIVE,
        db_default="live",
        help_text="حالت واقعی متصل به @CryptoBot و حالت آزمایشی متصل به @CryptoTestnetBot.",
    )
    cryptobot_api_token_ciphertext = models.TextField(
        "توکن رمزنگاری‌شدهٔ Crypto Pay API",
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    cryptobot_api_token_hint = models.CharField(
        "نمای توکن CryptoBot",
        max_length=24,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    cryptobot_accepted_assets = models.CharField(
        "رمزارزهای مجاز در CryptoBot",
        max_length=160,
        blank=True,
        default="USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB",
        db_default="USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB",
        help_text="فهرست رمزارزهای قابل پذیرش هنگام صدور فاکتور دلاری در CryptoBot (جداشده با کاما).",
    )
    usd_rate_source = models.CharField(
        "منبع نرخ دلار به تومان",
        max_length=16,
        choices=UsdRateSource,
        default=UsdRateSource.LIVE_AUTO,
        db_default="live_auto",
        help_text="در حالت خودکار، نرخ تتر/دلار به‌طور لحظه‌ای استعلام و کش می‌شود و در صورت عدم دسترسی به شبکه، از آخرین نرخ یا نرخ پشتیبان استفاده می‌گردد.",
    )
    usd_toman_manual_rate = WholeAmountField(
        f"نرخ دستی / پشتیبان هر ۱ دلار ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        default=Decimal(90000),
        validators=[MinValueValidator(Decimal(1000)), MaxValueValidator(Decimal(10_000_000))],
        help_text="نرخ پایهٔ هر ۱ دلار به تومان (در حالت دستی مستقیماً ملاک است و در حالت خودکار به‌عنوان نرخ پشتیبان اولیه عمل می‌کند).",
    )
    usd_toman_last_live_rate = WholeAmountField(
        f"آخرین نرخ لحظه‌ای دریافت‌شده ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        null=True,
        blank=True,
        editable=False,
    )
    usd_toman_rate_updated_at = models.DateTimeField(
        "زمان آخرین استعلام نرخ لحظه‌ای دلار",
        null=True,
        blank=True,
        editable=False,
    )
    toman_price_rate_percent = models.PositiveIntegerField(
        "درصد ضریب قیمت تومانی نسبت به نرخ لحظه‌ای دلار (٪)",
        default=110,
        db_default=110,
        validators=[MinValueValidator(50), MaxValueValidator(300)],
        help_text=(
            "قیمت تومانی محصول = قیمت دلاری × نرخ لحظه‌ای دلار × (این درصد ÷ ۱۰۰). "
            "مثلاً ۱۰۵ یعنی ۱۰۵٪ نرخ دلار، یا ۱۱۰ یعنی ۱۰٪ مزیت نسبی قیمت برای خرید دلاری/کریپتو."
        ),
    )
    updated_at = models.DateTimeField("آخرین ویرایش", auto_now=True)

    class Meta:
        verbose_name = "تنظیمات درگاه‌های پرداخت"
        verbose_name_plural = "تنظیمات درگاه‌های پرداخت"
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="orders_gateway_settings_singleton"),
            models.CheckConstraint(
                condition=(
                    models.Q(zibal_mode__in=["sandbox", "live"])
                    & models.Q(zarinpal_mode__in=["sandbox", "live"])
                    & models.Q(ccpayment_mode__in=["sandbox", "live"])
                    & models.Q(cryptobot_mode__in=["sandbox", "live"])
                ),
                name="orders_gateway_modes_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    usd_rate_source__in=["live_auto", "manual"],
                    usd_toman_manual_rate__gte=1000,
                    usd_toman_manual_rate__lte=10_000_000,
                    toman_price_rate_percent__gte=50,
                    toman_price_rate_percent__lte=300,
                ),
                name="orders_gateway_usd_rate_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(card_to_card_rotation_mode__in=["round_robin", "priority", "random"]),
                name="orders_gateway_c2c_rotation_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    phone_verification_scope__in=["fiat_irr", "all_payments", "gateway_only", "c2c_only"],
                    phone_verification_min_toman__gte=0,
                ),
                name="orders_gateway_phone_verif_valid",
            ),
        ]

    def set_ccpayment_app_secret(self, raw_secret: str) -> None:
        from catalog.stock_crypto import mask_api_key_hint, seal_supplier_secret

        cleaned = (raw_secret or "").strip()
        if not cleaned:
            self.ccpayment_app_secret_ciphertext = ""
            self.ccpayment_app_secret_hint = ""
            return
        self.ccpayment_app_secret_ciphertext = seal_supplier_secret(cleaned)
        self.ccpayment_app_secret_hint = mask_api_key_hint(cleaned)

    def get_ccpayment_app_secret(self) -> str:
        from catalog.stock_crypto import open_supplier_secret

        if self.ccpayment_app_secret_ciphertext:
            return open_supplier_secret(self.ccpayment_app_secret_ciphertext)
        return settings.CCPAYMENT_APP_SECRET

    def set_cryptobot_api_token(self, raw_token: str) -> None:
        from catalog.stock_crypto import mask_api_key_hint, seal_supplier_secret

        cleaned = (raw_token or "").strip()
        if not cleaned:
            self.cryptobot_api_token_ciphertext = ""
            self.cryptobot_api_token_hint = ""
            return
        self.cryptobot_api_token_ciphertext = seal_supplier_secret(cleaned)
        self.cryptobot_api_token_hint = mask_api_key_hint(cleaned)

    def get_cryptobot_api_token(self) -> str:
        from catalog.stock_crypto import open_supplier_secret

        if self.cryptobot_api_token_ciphertext:
            return open_supplier_secret(self.cryptobot_api_token_ciphertext)
        return settings.CRYPTOBOT_API_TOKEN

    def clean(self):
        super().clean()
        self.pk = 1
        self.public_base_url = (self.public_base_url or "").strip().rstrip("/")
        self.card_to_card_instructions = (self.card_to_card_instructions or "").strip()
        self.ccpayment_app_id = (self.ccpayment_app_id or "").strip()
        raw_assets = [a.strip().upper() for a in (self.cryptobot_accepted_assets or "").split(",") if a.strip()]
        self.cryptobot_accepted_assets = ",".join(raw_assets) or "USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB"
        if self.public_base_url and not is_valid_https_url(self.public_base_url + "/"):
            raise ValidationError({"public_base_url": "نشانی پایه باید یک آدرس معتبر با پیشوند https:// باشد."})

    def save(self, *args, **kwargs):
        self.pk = 1
        return super().save(*args, **kwargs)

    def __str__(self):
        return "تنظیمات درگاه‌های پرداخت"


class WalletTopUp(models.Model):
    """Customer wallet top-up paid via the unified Toman router (Zibal/Zarinpal) or Telegram Stars."""

    class Status(models.TextChoices):
        CREATED = "created", "ایجادشده"
        PENDING = "pending", "در انتظار پرداخت"
        CONFIRMED = "confirmed", "شارژشده"
        FAILED = "failed", "ناموفق"
        REVIEW = "review", "نیازمند بررسی مالی"

    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT, related_name="wallet_topups", verbose_name="مشتری",
    )
    number = models.CharField("شمارهٔ تراکنش شارژ", max_length=80, unique=True)
    credit_amount = WholeAmountField("مبلغ شارژ کیف‌پول", max_digits=18, decimal_places=0)
    credit_unit = models.CharField("واحد اعتبار", max_length=32, default=TOMAN_UNIT)
    channel = models.CharField("کانال", max_length=16, choices=PaymentAttempt.Channel)
    provider = models.CharField("ارائه‌دهنده", max_length=32)
    environment = models.CharField("محیط", max_length=32)
    merchant_account = models.CharField("حساب پذیرنده", max_length=128)
    expected_amount = WholeAmountField("مبلغ مورد انتظار درگاه", max_digits=24, decimal_places=0)
    expected_unit = models.CharField("واحد مورد انتظار درگاه", max_length=32)
    provider_reference = models.CharField("شناسهٔ درخواست درگاه", max_length=160, null=True, blank=True)
    checkout_url = models.CharField(
        "لینک مستقیم صفحهٔ پرداخت درگاه",
        max_length=600,
        blank=True,
        default="",
        db_default="",
    )
    transaction_reference = models.CharField("مرجع تراکنش تأییدشده", max_length=160, null=True, blank=True)
    bank_reference = models.CharField("مرجع بانکی", max_length=160, blank=True, default="", db_default="")
    status = models.CharField("وضعیت شارژ", max_length=16, choices=Status, default=Status.CREATED)
    reason = models.CharField("علت وضعیت", max_length=64, blank=True, default="", db_default="")
    settled_at = models.DateTimeField("زمان تسویه", null=True, blank=True)
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        verbose_name = "شارژ درگاهی کیف‌پول"
        verbose_name_plural = "شارژهای درگاهی کیف‌پول"
        indexes = [
            models.Index(fields=["customer", "-created_at", "-id"], name="orders_topup_customer_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "environment", "merchant_account", "provider_reference"],
                condition=models.Q(provider_reference__isnull=False),
                name="orders_topup_scoped_authority",
            ),
            models.UniqueConstraint(
                fields=["provider", "environment", "merchant_account", "transaction_reference"],
                condition=models.Q(transaction_reference__isnull=False),
                name="orders_topup_scoped_charge",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        number__regex=r"\S",
                        credit_unit__regex=r"\S",
                        provider__regex=r"\S",
                        environment__regex=r"\S",
                        merchant_account__regex=r"\S",
                        expected_unit__regex=r"\S",
                        credit_amount__gt=0,
                        expected_amount__gt=0,
                        channel__in=["web", "telegram"],
                        status__in=["created", "pending", "confirmed", "failed", "review"],
                    )
                    & (models.Q(provider_reference__isnull=True) | models.Q(provider_reference__regex=r"\S"))
                    & (models.Q(transaction_reference__isnull=True) | models.Q(transaction_reference__regex=r"\S"))
                ),
                name="orders_topup_valid_fields",
            ),
        ]

    def __str__(self):
        return f"شارژ {self.number} · {self.credit_amount} {self.credit_unit}"


class SupportTicket(models.Model):
    """Two-way support conversation thread between a customer in Telegram and shop staff."""

    class Status(models.TextChoices):
        OPEN = "open", "باز (در انتظار پاسخ پشتیبانی)"
        ANSWERED = "answered", "پاسخ‌داده‌شده"
        CLOSED = "closed", "بسته‌شده"

    class Category(models.TextChoices):
        ORDER = "order", "پیگیری سفارش و تحویل"
        PAYMENT = "payment", "پرداخت و شارژ کیف‌پول"
        PRE_SALE = "pre_sale", "مشاوره پیش از خرید"
        OTHER = "other", "سایر موارد"

    number = models.CharField("شمارهٔ تیکت", max_length=32, unique=True)
    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT, related_name="support_tickets", verbose_name="مشتری",
    )
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="support_tickets",
        verbose_name="سفارش مرتبط",
        null=True,
        blank=True,
    )
    category = models.CharField("موضوع", max_length=24, choices=Category, default=Category.OTHER)
    subject = models.CharField("عنوان تیکت", max_length=160)
    status = models.CharField("وضعیت تیکت", max_length=16, choices=Status, default=Status.OPEN)
    last_message_at = models.DateTimeField("زمان آخرین پیام", default=timezone.now)
    closed_at = models.DateTimeField("زمان بسته‌شدن", null=True, blank=True)
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        verbose_name = "تیکت پشتیبانی"
        verbose_name_plural = "تیکت‌های پشتیبانی"
        indexes = [
            models.Index(fields=["customer", "-last_message_at", "-id"], name="orders_ticket_customer_idx"),
            models.Index(fields=["status", "-last_message_at", "-id"], name="orders_ticket_status_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    number__regex=r"\S",
                    subject__regex=r"\S",
                    category__in=["order", "payment", "pre_sale", "other"],
                    status__in=["open", "answered", "closed"],
                ),
                name="orders_ticket_valid_fields",
            ),
        ]

    def __str__(self):
        return f"تیکت {self.number} · {self.subject}"


class SupportMessage(models.Model):
    """Single immutable message inside a SupportTicket thread."""

    class Sender(models.TextChoices):
        CUSTOMER = "customer", "مشتری"
        STAFF = "staff", "پشتیبانی"

    ticket = models.ForeignKey(
        SupportTicket, on_delete=models.PROTECT, related_name="messages", verbose_name="تیکت",
    )
    sender = models.CharField("فرستنده", max_length=16, choices=Sender)
    author_staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="support_replies",
        verbose_name="کارشناس پاسخ‌دهنده (وب)",
        null=True,
        blank=True,
    )
    author_telegram_id = models.BigIntegerField("شناسهٔ تلگرام پاسخ‌دهنده", null=True, blank=True)
    body = models.TextField("متن پیام", max_length=2000)
    attachment_image = models.ImageField(
        "تصویر پیوست (آپلود پنل وب — اختیاری)",
        upload_to="support_tickets/attachments/%Y/%m/",
        max_length=255,
        null=True,
        blank=True,
    )
    attachment_telegram_file_id = models.CharField(
        "شناسهٔ تصویر پیوست در تلگرام (file_id)",
        max_length=255,
        blank=True,
        default="",
        db_default="",
    )
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)

    @property
    def has_attachment(self) -> bool:
        return bool(self.attachment_image or (self.attachment_telegram_file_id or "").strip())

    class Meta:
        verbose_name = "پیام تیکت پشتیبانی"
        verbose_name_plural = "پیام‌های تیکت پشتیبانی"
        indexes = [
            models.Index(fields=["ticket", "created_at", "id"], name="orders_support_msg_ticket_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(sender__in=["customer", "staff"], body__regex=r"\S"),
                name="orders_support_msg_valid",
            ),
        ]

    def __str__(self):
        return f"{self.get_sender_display()} · {self.ticket.number}"


class SupportNotification(models.Model):
    """Transactional Telegram push notification outbox for customer and admin ticket updates."""

    class Recipient(models.TextChoices):
        CUSTOMER = "customer", "ارسال پاسخ پشتیبانی به مشتری"
        ADMIN = "admin", "ارسال اعلان تیکت به مدیر"

    Error = DeliveryError
    Status = DeliveryJob.Status

    message = models.ForeignKey(
        SupportMessage, on_delete=models.PROTECT, related_name="notifications", verbose_name="پیام تیکت",
    )
    recipient_kind = models.CharField("نوع گیرنده", max_length=16, choices=Recipient)
    chat_id = models.BigIntegerField("شناسهٔ گفت‌وگوی مقصد")
    status = models.CharField("وضعیت ارسال", max_length=16, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField("تعداد تلاش‌ها", default=0)
    automatic_retries = models.PositiveIntegerField("تلاش مجدد خودکار", default=0)
    available_at = models.DateTimeField("زمان آمادهٔ ارسال", default=timezone.now)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField("زمان تحویل", null=True, blank=True)
    telegram_message_id = models.BigIntegerField("شناسهٔ پیام تلگرام", null=True, blank=True)
    last_error = models.CharField("آخرین خطا", max_length=32, choices=Error, blank=True, default="")
    last_error_at = models.DateTimeField("زمان آخرین خطا", null=True, blank=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)

    class Meta:
        verbose_name = "اعلان تلگرام تیکت"
        verbose_name_plural = "اعلان‌های تلگرام تیکت"
        indexes = [
            models.Index(
                fields=["available_at", "id"],
                condition=models.Q(status__in=["pending", "processing"]),
                name="orders_support_notif_queue_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["message", "chat_id"],
                name="orders_unique_support_notif_per_chat",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    recipient_kind__in=["customer", "admin"],
                    status__in=["pending", "processing", "delivered", "failed"],
                    chat_id__gt=0,
                ),
                name="orders_support_notif_valid",
            ),
        ]

    def __str__(self):
        return f"اعلان {self.message.ticket.number} -> {self.chat_id} ({self.get_status_display()})"


class AdminAlertSettings(models.Model):
    """Singleton database configuration for automated Telegram group operational alerts."""

    enabled = models.BooleanField(
        "فعال‌بودن سیستم اعلان خودکار",
        default=False,
        db_default=False,
        help_text="کلید اصلی روشن یا خاموش کردن ارسال اعلان‌های خودکار به گروه تلگرام.",
    )
    target_chat_id = models.BigIntegerField(
        "شناسهٔ عددی گروه یا کانال مقصد (Chat ID)",
        null=True,
        blank=True,
        help_text=(
            "شناسهٔ عددی گروه تلگرام (برای گروه‌ها و سوپرگروه‌ها منفی است، مانند -1001234567890). "
            "همچنین می‌توانید ربات را عضو گروه کنید و دستور /bind_alerts را در گروه بفرستید تا خودکار ثبت شود."
        ),
    )
    target_chat_title = models.CharField(
        "عنوان گروه متصل‌شده",
        max_length=200,
        blank=True,
        default="",
        db_default="",
    )
    notify_successful_purchase = models.BooleanField(
        "اعلان خرید موفق محصول",
        default=True,
        db_default=True,
        help_text="اطلاع‌رسانی فوری در گروه پس از هر خرید قطعی (درگاه تومانی، استارز، کیف‌پول یا کد تخفیف).",
    )
    notify_wallet_topup = models.BooleanField(
        "اعلان شارژ موفق کیف‌پول",
        default=True,
        db_default=True,
        help_text="اطلاع‌رسانی فوری در گروه پس از هر شارژ موفق کیف‌پول مشتری.",
    )
    notify_low_stock = models.BooleanField(
        "اعلان موجودی اندک / اتمام موجودی محصولات",
        default=True,
        db_default=True,
        help_text="هشدار فوری در گروه هرگاه موجودی آزاد یک پلن قابل فروش به عدد آستانهٔ زیر یا کمتر برسد.",
    )
    low_stock_threshold = models.PositiveIntegerField(
        "حد آستانهٔ موجودی اندک (عدد دقیق)",
        default=2,
        db_default=2,
        validators=[MaxValueValidator(10000)],
        help_text="عدد دقیق آستانهٔ هشدار؛ مثلاً با مقدار ۵، رسیدن موجودی آزاد پلن به ۵ عدد یا کمتر در گروه اعلام می‌شود.",
    )
    auto_backup_enabled = models.BooleanField(
        "فعال‌بودن ارسال خودکار بکاپ زمان‌بندی‌شده به تلگرام مدیر",
        default=False,
        db_default=False,
        help_text="ارسال دوره‌ای فایل پشتیبان فشرده (و رمزنگاری‌شده) دیتابیس به تلگرام مدیر.",
    )
    auto_backup_interval_hours = models.PositiveSmallIntegerField(
        "فاصلهٔ زمانی ارسال خودکار بکاپ (ساعت)",
        default=24,
        db_default=24,
        validators=[MinValueValidator(1), MaxValueValidator(168)],
        help_text="بین ۱ تا ۱۶۸ ساعت (پیش‌فرض: هر ۲۴ ساعت یک‌بار).",
    )
    backup_target_chat_id = models.BigIntegerField(
        "شناسهٔ گفت‌وگو یا کانال خصوصی مقصد بکاپ (اختیاری)",
        null=True,
        blank=True,
        help_text="در صورت خالی‌بودن، فایل بکاپ به گفت‌وگوی خصوصی اولین ادمین تعریف‌شده در BOT_ADMIN_IDS ارسال می‌شود.",
    )
    backup_encrypt_archive = models.BooleanField(
        "رمزنگاری فایل بکاپ با کلید سرور (Fernet) پیش از ارسال به تلگرام",
        default=True,
        db_default=True,
        help_text="پیشنهاد امنیتی: فایل پشتیبان پیش از ارسال در تلگرام با کلید مشتق‌شده از STOCK_MASTER_KEY رمزنگاری می‌شود.",
    )
    auto_health_report_enabled = models.BooleanField(
        "پیوست خلاصهٔ وضعیت سلامت فروشگاه و صف‌های تحویل همراه بکاپ",
        default=True,
        db_default=True,
    )
    last_auto_backup_at = models.DateTimeField(
        "زمان آخرین ارسال خودکار بکاپ",
        null=True,
        blank=True,
        editable=False,
    )
    updated_at = models.DateTimeField("آخرین ویرایش", auto_now=True)

    class Meta:
        verbose_name = "تنظیمات اعلان خودکار گروه"
        verbose_name_plural = "تنظیمات اعلان خودکار گروه"
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="orders_alert_settings_singleton"),
            models.CheckConstraint(
                condition=models.Q(target_chat_id__isnull=True) | ~models.Q(target_chat_id=0),
                name="orders_alert_chat_id_nonzero",
            ),
            models.CheckConstraint(
                condition=models.Q(low_stock_threshold__lte=10000),
                name="orders_alert_low_stock_range",
            ),
            models.CheckConstraint(
                condition=models.Q(auto_backup_interval_hours__gte=1, auto_backup_interval_hours__lte=168),
                name="orders_alert_backup_interval_range",
            ),
            models.CheckConstraint(
                condition=models.Q(backup_target_chat_id__isnull=True) | ~models.Q(backup_target_chat_id=0),
                name="orders_alert_backup_chat_nonzero",
            ),
        ]

    def clean(self):
        super().clean()
        self.pk = 1
        self.target_chat_title = (self.target_chat_title or "").strip()
        if self.target_chat_id == 0:
            raise ValidationError({"target_chat_id": "شناسهٔ گروه تلگرام نمی‌تواند صفر باشد."})
        if self.backup_target_chat_id == 0:
            raise ValidationError({"backup_target_chat_id": "شناسهٔ مقصد بکاپ نمی‌تواند صفر باشد."})
        interval = int(self.auto_backup_interval_hours or 24)
        if not 1 <= interval <= 168:
            raise ValidationError({"auto_backup_interval_hours": "فاصلهٔ زمانی بکاپ خودکار باید بین ۱ تا ۱۶۸ ساعت باشد."})

    def save(self, *args, **kwargs):
        self.pk = 1
        return super().save(*args, **kwargs)

    def __str__(self):
        return "تنظیمات اعلان خودکار گروه"


class AdminAlertEvent(models.Model):
    """Transactional outbox row for one automated operational alert sent to the admin Telegram group."""

    class Kind(models.TextChoices):
        PURCHASE = "purchase", "خرید موفق محصول"
        WALLET_TOPUP = "wallet_topup", "شارژ کیف‌پول"
        LOW_STOCK = "low_stock", "هشدار موجودی اندک"
        TEST = "test", "پیام آزمایشی اتصال گروه"

    Error = DeliveryError
    Status = DeliveryJob.Status

    kind = models.CharField("نوع رویداد", max_length=24, choices=Kind)
    dedup_key = models.CharField("کلید یکتای رویداد", max_length=160, unique=True)
    chat_id = models.BigIntegerField("شناسهٔ گروه/گفت‌وگوی مقصد")
    text = models.TextField("متن اعلان", max_length=3800)
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="admin_alerts",
        verbose_name="سفارش مرتبط",
        null=True,
        blank=True,
    )
    wallet_topup = models.ForeignKey(
        WalletTopUp,
        on_delete=models.PROTECT,
        related_name="admin_alerts",
        verbose_name="شارژ کیف‌پول مرتبط",
        null=True,
        blank=True,
    )
    plan = models.ForeignKey(
        "catalog.ProductPlan",
        on_delete=models.PROTECT,
        related_name="admin_alerts",
        verbose_name="پلن مرتبط",
        null=True,
        blank=True,
    )
    status = models.CharField("وضعیت ارسال", max_length=16, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField("تعداد تلاش‌ها", default=0)
    automatic_retries = models.PositiveIntegerField("تلاش مجدد خودکار", default=0)
    available_at = models.DateTimeField("زمان آمادهٔ ارسال", default=timezone.now)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField("زمان تحویل", null=True, blank=True)
    telegram_message_id = models.BigIntegerField("شناسهٔ پیام تلگرام", null=True, blank=True)
    last_error = models.CharField("آخرین خطا", max_length=32, choices=Error, blank=True, default="")
    last_error_at = models.DateTimeField("زمان آخرین خطا", null=True, blank=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)

    class Meta:
        verbose_name = "لاگ اعلان خودکار گروه"
        verbose_name_plural = "لاگ اعلان‌های خودکار گروه"
        indexes = [
            models.Index(
                fields=["available_at", "id"],
                condition=models.Q(status__in=["pending", "processing"]),
                name="orders_admin_alert_queue_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        kind__in=["purchase", "wallet_topup", "low_stock", "test"],
                        status__in=["pending", "processing", "delivered", "failed"],
                        dedup_key__regex=r"\S",
                        text__regex=r"\S",
                    )
                    & ~models.Q(chat_id=0)
                ),
                name="orders_admin_alert_valid",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} -> {self.chat_id} ({self.get_status_display()})"


class LoyaltyRewardSettings(models.Model):
    """Singleton database configuration for customer referral rewards and purchase cashback."""

    class RewardKind(models.TextChoices):
        PERCENT = "percent", "درصدی از اولین خرید زیرمجموعه"
        FIXED = "fixed", "مبلغ ثابت (تومان)"

    referral_enabled = models.BooleanField(
        "فعال‌بودن سیستم دعوت از دوستان (Referral)",
        default=False,
        db_default=False,
        help_text="با فعال‌سازی، هر مشتری لینک دعوت اختصاصی می‌گیرد و پس از اولین خرید موفق دوست دعوت‌شده، پاداش به کیف‌پول معرف واریز می‌شود.",
    )
    referral_reward_kind = models.CharField(
        "نوع پاداش معرف",
        max_length=16,
        choices=RewardKind,
        default=RewardKind.PERCENT,
        db_default="percent",
    )
    referral_reward_value = WholeAmountField(
        "مقدار پاداش معرف",
        max_digits=12,
        decimal_places=0,
        default=10,
        validators=[MinValueValidator(Decimal("1"))],
        help_text="برای حالت درصدی عددی بین ۱ تا ۱۰۰ و برای حالت مبلغ ثابت، مبلغ به تومان.",
    )
    referral_max_reward_toman = WholeAmountField(
        f"سقف پاداش هر دعوت ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("1"))],
        help_text="اختیاری؛ ویژهٔ حالت درصدی جهت محدودکردن حداکثر پاداش هر دعوت.",
    )
    referral_min_order_toman = WholeAmountField(
        f"حداقل مبلغ خرید زیرمجموعه برای تعلق پاداش ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        default=1000,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="سفارش اول فرد دعوت‌شده باید حداقل به این مبلغ تومانی باشد تا پاداش معرف واریز شود.",
    )
    invitee_welcome_credit_toman = WholeAmountField(
        f"هدیهٔ کیف‌پول به فرد دعوت‌شده پس از اولین خرید ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        default=0,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="در صورت بزرگ‌تر بودن از صفر، پس از اولین خرید موفق فرد دعوت‌شده این مبلغ به کیف‌پول خود او نیز هدیه داده می‌شود.",
    )
    cashback_enabled = models.BooleanField(
        "فعال‌بودن کش‌بک خرید به کیف‌پول (Cashback)",
        default=False,
        db_default=False,
        help_text="با فعال‌سازی، درصدی از مبلغ سفارش‌های قطعی مشتری بلافاصله به کیف‌پول او بازگردانده می‌شود.",
    )
    cashback_percent = models.PositiveSmallIntegerField(
        "درصد کش‌بک خرید (۱ تا ۱۰۰)",
        default=5,
        db_default=5,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
    )
    cashback_max_toman = WholeAmountField(
        f"سقف کش‌بک هر سفارش ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("1"))],
        help_text="اختیاری؛ حداکثر مبلغ کش‌بک قابل واریز برای یک سفارش.",
    )
    cashback_min_order_toman = WholeAmountField(
        f"حداقل مبلغ سفارش برای دریافت کش‌بک ({TOMAN_UNIT})",
        max_digits=12,
        decimal_places=0,
        default=1000,
        validators=[MinValueValidator(Decimal("0"))],
    )
    cashback_on_wallet_purchases = models.BooleanField(
        "تعلق کش‌بک به خریدهای انجام‌شده با کیف‌پول",
        default=False,
        db_default=False,
        help_text="پیشنهاد امنیتی: غیرفعال بماند تا کش‌بک فقط به پرداخت‌های ورودی درگاه تومانی و استارز تعلق گیرد.",
    )
    updated_at = models.DateTimeField("آخرین ویرایش", auto_now=True)

    class Meta:
        verbose_name = "تنظیمات دعوت از دوستان و کش‌بک"
        verbose_name_plural = "تنظیمات دعوت از دوستان و کش‌بک"
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="orders_loyalty_settings_singleton"),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(referral_reward_kind="percent", referral_reward_value__gte=1, referral_reward_value__lte=100)
                        & (models.Q(referral_max_reward_toman__isnull=True) | models.Q(referral_max_reward_toman__gte=1))
                    )
                    | (
                        models.Q(referral_reward_kind="fixed", referral_reward_value__gte=1)
                        & (models.Q(referral_max_reward_toman__isnull=True) | models.Q(referral_max_reward_toman__gte=1))
                    )
                ),
                name="orders_loyalty_referral_value_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    referral_min_order_toman__gte=0,
                    invitee_welcome_credit_toman__gte=0,
                    cashback_percent__gte=1,
                    cashback_percent__lte=100,
                    cashback_min_order_toman__gte=0,
                )
                & (models.Q(cashback_max_toman__isnull=True) | models.Q(cashback_max_toman__gte=1)),
                name="orders_loyalty_cashback_values_valid",
            ),
        ]

    def clean(self):
        super().clean()
        self.pk = 1
        errors = {}
        if self.referral_reward_kind == self.RewardKind.PERCENT:
            if self.referral_reward_value is not None and not (Decimal("1") <= self.referral_reward_value <= Decimal("100")):
                errors["referral_reward_value"] = "در حالت درصدی، مقدار پاداش معرف باید بین ۱ تا ۱۰۰ باشد."
        elif self.referral_reward_kind == self.RewardKind.FIXED:
            self.referral_max_reward_toman = None
            if self.referral_reward_value is not None and self.referral_reward_value < Decimal("1"):
                errors["referral_reward_value"] = "مبلغ پاداش ثابت باید حداقل ۱ تومان باشد."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.pk = 1
        return super().save(*args, **kwargs)

    def __str__(self):
        return "تنظیمات دعوت از دوستان و کش‌بک"


class CustomerNotification(models.Model):
    """Transactional outbox row for personal customer push messages (referral & cashback rewards)."""

    class Kind(models.TextChoices):
        REFERRAL_BONUS = "referral_bonus", "پاداش معرفی دوست"
        INVITEE_BONUS = "invitee_bonus", "هدیه خوش‌آمد دعوت"
        CASHBACK = "cashback", "کش‌بک خرید"
        MANUAL_REFUND = "manual_refund", "لغو و بازگشت وجه سفارش دستی"
        MANUAL_ORDER_OP = "manual_order_op", "اعلان سفارش تحویل دستی به اپراتور"
        SUPPLIER_FALLBACK_OP = "supplier_fallback_op", "هشدار خطای API تأمین‌کننده و انتقال به اپراتور"
        VIP_TIER_UPGRADE = "vip_tier_upgrade", "ارتقای خودکار سطح کاربری VIP"
        VIP_PERSONAL_GRANT = "vip_personal_grant", "اعطای تخفیف اختصاصی یا سطح VIP"
        ACCOUNT_MODERATION = "account_moderation", "اطلاع‌رسانی وضعیت مسدودسازی / رفع مسدودیت"
        C2C_APPROVED = "c2c_approved", "تأیید پرداخت کارت‌به‌کارت"
        C2C_REJECTED = "c2c_rejected", "رد پرداخت کارت‌به‌کارت"
        C2C_OPERATOR_ALERT = "c2c_operator_alert", "اعلان رسید جدید کارت‌به‌کارت به اپراتور"
        BACK_IN_STOCK = "back_in_stock", "اعلان موجود شدن محصول (خبرم کن)"
        SUBSCRIPTION_EXPIRY_SOON = "sub_expiry_soon", "یادآور نزدیک‌شدن انقضای اشتراک"
        SUBSCRIPTION_EXPIRED = "sub_expired", "اعلان پایان اعتبار اشتراک"
        WARRANTY_REPLACEMENT = "warranty_replacement", "تعویض اکانت گارانتی"

    Error = DeliveryError
    Status = DeliveryJob.Status

    kind = models.CharField("نوع پیام", max_length=24, choices=Kind)
    dedup_key = models.CharField("کلید یکتای پیام", max_length=160, unique=True)
    customer = models.ForeignKey(
        Customer,
        on_delete=models.PROTECT,
        related_name="reward_notifications",
        verbose_name="مشتری",
        null=True,
        blank=True,
    )
    chat_id = models.BigIntegerField("شناسهٔ تلگرام گیرنده")
    text = models.TextField("متن پیام", max_length=3800)
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="customer_notifications",
        verbose_name="سفارش مرتبط",
        null=True,
        blank=True,
    )
    target_plan = models.ForeignKey(
        "catalog.ProductPlan",
        on_delete=models.SET_NULL,
        related_name="customer_notifications",
        verbose_name="پلن مقصد دکمهٔ خرید",
        null=True,
        blank=True,
    )
    status = models.CharField("وضعیت ارسال", max_length=16, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField("تعداد تلاش‌ها", default=0)
    automatic_retries = models.PositiveIntegerField("تلاش مجدد خودکار", default=0)
    available_at = models.DateTimeField("زمان آمادهٔ ارسال", default=timezone.now)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField("زمان تحویل", null=True, blank=True)
    telegram_message_id = models.BigIntegerField("شناسهٔ پیام تلگرام", null=True, blank=True)
    last_error = models.CharField("آخرین خطا", max_length=32, choices=Error, blank=True, default="")
    last_error_at = models.DateTimeField("زمان آخرین خطا", null=True, blank=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)

    class Meta:
        verbose_name = "اعلان هدیه و کش‌بک مشتری"
        verbose_name_plural = "اعلان‌های هدیه و کش‌بک مشتریان"
        indexes = [
            models.Index(
                fields=["available_at", "id"],
                condition=models.Q(status__in=["pending", "processing"]),
                name="orders_cust_notif_queue_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    kind__in=[
                        "referral_bonus",
                        "invitee_bonus",
                        "cashback",
                        "manual_refund",
                        "manual_order_op",
                        "supplier_fallback_op",
                        "vip_tier_upgrade",
                        "vip_personal_grant",
                        "account_moderation",
                        "c2c_approved",
                        "c2c_rejected",
                        "c2c_operator_alert",
                        "back_in_stock",
                        "sub_expiry_soon",
                        "sub_expired",
                        "warranty_replacement",
                    ],
                    status__in=["pending", "processing", "delivered", "failed"],
                    dedup_key__regex=r"\S",
                    text__regex=r"\S",
                    chat_id__gt=0,
                ),
                name="orders_cust_notif_valid",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} -> {self.chat_id} ({self.get_status_display()})"


class BroadcastCampaign(models.Model):
    """Targeted Telegram broadcast campaign with rate-limit-safe outbox delivery tracking."""

    class Audience(models.TextChoices):
        ALL = "all", "همهٔ کاربران ربات"
        BUYERS = "buyers", "فقط خریداران (دارای حداقل یک خرید موفق)"
        NON_BUYERS = "non_buyers", "کاربران بدون خرید (فرصت تبدیل)"
        PRODUCT_BUYERS = "product_buyers", "خریداران یک محصول خاص"
        POSITIVE_WALLET = "positive_wallet", "کاربران دارای موجودی کیف‌پول"

    class Status(models.TextChoices):
        DRAFT = "draft", "پیش‌نویس (منتظر تأیید ارسال)"
        RUNNING = "running", "در حال ارسال"
        PAUSED = "paused", "متوقف‌شدهٔ موقت"
        COMPLETED = "completed", "تکمیل‌شده"
        CANCELLED = "cancelled", "لغوشده"

    class ButtonKind(models.TextChoices):
        NONE = "none", "بدون دکمه"
        STOREFRONT = "storefront", "دکمهٔ ورود به ویترین فروشگاه در ربات"
        URL = "url", "دکمهٔ لینک وب یا تلگرام (HTTPS)"

    title = models.CharField(
        "عنوان داخلی کمپین",
        max_length=150,
        help_text="فقط برای مدیریت در پنل نمایش داده می‌شود (برای کاربران ارسال نمی‌شود).",
    )
    audience = models.CharField(
        "جامعهٔ هدف",
        max_length=24,
        choices=Audience,
        default=Audience.ALL,
    )
    target_product = models.ForeignKey(
        "catalog.Product",
        verbose_name="محصول هدف (ویژه خریداران محصول خاص)",
        on_delete=models.PROTECT,
        related_name="broadcast_campaigns",
        null=True,
        blank=True,
    )
    body = models.TextField(
        "متن پیام ارسالی",
        max_length=3800,
    )
    button_kind = models.CharField(
        "نوع دکمهٔ شیشه‌ای زیر پیام",
        max_length=16,
        choices=ButtonKind,
        default=ButtonKind.NONE,
        db_default="none",
    )
    button_label = models.CharField(
        "متن روی دکمه (اختیاری)",
        max_length=80,
        blank=True,
        default="",
        db_default="",
    )
    button_url = models.CharField(
        "لینک دکمه (HTTPS — ویژهٔ دکمهٔ لینک)",
        max_length=500,
        blank=True,
        default="",
        db_default="",
    )
    status = models.CharField(
        "وضعیت کمپین",
        max_length=16,
        choices=Status,
        default=Status.DRAFT,
        db_default="draft",
    )
    total_recipients = models.PositiveIntegerField("تعداد کل گیرندگان", default=0)
    sent_count = models.PositiveIntegerField("تحویل موفق", default=0)
    failed_count = models.PositiveIntegerField("ناموفق / بلاک‌شده", default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="ثبت‌کننده در پنل وب",
        on_delete=models.PROTECT,
        related_name="broadcast_campaigns",
        null=True,
        blank=True,
    )
    created_by_telegram_id = models.BigIntegerField("شناسهٔ تلگرام مدیر ثبت‌کننده", null=True, blank=True)
    started_at = models.DateTimeField("زمان شروع ارسال", null=True, blank=True)
    completed_at = models.DateTimeField("زمان تکمیل", null=True, blank=True)
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        verbose_name = "کمپین پیام همگانی"
        verbose_name_plural = "کمپین‌های پیام همگانی"
        ordering = ("-pk",)
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    title__regex=r"\S",
                    body__regex=r"\S",
                    audience__in=["all", "buyers", "non_buyers", "product_buyers", "positive_wallet"],
                    status__in=["draft", "running", "paused", "completed", "cancelled"],
                    button_kind__in=["none", "storefront", "url"],
                ),
                name="orders_broadcast_campaign_valid",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(audience="product_buyers") | models.Q(target_product__isnull=False)
                ),
                name="orders_broadcast_product_target_req",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(button_kind="none", button_url="")
                    | models.Q(button_kind="storefront", button_label__regex=r"\S", button_url="")
                    | models.Q(button_kind="url", button_label__regex=r"\S", button_url__regex=r"^https://\S+$")
                ),
                name="orders_broadcast_button_consistent",
            ),
        ]

    def clean(self):
        super().clean()
        self.title = " ".join((self.title or "").split())
        self.body = (self.body or "").strip()
        self.button_label = " ".join((self.button_label or "").split())
        self.button_url = (self.button_url or "").strip()

        errors = {}
        if not self.title:
            errors["title"] = "عنوان داخلی کمپین الزامی است."
        if not self.body:
            errors["body"] = "متن پیام همگانی نمی‌تواند خالی باشد."

        if self.audience == self.Audience.PRODUCT_BUYERS:
            if self.target_product_id is None:
                errors["target_product"] = "برای جامعهٔ هدف «خریداران یک محصول خاص»، محصول مورد نظر را انتخاب کنید."
        else:
            self.target_product = None

        if self.button_kind == self.ButtonKind.NONE:
            self.button_label = ""
            self.button_url = ""
        elif self.button_kind == self.ButtonKind.STOREFRONT:
            self.button_url = ""
            if not self.button_label:
                self.button_label = "🛍️ مشاهده محصولات فروشگاه"
        elif self.button_kind == self.ButtonKind.URL:
            if not self.button_label:
                errors["button_label"] = "متن روی دکمهٔ لینک را وارد کنید."
            if not is_valid_https_url(self.button_url):
                errors["button_url"] = "لینک دکمه باید یک نشانی معتبر با پیشوند https:// باشد."

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"#{self.pk} · {self.title} ({self.get_status_display()})"


class BroadcastRecipient(models.Model):
    """One per-customer delivery job in a BroadcastCampaign."""

    Error = DeliveryError
    Status = DeliveryJob.Status

    campaign = models.ForeignKey(
        BroadcastCampaign, on_delete=models.CASCADE, related_name="recipients", verbose_name="کمپین",
    )
    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT, related_name="broadcast_deliveries", verbose_name="مشتری",
    )
    chat_id = models.BigIntegerField("شناسهٔ تلگرام گیرنده")
    status = models.CharField("وضعیت ارسال", max_length=16, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField("تعداد تلاش‌ها", default=0)
    automatic_retries = models.PositiveIntegerField("تلاش مجدد خودکار", default=0)
    available_at = models.DateTimeField("زمان آمادهٔ ارسال", default=timezone.now)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField("زمان تحویل", null=True, blank=True)
    telegram_message_id = models.BigIntegerField("شناسهٔ پیام تلگرام", null=True, blank=True)
    last_error = models.CharField("آخرین خطا", max_length=32, choices=Error, blank=True, default="")
    last_error_at = models.DateTimeField("زمان آخرین خطا", null=True, blank=True)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)

    class Meta:
        verbose_name = "گیرندهٔ پیام همگانی"
        verbose_name_plural = "گیرندگان پیام همگانی"
        indexes = [
            models.Index(
                fields=["available_at", "id"],
                condition=models.Q(status__in=["pending", "processing"]),
                name="orders_broadcast_rcpt_q_idx",
            ),
            models.Index(
                fields=["campaign", "status"],
                name="orders_broadcast_camp_st_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "customer"],
                name="orders_unique_broadcast_recipient",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["pending", "processing", "delivered", "failed"],
                    chat_id__gt=0,
                ),
                name="orders_broadcast_rcpt_valid",
            ),
        ]

    def __str__(self):
        return f"کمپین #{self.campaign_id} -> {self.chat_id} ({self.get_status_display()})"


class SupplierFulfillmentJob(models.Model):
    """Transactional leased outbox for provisioning paid resell orders against external supplier APIs."""

    class Status(models.TextChoices):
        PENDING = "pending", "در صف ارسال به API"
        PROCESSING = "processing", "در حال ارتباط با API"
        POLLING = "polling", "منتظر آماده‌شدن نزد تأمین‌کننده"
        COMPLETED = "completed", "تأمین و تحویل شد"
        FALLBACK = "fallback", "منتقل‌شده به صف اپراتور (/manual)"
        FAILED = "failed", "خطای قطعی (نیازمند اقدام)"

    order = models.OneToOneField(
        Order,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="supplier_job",
        verbose_name="سفارش",
    )
    idempotency_key = models.CharField("کلید یکتای ارسال به API", max_length=160, unique=True)
    status = models.CharField("وضعیت تأمین", max_length=16, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField("تعداد تلاش‌های ارسال", default=0)
    poll_attempts = models.PositiveIntegerField("تعداد استعلام‌های وضعیت", default=0)
    queued_at = models.DateTimeField("زمان ثبت در صف", default=timezone.now)
    available_at = models.DateTimeField("زمان تلاش بعدی", default=timezone.now)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField("زمان تکمیل تأمین", null=True, blank=True)
    last_error = models.CharField("علت آخرین خطا", max_length=300, blank=True, default="")
    last_error_at = models.DateTimeField("زمان آخرین خطا", null=True, blank=True)

    class Meta:
        verbose_name = "کار تأمین خودکار از API"
        verbose_name_plural = "کارهای تأمین خودکار از API"
        indexes = [
            models.Index(
                fields=["available_at", "order"],
                condition=models.Q(status__in=["pending", "processing", "polling"]),
                name="orders_supplier_job_queue_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["pending", "processing", "polling", "completed", "fallback", "failed"],
                    idempotency_key__regex=r"\S",
                ),
                name="orders_supplier_job_valid",
            ),
        ]

    def __str__(self):
        return f"تأمین API سفارش {self.order.number} ({self.get_status_display()})"


class VipProgramSettings(models.Model):
    """Singleton database configuration for 4-tier spend-based VIP automatic discounts and Partner tier."""

    vip_tiers_enabled = models.BooleanField(
        "فعال‌بودن ارتقای خودکار ۴ سطح کاربری بر اساس مجموع خرید",
        default=False,
        db_default=False,
        help_text=(
            "با فعال‌سازی، هر مشتری بر اساس مجموع خریدهای قطعی خود در فروشگاه به‌طور خودکار در یکی از سطوح "
            "برنزی، نقره‌ای، طلایی یا الماسی قرار می‌گیرد و درصد تخفیف آن سطح روی خریدهای بعدی اعمال می‌شود."
        ),
    )
    bronze_min_spend_toman = WholeAmountField(
        f"حداقل مجموع خرید برای سطح 🥉 برنزی ({TOMAN_UNIT})",
        max_digits=14,
        decimal_places=0,
        default=1_000_000,
        validators=[MinValueValidator(Decimal("1"))],
    )
    bronze_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف خودکار سطح 🥉 برنزی",
        default=3,
        db_default=3,
        validators=[MaxValueValidator(100)],
    )
    silver_min_spend_toman = WholeAmountField(
        f"حداقل مجموع خرید برای سطح 🥈 نقره‌ای ({TOMAN_UNIT})",
        max_digits=14,
        decimal_places=0,
        default=3_000_000,
        validators=[MinValueValidator(Decimal("1"))],
    )
    silver_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف خودکار سطح 🥈 نقره‌ای",
        default=6,
        db_default=6,
        validators=[MaxValueValidator(100)],
    )
    gold_min_spend_toman = WholeAmountField(
        f"حداقل مجموع خرید برای سطح 🥇 طلایی ({TOMAN_UNIT})",
        max_digits=14,
        decimal_places=0,
        default=10_000_000,
        validators=[MinValueValidator(Decimal("1"))],
    )
    gold_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف خودکار سطح 🥇 طلایی",
        default=10,
        db_default=10,
        validators=[MaxValueValidator(100)],
    )
    diamond_min_spend_toman = WholeAmountField(
        f"حداقل مجموع خرید برای سطح 💎 الماسی ({TOMAN_UNIT})",
        max_digits=14,
        decimal_places=0,
        default=25_000_000,
        validators=[MinValueValidator(Decimal("1"))],
    )
    diamond_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف خودکار سطح 💎 الماسی",
        default=15,
        db_default=15,
        validators=[MaxValueValidator(100)],
    )
    partner_discount_percent = models.PositiveSmallIntegerField(
        "درصد تخفیف پیش‌فرض سطح 🤝 همکار / نماینده",
        default=20,
        db_default=20,
        validators=[MaxValueValidator(100)],
        help_text="درصد تخفیف خودکار برای کاربرانی که مدیر سطح کاربری آن‌ها را روی «همکار / نماینده ویژه» تنظیم کند.",
    )
    allow_stacking_with_coupon = models.BooleanField(
        "امکان استفادهٔ هم‌زمان کد تخفیف روی قیمتِ تخفیف‌خوردهٔ VIP",
        default=True,
        db_default=True,
        help_text="در صورت غیرفعال‌بودن، کاربرانی که تخفیف VIP فعال دارند نمی‌توانند هم‌زمان کد تخفیف نیز وارد کنند.",
    )
    updated_at = models.DateTimeField("آخرین ویرایش", auto_now=True)

    class Meta:
        verbose_name = "تنظیمات سطوح کاربری VIP و همکار"
        verbose_name_plural = "تنظیمات سطوح کاربری VIP و همکار"
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="orders_vip_settings_singleton"),
            models.CheckConstraint(
                condition=models.Q(
                    bronze_min_spend_toman__gte=1,
                    silver_min_spend_toman__gt=models.F("bronze_min_spend_toman"),
                    gold_min_spend_toman__gt=models.F("silver_min_spend_toman"),
                    diamond_min_spend_toman__gt=models.F("gold_min_spend_toman"),
                ),
                name="orders_vip_thresholds_ascending",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    bronze_discount_percent__lte=100,
                    silver_discount_percent__lte=100,
                    gold_discount_percent__lte=100,
                    diamond_discount_percent__lte=100,
                    partner_discount_percent__lte=100,
                    silver_discount_percent__gte=models.F("bronze_discount_percent"),
                    gold_discount_percent__gte=models.F("silver_discount_percent"),
                    diamond_discount_percent__gte=models.F("gold_discount_percent"),
                ),
                name="orders_vip_percents_ascending",
            ),
        ]

    def clean(self):
        super().clean()
        self.pk = 1
        errors = {}
        b_min = self.bronze_min_spend_toman or Decimal(0)
        s_min = self.silver_min_spend_toman or Decimal(0)
        g_min = self.gold_min_spend_toman or Decimal(0)
        d_min = self.diamond_min_spend_toman or Decimal(0)
        if not (b_min >= 1 and b_min < s_min < g_min < d_min):
            errors["silver_min_spend_toman"] = (
                "حد نصاب مبالغ خرید باید اکیداً صعودی باشد (برنزی < نقره‌ای < طلایی < الماسی)."
            )
        b_pct = int(self.bronze_discount_percent or 0)
        s_pct = int(self.silver_discount_percent or 0)
        g_pct = int(self.gold_discount_percent or 0)
        d_pct = int(self.diamond_discount_percent or 0)
        if not (0 <= b_pct <= s_pct <= g_pct <= d_pct <= 100):
            errors["silver_discount_percent"] = (
                "درصد تخفیف سطوح باید صعودی و بین ۰ تا ۱۰۰ باشد (برنزی ≤ نقره‌ای ≤ طلایی ≤ الماسی)."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.pk = 1
        return super().save(*args, **kwargs)

    def __str__(self):
        return "تنظیمات سطوح کاربری VIP و همکار"


_BANK_DIGITS_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_bank_card_number(raw: str | None) -> str:
    cleaned = (raw or "").translate(_BANK_DIGITS_MAP)
    for sep in (" ", "-", "–", "—", "_", ",", "٬", "\u200c", "\t", "\n", "\r"):
        cleaned = cleaned.replace(sep, "")
    return cleaned


def format_bank_card_number(card_number: str, sep: str = "-") -> str:
    norm = normalize_bank_card_number(card_number)
    if len(norm) == 16 and norm.isascii() and norm.isdecimal():
        return sep.join(norm[i : i + 4] for i in range(0, 16, 4))
    return card_number or ""


def normalize_sheba_number(raw: str | None) -> str:
    cleaned = (raw or "").translate(_BANK_DIGITS_MAP).upper()
    for sep in (" ", "-", "–", "—", "_", "\u200c", "\t", "\n", "\r"):
        cleaned = cleaned.replace(sep, "")
    if cleaned and len(cleaned) == 24 and cleaned.isascii() and cleaned.isdecimal():
        cleaned = "IR" + cleaned
    return cleaned


class DestinationBankCardQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True, archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)

    def archive(self):
        now = timezone.now()
        return self.update(is_active=False, archived_at=now, updated_at=now)

    def restore(self):
        now = timezone.now()
        return self.update(is_active=True, archived_at=None, updated_at=now)


class DestinationBankCard(models.Model):
    """Shop-owned destination bank card for Card-to-Card payments with daily limit & rotation."""

    bank_name = models.CharField(
        "نام بانک",
        max_length=80,
        help_text="مانند: بانک ملت، بانک سامان، بانک ملی، بلو بانک",
    )
    card_number = models.CharField(
        "شماره کارت ۱۶ رقمی",
        max_length=24,
        unique=True,
        help_text="۱۶ رقم شماره کارت مقصد (با یا بدون فاصله و خط تیره قابل وارد کردن است).",
    )
    sheba_number = models.CharField(
        "شماره شبا (اختیاری)",
        max_length=34,
        blank=True,
        default="",
        db_default="",
        help_text="اختیاری؛ ۲۴ رقم با پیشوند IR (مانند IR120120000000001234567890).",
    )
    holder_name = models.CharField(
        "نام صاحب کارت",
        max_length=150,
    )
    daily_limit_toman = WholeAmountField(
        f"سقف دریافت روزانه ({TOMAN_UNIT})",
        max_digits=15,
        decimal_places=0,
        default=0,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="۰ یعنی بدون سقف روزانه؛ در صورت تعیین سقف، پس از تکمیل ظرفیت امروز خودکار به کارت بعدی چرخش می‌کند.",
    )
    is_active = models.BooleanField(
        "فعال در چرخش پرداخت",
        default=True,
        db_default=True,
    )
    sort_order = models.PositiveIntegerField(
        "ترتیب اولویت",
        default=0,
        db_default=0,
    )
    last_assigned_at = models.DateTimeField(
        "آخرین تخصیص",
        null=True,
        blank=True,
    )
    archived_at = models.DateTimeField(
        "زمان بایگانی",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین ویرایش", auto_now=True)

    objects = DestinationBankCardQuerySet.as_manager()

    class Meta:
        verbose_name = "شماره کارت مقصد (کارت‌به‌کارت)"
        verbose_name_plural = "شماره‌کارت‌های مقصد (کارت‌به‌کارت)"
        ordering = ("sort_order", "pk")
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        bank_name__regex=r"\S",
                        holder_name__regex=r"\S",
                        card_number__regex=r"^[0-9]{16}$",
                        daily_limit_toman__gte=0,
                    )
                    & (models.Q(sheba_number="") | models.Q(sheba_number__regex=r"^IR[0-9]{24}$"))
                ),
                name="orders_dest_card_valid_fields",
            ),
        ]

    @property
    def formatted_card_number(self) -> str:
        return format_bank_card_number(self.card_number, sep="-")

    @property
    def spaced_card_number(self) -> str:
        return format_bank_card_number(self.card_number, sep=" ")

    @property
    def masked_card_number(self) -> str:
        if len(self.card_number or "") == 16:
            return f"{self.card_number[:4]}-****-****-{self.card_number[-4:]}"
        return self.card_number or ""

    def clean(self):
        super().clean()
        self.bank_name = " ".join((self.bank_name or "").split())
        self.holder_name = " ".join((self.holder_name or "").split())
        self.card_number = normalize_bank_card_number(self.card_number)
        self.sheba_number = normalize_sheba_number(self.sheba_number)
        if self.archived_at is not None:
            self.is_active = False

        errors = {}
        if not self.bank_name:
            errors["bank_name"] = "نام بانک را وارد کنید."
        if not self.holder_name:
            errors["holder_name"] = "نام صاحب کارت را وارد کنید."
        if not (len(self.card_number) == 16 and self.card_number.isascii() and self.card_number.isdecimal()):
            errors["card_number"] = "شماره کارت باید دقیقاً ۱۶ رقم عددی معتبر باشد."
        if self.sheba_number and not (
            len(self.sheba_number) == 26
            and self.sheba_number.startswith("IR")
            and self.sheba_number[2:].isascii()
            and self.sheba_number[2:].isdecimal()
        ):
            errors["sheba_number"] = "شماره شبا باید با IR شروع شود و شامل ۲۴ رقم باشد (مجموعاً ۲۶ کاراکتر)."
        if self.daily_limit_toman is not None and self.daily_limit_toman < 0:
            errors["daily_limit_toman"] = "سقف روزانه نمی‌تواند منفی باشد (۰ برای نامحدود)."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.bank_name = " ".join((self.bank_name or "").split())
        self.holder_name = " ".join((self.holder_name or "").split())
        self.card_number = normalize_bank_card_number(self.card_number)
        self.sheba_number = normalize_sheba_number(self.sheba_number)
        if self.archived_at is not None:
            self.is_active = False
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.bank_name} · {self.formatted_card_number} ({self.holder_name})"


class CardToCardSubmission(models.Model):
    """Customer Card-to-Card transfer receipt awaiting 1-click operator approval or rejection."""

    class TargetKind(models.TextChoices):
        ORDER = "order", "خرید سفارش"
        TOPUP = "topup", "شارژ کیف‌پول"

    class Status(models.TextChoices):
        AWAITING_RECEIPT = "awaiting_receipt", "منتظر ارسال رسید مشتری"
        PENDING_REVIEW = "pending_review", "منتظر تأیید اپراتور"
        APPROVED = "approved", "تأیید و تکمیل‌شده"
        REJECTED = "rejected", "ردشده توسط اپراتور"
        CANCELLED = "cancelled", "لغو یا منقضی‌شده"

    number = models.CharField("شمارهٔ درخواست کارت‌به‌کارت", max_length=40, unique=True)
    customer = models.ForeignKey(
        Customer,
        on_delete=models.PROTECT,
        related_name="c2c_submissions",
        verbose_name="مشتری",
    )
    target_kind = models.CharField("نوع تراکنش", max_length=16, choices=TargetKind)
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="c2c_submissions",
        verbose_name="سفارش مرتبط",
        null=True,
        blank=True,
    )
    wallet_topup = models.OneToOneField(
        WalletTopUp,
        on_delete=models.PROTECT,
        related_name="c2c_submission",
        verbose_name="شارژ کیف‌پول مرتبط",
        null=True,
        blank=True,
    )
    destination_card = models.ForeignKey(
        DestinationBankCard,
        on_delete=models.PROTECT,
        related_name="submissions",
        verbose_name="کارت مقصد",
    )
    card_number_snapshot = models.CharField("شماره کارت مقصد (ثبت‌شده)", max_length=16)
    bank_name_snapshot = models.CharField("نام بانک مقصد (ثبت‌شده)", max_length=80)
    holder_name_snapshot = models.CharField("صاحب کارت مقصد (ثبت‌شده)", max_length=150)
    sheba_number_snapshot = models.CharField(
        "شماره شبای مقصد (ثبت‌شده)",
        max_length=34,
        blank=True,
        default="",
        db_default="",
    )
    amount_toman = WholeAmountField(
        f"مبلغ قابل واریز ({TOMAN_UNIT})",
        max_digits=18,
        decimal_places=0,
    )
    status = models.CharField(
        "وضعیت رسید",
        max_length=20,
        choices=Status,
        default=Status.AWAITING_RECEIPT,
        db_default="awaiting_receipt",
    )
    tracking_code = models.CharField(
        "کد پیگیری / شماره مرجع ارسالی مشتری",
        max_length=160,
        blank=True,
        default="",
        db_default="",
    )
    customer_note = models.CharField(
        "توضیحات / کپشن رسید مشتری",
        max_length=600,
        blank=True,
        default="",
        db_default="",
    )
    receipt_photo_file_id = models.CharField(
        "شناسهٔ تصویر رسید در تلگرام (file_id)",
        max_length=255,
        blank=True,
        default="",
        db_default="",
    )
    submitted_at = models.DateTimeField("زمان ارسال رسید", null=True, blank=True)
    reviewed_at = models.DateTimeField("زمان بررسی اپراتور", null=True, blank=True)
    reviewed_by_staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="reviewed_c2c_submissions",
        verbose_name="اپراتور بررسی‌کننده (پنل وب)",
        null=True,
        blank=True,
    )
    reviewed_by_telegram_id = models.BigIntegerField(
        "شناسهٔ تلگرام ادمین بررسی‌کننده",
        null=True,
        blank=True,
    )
    rejection_reason = models.CharField(
        "علت رد پرداخت",
        max_length=400,
        blank=True,
        default="",
        db_default="",
    )
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        verbose_name = "رسید پرداخت کارت‌به‌کارت"
        verbose_name_plural = "رسیدهای پرداخت کارت‌به‌کارت"
        ordering = ("-pk",)
        permissions = [
            ("review_card_to_card", "تأیید یا رد رسیدهای پرداخت کارت‌به‌کارت"),
        ]
        indexes = [
            models.Index(fields=["status", "-submitted_at", "-id"], name="orders_c2c_status_idx"),
            models.Index(fields=["destination_card", "status", "created_at"], name="orders_c2c_card_daily_idx"),
            models.Index(fields=["customer", "-created_at"], name="orders_c2c_customer_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(target_kind="order", order__isnull=False, wallet_topup__isnull=True)
                    | models.Q(target_kind="topup", order__isnull=True, wallet_topup__isnull=False)
                ),
                name="orders_c2c_target_xor",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    number__regex=r"\S",
                    card_number_snapshot__regex=r"^[0-9]{16}$",
                    bank_name_snapshot__regex=r"\S",
                    holder_name_snapshot__regex=r"\S",
                    amount_toman__gt=0,
                    status__in=["awaiting_receipt", "pending_review", "approved", "rejected", "cancelled"],
                ),
                name="orders_c2c_valid_fields",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status__in=["awaiting_receipt", "rejected", "cancelled"])
                    | models.Q(tracking_code__regex=r"\S")
                    | models.Q(receipt_photo_file_id__regex=r"\S")
                ),
                name="orders_c2c_receipt_present",
            ),
        ]

    @property
    def formatted_card_snapshot(self) -> str:
        return format_bank_card_number(self.card_number_snapshot, sep="-")

    @property
    def spaced_card_snapshot(self) -> str:
        return format_bank_card_number(self.card_number_snapshot, sep=" ")

    def __str__(self):
        return f"{self.number} · {self.get_target_kind_display()} ({self.get_status_display()})"


class StockWaitlistEntry(models.Model):
    """Customer 'Notify me when back in stock' subscription for an out-of-stock ProductPlan."""

    class Status(models.TextChoices):
        WAITING = "waiting", "در انتظار موجود شدن"
        NOTIFIED = "notified", "اطلاع‌رسانی‌شده"
        CANCELLED = "cancelled", "لغوشده توسط مشتری"

    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name="stock_waitlist_entries",
        verbose_name="مشتری",
    )
    plan = models.ForeignKey(
        "catalog.ProductPlan",
        on_delete=models.CASCADE,
        related_name="waitlist_entries",
        verbose_name="پلن مورد نظر",
    )
    status = models.CharField(
        "وضعیت انتظار",
        max_length=16,
        choices=Status,
        default=Status.WAITING,
        db_default="waiting",
    )
    notified_at = models.DateTimeField("زمان ارسال اعلان موجودشدن", null=True, blank=True)
    created_at = models.DateTimeField("زمان ثبت درخواست", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        verbose_name = "درخواست خبرم کن (موجودی)"
        verbose_name_plural = "لیست انتظار موجود شدن محصولات"
        ordering = ("-created_at", "-pk")
        indexes = [
            models.Index(
                fields=["plan", "created_at"],
                condition=models.Q(status="waiting"),
                name="orders_waitlist_plan_wait_idx",
            ),
            models.Index(
                fields=["customer", "status"],
                name="orders_waitlist_cust_st_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["customer", "plan"],
                condition=models.Q(status="waiting"),
                name="orders_unique_active_waitlist",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["waiting", "notified", "cancelled"]),
                name="orders_waitlist_status_valid",
            ),
        ]

    def __str__(self):
        return f"{self.customer.display_name} -> پلن #{self.plan_id} ({self.get_status_display()})"


class WarrantyReplacement(models.Model):
    """Immutable audit record of an operator-issued 1-click warranty stock replacement."""

    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="warranty_replacements",
        verbose_name="سفارش",
    )
    ticket = models.ForeignKey(
        SupportTicket,
        on_delete=models.PROTECT,
        related_name="warranty_replacements",
        verbose_name="تیکت پشتیبانی مرتبط",
        null=True,
        blank=True,
    )
    replaced_stock_unit = models.ForeignKey(
        "catalog.StockUnit",
        on_delete=models.PROTECT,
        related_name="warranty_replaced_records",
        verbose_name="واحد موجودی معیوب (بایگانی‌شده)",
        null=True,
        blank=True,
    )
    replacement_stock_unit = models.OneToOneField(
        "catalog.StockUnit",
        on_delete=models.PROTECT,
        related_name="warranty_replacement_record",
        verbose_name="واحد موجودی جایگزین جدید",
    )
    operator_staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="issued_warranty_replacements",
        verbose_name="اپراتور پنل وب",
        null=True,
        blank=True,
    )
    operator_telegram_id = models.BigIntegerField(
        "شناسهٔ تلگرام اپراتور ربات",
        null=True,
        blank=True,
    )
    note = models.CharField(
        "توضیح گارانتی / علت تعویض",
        max_length=500,
        blank=True,
        default="",
        db_default="",
    )
    created_at = models.DateTimeField("زمان تعویض", auto_now_add=True)

    class Meta:
        verbose_name = "سابقهٔ تعویض گارانتی اکانت"
        verbose_name_plural = "سوابق تعویض گارانتی اکانت"
        ordering = ("-created_at", "-pk")
        permissions = [
            ("replace_warranty_stock", "تعویض یک‌کلیکه اکانت گارانتی از انبار"),
        ]
        indexes = [
            models.Index(fields=["order", "-created_at"], name="orders_warranty_rep_ord_idx"),
        ]

    def __str__(self):
        return f"گارانتی سفارش {self.order.number} -> واحد #{self.replacement_stock_unit_id}"
