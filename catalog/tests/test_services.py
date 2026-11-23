from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan
from catalog.selectors import (
    get_sellable_categories,
    get_sellable_plans,
    get_sellable_products,
)
from catalog.services import (
    archive_categories,
    archive_plans,
    archive_products,
    restore_categories,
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

    def test_archive_and_restore_category_preserve_children_and_sale_visibility(self):
        archived_product = Product.objects.create(
            category=self.category,
            name="محصول بایگانی‌شده",
            slug="archived-product",
            is_active=False,
        )
        for active in (True, False):
            ProductPlan.objects.create(
                product=archived_product,
                name="پلن محصول بایگانی‌شده",
                price=75000,
                duration_days=20,
                is_active=active,
            )
        children = Product.objects.filter(category=self.category).order_by("pk")
        plans = ProductPlan.objects.filter(
            product__category=self.category
        ).order_by("pk")
        product_values = list(children.values_list("pk", "is_active", "updated_at"))
        plan_values = list(plans.values_list(
            "pk", "product_id", "is_active", "price", "duration_days", "updated_at"
        ))
        selected = Category.objects.filter(pk=self.category.pk)

        self.assertEqual(archive_categories(selected), 1)
        self.category.refresh_from_db()
        self.assertFalse(self.category.is_active)
        self.assertFalse(get_sellable_categories().exists())
        self.assertFalse(get_sellable_products().exists())
        self.assertFalse(get_sellable_plans().exists())
        self.assertEqual(
            list(children.values_list("pk", "is_active", "updated_at")),
            product_values,
        )
        self.assertEqual(list(plans.values_list(
            "pk", "product_id", "is_active", "price", "duration_days", "updated_at"
        )), plan_values)

        self.assertEqual(restore_categories(selected), 1)
        self.category.refresh_from_db()
        self.assertTrue(self.category.is_active)
        self.assertQuerySetEqual(get_sellable_categories(), [self.category])
        self.assertQuerySetEqual(get_sellable_products(), [self.product])
        self.assertQuerySetEqual(get_sellable_plans(), [self.plan])
        self.assertEqual(
            get_sellable_products().get(pk=self.product.pk).sellable_plans,
            [self.plan],
        )
        self.assertEqual(
            list(children.values_list("pk", "is_active", "updated_at")),
            product_values,
        )
        self.assertEqual(list(plans.values_list(
            "pk", "product_id", "is_active", "price", "duration_days", "updated_at"
        )), plan_values)

    def test_category_mutations_are_idempotent(self):
        selected = Category.objects.filter(pk=self.category.pk)
        self.assertEqual(archive_categories(selected), 1)
        self.assertEqual(archive_categories(selected), 0)
        self.assertEqual(restore_categories(selected), 1)
        self.assertEqual(restore_categories(selected), 0)

    def test_category_mutations_leave_unselected_categories_unchanged(self):
        active = Category.objects.create(name="فعال دیگر", slug="other-active")
        archived = Category.objects.create(
            name="بایگانی دیگر", slug="other-archived", is_active=False
        )
        selected = Category.objects.filter(pk=self.category.pk)
        unselected = Category.objects.filter(pk__in=[active.pk, archived.pk]).order_by("pk")
        original_values = list(unselected.values_list("pk", "is_active", "updated_at"))
        for action in (archive_categories, restore_categories):
            self.assertEqual(action(selected), 1)
            self.assertEqual(
                list(unselected.values_list("pk", "is_active", "updated_at")),
                original_values,
            )

    def test_category_archive_and_restore_update_timestamp(self):
        selected = Category.objects.filter(pk=self.category.pk)
        old_time = timezone.now() - timedelta(days=1)
        for action in (archive_categories, restore_categories):
            selected.update(updated_at=old_time)
            self.assertEqual(action(selected), 1)
            self.category.refresh_from_db()
            self.assertGreater(self.category.updated_at, old_time)

    def test_restore_category_without_sellable_children_does_not_list_it(self):
        archive_products(Product.objects.filter(pk=self.product.pk))
        selected = Category.objects.filter(pk=self.category.pk)
        archive_categories(selected)
        self.assertEqual(restore_categories(selected), 1)
        self.category.refresh_from_db()
        self.assertTrue(self.category.is_active)
        self.assertFalse(get_sellable_categories().exists())
        self.assertFalse(get_sellable_products().exists())
        self.assertFalse(get_sellable_plans().exists())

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
