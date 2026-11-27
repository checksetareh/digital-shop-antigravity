"""Customer accounts, credit ledger, historical orders and settlements."""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from catalog.models import TOMAN_UNIT


class Customer(models.Model):
    telegram_id = models.BigIntegerField("شناسهٔ تلگرام", unique=True)
    display_name = models.CharField("نام نمایشی", max_length=256)
    username = models.CharField("نام کاربری تلگرام", max_length=64, blank=True)
    joined_at = models.DateTimeField("زمان اولین عضویت", auto_now_add=True)

    class Meta:
        verbose_name = "مشتری"
        verbose_name_plural = "مشتریان"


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

    customer = models.ForeignKey(
        Customer, verbose_name="مشتری", on_delete=models.PROTECT, related_name="credit_entries",
    )
    amount = WholeAmountField("مبلغ تغییر", max_digits=18, decimal_places=0)
    unit = models.CharField("واحد", max_length=32, blank=True)
    confirmed = models.BooleanField("قطعی", default=False)
    created_at = models.DateTimeField("زمان ثبت", auto_now_add=True)
    reference = models.CharField("مرجع رویداد", max_length=160, unique=True)

    class Meta:
        verbose_name = "گردش اعتبار"
        verbose_name_plural = "گردش‌های اعتبار"
        constraints = [
            models.CheckConstraint(condition=~models.Q(reference=""), name="orders_credit_reference_nonempty"),
        ]


class Order(models.Model):
    """An order as recorded by the sales system, independent of the current catalog."""

    class Status(models.TextChoices):
        PENDING = "pending", "در انتظار پرداخت"
        CONFIRMED = "confirmed", "تأییدشده"
        CANCELLED = "cancelled", "لغوشده"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="orders", verbose_name="مشتری")
    number = models.CharField("شمارهٔ سفارش", max_length=80, unique=True)
    product_name = models.CharField("نام محصول در زمان سفارش", max_length=200)
    plan_name = models.CharField("نام پلن در زمان سفارش", max_length=150)
    duration_days = models.PositiveIntegerField("مدت سفارش (روز)", validators=[MinValueValidator(1)])
    placed_at = models.DateTimeField("زمان سفارش", default=timezone.now)
    unit = models.CharField("واحد مبلغ سفارش", max_length=32)
    amount = WholeAmountField("مبلغ سفارش پس از تخفیف", max_digits=18, decimal_places=0)
    discount_amount = WholeAmountField("تخفیف ثبت‌شده", max_digits=18, decimal_places=0, default=0)
    status = models.CharField("وضعیت سفارش", max_length=16, choices=Status, default=Status.PENDING)

    class Meta:
        verbose_name = "سفارش"
        verbose_name_plural = "سفارش‌ها"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(number__regex=r"\S", unit__regex=r"\S", product_name__regex=r"\S", plan_name__regex=r"\S"),
                name="orders_snapshot_text_present",
            ),
            models.CheckConstraint(condition=models.Q(duration_days__gte=1), name="orders_duration_positive"),
            models.CheckConstraint(
                condition=models.Q(amount__gte=0, discount_amount__gte=0), name="orders_amounts_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "confirmed", "cancelled"]), name="orders_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["customer", "-placed_at", "-id"], condition=models.Q(status="confirmed"),
                name="orders_confirmed_history_idx",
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
