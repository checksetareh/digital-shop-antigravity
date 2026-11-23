from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase

from catalog.models import Category, Product, ProductPlan


class CatalogModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create(name="اشتراک", slug="subscriptions")
        cls.product = Product.objects.create(
            category=cls.category, name="محصول آزمایشی", slug="sample-product"
        )
        cls.plan = ProductPlan.objects.create(
            product=cls.product,
            name="ماهانه",
            price=Decimal("250000"),
            duration_days=30,
        )

    def test_product_and_category_details_are_editable(self):
        self.category.name = "دسته جدید"
        self.category.slug = "دسته-جدید"
        self.category.full_clean()
        self.category.save()
        self.product.name = "نام جدید"
        self.product.description = "توضیحات جدید"
        self.product.slug = "محصول-جدید"
        self.product.full_clean()
        self.product.save()
        self.category.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.category.name, "دسته جدید")
        self.assertEqual(self.product.name, "نام جدید")
        self.assertEqual(self.product.description, "توضیحات جدید")
        self.assertEqual(self.product.slug, "محصول-جدید")

    def test_price_and_duration_change_only_the_selected_plan(self):
        other = ProductPlan.objects.create(
            product=self.product, name="سالانه", price=2000000, duration_days=365
        )
        self.plan.price = Decimal("300000")
        self.plan.duration_days = 31
        self.plan.full_clean()
        self.plan.save()
        self.plan.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.plan.price, Decimal("300000"))
        self.assertEqual(self.plan.duration_days, 31)
        self.assertEqual(other.price, Decimal("2000000"))
        self.assertEqual(other.duration_days, 365)

    def test_zero_price_and_one_day_are_valid(self):
        self.plan.price = Decimal("0")
        self.plan.duration_days = 1
        self.plan.full_clean()
        self.plan.save()
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.price, Decimal("0"))
        self.assertEqual(self.plan.duration_days, 1)

    def test_negative_price_is_rejected_by_validation(self):
        self.plan.price = Decimal("-1")
        with self.assertRaises(ValidationError) as error:
            self.plan.full_clean()
        self.assertIn("price", error.exception.message_dict)

    def test_fractional_toman_is_rejected_by_validation(self):
        self.plan.price = Decimal("100.5")
        with self.assertRaises(ValidationError) as error:
            self.plan.full_clean()
        self.assertIn("price", error.exception.message_dict)

    def test_zero_duration_is_rejected_by_validation(self):
        self.plan.duration_days = 0
        with self.assertRaises(ValidationError) as error:
            self.plan.full_clean()
        self.assertIn("duration_days", error.exception.message_dict)

    def test_negative_price_is_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductPlan.objects.filter(pk=self.plan.pk).update(price=-1)

    def test_zero_duration_is_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductPlan.objects.filter(pk=self.plan.pk).update(duration_days=0)

    def test_category_with_products_is_protected_from_cascade_deletion(self):
        with self.assertRaises(ProtectedError):
            self.category.delete()
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_product_with_plans_is_protected_from_cascade_deletion(self):
        with self.assertRaises(ProtectedError):
            self.product.delete()
        self.assertTrue(ProductPlan.objects.filter(pk=self.plan.pk).exists())

    def test_archived_products_remain_visible_to_default_manager(self):
        self.product.is_active = False
        self.product.save()
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertFalse(Product.objects.active().filter(pk=self.product.pk).exists())
