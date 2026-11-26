from django.test import TestCase

from catalog.models import Category, Product, ProductPlan
from catalog.services import archive_plans, archive_products
from telegram_bot.catalog import render_menu


class CatalogMenuPagingTests(TestCase):
    @staticmethod
    def buttons(menu):
        return [button for row in menu.markup.inline_keyboard for button in row]

    def follow(self, menu, label):
        matches = [button for button in self.buttons(menu) if button.text.startswith(label)]
        self.assertTrue(matches, f"No button starting with {label!r}")
        return render_menu(matches[0].callback_data)

    def assert_telegram_limits(self, *menus):
        for menu in menus:
            self.assertLessEqual(len(menu.text.encode("utf-16-le")) // 2, 4096)
            for button in self.buttons(menu):
                self.assertTrue(button.callback_data.startswith("catalog:"))
                self.assertLessEqual(len(button.callback_data.encode("utf-8")), 64)

    def make_paged_catalog(self):
        category = Category.objects.create(name="اشتراک‌ها", slug="subscriptions")
        products = []
        for index in range(10):
            product = Product.objects.create(
                pk=9_223_372_036_854_775_800 - index,
                category=category, name=f"محصول {index}", slug=f"product-{index}",
                sort_order=index,
            )
            ProductPlan.objects.create(
                product=product, name="ماهانه", price=100000, duration_days=30
            )
            products.append(product)
        return products

    def test_storefront_query_count_is_independent_of_each_product_button(self):
        products = self.make_paged_catalog()
        Product.objects.update(is_active=False)
        for size, queries in ((1, 2), (7, 2), (10, 3)):
            with self.subTest(size=size):
                Product.objects.filter(sort_order__lt=size).update(is_active=True)
                with self.assertNumQueries(queries):
                    home = render_menu()
                shown = [b.text for b in self.buttons(home) if b.text.startswith("محصول ")]
                self.assertEqual(shown, [p.name for p in products[:min(size, 8)]])

        self.assertIn("صفحهٔ ۱ از ۲", home.text)
        with self.assertNumQueries(3):
            second = self.follow(home, "بعدی")
        self.assertIn("صفحهٔ ۲ از ۲", second.text)
        self.assertEqual(
            [b.text for b in self.buttons(second) if b.text.startswith("محصول ")],
            [p.name for p in products[8:]],
        )

    def test_opening_product_and_selecting_a_plan_each_read_the_current_catalog_once(self):
        single, multiple = self.make_paged_catalog()[:2]
        yearly = ProductPlan.objects.create(
            product=multiple, name="سالانه", duration_days=365, price=900000,
        )
        home = render_menu()
        with self.assertNumQueries(1):
            summary = self.follow(home, single.name)
        self.assertIn("۱۰۰٬۰۰۰ تومان", summary.text)
        with self.assertNumQueries(1):
            choices = self.follow(home, multiple.name)
        old_button = next(b for b in self.buttons(choices) if yearly.name in b.text)
        self.assertIn("۹۰۰٬۰۰۰ تومان", old_button.text)

        yearly.price = 950000
        yearly.save(update_fields=["price"])
        with self.assertNumQueries(1):
            summary = render_menu(old_button.callback_data)
        self.assertIn("۹۵۰٬۰۰۰ تومان", summary.text)
        self.assertIn("تغییر", summary.text)

    def test_back_restores_both_pages_from_summary_and_skips_plans_for_single_plan(self):
        products = self.make_paged_catalog()
        for index in range(1, 10):
            ProductPlan.objects.create(
                pk=9_223_372_036_854_775_800 - index, product=products[8],
                name=f"گزینه {index}", sort_order=index, duration_days=30 + index,
                price=999_999_999_990 + index,
            )

        first_page = render_menu()
        second_page = self.follow(first_page, "بعدی")
        self.assertEqual(self.follow(second_page, "قبلی"), first_page)
        for page, expected in ((first_page, products[:8]), (second_page, products[8:])):
            rows = [row for row in page.markup.inline_keyboard if row[0].text.startswith("محصول ")]
            self.assertEqual([[button.text for button in row] for row in rows], [[p.name] for p in expected])

        single_summary = self.follow(second_page, products[9].name)
        self.assertIn("۱۰۰٬۰۰۰ تومان", single_summary.text)
        self.assertEqual(self.follow(single_summary, "بازگشت"), second_page)

        plans_page_one = self.follow(second_page, products[8].name)
        plans_page_two = self.follow(plans_page_one, "بعدی")
        self.assertEqual(self.follow(plans_page_two, "قبلی"), plans_page_one)
        selected = next(button for button in self.buttons(plans_page_two) if "گزینه 9" in button.text)
        self.assertIn("۳۹ روز", selected.text)
        self.assertIn("۹۹۹٬۹۹۹٬۹۹۹٬۹۹۹ تومان", selected.text)
        detail = render_menu(selected.callback_data)
        self.assertIn(products[8].name, detail.text)
        self.assertIn("گزینه 9", detail.text)
        self.assertIn("۹۹۹٬۹۹۹٬۹۹۹٬۹۹۹ تومان", detail.text)
        restored_plans = self.follow(detail, "بازگشت")
        self.assertEqual(restored_plans, plans_page_two)
        self.assertEqual(self.follow(restored_plans, "بازگشت"), second_page)
        self.assert_telegram_limits(
            first_page, second_page, single_summary, plans_page_one, plans_page_two, detail
        )

        self.assertEqual(archive_plans(products[8].plans.filter(sort_order__gte=8)), 2)
        self.assertEqual(self.follow(detail, "بازگشت"), self.follow(second_page, products[8].name))

    def test_archiving_last_page_clamps_old_back_and_next_buttons_to_remaining_products(self):
        products = self.make_paged_catalog()
        home = render_menu()
        second_page = self.follow(home, "بعدی")
        summary = self.follow(second_page, products[-1].name)
        self.assertEqual(archive_products(Product.objects.filter(pk__in=[p.pk for p in products[8:]])), 2)

        current = render_menu()
        self.assertEqual(self.follow(home, "بعدی"), current)
        self.assertEqual(self.follow(summary, "بازگشت"), current)
        self.assertFalse(any(b.text in ("قبلی", "بعدی") for b in self.buttons(current)))
        self.assertEqual(
            [b.text for b in self.buttons(current) if b.text.startswith("محصول ")],
            [p.name for p in products[:8]],
        )

    def test_long_unicode_names_and_description_keep_price_and_duration_visible(self):
        category = Category.objects.create(name="محصولات دیجیتال", slug="digital")
        product = Product.objects.create(
            category=category, name="📦" * 194 + " محصول", slug="long-product",
            description="توضیح آزمایشی 🚀 " * 1000,
        )
        short = ProductPlan.objects.create(
            product=product, name="ماهانه", price=100000, duration_days=30
        )
        long = ProductPlan.objects.create(
            product=product, name="🚀" * 145 + " ویژه", price=1234567, duration_days=37
        )

        home = render_menu()
        plans = self.follow(home, "📦")
        self.assertIn(product.name, plans.text)
        self.assertTrue(any(short.name in b.text and "۱۰۰٬۰۰۰ تومان" in b.text for b in self.buttons(plans)))
        selected = next(b for b in self.buttons(plans) if "۱٬۲۳۴٬۵۶۷ تومان" in b.text)
        self.assertIn("۳۷ روز", selected.text)
        detail = render_menu(selected.callback_data)
        self.assertIn(product.name, detail.text)
        self.assertIn(long.name, detail.text)
        self.assertIn("۱٬۲۳۴٬۵۶۷ تومان", detail.text)
        self.assertIn("۳۷ روز", detail.text)
        self.assert_telegram_limits(home, plans, detail)
