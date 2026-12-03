from decimal import Decimal

from django.test import TestCase

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.selectors import (
    get_sellable_categories,
    get_sellable_plans,
    get_sellable_products,
    storefront_products,
)
from orders.models import Customer, Order


class CatalogSelectorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create(name="اشتراک", slug="subscriptions")
        cls.product = Product.objects.create(
            category=cls.category, name="محصول", slug="product", sort_order=2
        )
        cls.plan = ProductPlan.objects.create(
            product=cls.product, name="ماهانه", price=100000, duration_days=30,
            sort_order=2,
        )
        cls.second_plan = ProductPlan.objects.create(
            product=cls.product, name="سالانه", price=900000, duration_days=365,
            sort_order=1,
        )
        cls.archived_plan = ProductPlan.objects.create(
            product=cls.product, name="قدیمی", price=80000, duration_days=15,
            is_active=False,
        )

    def test_products_without_plans_are_not_sellable(self):
        Product.objects.create(category=self.category, name="بدون پلن", slug="empty")
        self.assertQuerySetEqual(get_sellable_products(), [self.product])

    def test_products_with_only_archived_plans_are_not_sellable(self):
        ProductPlan.objects.filter(product=self.product).update(is_active=False)
        self.assertFalse(get_sellable_products().exists())
        self.assertFalse(get_sellable_categories().exists())

    def test_archived_products_and_their_active_plans_are_not_sellable(self):
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        self.assertFalse(get_sellable_products().exists())
        self.assertFalse(get_sellable_plans().exists())
        self.assertFalse(get_sellable_categories().exists())

    def test_inactive_category_hides_products_and_plans(self):
        Category.objects.filter(pk=self.category.pk).update(is_active=False)
        self.assertFalse(get_sellable_products().exists())
        self.assertFalse(get_sellable_plans().exists())
        self.assertFalse(get_sellable_categories().exists())

    def test_multiple_active_plans_do_not_duplicate_products_or_categories(self):
        self.assertQuerySetEqual(get_sellable_products(), [self.product])
        self.assertQuerySetEqual(get_sellable_categories(), [self.category])

    def test_category_requires_active_product_with_active_plan(self):
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        Product.objects.create(category=self.category, name="بدون پلن", slug="empty")
        self.assertFalse(get_sellable_categories().exists())

    def test_empty_categories_are_not_sellable(self):
        Category.objects.create(name="دسته خالی", slug="empty")
        self.assertQuerySetEqual(get_sellable_categories(), [self.category])

    def test_plan_selection_honors_product_and_ignores_archived_plans(self):
        other = Product.objects.create(
            category=self.category, name="محصول دیگر", slug="other"
        )
        ProductPlan.objects.create(
            product=other, name="دیگر", price=50000, duration_days=10
        )
        self.assertQuerySetEqual(
            get_sellable_plans(product_id=self.product.pk),
            [self.second_plan, self.plan],
        )
        self.assertFalse(get_sellable_plans(product_id=0).exists())

    def test_prefetched_plans_are_sellable_and_ordered_without_extra_queries(self):
        with self.assertNumQueries(2):
            products = list(get_sellable_products())
            self.assertEqual(products[0].category.name, "اشتراک")
            self.assertEqual(products[0].sellable_plans, [self.second_plan, self.plan])

    def test_stock_counts_include_only_available_units_and_preserve_empty_plans(self):
        customer = Customer.objects.create(telegram_id=7_123_456_789, display_name="آزمایشی")
        for index, status in enumerate((
            StockUnit.Status.AVAILABLE, StockUnit.Status.AVAILABLE, StockUnit.Status.ARCHIVED,
            StockUnit.Status.RESERVED, StockUnit.Status.SOLD,
        )):
            order = None
            if status in (StockUnit.Status.RESERVED, StockUnit.Status.SOLD):
                order = Order.objects.create(
                    customer=customer, number=f"stock-count-{index}", product_name="تستی",
                    plan_name="ماهانه", duration_days=30, unit=ProductPlan.PRICE_UNIT, amount=100000,
                )
            StockUnit.objects.create(
                plan=self.plan, kind=StockUnit.Kind.CODE, status=status, order=order,
                fingerprint=f"{index:064x}", ciphertext="synthetic",
            )
        expected = [(self.second_plan.pk, 0), (self.plan.pk, 2)]
        with self.assertNumQueries(1):
            plans = get_sellable_plans(self.product.pk)
            self.assertEqual([(p.pk, p.available_count) for p in plans], expected)
        with self.assertNumQueries(2):
            product = get_sellable_products().get(pk=self.product.pk)
            self.assertEqual([(p.pk, p.available_count) for p in product.sellable_plans], expected)
        StockUnit.objects.create(plan=self.archived_plan, status=StockUnit.Status.AVAILABLE, kind=StockUnit.Kind.CODE,
                                 fingerprint="f" * 64, ciphertext="synthetic")
        with self.assertNumQueries(1):
            overview = storefront_products().get(pk=self.product.pk)
            self.assertEqual(overview.available_count, 2)
            self.assertNotEqual(overview.first_plan_id, overview.last_plan_id)
        ProductPlan.objects.filter(pk=self.second_plan.pk).archive()
        overview = storefront_products().get(pk=self.product.pk)
        self.assertEqual((overview.first_plan_id, overview.last_plan_id, overview.plan_price),
                         (self.plan.pk, self.plan.pk, self.plan.price))

    def test_products_follow_database_display_order(self):
        first = Product.objects.create(
            category=self.category, name="اول", slug="first", sort_order=1
        )
        ProductPlan.objects.create(
            product=first, name="ماهانه", price=10000, duration_days=30
        )
        self.assertQuerySetEqual(get_sellable_products(), [first, self.product])

    def test_selection_reads_updated_names_prices_and_durations(self):
        Product.objects.filter(pk=self.product.pk).update(name="نام تازه")
        ProductPlan.objects.filter(pk=self.plan.pk).update(
            name="پلن تازه", price=120000, duration_days=31
        )
        selected = get_sellable_plans(product_id=self.product.pk).get(pk=self.plan.pk)
        self.assertEqual(selected.product.name, "نام تازه")
        self.assertEqual(selected.name, "پلن تازه")
        self.assertEqual(selected.price, Decimal("120000"))
        self.assertEqual(selected.duration_days, 31)
