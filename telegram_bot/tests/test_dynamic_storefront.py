"""Verify live database-driven storefront texts, buttons, and single-query home reads."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.test import TestCase, TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontButton, StorefrontSettings
from catalog.services import archive_buttons, restore_buttons
from catalog.stock import create_stock_unit
from orders.models import CreditEntry, Customer
from orders.payments import VerifiedPayment, finalize_payment
from orders.reservations import start_purchase
from orders.services import record_credit
from telegram_bot import handlers
from telegram_bot.catalog import HOME, render_menu
from telegram_bot.tests.test_catalog_flow import RecordingSession


class DynamicHomeQueryTests(TestCase):
    def test_home_menu_executes_exactly_one_query_with_db_settings_and_custom_buttons(self):
        cat = Category.objects.create(name="هوش مصنوعی", slug="ai")
        for idx in range(5):
            prod = Product.objects.create(category=cat, name=f"سرویس {idx}", slug=f"srv-{idx}", sort_order=idx)
            ProductPlan.objects.create(product=prod, name="ماهانه", price=120000, duration_days=30)
        StorefrontSettings.objects.create(
            store_name="ویترین سریع",
            tagline="تحویل فوری",
            welcome_note="محصول خود را انتخاب کنید.",
            website_url="https://fast.example.com",
            support_url="https://t.me/FastSupport",
            featured_products_limit=4,
            store_credit_enabled=True,
        )
        StorefrontButton.objects.create(
            label="📖 راهنمای خرید", kind=StorefrontButton.Kind.PAGE, body="راهنمای کامل خرید", row=1, sort_order=0,
        )
        StorefrontButton.objects.create(
            label="🤖 دسته هوش مصنوعی", kind=StorefrontButton.Kind.CATEGORY, category=cat, row=1, sort_order=1,
        )
        StorefrontButton.objects.create(
            label="📢 کانال ما", kind=StorefrontButton.Kind.URL, url="https://t.me/fast_news", row=2, sort_order=0,
        )

        with self.assertNumQueries(1):
            menu = render_menu(HOME)

        self.assertIn("🛍️ ویترین سریع\nتحویل فوری\n\nمحصول خود را انتخاب کنید.", menu.text)
        rows = [[btn.text for btn in row] for row in menu.markup.inline_keyboard]
        self.assertEqual(rows[0], ["🛍️ همهٔ محصولات"])
        self.assertEqual(len([r for r in rows if r[0].startswith("سرویس ")]), 4)
        self.assertIn(["📖 راهنمای خرید", "🤖 دسته هوش مصنوعی"], rows)
        self.assertIn(["📢 کانال ما"], rows)
        self.assertEqual(rows[-1], ["🌐 سایت فروشگاه", "💬 پشتیبانی"])


class DynamicStorefrontBotFlowTests(TransactionTestCase):
    def setUp(self):
        self.category = Category.objects.create(name="اشتراک‌ها", slug="subscriptions")
        self.product = Product.objects.create(
            category=self.category, name="سرویس موسیقی", slug="music", description="توضیح محصول آزمایشی",
        )
        self.plan = ProductPlan.objects.create(
            product=self.product, name="پلن ماهانه", price=100000, duration_days=30,
        )
        self.session = RecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
        self.chat_id = 987654321
        self.telegram_user = User(id=self.chat_id, is_bot=False, first_name="کاربر آزمایشی")
        self.runner = self.enterContext(asyncio.Runner())
        self.addCleanup(lambda: self.runner.run(self.session.close()))
        self.worker_lifecycle = self.enterContext(ExitStack())
        self.runner.run(self.dispatcher.emit_startup(bot=self.bot))
        self.worker_lifecycle.callback(lambda: self.runner.run(self.dispatcher.emit_shutdown(bot=self.bot)))

    def feed(self, **payload):
        self.update_id += 1
        offset = len(self.session.methods)
        update = Update(update_id=self.update_id, **payload)
        self.runner.run(self.dispatcher.feed_update(self.bot, update))
        return self.session.methods[offset:]

    def start(self):
        msg = Message(
            message_id=self.update_id + 1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"),
            from_user=self.telegram_user,
            text="/start",
            entities=[MessageEntity(type="bot_command", offset=0, length=6)],
        )
        sends = [m for m in self.feed(message=msg) if isinstance(m, SendMessage)]
        self.assertEqual(len(sends), 1)
        return sends[0]

    def callback(self, data, *, source=None):
        message = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=source.text if source else "منوی قبلی",
            reply_markup=source.reply_markup if source else None,
        )
        query = CallbackQuery(
            id=f"dyn-cb-{self.update_id + 1}",
            from_user=self.telegram_user,
            chat_instance="dyn-chat",
            data=data,
            message=message,
        )
        methods = self.feed(callback_query=query)
        self.assertTrue(any(isinstance(m, AnswerCallbackQuery) for m in methods))
        edits = [m for m in methods if isinstance(m, EditMessageText)]
        self.assertEqual(len(edits), 1)
        return edits[0]

    def buttons(self, menu):
        return [button for row in menu.reply_markup.inline_keyboard for button in row]

    def find_button(self, menu, label):
        matches = [button for button in self.buttons(menu) if label in button.text]
        self.assertEqual(len(matches), 1, (label, [button.text for button in self.buttons(menu)]))
        return matches[0]

    def tap(self, menu, label):
        return self.callback(self.find_button(menu, label).callback_data, source=menu)

    @override_settings(
        BOT_STORE_NAME="نام قدیمی محیط",
        BOT_WEBSITE_URL="https://legacy.example.com",
        BOT_SUPPORT_URL="https://t.me/LegacyHelp",
        STORE_CREDIT_ENABLED=False,
    )
    def test_live_database_updates_texts_buttons_credit_and_support_without_bot_restart(self):
        second_cat = Category.objects.create(name="گیفت‌کارت", slug="gift-cards", sort_order=2)
        gift = Product.objects.create(category=second_cat, name="گیفت‌کارت استیم", slug="steam", sort_order=1)
        gift_plan = ProductPlan.objects.create(product=gift, name="۱۰ دلاری", price=650000, duration_days=365)

        for idx in range(2, 5):
            extra = Product.objects.create(
                category=self.category, name=f"ابزار {idx}", slug=f"tool-{idx}", sort_order=idx,
            )
            ProductPlan.objects.create(product=extra, name="ماهانه", price=90000, duration_days=30)

        # Before creating StorefrontSettings in DB, env settings act as fallback.
        initial = self.start()
        self.assertIn("🛍️ نام قدیمی محیط", initial.text)
        self.assertEqual(self.find_button(initial, "🌐 سایت فروشگاه").url, "https://legacy.example.com")

        # Save dynamic settings and custom buttons in DB while the dispatcher is already running.
        cfg = StorefrontSettings(
            store_name="فروشگاه پویا Antigravity",
            tagline="نسل جدید ویترین تلگرام",
            welcome_note="همهٔ دکمه‌ها و پیام‌ها زنده از دیتابیس خوانده می‌شوند.",
            empty_catalog_message="در حال به‌روزرسانی ویترین هستیم.",
            website_url="",  # Intentionally blank to hide legacy .env website link!
            support_url="https://t.me/AgyLiveSupport",
            featured_products_limit=2,
            store_credit_enabled=True,
        )
        cfg.full_clean()
        cfg.save()

        rules_btn = StorefrontButton.objects.create(
            label="📖 قوانین و راهنما",
            kind=StorefrontButton.Kind.PAGE,
            body="۱. تحویل آنی پس از پرداخت\n۲. پشتیبانی ۲۴ ساعته",
            row=1,
            sort_order=1,
        )
        StorefrontButton.objects.create(
            label="🎮 گیفت‌کارت‌ها",
            kind=StorefrontButton.Kind.CATEGORY,
            category=second_cat,
            row=1,
            sort_order=2,
        )
        StorefrontButton.objects.create(
            label="📢 کانال اطلاع‌رسانی",
            kind=StorefrontButton.Kind.URL,
            url="https://t.me/AgyChannel",
            row=1,
            sort_order=3,
        )

        home = self.start()
        self.assertEqual(
            home.text,
            "🛍️ فروشگاه پویا Antigravity\nنسل جدید ویترین تلگرام\n\nهمهٔ دکمه‌ها و پیام‌ها زنده از دیتابیس خوانده می‌شوند.",
        )
        keyboard_labels = [[b.text for b in row] for row in home.reply_markup.inline_keyboard]
        self.assertIn(["📖 قوانین و راهنما", "🎮 گیفت‌کارت‌ها"], keyboard_labels)
        self.assertIn(["📢 کانال اطلاع‌رسانی"], keyboard_labels)
        self.assertEqual(self.find_button(home, "📢 کانال اطلاع‌رسانی").url, "https://t.me/AgyChannel")
        self.assertIsNone(next((b for b in self.buttons(home) if b.text == "🌐 سایت فروشگاه"), None))
        self.assertEqual(self.find_button(home, "💬 پشتیبانی").url, "https://t.me/AgyLiveSupport")
        featured_rows = [r for r in keyboard_labels if " · " in r[0]]
        self.assertEqual(len(featured_rows), 2)

        # 1. Tap in-bot text page button, verify content & bold header, then return Home.
        rules_view = self.tap(home, "📖 قوانین و راهنما")
        self.assertIn("تحویل آنی پس از پرداخت", rules_view.text)
        self.assertEqual(rules_view.entities[0].extract_from(rules_view.text), "📖 قوانین و راهنما")
        back_home = self.tap(rules_view, "↩️ بازگشت")
        self.assertEqual(back_home.text, home.text)

        # Archiving the page button immediately disables old buttons cleanly; restoring re-enables it.
        rules_callback = self.find_button(home, "📖 قوانین و راهنما").callback_data
        archive_buttons(StorefrontButton.objects.filter(pk=rules_btn.pk))
        self.assertIn("در دسترس نیست", self.callback(rules_callback).text)
        restore_buttons(StorefrontButton.objects.filter(pk=rules_btn.pk))
        self.assertIn("تحویل آنی پس از پرداخت", self.callback(rules_callback).text)

        # 2. Tap category shortcut button -> opens that category's products directly.
        gift_cat_view = self.tap(home, "🎮 گیفت‌کارت‌ها")
        self.assertIn("گیفت‌کارت", gift_cat_view.text)
        gift_summary = self.tap(gift_cat_view, "گیفت‌کارت استیم")
        self.assertIn("۶۵۰٬۰۰۰ تومان", gift_summary.text)
        self.assertEqual(self.tap(gift_summary, "↩️ بازگشت").text, gift_cat_view.text)

        # Archiving the target category automatically hides its shortcut button from Home.
        second_cat.is_active = False
        second_cat.save(update_fields=["is_active"])
        refreshed_home = self.start()
        self.assertFalse(any(b.text == "🎮 گیفت‌کارت‌ها" for b in self.buttons(refreshed_home)))
        second_cat.is_active = True
        second_cat.save(update_fields=["is_active"])

        # 3. Wallet credit visibility in "حساب من" follows DB store_credit_enabled live!
        self.tap(home, "👤 حساب من")
        customer = Customer.objects.get(telegram_id=self.chat_id)
        record_credit(customer=customer, amount=420000, reference="live-wallet-topup", unit=CreditEntry.TOMAN)
        account = self.tap(self.start(), "👤 حساب من")
        self.assertIn("۴۲۰٬۰۰۰ تومان", account.text)

        cfg.store_credit_enabled = False
        cfg.save(update_fields=["store_credit_enabled"])
        hidden_credit_account = self.tap(self.start(), "👤 حساب من")
        self.assertIn("هنوز فعال نشده است", hidden_credit_account.text)

        # 4. Support button on financial-review purchases also uses the live DB support_url!
        with override_settings(STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"d" * 32).decode("ascii")):
            create_stock_unit(plan=gift_plan, kind=StockUnit.Kind.CODE, payload="GIFT-CODE-01")
            order = start_purchase(customer=customer, plan=gift_plan, attempt_key="dyn-support-check")
            for ref in ("pay-1", "pay-2"):
                finalize_payment(VerifiedPayment(
                    order_id=order.pk, customer_id=customer.pk, reference=ref,
                    amount=order.amount, unit=order.unit, settled_amount=order.amount,
                    settled_unit=order.unit, settled_at=datetime.now(timezone.utc),
                ))
        purchases = self.tap(hidden_credit_account, "🧾 خریدهای من")
        self.assertEqual(self.find_button(purchases, "💬 پشتیبانی").url, "https://t.me/AgyLiveSupport")

        # 5. Empty catalog message also comes from DB StorefrontSettings.
        Product.objects.update(is_active=False)
        empty_home = self.start()
        self.assertEqual(empty_home.text, "در حال به‌روزرسانی ویترین هستیم.")
