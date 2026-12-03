from django.test import TestCase
from emoji import emoji_count

from catalog.models import Category, Product, ProductPlan
from catalog.services import archive_plans, archive_products
from telegram_bot.catalog import MAX_OBJECT_ID, StorePage, render_menu, search_back


class CatalogMenuPagingTests(TestCase):
    def test_search_prompt_recovers_maximum_category_and_search_coordinates(self):
        for origin in (StorePage(MAX_OBJECT_ID), StorePage(MAX_OBJECT_ID, MAX_OBJECT_ID),
                       StorePage(MAX_OBJECT_ID, search_id=MAX_OBJECT_ID)):
            data = origin.search_button().callback_data
            self.assertLessEqual(len(data.encode()), 64)
            self.assertEqual(search_back(data), origin.link())

    @staticmethod
    def buttons(menu):
        return [button for row in menu.markup.inline_keyboard for button in row]

    def follow(self, menu, label):
        matches = [button for button in self.buttons(menu) if button.text == label]
        self.assertEqual(len(matches), 1, f"Expected exactly one {label!r} button")
        return render_menu(matches[0].callback_data)

    def follow_unstocked_product(self, menu, product):
        return self.follow(menu, f"{product.name} · ناموجود")

    def assert_telegram_limits(self, *menus):
        for menu in menus:
            self.assertLessEqual(len(menu.text.encode("utf-16-le")) // 2, 4096)
            for button in self.buttons(menu):
                if button.url:
                    self.assertIsNone(button.callback_data)
                    continue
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
        for size in (1, 3, 4, 7, 10):
            with self.subTest(size=size):
                Product.objects.filter(sort_order__lt=size).update(is_active=True)
                with self.assertNumQueries(1):
                    home = render_menu()
                shown = [b.text for b in self.buttons(home) if b.text.startswith("محصول ")]
                self.assertEqual(shown, [f"{p.name} · ناموجود" for p in products[:min(size, 3)]])
                self.assertEqual("🛍️ همهٔ محصولات" in [b.text for b in self.buttons(home)], size > 3)

        with self.assertNumQueries(2):
            first = self.follow(home, "🛍️ همهٔ محصولات")
        self.assertIn("صفحهٔ ۱ از ۲", first.text)
        with self.assertNumQueries(2):
            second = self.follow(first, "بعدی")
        self.assertIn("صفحهٔ ۲ از ۲", second.text)
        self.assertEqual(
            [b.text for b in self.buttons(second) if b.text.startswith("محصول ")],
            [f"{p.name} · ناموجود" for p in products[8:]],
        )
        self.assertEqual(render_menu("catalog:home:2"), second)

    def test_opening_product_and_selecting_a_plan_each_read_the_current_catalog_once(self):
        single, multiple = self.make_paged_catalog()[:2]
        yearly = ProductPlan.objects.create(
            product=multiple, name="سالانه", duration_days=365, price=900000,
        )
        home = render_menu()
        with self.assertNumQueries(1):
            summary = self.follow_unstocked_product(home, single)
        self.assertIn("۱۰۰٬۰۰۰ تومان", summary.text)
        self.assertIn("ناموجود", summary.text)
        with self.assertNumQueries(1):
            choices = self.follow_unstocked_product(home, multiple)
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

        home = render_menu()
        first_page = self.follow(home, "🛍️ همهٔ محصولات")
        second_page = self.follow(first_page, "بعدی")
        self.assertEqual(self.follow(second_page, "قبلی"), first_page)
        first_summary = self.follow_unstocked_product(first_page, products[0])
        self.assertEqual(self.follow(first_summary, "↩️ بازگشت"), first_page)
        self.assertEqual(self.follow(first_summary, "🏠 خانه"), home)
        preview_summary = self.follow_unstocked_product(home, products[0])
        self.assertEqual(self.follow(preview_summary, "↩️ بازگشت"), home)
        for page, expected in ((first_page, products[:8]), (second_page, products[8:])):
            rows = [row for row in page.markup.inline_keyboard if row[0].text.startswith("محصول ")]
            self.assertEqual([[button.text for button in row] for row in rows], [[f"{p.name} · ناموجود"] for p in expected])

        single_summary = self.follow_unstocked_product(second_page, products[9])
        self.assertIn("۱۰۰٬۰۰۰ تومان", single_summary.text)
        self.assertEqual(self.follow(single_summary, "↩️ بازگشت"), second_page)

        plans_page_one = self.follow_unstocked_product(second_page, products[8])
        plans_page_two = self.follow(plans_page_one, "بعدی")
        self.assertEqual(self.follow(plans_page_two, "قبلی"), plans_page_one)
        selected = next(button for button in self.buttons(plans_page_two) if "گزینه 9" in button.text)
        self.assertIn("۳۹ روز", selected.text)
        self.assertIn("۹۹۹٬۹۹۹٬۹۹۹٬۹۹۹ تومان", selected.text)
        detail = render_menu(selected.callback_data)
        self.assertIn(products[8].name, detail.text)
        self.assertIn("گزینه 9", detail.text)
        self.assertIn("۹۹۹٬۹۹۹٬۹۹۹٬۹۹۹ تومان", detail.text)
        restored_plans = self.follow(detail, "↩️ بازگشت")
        self.assertEqual(restored_plans, plans_page_two)
        self.assertEqual(self.follow(restored_plans, "↩️ بازگشت"), second_page)
        for menu in (first_page, second_page, single_summary, plans_page_one, plans_page_two, detail):
            self.assertEqual(self.follow(menu, "🏠 خانه"), home)
        self.assert_telegram_limits(
            first_page, second_page, single_summary, plans_page_one, plans_page_two, detail
        )

        self.assertEqual(archive_plans(products[8].plans.filter(sort_order__gte=8)), 2)
        self.assertEqual(self.follow(detail, "↩️ بازگشت"), self.follow_unstocked_product(second_page, products[8]))

    def test_archiving_last_page_clamps_old_back_and_next_buttons_to_remaining_products(self):
        products = self.make_paged_catalog()
        home = render_menu()
        first_page = self.follow(home, "🛍️ همهٔ محصولات")
        second_page = self.follow(first_page, "بعدی")
        summary = self.follow_unstocked_product(second_page, products[-1])
        self.assertEqual(archive_products(Product.objects.filter(pk__in=[p.pk for p in products[8:]])), 2)

        current = self.follow(render_menu(), "🛍️ همهٔ محصولات")
        self.assertEqual(self.follow(first_page, "بعدی"), current)
        self.assertEqual(self.follow(summary, "↩️ بازگشت"), current)
        self.assertFalse(any(b.text in ("قبلی", "بعدی") for b in self.buttons(current)))
        self.assertEqual(
            [b.text for b in self.buttons(current) if b.text.startswith("محصول ")],
            [f"{p.name} · ناموجود" for p in products[:8]],
        )

    def test_plans_with_the_same_shortened_name_and_price_remain_distinguishable(self):
        category = Category.objects.create(name="اشتراک", slug="subscriptions")
        product = Product.objects.create(category=category, name="دستیار", slug="assistant")
        prefix = "اشتراک دستیار هوش مصنوعی برای استفادهٔ "
        for suffix in ("شخصی", "تیمی"):
            ProductPlan.objects.create(
                product=product, name=prefix + suffix, duration_days=30, price=350000
            )
        choices = self.follow_unstocked_product(render_menu(), product)
        for suffix in ("شخصی", "تیمی"):
            label = next(button.text for button in self.buttons(choices) if suffix in button.text)
            self.assertIn("۳۰ روزه · ۳۵۰٬۰۰۰ تومان", label)
            self.assertIn(prefix + suffix, self.follow(choices, label).text)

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
        product_button = next(b for b in self.buttons(home) if b.text.startswith("📦"))
        self.assertLess(len(product_button.text), len(product.name))
        self.assertTrue(product_button.text.endswith(" · ناموجود"))
        plans = render_menu(product_button.callback_data)
        self.assertIn(product.name, plans.text)
        self.assertTrue(any(short.name in b.text and "۱۰۰٬۰۰۰ تومان" in b.text for b in self.buttons(plans)))
        selected = next(b for b in self.buttons(plans) if "۱٬۲۳۴٬۵۶۷ تومان" in b.text)
        for menu in (home, plans):
            self.assertTrue(all(emoji_count(button.text) <= 1 for button in self.buttons(menu)))
        self.assertIn([selected], plans.markup.inline_keyboard)
        self.assertIn("۳۷ روز", selected.text)
        self.assertNotIn(long.name, selected.text)
        detail = render_menu(selected.callback_data)
        self.assertIn(product.name, detail.text)
        self.assertIn(long.name, detail.text)
        self.assertIn("۱٬۲۳۴٬۵۶۷ تومان", detail.text)
        self.assertIn("۳۷ روز", detail.text)
        self.assert_telegram_limits(home, plans, detail)
