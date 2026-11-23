from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan
from catalog.selectors import get_sellable_plans, get_sellable_products
from catalog.services import (
    archive_plans,
    archive_products,
    restore_plans,
    restore_products,
)


class CatalogServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create(name="اشتراک", slug="subscriptions")
        cls.product = Product.objects.create(
            category=cls.category, name="محصول", slug="product"
        )
        cls.plan = ProductPlan.objects.create(
            product=cls.product, name="ماهانه", price=100000, duration_days=30
        )
        cls.archived_plan = ProductPlan.objects.create(
            product=cls.product,
            name="پلن قدیمی",
            price=90000,
            duration_days=15,
            is_active=False,
        )

    def test_archive_and_restore_product_preserve_plan_states_and_values(self):
        selected = Product.objects.filter(pk=self.product.pk)
        self.assertEqual(archive_products(selected), 1)
        self.assertFalse(get_sellable_products().exists())
        self.assertFalse(get_sellable_plans().exists())
        self.product.refresh_from_db()
        self.plan.refresh_from_db()
        self.archived_plan.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertTrue(self.plan.is_active)
        self.assertFalse(self.archived_plan.is_active)

        self.assertEqual(restore_products(selected), 1)
        self.assertQuerySetEqual(get_sellable_products(), [self.product])
        self.assertQuerySetEqual(get_sellable_plans(), [self.plan])
        self.archived_plan.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertFalse(self.archived_plan.is_active)
        self.assertEqual(self.plan.price, Decimal("100000"))
        self.assertEqual(self.plan.duration_days, 30)
        self.assertEqual(ProductPlan.objects.count(), 2)

    def test_archive_and_restore_plan_preserve_price_duration_and_parent(self):
        selected = ProductPlan.objects.filter(pk=self.plan.pk)
        self.assertEqual(archive_plans(selected), 1)
        self.assertFalse(get_sellable_products().exists())
        self.plan.refresh_from_db()
        self.product.refresh_from_db()
        self.assertFalse(self.plan.is_active)
        self.assertTrue(self.product.is_active)
        self.assertEqual(restore_plans(selected), 1)
        self.plan.refresh_from_db()
        self.assertTrue(self.plan.is_active)
        self.assertEqual(self.plan.price, Decimal("100000"))
        self.assertEqual(self.plan.duration_days, 30)
        self.assertEqual(self.plan.product_id, self.product.pk)

    def test_restore_plan_does_not_restore_archived_parent(self):
        archive_products(Product.objects.filter(pk=self.product.pk))
        restore_plans(ProductPlan.objects.filter(pk=self.archived_plan.pk))
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertFalse(get_sellable_plans().exists())

    def test_product_mutations_are_idempotent(self):
        selected = Product.objects.filter(pk=self.product.pk)
        self.assertEqual(archive_products(selected), 1)
        self.assertEqual(archive_products(selected), 0)
        self.assertEqual(restore_products(selected), 1)
        self.assertEqual(restore_products(selected), 0)

    def test_plan_mutations_are_idempotent(self):
        selected = ProductPlan.objects.filter(pk=self.plan.pk)
        self.assertEqual(archive_plans(selected), 1)
        self.assertEqual(archive_plans(selected), 0)
        self.assertEqual(restore_plans(selected), 1)
        self.assertEqual(restore_plans(selected), 0)

    def test_only_selected_products_and_plans_are_changed(self):
        other = Product.objects.create(
            category=self.category, name="محصول دیگر", slug="other"
        )
        other_plan = ProductPlan.objects.create(
            product=other, name="ماهانه", price=200000, duration_days=30
        )
        archive_products(Product.objects.filter(pk=self.product.pk))
        archive_plans(ProductPlan.objects.filter(pk=self.plan.pk))
        other.refresh_from_db()
        other_plan.refresh_from_db()
        self.assertTrue(other.is_active)
        self.assertTrue(other_plan.is_active)

    def test_product_archive_and_restore_update_timestamp(self):
        selected = Product.objects.filter(pk=self.product.pk)
        old_time = timezone.now() - timedelta(days=1)
        for action in (archive_products, restore_products):
            selected.update(updated_at=old_time)
            action(selected)
            self.product.refresh_from_db()
            self.assertGreater(self.product.updated_at, old_time)

    def test_plan_archive_and_restore_update_timestamp(self):
        selected = ProductPlan.objects.filter(pk=self.plan.pk)
        old_time = timezone.now() - timedelta(days=1)
        for action in (archive_plans, restore_plans):
            selected.update(updated_at=old_time)
            action(selected)
            self.plan.refresh_from_db()
            self.assertGreater(self.plan.updated_at, old_time)
