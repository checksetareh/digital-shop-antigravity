import base64

from django.test import TestCase, override_settings
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.services import archive_plans, archive_products, restore_plans, restore_products
from catalog.stock import archive_units, create_stock_unit, restore_units
from orders.models import Customer, DeliveryJob, Order, PaymentReceipt
from orders.payments import VerifiedPayment, finalize_payment
from orders.reservations import cancel_purchase, start_purchase
from telegram_bot.catalog import render_menu


@override_settings(STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"s" * 32).decode("ascii"))
class StorefrontStockTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="آزمایشی", slug="sample")
        self.product = Product.objects.create(category=category, name="اشتراک نمونه", slug="subscription")
        self.plan = ProductPlan.objects.create(
            product=self.product, name="ماهانه", duration_days=30, price=350000, sort_order=1,
        )
        self.customer = Customer.objects.create(telegram_id=5600000001, display_name="خریدار آزمایشی")

    def add_unit(self, plan, code):
        return create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=code)

    def button(self, menu, prefix):
        matches = [b for row in menu.markup.inline_keyboard for b in row if b.text.startswith(prefix)]
        self.assertEqual(len(matches), 1, prefix)
        return matches[0]

    def test_mobile_product_details_use_live_public_fields_and_native_formatting(self):
        self.product.name = "اشتراک <AI Pro> 🚀"
        self.product.description = "دسترسی آزمایشی به ابزار"
        self.product.save()
        self.plan.activation_guide = "در بخش Settings گزینهٔ Activate را بزنید. " * 20
        self.plan.save()
        long_name = "اشتراک سالانهٔ سازمانی برای تیم تولید محتوا، نسخهٔ Pro"
        yearly = ProductPlan.objects.create(
            product=self.product, name=long_name, duration_days=365, price=499000,
            activation_guide=self.plan.activation_guide,
        )
        self.add_unit(self.plan, "SECRET-DEMO-CODE")
        create_stock_unit(plan=yearly, kind=StockUnit.Kind.LINK, payload="https://example.test/secret")
        product_button = self.button(render_menu(), self.product.name)
        with self.assertNumQueries(1):
            page = render_menu(product_button.callback_data)
        self.assertEqual(page.entities[0].extract_from(page.text), "📦 " + self.product.name)
        self.assertIn(self.product.description, page.text.split("قیمت")[0])
        self.assertIn("۳۵۰٬۰۰۰ تا ۴۹۹٬۰۰۰ تومان", page.text)
        self.assertIn("۳۰ تا ۳۶۵ روز", page.text)
        self.assertIn(long_name + "\n۳۶۵ روزه · ۴۹۹٬۰۰۰ تومان · ۱ عدد", page.text)
        self.assertIn("کد یا لینک خصوصی در گفت‌وگوی خصوصی", page.text)
        self.assertIn("راهنمای فعال‌سازی · در بخش Settings", page.text)
        self.assertNotIn(self.plan.activation_guide, page.text)
        self.assertNotIn("SECRET-DEMO", page.text)
        self.assertNotIn("example.test", page.text)

        old = self.button(page, self.plan.name).callback_data
        self.plan.activation_guide = "راهنمای تازه"
        self.plan.save()
        archive_units(self.plan.stock_units.all())
        summary = render_menu(old)
        self.assertEqual(summary.entities[0].extract_from(summary.text), self.product.name)
        self.assertIn("۰ عدد · ناموجود", summary.text)
        self.assertIn(self.plan.activation_guide, summary.text)
        self.assertNotIn("روش دریافت", summary.text)
        self.assertIn("۴۹۹٬۰۰۰ تومان", render_menu(self.button(summary, "↩️ بازگشت").callback_data).text)

    def test_stale_single_plan_button_reads_current_stock_through_reservation_and_sale(self):
        first = self.add_unit(self.plan, "DEMO-FIRST")
        second = self.add_unit(self.plan, "DEMO-SECOND")
        old = self.button(render_menu(), self.product.name).callback_data

        def check_stock(count):
            summary = render_menu(old)
            self.assertIn("🧾 خلاصهٔ انتخاب", summary.text)
            self.assertIn(f"📦 موجودی قابل خرید · {count} عدد", summary.text)
            home = render_menu(self.button(summary, "🏠 خانه").callback_data)
            label = self.button(home, self.product.name).text
            self.assertTrue(label.endswith(" · ناموجود" if count == "۰" else f" · {count} عدد"), label)
            if count == "۰":
                self.assertIn("ناموجود", summary.text)

        check_stock("۲")
        self.assertFalse(Order.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())
        reserved = start_purchase(customer=self.customer, plan=self.plan, attempt_key="display-reserve")
        check_stock("۱")
        cancel_purchase(customer=self.customer, order_id=reserved.pk)
        check_stock("۲")
        paid = start_purchase(customer=self.customer, plan=self.plan, attempt_key="display-sale")
        event = VerifiedPayment(
            order_id=paid.pk, customer_id=self.customer.pk, reference="display-receipt",
            amount=paid.amount, unit=paid.unit, settled_amount=paid.amount,
            settled_unit=paid.unit, settled_at=timezone.now(),
        )
        self.assertEqual(finalize_payment(event).outcome, PaymentReceipt.Outcome.APPLIED)
        check_stock("۱")
        units = StockUnit.objects.filter(pk__in=[first.pk, second.pk])
        self.assertEqual(archive_units(units), 1)
        check_stock("۰")
        self.assertEqual(restore_units(units), 1)
        check_stock("۱")
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(DeliveryJob.objects.count(), 1)
        self.assertEqual(units.filter(status=StockUnit.Status.SOLD, order=paid).count(), 1)

    def test_product_total_includes_off_page_active_plans_and_summary_counts_only_selected_plan(self):
        self.add_unit(self.plan, "SYNTHETIC-MONTH")
        for i in range(2, 10):
            last = ProductPlan.objects.create(
                product=self.product, name=f"پلن {i}", duration_days=i * 10, price=10000 * i, sort_order=i,
            )
        for i in range(2):
            self.add_unit(last, f"SYNTHETIC-LAST-{i}")
        hidden = ProductPlan.objects.create(
            product=self.product, name="قدیمی", duration_days=1, price=85000, is_active=False,
        )
        self.add_unit(hidden, "SYNTHETIC-ARCHIVED-PLAN")
        product_button = self.button(render_menu(), self.product.name)
        self.assertTrue(product_button.text.endswith(" · ۳ عدد"))
        with self.assertNumQueries(1):
            first = render_menu(product_button.callback_data)
        self.assertIn("📦 موجودی قابل خرید · ۳ عدد", first.text)
        self.assertTrue(self.button(first, self.plan.name).text.endswith(" · ۱ عدد"))
        self.assertTrue(self.button(first, "پلن 2 ").text.endswith(" · ناموجود"))
        next_data = self.button(first, "بعدی").callback_data
        with self.assertNumQueries(1):
            second = render_menu(next_data)
        self.assertIn("📦 موجودی قابل خرید · ۳ عدد", second.text)
        plan_button = self.button(second, last.name)
        self.assertTrue(plan_button.text.endswith(" · ۲ عدد"))
        summary = render_menu(plan_button.callback_data)
        self.assertIn("📦 موجودی قابل خرید · ۲ عدد", summary.text)
        archive_units(last.stock_units.all())
        unavailable = render_menu(plan_button.callback_data)
        self.assertIn("📦 موجودی قابل خرید · ۰ عدد", unavailable.text)
        self.assertIn("ناموجود", unavailable.text)
        restored_page = render_menu(self.button(unavailable, "↩️ بازگشت").callback_data)
        self.assertIn("📦 موجودی قابل خرید · ۱ عدد", restored_page.text)
        self.assertTrue(self.button(restored_page, last.name).text.endswith(" · ناموجود"))
        self.assertFalse(Order.objects.exists())
        self.assertFalse(StockUnit.objects.filter(order__isnull=False).exists())

    def test_archived_stocked_plan_and_product_on_existing_buttons(self):
        yearly = ProductPlan.objects.create(product=self.product, name="سالانه", duration_days=365, price=900000)
        self.add_unit(yearly, "DEMO-YEAR")
        self.add_unit(self.plan, "DEMO-MONTH")
        old_product = self.button(render_menu(), self.product.name).callback_data
        choices = render_menu(old_product)
        old_plan = self.button(choices, yearly.name).callback_data
        self.assertIn("📦 موجودی قابل خرید · ۲ عدد", choices.text)

        archive_plans(ProductPlan.objects.filter(pk=yearly.pk))
        self.assertIn("دسترس نیست", render_menu(old_plan).text)
        single = render_menu(old_product)
        self.assertIn("🧾 خلاصهٔ انتخاب", single.text)
        self.assertIn("📦 موجودی قابل خرید · ۱ عدد", single.text)
        restore_plans(ProductPlan.objects.filter(pk=yearly.pk))
        self.assertEqual(render_menu(old_product), choices)

        archive_products(Product.objects.filter(pk=self.product.pk))
        for callback in (old_product, old_plan):
            unavailable = render_menu(callback)
            self.assertIn("دسترس نیست", unavailable.text)
            home = render_menu(self.button(unavailable, "↩️ بازگشت").callback_data)
            self.assertIn("فعلاً محصولی برای نمایش نداریم", home.text)
        restore_products(Product.objects.filter(pk=self.product.pk))
        self.assertEqual(render_menu(old_product), choices)
