from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone


TOMAN_UNIT = "تومان"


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
