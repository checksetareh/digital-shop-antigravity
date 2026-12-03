"""Exercise real aiogram routing and Django admin against synthetic test data."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage
from aiogram.types import CallbackQuery, Chat, InlineKeyboardButton, Message, MessageEntity, Update, User
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from orders.delivery import claim_delivery, fail_delivery, finish_delivery
from orders.models import CreditEntry, Customer, DeliveryJob, Order, OrderSettlement
from orders.payments import VerifiedPayment, finalize_payment
from orders.reservations import start_purchase
from orders.services import record_credit
from telegram_bot import handlers


class RecordingSession(BaseSession):
    """Return Telegram-shaped responses without an HTTP client or network calls."""

    def __init__(self):
        super().__init__()
        self.methods = []
        self.closed = False
        self.edit_error = None
        self.answer_error = None

    async def close(self):
        self.closed = True

    async def make_request(self, bot, method, timeout=None):
        self.methods.append(method)
        if isinstance(method, EditMessageText) and self.edit_error:
            raise TelegramBadRequest(method=method, message=self.edit_error)
        if isinstance(method, AnswerCallbackQuery):
            if self.answer_error:
                raise TelegramBadRequest(method=method, message=self.answer_error)
            return True
        if isinstance(method, GetMe):
            return User(
                id=bot.id, is_bot=True, first_name="ربات آزمایشی", username="catalog_test_bot"
            )
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=getattr(method, "message_id", None) or 100,
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
                reply_markup=method.reply_markup,
            ).as_(bot)
        raise AssertionError(f"Unexpected Telegram operation: {type(method).__name__}")

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Catalog browsing must not download files")
        yield b""  # Keep this override an async generator, like BaseSession.


class CatalogBotFlowTests(TransactionTestCase):
    """Real transactions allow the worker to close old ORM connections safely."""

    def setUp(self):
        self.category = Category.objects.create(name="اشتراک‌ها", slug="subscriptions")
        self.product = Product.objects.create(
            category=self.category, name="سرویس موسیقی", slug="music",
            description="توضیح محصول آزمایشی",
        )
        self.plan = ProductPlan.objects.create(
            product=self.product, name="پلن ماهانه", price=100000, duration_days=30,
        )
        self.admin_user = get_user_model().objects.create_superuser(
            username="catalog-bot-test-admin", password=None,
        )
        self.client.force_login(self.admin_user)
        self.session = RecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
        self.chat_id = 987654321
        self.telegram_user = User(id=self.chat_id, is_bot=False, first_name="کاربر آزمایشی")
        # One event loop for the whole conversation, just like the polling worker.
        self.runner = self.enterContext(asyncio.Runner())
        self.addCleanup(lambda: self.runner.run(self.session.close()))
        self.web_connection_options = (
            connection.settings_dict["CONN_MAX_AGE"], connection.settings_dict["CONN_HEALTH_CHECKS"],
        )
        self.worker_lifecycle = self.enterContext(ExitStack())
        self.runner.run(self.dispatcher.emit_startup(bot=self.bot))
        self.worker_lifecycle.callback(lambda: self.runner.run(self.dispatcher.emit_shutdown(bot=self.bot)))

    def feed(self, **payload):
        self.update_id += 1
        offset = len(self.session.methods)
        update = Update(update_id=self.update_id, **payload)
        self.runner.run(self.dispatcher.feed_update(self.bot, update))
        return self.session.methods[offset:]

    def start_message(self, chat):
        return Message(
            message_id=self.update_id + 1,
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=self.telegram_user,
            text="/start",
            entities=[MessageEntity(type="bot_command", offset=0, length=6)],
        )

    def start(self):
        methods = self.feed(message=self.start_message(Chat(id=self.chat_id, type="private")))
        sends = [method for method in methods if isinstance(method, SendMessage)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].chat_id, self.chat_id)
        self.assertIsNotNone(sends[0].reply_markup)
        return sends[0]

    def make_callback(self, data, callback_id, *, source=None, with_message=True, chat=None):
        message = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=chat or Chat(id=self.chat_id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=source.text if source else "منوی قبلی",
            reply_markup=source.reply_markup if source else None,
        ) if with_message else None
        return CallbackQuery(
            id=callback_id, from_user=self.telegram_user, chat_instance="test-chat",
            data=data, message=message,
        )

    def callback(self, data, *, source=None, with_message=True, handled=True):
        query = self.make_callback(
            data, f"catalog-test-{self.update_id + 1}", source=source, with_message=with_message,
        )
        methods = self.feed(callback_query=query)
        answers = [method for method in methods if isinstance(method, AnswerCallbackQuery)]
        edits = [method for method in methods if isinstance(method, EditMessageText)]
        self.assertFalse(any(isinstance(method, SendMessage) for method in methods))
        if not handled:
            self.assertEqual(answers, [])
            self.assertEqual(edits, [])
            return None
        self.assertEqual([answer.callback_query_id for answer in answers], [query.id])
        if not with_message:
            self.assertTrue(answers[0].show_alert)
            self.assertIn("/start", answers[0].text)
            self.assertEqual(edits, [])
            return None
        self.assertFalse(answers[0].show_alert)
        self.assertEqual(len(edits), 1)
        self.assertLess(methods.index(answers[0]), methods.index(edits[0]))
        self.assertEqual((edits[0].chat_id, edits[0].message_id), (self.chat_id, 100))
        self.assertIsNotNone(edits[0].reply_markup)
        return edits[0]

    def buttons(self, menu):
        return [button for row in menu.reply_markup.inline_keyboard for button in row]

    def names_before_stock_labels(self, menu):
        return [button.text.rsplit(" · ", 1)[0] for button in self.buttons(menu)]

    def find_button(self, menu, label):
        matches = [button for button in self.buttons(menu) if label in button.text]
        self.assertEqual(len(matches), 1, (label, [button.text for button in self.buttons(menu)]))
        return matches[0]

    def tap(self, menu, label):
        return self.callback(self.find_button(menu, label).callback_data, source=menu)

    def assert_summary(self, menu, plan_name, price, duration):
        self.assertEqual(menu.text.splitlines()[0], "🧾 خلاصهٔ انتخاب")
        self.assertIn(plan_name, menu.text)
        self.assertIn(f"{price} تومان", menu.text)
        self.assertIn(f"{duration} روز", menu.text)

    def add_yearly_plan(self):
        return ProductPlan.objects.create(
            product=self.product, name="پلن سالانه", price=890000, duration_days=365,
        )

    def admin_action(self, instance, action):
        response = self.client.post(
            reverse(f"admin:catalog_{instance._meta.model_name}_changelist"),
            {"action": action, "_selected_action": [instance.pk]},
        )
        self.assertEqual(response.status_code, 302)
        instance.refresh_from_db()

    def admin_edit_plan(self, *, name, price, duration_days):
        response = self.client.post(
            reverse("admin:catalog_productplan_change", args=[self.plan.pk]),
            {
                "product": self.plan.product_id, "name": name, "price": price,
                "duration_days": duration_days, "sort_order": self.plan.sort_order,
                "is_active": "on", "_save": "ذخیره",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.plan.refresh_from_db()
        self.assertEqual(
            (self.plan.name, self.plan.price, self.plan.duration_days), (name, Decimal(price), duration_days)
        )

    def assert_unavailable(self, data, source=None):
        menu = self.callback(data, source=source)
        self.assertRegex(menu.text, "دسترس|بایگانی|قابل فروش نیست|موجود نیست")
        self.assertTrue(any("بازگشت" in button.text for button in self.buttons(menu)))
        return menu

    def catalog_snapshot(self):
        return {
            model._meta.label: list(model.objects.order_by("pk").values())
            for app_label in ("catalog", "orders")
            for model in apps.get_app_config(app_label).get_models()
        }

    def test_start_lists_products_and_single_sellable_plan_opens_summary(self):
        home = self.start()
        self.assertEqual(self.find_button(home, self.product.name).text, f"{self.product.name} · ناموجود")
        self.assertNotIn(self.category.name, self.names_before_stock_labels(home))
        summary = self.tap(home, self.product.name)
        self.assertIn(self.product.name, summary.text)
        self.assert_summary(summary, self.plan.name, "۱۰۰٬۰۰۰", "۳۰")
        self.assertEqual(self.tap(summary, "بازگشت").reply_markup, home.reply_markup)

    @override_settings(BOT_STORE_NAME="فروشگاه <تست> & 🛍")
    def test_configured_store_title_is_bold_on_start_and_after_editing_back_home(self):
        title = "🛍️ فروشگاه <تست> & 🛍"
        expected = (
            title + "\nاشتراک‌های هوش مصنوعی و محصولات دیجیتال\n\n"
            "برای دیدن قیمت و مدت، محصول دلخواهت را انتخاب کن."
        )
        home = self.start()
        summary = self.tap(home, self.product.name)
        fields = [self.product.name, self.plan.name, "۳۰ روز", "۱۰۰٬۰۰۰ تومان"]
        lines = summary.text.splitlines()
        positions = [next(i for i, line in enumerate(lines) if field in line) for field in fields]
        self.assertEqual(len(set(positions)), 4)
        self.find_button(summary, "↩️ بازگشت")
        for message in (home, self.tap(summary, "🏠 خانه")):
            self.assertEqual(message.text, expected)
            self.assertIsNone(message.parse_mode)
            bold = [
                entity.extract_from(message.text)
                for entity in message.entities or []
                if entity.type == "bold"
            ]
            self.assertIn(title, bold)

    @override_settings(BOT_WEBSITE_URL="https://shop.example.com", BOT_SUPPORT_URL="https://t.me/ExampleHelp")
    def test_home_previews_first_three_sellable_products_and_opens_all_in_place(self):
        products = [self.product]
        footer = [["🔎 جست‌وجوی محصول"], ["👤 حساب من"], ["🌐 سایت فروشگاه", "💬 پشتیبانی"]]
        for order in range(1, 4):
            item = Product.objects.create(
                category=self.category, name=f"گزینه {order}", slug=f"item-{order}",
                sort_order=order,
            )
            ProductPlan.objects.create(product=item, name="کوتاه", duration_days=3, price=25000)
            products.append(item)
            home = self.start()
            labels = [[button.text for button in row] for row in home.reply_markup.inline_keyboard]
            expected = [[f"{product.name} · ناموجود"] for product in products[:3]] + footer
            if len(products) > 3:
                expected.insert(0, ["🛍️ همهٔ محصولات"])
            self.assertEqual(labels, expected)

        all_button = self.find_button(home, "🛍️ همهٔ محصولات")
        if "style" in InlineKeyboardButton.model_fields:
            self.assertEqual(all_button.style, "primary")
        listing = self.tap(home, "🛍️ همهٔ محصولات")
        detail = self.tap(listing, products[-1].name)
        self.assert_summary(detail, "کوتاه", "۲۵٬۰۰۰", "۳")
        self.assertEqual(self.tap(detail, "↩️ بازگشت").reply_markup, listing.reply_markup)
        self.assertEqual(self.tap(detail, "🏠 خانه").reply_markup, home.reply_markup)

    def type_search(self, text):
        message = Message(
            message_id=self.update_id + 100, date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"), from_user=self.telegram_user, text=text,
        )
        return self.feed(message=message)

    def test_search_matches_catalog_spelling_and_restores_result_and_browse_pages(self):
        long_name = "پلن كاربري‌۱۲ Pro " + "آزمایشی " * 12 + "تیمی"
        for n in range(10):
            product = Product.objects.create(
                category=self.category, name=f"پلن كاربري‌۱۲ Pro {n}" if n else long_name,
                slug=f"search-{n}", sort_order=n,
            )
            ProductPlan.objects.create(product=product, name="ماهانه", duration_days=30, price=350000)
        home = self.start()
        listing = self.tap(self.tap(home, "همهٔ محصولات"), "بعدی")
        self.tap(listing, "جست‌وجوی محصول")
        [results] = self.type_search("کاربری ١2 pro")
        self.assertIsInstance(results, EditMessageText)
        self.assertEqual(results.message_id, 100)
        self.assertIn("کاربری ١2 pro", results.text)
        self.assertIn("صفحهٔ ۱ از ۲", results.text)
        self.assertIn(long_name, results.text)
        second = self.tap(results, "بعدی")
        prompt = self.tap(second, "جست‌وجوی محصول")
        self.assertEqual(self.tap(prompt, "↩️ بازگشت").reply_markup, second.reply_markup)
        self.tap(second, "جست‌وجوی محصول")
        [nested] = self.type_search("عبارت تازه")
        self.assertEqual(self.tap(nested, "↩️ بازگشت").text, second.text)
        product_button = self.find_button(second, "كاربري‌۱۲ Pro 9")
        self.assertLessEqual(len(product_button.callback_data.encode()), 64)
        detail = self.callback(product_button.callback_data)
        self.assertIn("۳۵۰٬۰۰۰ تومان", detail.text)
        restored = self.tap(detail, "↩️ بازگشت")
        self.assertEqual(restored.text, second.text)
        self.assertEqual(restored.reply_markup, second.reply_markup)
        first = self.tap(restored, "قبلی")
        self.assertEqual(self.tap(first, "↩️ بازگشت").reply_markup, listing.reply_markup)
        product.is_active = False
        product.save(update_fields=["is_active"])
        self.assertIn("دسترس نیست", self.callback(product_button.callback_data).text)

    def test_search_empty_invalid_input_isolation_and_old_buttons(self):
        home = self.start()
        self.tap(home, "جست‌وجوی محصول")
        self.assertIn("۲۰۰", self.type_search("x" * 201)[0].text)
        [empty] = self.type_search("پیدا نمی‌شود")
        self.assertIn("پیدا نشد", empty.text)
        self.assertEqual(self.tap(empty, "↩️ بازگشت").reply_markup, home.reply_markup)
        self.tap(home, "جست‌وجوی محصول")
        self.tap(home, "👤 حساب من")
        self.assertEqual(self.type_search("موسیقی"), [])
        self.tap(home, "جست‌وجوی محصول")
        self.chat_id += 1
        self.telegram_user = User(id=self.chat_id, is_bot=False, first_name="کاربر دیگر")
        self.assertEqual(self.type_search("پیام دیگر"), [])
        expired = self.callback("catalog:results:9000000000:1")
        self.assertIn("به پایان", expired.text)
        self.assertIsNotNone(self.find_button(expired, "جست‌وجوی محصول"))

    def test_home_contact_links_have_exact_urls_and_are_independently_optional(self):
        website = "https://shop.example.com:8443/store/?source=telegram#plans"
        support = "https://t.me/Example_Help"
        site_button = ("🌐 سایت فروشگاه", website)
        help_button = ("💬 پشتیبانی", support)
        cases = (
            (website, support, [site_button, help_button]),
            (website, "", [site_button]),
            ("", support, [help_button]),
            ("", "", []),
            ("http://shop.example.com", "https://t.me/+invite", []),
            ("https://shop.example.com:99999", support, [help_button]),
            ("://", support, [help_button]),
            (website, "https://t.me.example.com/Example_Help", [site_button]),
            (website, "https://t.me/Example_Help/42", [site_button]),
            (website, "https://t.me/Example_Help?profile", [site_button]),
            (website, "https://t.me/share", [site_button]),
        )
        for site, chat, expected in cases:
            with self.subTest(site=site, chat=chat), override_settings(BOT_WEBSITE_URL=site, BOT_SUPPORT_URL=chat):
                rows = self.start().reply_markup.inline_keyboard
                self.assertTrue(all(rows))
                contacts = [button for row in rows for button in row if button.url]
                self.assertEqual([(b.text, b.url) for b in contacts], expected)
                self.assertTrue(all(b.callback_data is None for b in contacts))
                if expected:
                    self.assertEqual(rows[-1], contacts)
                account_row = rows[-2] if expected else rows[-1]
                self.assertEqual([button.text for button in account_row], ["👤 حساب من"])
                labels = [b.text for row in rows for b in row if b.url is None]
                self.assertNotIn(site_button[0], labels)
                self.assertNotIn(help_button[0], labels)

    @override_settings(BOT_WEBSITE_URL="https://shop.example.com", BOT_SUPPORT_URL="")
    def test_old_contact_callbacks_refresh_the_existing_message(self):
        home = self.start()
        for data in ("catalog:support", "catalog:website"):
            self.assertEqual(self.callback(data).reply_markup, home.reply_markup)

    @override_settings(STORE_CREDIT_ENABLED=True)
    def test_private_start_and_account_update_one_profile_and_display_its_credit(self):
        self.chat_id = 8_000_000_321
        self.telegram_user = User(id=self.chat_id, first_name="مینا", is_bot=False)
        home = self.start()
        customer = Customer.objects.get(telegram_id=self.chat_id)
        self.assertFalse(customer.username)
        joined_at = customer.joined_at

        self.telegram_user = self.telegram_user.model_copy(update={"username": "ExampleCustomer"})
        self.start()
        customer.refresh_from_db()
        self.assertEqual(customer.username, "ExampleCustomer")
        self.assertIn("اعتبار فروشگاه · ۰ تومان", self.tap(home, "👤 حساب من").text.splitlines())
        record_credit(customer=customer, amount=500000, unit="تومان", reference="confirmed-credit")
        record_credit(customer=customer, amount=-150000, unit="تومان", reference="confirmed-debit")
        credit_history = list(customer.credit_entries.values())

        self.telegram_user = self.telegram_user.model_copy(update={
            "username": "RenamedCustomer", "last_name": "<نمونه>",
        })
        account = self.tap(home, "👤 حساب من")
        lines = account.text.splitlines()
        self.assertEqual(lines[0], "👤 حساب من")
        self.assertIn("نام · مینا <نمونه>", lines)
        self.assertRegex(next(line for line in lines if line.startswith("عضو از")), r"[۰-۹]")
        self.assertIn("اعتبار فروشگاه · ۳۵۰٬۰۰۰ تومان", lines)
        self.assertIsNone(account.parse_mode)
        self.assertEqual([button.text for button in self.buttons(account)], ["🧾 خریدهای من", "🏠 خانه"])
        self.assertEqual(self.tap(account, "🏠 خانه").reply_markup, home.reply_markup)

        self.assertEqual(Customer.objects.count(), 1)
        customer.refresh_from_db()
        self.assertEqual(customer.joined_at, joined_at)
        self.assertEqual(customer.display_name, self.telegram_user.full_name)
        self.assertEqual(customer.username, "RenamedCustomer")
        self.assertEqual(list(customer.credit_entries.values()), credit_history)

    @override_settings(STORE_CREDIT_ENABLED=False)
    def test_account_with_inactive_credit_shows_notice_and_still_opens_from_an_old_button(self):
        account = self.callback("catalog:account")
        self.assertIn("اعتبار فروشگاه هنوز فعال نشده است", account.text.splitlines())
        self.assertNotIn("تومان", account.text)
        self.assertEqual(Customer.objects.get().telegram_id, self.telegram_user.id)
        self.find_button(account, "🏠 خانه")

    @override_settings(STORE_CREDIT_ENABLED=True)
    def test_different_private_sender_sees_only_their_own_account(self):
        home = self.start()
        owner = Customer.objects.get(telegram_id=self.chat_id)
        record_credit(customer=owner, amount=78000, unit="تومان", reference="first-customer")
        other_id = self.chat_id + 1
        self.telegram_user = User(id=other_id, is_bot=False, first_name="مشتری دوم")
        self.chat_id = other_id
        account = self.tap(home, "👤 حساب من")
        self.assertIn("نام · مشتری دوم", account.text.splitlines())
        self.assertIn("اعتبار فروشگاه · ۰ تومان", account.text.splitlines())
        self.assertNotIn(owner.display_name, account.text)
        self.assertEqual(Customer.objects.count(), 2)

        query = self.make_callback(f"catalog:account:{owner.telegram_id}", "forged")
        for method in self.feed(callback_query=query):
            text = getattr(method, "text", "") or ""
            self.assertNotIn(owner.display_name, text)
            self.assertNotIn("۷۸٬۰۰۰", text)

    def test_account_is_private_and_rejects_callbacks_in_another_users_chat(self):
        for chat in (Chat(id=-12345, type="supergroup"), Chat(id=self.chat_id + 1, type="private")):
            with self.subTest(chat_type=chat.type):
                self.feed(message=self.start_message(chat))
                query = self.make_callback("catalog:account", f"denied-{chat.type}", chat=chat)
                methods = self.feed(callback_query=query)
                self.assertEqual([type(method) for method in methods], [AnswerCallbackQuery])
                self.assertEqual(methods[0].callback_query_id, query.id)
                self.assertIn("خصوصی", methods[0].text)
                self.assertFalse(Customer.objects.exists())

    def saved_order(self, customer, number, **overrides):
        fields = dict(
            customer=customer, number=number, status=Order.Status.CONFIRMED,
            product_name=self.product.name, plan_name=self.plan.name,
            duration_days=self.plan.duration_days, amount=self.plan.price, unit=self.plan.PRICE_UNIT,
        )
        return Order.objects.create(**(fields | overrides))

    def make_delivery_order(self):
        owner = Customer.objects.create(telegram_id=self.chat_id, display_name="خریدار آزمایشی")
        self.plan.activation_guide = "راهنمای ساختگی و محرمانهٔ تست"
        self.plan.save(update_fields=["activation_guide"])
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="TEST-PRIVATE-CODE")
        order = start_purchase(customer=owner, plan=self.plan, attempt_key="purchase-history")
        finalize_payment(VerifiedPayment(
            order_id=order.pk, customer_id=owner.pk, reference="test-history-receipt",
            amount=order.amount, unit=order.unit, settled_amount=order.amount, settled_unit=order.unit,
            settled_at=datetime.now(timezone.utc),
        ))
        return order, unit

    @override_settings(
        STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"h" * 32).decode("ascii"),
        BOT_SUPPORT_URL="https://t.me/ShopTestSupport",
    )
    def test_delivery_status_and_owner_only_private_redelivery(self):
        order, unit = self.make_delivery_order()
        account = self.tap(self.start(), "👤 حساب من")
        listing = self.tap(account, "🧾 خریدهای من")
        detail = self.tap(listing, self.product.name)
        self.assertIn("پرداخت تأیید شد · در انتظار تحویل", listing.text)
        self.assertIn("پرداخت تأیید شد · در انتظار تحویل", detail.text)
        self.assertFalse(any(b.text == "💬 پشتیبانی" for b in self.buttons(detail)))
        self.assertFalse(any("دریافت دوباره" in b.text for b in self.buttons(detail)))
        first = claim_delivery()
        self.assertIn("پرداخت تأیید شد · در حال ارسال", self.tap(listing, self.product.name).text)
        finish_delivery(first, message_id=10)
        self.assertIn("تحویل شد", self.tap(account, "🧾 خریدهای من").text)
        delivered = self.tap(listing, self.product.name)
        self.assertIn("تحویل شد · دریافت دوباره", delivered.text)
        old_button = self.find_button(delivered, "دریافت دوباره").callback_data
        self.assertLessEqual(len(old_button.encode()), 64)

        query = self.make_callback(old_button, "group-resend", chat=Chat(id=-456, type="supergroup"))
        methods = self.feed(callback_query=query)
        self.assertEqual([type(method) for method in methods], [AnswerCallbackQuery])
        self.assertIn("خصوصی", methods[0].text)
        original_user = self.telegram_user
        self.chat_id += 1
        self.telegram_user = User(id=self.chat_id, first_name="مشتری دیگر", is_bot=False)
        denied = self.callback(old_button)
        self.assertIn("این خرید در دسترس نیست", denied.text)
        self.assertNotIn(order.number, denied.text)
        self.assertEqual(DeliveryJob.objects.get(pk=order.pk).status, DeliveryJob.Status.DELIVERED)
        self.chat_id = original_user.id
        self.telegram_user = original_user

        queued = self.callback(old_button)
        self.assertIn("در انتظار تحویل", queued.text)
        self.assertFalse(any("دریافت دوباره" in b.text for b in self.buttons(queued)))
        second = claim_delivery()
        fail_delivery(second, DeliveryJob.Error.FORBIDDEN)
        failed = self.callback(old_button)
        self.assertIn("نیاز به پیگیری", failed.text)
        for view in (failed, self.tap(account, "🧾 خریدهای من")):
            self.assertIn(f"شمارهٔ سفارش · {order.number}", view.text)
            self.assertEqual(self.find_button(view, "💬 پشتیبانی").url, "https://t.me/ShopTestSupport")
        current = self.find_button(failed, "دریافت دوباره").callback_data
        self.assertNotEqual(old_button, current)
        self.assertIn("در انتظار تحویل", self.callback(current).text)
        self.assertEqual(DeliveryJob.objects.count(), 1)
        unit.refresh_from_db()
        self.assertEqual((unit.order_id, unit.status), (order.pk, StockUnit.Status.SOLD))
        for view in (listing, detail, delivered, queued, failed, denied):
            self.assertNotIn("TEST-PRIVATE-CODE", view.text)
            self.assertNotIn(self.plan.activation_guide, view.text)

    @override_settings(
        STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"h" * 32).decode("ascii"),
        BOT_SUPPORT_URL="https://t.me/ShopTestSupport",
    )
    def test_second_payment_flag_shows_support_and_order_number_for_owner(self):
        order, _ = self.make_delivery_order()
        finalize_payment(VerifiedPayment(
            order_id=order.pk, customer_id=order.customer_id, reference="test-extra-charge",
            amount=order.amount, unit=order.unit, settled_amount=order.amount, settled_unit=order.unit,
            settled_at=datetime.now(timezone.utc),
        ))
        account = self.tap(self.start(), "👤 حساب من")
        listing = self.tap(account, "🧾 خریدهای من")
        detail = self.tap(listing, self.product.name)
        for view in (listing, detail):
            self.assertIn("نیازمند بررسی مالی", view.text)
            self.assertIn(f"شمارهٔ سفارش · {order.number}", view.text)
            self.assertEqual(self.find_button(view, "💬 پشتیبانی").url, "https://t.me/ShopTestSupport")
        with override_settings(BOT_SUPPORT_URL="https://t.me/joinchat"):
            no_support = self.tap(listing, self.product.name)
        self.assertIn(order.number, no_support.text)
        self.assertFalse(any(button.url for button in self.buttons(no_support)))

    @override_settings(STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"h" * 32).decode("ascii"))
    def test_delivery_admin_is_read_only_and_limits_fields_to_tracking(self):
        order, unit = self.make_delivery_order()
        fail_delivery(claim_delivery(), DeliveryJob.Error.FORBIDDEN)
        list_url = reverse("admin:orders_deliveryjob_changelist")
        detail_url = reverse("admin:orders_deliveryjob_change", args=[order.pk])
        staff = get_user_model().objects.create_user(username="delivery-test-staff", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(list_url).status_code, 403)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="orders", codename="view_deliveryjob"))
        for url in (list_url, detail_url):
            response = self.client.get(url)
            self.assertContains(response, order.number)
            self.assertContains(response, "نیاز به پیگیری")
            self.assertContains(response, DeliveryJob.Error.FORBIDDEN.label)
            for secret in ("TEST-PRIVATE-CODE", unit.ciphertext, unit.fingerprint, self.plan.activation_guide):
                self.assertNotContains(response, secret)
        self.client.force_login(self.admin_user)
        for path in (detail_url, reverse("admin:orders_deliveryjob_delete", args=[order.pk]),
                     reverse("admin:orders_deliveryjob_add")):
            self.assertEqual(self.client.post(path, {"status": "pending"}).status_code, 403)
        self.assertEqual(DeliveryJob.objects.get(pk=order.pk).status, DeliveryJob.Status.FAILED)

    def test_purchase_snapshot_survives_catalog_price_name_and_archive_changes(self):
        self.plan.price = Decimal("350000")
        self.plan.save(update_fields=["price"])
        home = self.start()
        summary = self.tap(home, self.product.name)
        self.assertIn("۳۵۰٬۰۰۰ تومان", summary.text)
        account = self.tap(self.tap(summary, "🏠 خانه"), "👤 حساب من")
        empty = self.tap(account, "🧾 خریدهای من")
        self.assertIn("هنوز خرید تأییدشده‌ای ثبت نشده است", empty.text.splitlines())
        self.assertFalse(Order.objects.exists())
        self.assertFalse(OrderSettlement.objects.exists())
        self.assertEqual(self.tap(empty, "بازگشت به حساب").text, account.text)

        owner = Customer.objects.get(telegram_id=self.chat_id)
        order = self.saved_order(owner, "SHOP-ALPHA", placed_at=datetime(2022, 11, 10, tzinfo=timezone.utc))
        self.admin_edit_plan(name="پلن تازه", price=420000, duration_days=90)
        self.product.name = "محصول تازه"
        self.product.save(update_fields=["name"])
        listing = self.tap(account, "🧾 خریدهای من")
        before_archive = self.tap(listing, order.product_name)
        self.assertIn("سابقهٔ تحویل ثبت نشده است", before_archive.text)
        self.assertIn("مبلغ سفارش · ۳۵۰٬۰۰۰ تومان", before_archive.text)
        self.assertNotIn("۴۲۰٬۰۰۰", before_archive.text)
        self.admin_action(self.product, "archive_selected")
        detail = self.tap(listing, order.product_name)
        listing = self.tap(account, "🧾 خریدهای من")
        for menu in (listing, detail):
            self.assertIn(order.product_name, menu.text)
            self.assertIn("۲۰۲۲", menu.text)
            self.assertIn("۳۵۰٬۰۰۰ تومان", menu.text)
            self.assertNotIn("۴۲۰٬۰۰۰", menu.text)
            self.assertNotIn("محصول تازه", menu.text)
            self.assertNotIn("مبلغ پرداخت‌شده", menu.text)
            self.assertEqual(self.tap(menu, "بازگشت به حساب").text, account.text)
        self.assertIn(order.number, detail.text)
        self.assertIn(order.plan_name, detail.text)
        self.assertIn("۳۰ روز", detail.text)
        self.assertNotIn("پلن تازه", detail.text)
        self.assertIn("مبلغ سفارش · ۳۵۰٬۰۰۰ تومان", detail.text)
        self.assertEqual(self.tap(detail, "فهرست خریدها").reply_markup, listing.reply_markup)

    def test_purchase_list_and_detail_are_owner_scoped_and_pending_is_not_a_purchase(self):
        first_account = self.tap(self.start(), "👤 حساب من")
        first = Customer.objects.get(telegram_id=self.chat_id)
        paid = self.saved_order(first, "PRIVATE-ORDER", product_name="خرید اختصاصی اول", amount=788500)
        listing = self.tap(first_account, "🧾 خریدهای من")
        first_detail_data = self.find_button(listing, paid.product_name).callback_data

        self.chat_id += 1
        self.telegram_user = User(id=self.chat_id, first_name="مشتری دوم", is_bot=False)
        second_account = self.tap(self.start(), "👤 حساب من")
        second = Customer.objects.get(telegram_id=self.chat_id)
        pending = self.saved_order(
            second, "NOT-YET-PAID", status=Order.Status.PENDING, product_name="در انتظار پرداخت"
        )
        empty = self.tap(second_account, "🧾 خریدهای من")
        self.assertIn("هنوز خرید تأییدشده‌ای ثبت نشده است", empty.text.splitlines())
        unknown = self.callback(first_detail_data)
        for field in (paid.number, paid.product_name, "۷۸۸٬۵۰۰", pending.product_name):
            self.assertNotIn(field, empty.text + unknown.text)
        self.assertEqual(self.tap(unknown, "بازگشت به حساب").text, second_account.text)

        own = self.saved_order(second, "SECOND-ORDER", product_name="خرید مشتری دوم")
        own_list = self.tap(second_account, "🧾 خریدهای من")
        own_button = self.find_button(own_list, own.product_name)
        self.assertNotIn(paid.product_name, own_list.text)
        self.assertNotIn(pending.product_name, own_list.text)
        self.assertIn(own.number, self.callback(own_button.callback_data).text)
        Order.objects.filter(pk=own.pk).update(status=Order.Status.PENDING)
        self.assertEqual(self.callback(own_button.callback_data).text, unknown.text)

        for data in ("catalog:purchases", first_detail_data):
            for chat in (Chat(id=-1234, type="group"), Chat(id=first.telegram_id, type="private")):
                query = self.make_callback(data, "outside-private-account", chat=chat)
                methods = self.feed(callback_query=query)
                self.assertEqual([type(method) for method in methods], [AnswerCallbackQuery])
                self.assertIn("خصوصی", methods[0].text)
                self.assertNotIn(paid.product_name, methods[0].text)

    def test_purchase_history_uses_source_date_and_distinguishes_order_settlement_and_refund(self):
        account = self.tap(self.start(), "👤 حساب من")
        owner = Customer.objects.get(telegram_id=self.chat_id)
        newer = self.saved_order(
            owner, "RECENT", product_name="اشتراک جدید", amount=350000, discount_amount=50000,
            placed_at=datetime(2024, 2, 1, tzinfo=timezone.utc),
        )
        self.saved_order(owner, "OLDER", product_name="اشتراک قبلی", placed_at=datetime(2023, 1, 1, tzinfo=timezone.utc))
        settlement = OrderSettlement.objects.create(
            order=newer, reference="TEST-SETTLED", settled_at=datetime(2024, 2, 2, tzinfo=timezone.utc),
            amount=320000, refunded_amount=20000,
        )
        listing = self.tap(account, "🧾 خریدهای من")
        self.assertLess(listing.text.index(newer.product_name), listing.text.index("اشتراک قبلی"))
        detail = self.tap(listing, newer.product_name)
        for line in (
            "مبلغ سفارش · ۳۵۰٬۰۰۰ تومان", "مبلغ پرداخت‌شده · ۳۲۰٬۰۰۰ تومان",
            "تخفیف · ۵۰٬۰۰۰ تومان", "مبلغ بازگشتی · ۲۰٬۰۰۰ تومان",
        ):
            self.assertIn(line, detail.text.splitlines())
        self.assertIn("بازگشت بخشی از وجه", listing.text)
        self.assertIn("وضعیت · بازگشت بخشی از وجه", detail.text)

        settlement.refunded_amount = settlement.amount
        settlement.save(update_fields=["refunded_amount"])
        refunded = self.tap(listing, newer.product_name)
        self.assertIn("مبلغ بازگشتی · ۳۲۰٬۰۰۰ تومان", refunded.text)
        self.assertIn("وضعیت · بازگشت کامل وجه", refunded.text)

    def test_purchase_history_paging_preserves_source_unit_and_returns_to_same_page(self):
        account = self.tap(self.start(), "👤 حساب من")
        owner = Customer.objects.get(telegram_id=self.chat_id)
        oldest = self.saved_order(
            owner, "FIRST", product_name="خرید قدیمی", amount=1234, unit="ریال",
            placed_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
        )
        for index in range(8):
            self.saved_order(owner, f"NEW-{index}")
        first_page = self.tap(account, "🧾 خریدهای من")
        self.assertNotIn(oldest.product_name, first_page.text)
        last_page = self.tap(first_page, "بعدی")
        self.assertIn("مبلغ سفارش · ۱٬۲۳۴ ریال", last_page.text)
        detail = self.tap(last_page, oldest.product_name)
        self.assertIn("مبلغ سفارش · ۱٬۲۳۴ ریال", detail.text)
        self.assertNotIn("تومان", detail.text)
        self.assertEqual(self.tap(detail, "فهرست خریدها").text, last_page.text)
        self.assertEqual(self.tap(last_page, "بازگشت به حساب").text, account.text)

    def test_equal_product_names_have_independent_buttons_ordered_by_admin(self):
        self.product.sort_order = 10
        self.product.save(update_fields=["sort_order"])
        other_category = Category.objects.create(name="نرم‌افزار", slug="software")
        other = Product.objects.create(
            category=other_category, name=self.product.name, slug="other", sort_order=1,
        )
        other_plan = ProductPlan.objects.create(
            product=other, name="اشتراک کوتاه", price=99, duration_days=7,
        )
        home = self.start()
        rows = [row for row in home.reply_markup.inline_keyboard if row[0].text == f"{self.product.name} · ناموجود"]
        self.assertEqual([len(row) for row in rows], [1, 1])
        first, second = [row[0].callback_data for row in rows]
        self.assertNotEqual(first, second)
        self.assert_summary(self.callback(first, source=home), other_plan.name, "۹۹", "۷")
        self.assert_summary(self.callback(second, source=home), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_multiplan_buttons_show_ordered_terms_and_stale_price_uses_admin_edit(self):
        self.plan.sort_order = 7
        self.plan.save(update_fields=["sort_order"])
        yearly = self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        self.assertEqual(choices.text.splitlines()[0], f"📦 {self.product.name}")
        self.assertIn(self.product.description, choices.text)
        monthly_button = self.find_button(choices, self.plan.name)
        yearly_button = self.find_button(choices, yearly.name)
        self.assertLess(self.buttons(choices).index(yearly_button), self.buttons(choices).index(monthly_button))
        self.assertEqual(monthly_button.text, f"{self.plan.name} · ۳۰ روزه · ۱۰۰٬۰۰۰ تومان · ناموجود")
        self.assertEqual(yearly_button.text, f"{yearly.name} · ۳۶۵ روزه · ۸۹۰٬۰۰۰ تومان · ناموجود")
        rows = choices.reply_markup.inline_keyboard
        self.assertIn([monthly_button], rows)
        self.assertIn([yearly_button], rows)
        self.assertNotEqual(monthly_button.callback_data, yearly_button.callback_data)
        self.admin_edit_plan(name="اشتراک تازه", price=275000, duration_days=45)

        summary = self.callback(monthly_button.callback_data, source=choices)
        self.assert_summary(summary, "اشتراک تازه", "۲۷۵٬۰۰۰", "۴۵")
        self.assertIn("قیمت", summary.text)
        self.assertIn("تغییر", summary.text)
        returned = self.tap(summary, "بازگشت")
        new_monthly = self.find_button(returned, "اشتراک تازه")
        self.assertIn("۲۷۵٬۰۰۰ تومان", new_monthly.text)
        self.assertIn("۴۵ روز", new_monthly.text)
        fresh_summary = self.callback(new_monthly.callback_data, source=returned)
        self.assertNotIn("تغییر", fresh_summary.text)

    def test_single_plan_product_rechecks_cardinality_when_opening_old_button(self):
        home = self.start()
        yearly = self.add_yearly_plan()
        choices = self.tap(home, self.product.name)
        self.assertIn("۳۶۵ روز", self.find_button(choices, yearly.name).text)
        self.admin_action(self.plan, "archive_selected")
        self.assert_unavailable(self.find_button(choices, self.plan.name).callback_data, choices)
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, yearly.name, "۸۹۰٬۰۰۰", "۳۶۵")
        self.assertEqual(self.tap(summary, "بازگشت").reply_markup, self.start().reply_markup)

    def test_single_plan_product_shows_new_price_when_reopened_from_old_storefront(self):
        old_home = self.start()
        self.plan.price = Decimal("350000")
        self.plan.save(update_fields=["price"])
        summary = self.tap(old_home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۳۵۰٬۰۰۰", "۳۰")
        self.assertIn("تغییر", summary.text)

    def test_back_from_summary_keeps_plan_list_after_only_one_choice_remains(self):
        yearly = self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        summary = self.tap(choices, self.plan.name)
        self.admin_action(yearly, "archive_selected")

        remaining = self.tap(summary, "بازگشت")
        self.assertIn("۳۰ روز", self.find_button(remaining, self.plan.name).text)
        self.assertFalse(any(yearly.name in button.text for button in self.buttons(remaining)))
        returned = self.tap(remaining, "بازگشت")
        self.assert_summary(self.tap(returned, self.product.name), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_old_plan_button_cannot_select_a_plan_moved_to_another_product(self):
        self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        old_button = self.find_button(choices, self.plan.name)
        other = Product.objects.create(category=self.category, name="محصول دوم", slug="second")
        self.plan.product = other
        self.plan.save(update_fields=["product"])

        stale = self.assert_unavailable(old_button.callback_data, choices)
        current = self.tap(stale, "بازگشت")
        self.assert_summary(self.tap(current, other.name), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_buttons_sent_before_storefront_redesign_read_the_live_catalog(self):
        legacy_category = self.callback(f"catalog:category:{self.category.pk}")
        self.find_button(legacy_category, self.product.name)
        for data in (f"catalog:product:{self.product.pk}", f"catalog:plan:{self.plan.pk}"):
            with self.subTest(data=data):
                self.assert_summary(self.callback(data), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_back_restores_category_and_page_for_single_and_multiple_plans(self):
        high_id = 2**63 - 1
        category = Category.objects.create(pk=high_id, name="کتاب‌ها", slug="books")
        self.product.sort_order = 3
        self.product.save(update_fields=["sort_order"])
        books = []
        for index in range(10):
            book = Product.objects.create(
                pk=high_id - index, category=category, name=f"کتاب {index}", slug=f"book-{index}",
                sort_order=2 * index,
            )
            ProductPlan.objects.create(
                product=book, name="ماهانه", duration_days=30, price=120000,
            )
            books.append(book)
        for index in range(1, 9):
            ProductPlan.objects.create(
                pk=high_id - index, product=books[9], name=f"گزینه {index}", duration_days=index,
                price=999_999_999_999, sort_order=index,
            )

        home = self.start()
        self.find_button(home, self.product.name)
        self.find_button(home, books[0].name)
        all_products = self.tap(home, "🛍️ همهٔ محصولات")
        all_page_two = self.tap(all_products, "بعدی")
        detail = self.tap(all_page_two, books[8].name)
        self.assertEqual(self.tap(detail, "↩️ بازگشت").reply_markup, all_page_two.reply_markup)
        self.assertEqual(self.tap(all_page_two, "🏠 خانه").reply_markup, home.reply_markup)
        page = self.callback(f"catalog:category:{category.pk}:2")
        names = self.names_before_stock_labels(page)
        book_names = {book.name for book in books}
        self.assertEqual([name for name in names if name in book_names], [books[8].name, books[9].name])
        self.assertNotIn(self.product.name, names)

        single = self.tap(page, books[8].name)
        self.assert_summary(single, "ماهانه", "۱۲۰٬۰۰۰", "۳۰")
        self.assertEqual(self.tap(single, "بازگشت").reply_markup, page.reply_markup)
        plans = self.tap(page, books[9].name)
        later_plans = self.tap(plans, "بعدی")
        summary = self.tap(later_plans, "گزینه 8")
        self.assert_summary(summary, "گزینه 8", "۹۹۹٬۹۹۹٬۹۹۹٬۹۹۹", "۸")
        back_to_plans = self.tap(summary, "بازگشت")
        self.assertEqual(back_to_plans.reply_markup, later_plans.reply_markup)
        self.assertEqual(self.tap(back_to_plans, "بازگشت").reply_markup, page.reply_markup)
        for menu in (page, single, plans, later_plans, summary):
            for button in self.buttons(menu):
                self.assertLessEqual(len(button.callback_data.encode("utf-8")), 64)

    def test_stale_category_buttons_recheck_membership_and_offer_a_working_return(self):
        self.add_yearly_plan()
        remaining = Product.objects.create(category=self.category, name="محصول باقی‌مانده", slug="remaining")
        ProductPlan.objects.create(product=remaining, name="روزانه", duration_days=1, price=5000)
        other_category = Category.objects.create(name="کتاب‌ها", slug="books")
        other = Product.objects.create(category=other_category, name="کتاب صوتی", slug="audio-book")
        page = self.callback(f"catalog:category:{self.category.pk}")
        product_button = self.find_button(page, self.product.name)
        plans = self.tap(page, self.product.name)
        plan_button = self.find_button(plans, self.plan.name)

        self.plan.price = Decimal("220000")
        self.plan.save(update_fields=["price"])
        repriced = self.callback(plan_button.callback_data, source=plans)
        self.assertIn("تغییر", repriced.text)
        self.assert_summary(repriced, self.plan.name, "۲۲۰٬۰۰۰", "۳۰")

        self.plan.product = other
        self.plan.save(update_fields=["product"])
        stale_plan = self.assert_unavailable(plan_button.callback_data, plans)
        recovered = self.tap(stale_plan, "بازگشت")
        self.find_button(recovered, remaining.name)
        self.assertNotIn(other.name, self.names_before_stock_labels(recovered))

        self.product.category = other_category
        self.product.save(update_fields=["category"])
        stale_product = self.assert_unavailable(product_button.callback_data, page)
        scoped = self.tap(stale_product, "بازگشت")
        self.find_button(scoped, remaining.name)
        self.assertNotIn(self.product.name, self.names_before_stock_labels(scoped))

        self.admin_action(self.category, "archive_selected")
        archived = self.assert_unavailable(product_button.callback_data, page)
        self.assertEqual(self.tap(archived, "بازگشت").reply_markup, self.start().reply_markup)

    def test_archive_and_restore_product_control_existing_buttons_and_recovery(self):
        self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        self.admin_action(self.product, "archive_selected")
        old_product = self.find_button(home, self.product.name)
        unavailable = self.assert_unavailable(old_product.callback_data, home)
        self.assertEqual(unavailable.text, "این محصول فعلاً در دسترس نیست")
        self.assert_unavailable(self.find_button(choices, self.plan.name).callback_data, choices)
        returned = self.tap(unavailable, "بازگشت")
        self.assertNotIn(self.product.name, self.names_before_stock_labels(returned))
        self.assertEqual(returned.reply_markup, self.start().reply_markup)
        self.admin_action(self.product, "restore_selected")
        restored = self.callback(old_product.callback_data, source=home)
        self.assertIn("۳۰ روز", self.find_button(restored, self.plan.name).text)

    def test_category_archive_invalidates_current_and_legacy_buttons(self):
        self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        self.admin_action(self.category, "archive_selected")
        self.assert_unavailable(self.find_button(choices, self.plan.name).callback_data, choices)
        for data in (
            self.find_button(home, self.product.name).callback_data,
            f"catalog:category:{self.category.pk}", f"catalog:product:{self.product.pk}",
            f"catalog:plan:{self.plan.pk}",
        ):
            with self.subTest(callback=data):
                self.assert_unavailable(data)
        self.product.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertTrue(self.product.is_active)
        self.assertTrue(self.plan.is_active)
        self.admin_action(self.category, "restore_selected")
        restored = self.tap(home, self.product.name)
        self.assertIn("۱۰۰٬۰۰۰ تومان", self.find_button(restored, self.plan.name).text)

    def test_deleted_plan_and_product_leave_recoverable_old_buttons(self):
        home = self.start()
        old_product = self.find_button(home, self.product.name)
        for instance in (self.plan, self.product):
            self.admin_action(instance, "archive_selected")
            response = self.client.post(
                reverse(f"admin:catalog_{instance._meta.model_name}_delete", args=[instance.pk]),
                {"post": "yes"},
            )
            self.assertEqual(response.status_code, 302)
            self.assertFalse(type(instance).objects.filter(pk=instance.pk).exists())
        for data in (old_product.callback_data, f"catalog:plan:{self.plan.pk}", f"catalog:product:{self.product.pk}"):
            with self.subTest(callback=data):
                self.assert_unavailable(data)

    def test_non_sellable_rows_are_hidden_and_archived_plans_do_not_prevent_shortcut(self):
        archived_category = Category.objects.create(name="دسته پنهان", slug="hidden", is_active=False)
        hidden = Product.objects.create(category=archived_category, name="محصول پنهان", slug="hidden-product")
        ProductPlan.objects.create(product=hidden, name="پلن مخفی", price=500, duration_days=1)
        empty = Product.objects.create(category=self.category, name="بدون پلن", slug="without-plan")
        archived = ProductPlan.objects.create(
            product=self.product, name="پلن بایگانی", price=75000, duration_days=20, is_active=False,
        )
        home = self.start()
        names = self.names_before_stock_labels(home)
        self.assertNotIn(hidden.name, names)
        self.assertNotIn(empty.name, names)
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۱۰۰٬۰۰۰", "۳۰")
        self.assertNotIn(archived.name, summary.text)
        self.assert_unavailable(f"catalog:plan:{archived.pk}")

    def test_empty_store_and_malformed_callbacks_offer_working_navigation(self):
        self.admin_action(self.product, "archive_selected")
        empty = self.start()
        self.assertEqual(empty.text, "فعلاً محصولی برای نمایش نداریم")
        self.assertNotIn(self.product.name, self.names_before_stock_labels(empty))
        self.assertNotIn("🛍️ همهٔ محصولات", [button.text for button in self.buttons(empty)])
        for data in (
            "catalog:", "catalog:unknown", "catalog:home:extra",
            "catalog:product:-1", "catalog:plan:999999999999999999999999",
            "catalog:P1..0", "catalog:P1.0.1", "catalog:S1.2.1.1.-1",
            "catalog:S" + "z" * 56, "catalog:P۱.۱.۰",
            "cat:!", "cat:AA==", "cat:" + "A" * 60,
        ):
            with self.subTest(data=data):
                menu = self.callback(data)
                returned = self.tap(menu, "بازگشت")
                self.assertEqual(returned.reply_markup, empty.reply_markup)
        self.admin_action(self.product, "restore_selected")
        refreshed = self.tap(empty, "🏠 خانه")
        self.assertEqual(self.find_button(refreshed, self.product.name).text, f"{self.product.name} · ناموجود")

    def test_callbacks_without_catalog_data_are_safely_ignored(self):
        for data in (None, "", "unrelated:action"):
            with self.subTest(callback=data):
                self.callback(data, handled=False)

    def test_catalog_callback_without_message_is_acknowledged(self):
        self.callback("catalog:home", with_message=False)

    @override_settings(STORE_CREDIT_ENABLED=True)
    def test_purchase_history_is_loaded_only_when_requested(self):
        reads = set()
        tables = {model._meta.db_table for model in (Product, CreditEntry, Order, OrderSettlement)}

        def record_tables(execute, sql, params, many, context):
            reads.update(table for table in tables if f'"{table}"' in sql)
            return execute(sql, params, many, context)

        stack = ExitStack()

        def watch_worker_queries():
            stack.enter_context(connection.execute_wrapper(record_tables))

        workers = self.dispatcher["menu_threads"]
        self.runner.run(workers.run(self.chat_id, watch_worker_queries))
        self.addCleanup(lambda: self.runner.run(workers.run(self.chat_id, stack.close)))
        home = self.start()
        self.tap(home, self.product.name)
        account = self.tap(home, "👤 حساب من")
        self.assertIn(Product._meta.db_table, reads)
        self.assertIn(CreditEntry._meta.db_table, reads)
        self.assertNotIn(Order._meta.db_table, reads)
        self.assertNotIn(OrderSettlement._meta.db_table, reads)
        self.tap(account, "🧾 خریدهای من")
        self.assertIn(Order._meta.db_table, reads)

    def test_callbacks_are_acknowledged_once_before_catalog_account_and_history_reads(self):
        home = self.start()
        read_menu = handlers.read_menu

        async def checked_read(data, **kwargs):
            self.assertIsInstance(self.session.methods[-1], AnswerCallbackQuery)
            return await read_menu(data, **kwargs)

        with patch.object(handlers, "read_menu", new_callable=AsyncMock, side_effect=checked_read) as read:
            self.tap(home, self.product.name)
            account = self.tap(home, "👤 حساب من")
            self.tap(account, "🧾 خریدهای من")
        self.assertEqual(read.await_count, 3)

    def test_worker_reuses_connection_for_fresh_reads_and_closes_it_at_shutdown(self):
        def worker_connection():
            return connection.connection

        workers = self.dispatcher["menu_threads"]
        home = self.start()
        raw = self.runner.run(workers.run(self.chat_id, worker_connection))
        self.assertIsNotNone(raw)
        self.plan.price = Decimal("350000")
        self.plan.save(update_fields=["price"])
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۳۵۰٬۰۰۰", "۳۰")
        self.assertIs(self.runner.run(workers.run(self.chat_id, worker_connection)), raw)
        self.assertEqual(
            (connection.settings_dict["CONN_MAX_AGE"], connection.settings_dict["CONN_HEALTH_CHECKS"]),
            self.web_connection_options,
        )

        def backend():
            connection.ensure_connection()
            return connection.connection

        async def open_all():
            return await asyncio.gather(*(workers.run(self.chat_id + i, backend) for i in range(8)))

        connections_used = self.runner.run(open_all())
        self.assertIs(connections_used[0], raw)
        self.assertEqual(len({db.info.backend_pid for db in connections_used}), 4)
        for i in range(4):
            self.assertIs(connections_used[i], connections_used[i + 4])
        self.worker_lifecycle.close()
        self.assertTrue(all(db.closed for db in connections_used))

    def test_uneditable_message_is_acknowledged_once_without_sending_a_copy(self):
        home = self.start()
        for error in ("message to edit not found", "message can't be edited"):
            with self.subTest(error=error):
                self.session.edit_error = "Bad Request: " + error
                self.tap(home, self.product.name)

    def test_expired_callback_acknowledgment_does_not_repeat_successful_edit(self):
        home = self.start()
        self.session.answer_error = "Bad Request: query is too old or query ID is invalid"
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_simultaneous_repeated_taps_only_edit_the_original_message(self):
        home = self.start()
        account = self.tap(home, "👤 حساب من")
        self.session.edit_error = "Bad Request: message is not modified"

        async def tap_together(source, button):
            updates = []
            for _ in range(3):
                self.update_id += 1
                query = self.make_callback(button.callback_data, f"quick-{self.update_id}", source=source)
                updates.append(Update(update_id=self.update_id, callback_query=query))
            await asyncio.gather(*(self.dispatcher.feed_update(self.bot, update) for update in updates))
            return [update.callback_query.id for update in updates]

        for source, label in ((home, self.product.name), (home, "👤 حساب من"), (account, "🧾 خریدهای من")):
            with self.subTest(page=label):
                button = self.find_button(source, label)
                offset = len(self.session.methods)
                ids = self.runner.run(tap_together(source, button))
                operations = self.session.methods[offset:]
                self.assertCountEqual(
                    [m.callback_query_id for m in operations if isinstance(m, AnswerCallbackQuery)], ids,
                )
                self.assertFalse(any(isinstance(m, SendMessage) for m in operations))
                edits = [m for m in operations if isinstance(m, EditMessageText)]
                self.assertTrue(edits)
                self.assertEqual({(m.chat_id, m.message_id) for m in edits}, {(self.chat_id, 100)})

    def test_browsing_only_reads_catalog_and_orders_and_offers_no_checkout(self):
        self.add_yearly_plan()
        home = self.start()
        before = self.catalog_snapshot()
        choices = self.tap(home, self.product.name)
        summary = self.tap(choices, self.plan.name)
        returned = self.tap(summary, "بازگشت")
        self.assertEqual(self.catalog_snapshot(), before)
        for menu in (home, choices, summary, returned):
            for button in self.buttons(menu):
                self.assertFalse(button.pay)
                if button.url:
                    self.assertIn(button.text, ("🌐 سایت فروشگاه", "💬 پشتیبانی"))
                    self.assertIsNone(button.callback_data)
                    continue
                self.assertTrue(button.callback_data.startswith("catalog:"))
                self.assertLessEqual(len(button.callback_data.encode("utf-8")), 64)
