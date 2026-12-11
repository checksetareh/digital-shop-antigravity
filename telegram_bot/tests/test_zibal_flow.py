"""Telegram updates, the real checkout services, and two simulated remote endpoints."""

import asyncio
import json
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery, Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageEntity, Update, User,
)
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit
from catalog.stock import archive_units, create_stock_unit
from catalog.tests.test_stock import TEST_KEY, make_plan
from orders.models import DeliveryJob, Order, OrderSettlement, PaymentAttempt, PaymentReceipt
from telegram_bot.handlers import create_dispatcher
from .test_catalog_flow import RecordingSession


PAY = "💳 پرداخت آزمایشی زیبال"
STATUS = "بررسی وضعیت سفارش"
URL = "https://gateway.zibal.ir/start/2084001521"
BOT_ID = 421001
OWNER_ID = 6340000591
BOT_TOKEN = "421001:synthetic"


@override_settings(
    STOCK_MASTER_KEY=TEST_KEY, SHOP_ENVIRONMENT="staging", ALLOWED_HOSTS=["sandbox.example.test"],
    ZIBAL_SANDBOX_ENABLED=True, ZIBAL_SANDBOX_MERCHANT="zibal", ZIBAL_SANDBOX_BOT_ID=BOT_ID,
    ZIBAL_SANDBOX_CALLBACK_URL="https://sandbox.example.test/payments/zibal/return/",
    TELEGRAM_BOT_TOKEN=BOT_TOKEN, ZIBAL_SANDBOX_TESTER_IDS=frozenset({OWNER_ID, OWNER_ID + 1}),
    ZIBAL_SANDBOX_BOT_USERNAME="ExampleSandboxBot",
)
class TelegramZibalTests(TransactionTestCase):
    def setUp(self):
        self.plan = make_plan("sandbox-selection")
        self.unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="SYNTHETIC-SANDBOX")
        self.enterContext(override_settings(
            ZIBAL_SANDBOX_PLAN_ID=self.plan.pk, ZIBAL_SANDBOX_DB_NAME=connection.settings_dict["NAME"],
            CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": self.id()}},
        ))
        self.runner = self.enterContext(asyncio.Runner())
        self.session = RecordingSession()
        self.bot = Bot(token=BOT_TOKEN, session=self.session)
        self.dispatcher = create_dispatcher()
        self.runner.run(self.dispatcher.emit_startup(bot=self.bot))
        self.addCleanup(lambda: self.runner.run(self.session.close()))
        self.addCleanup(lambda: self.runner.run(self.dispatcher.emit_shutdown(bot=self.bot)))
        self.sequence = 0
        self.https = self.enterContext(patch("orders.zibal.HTTPSConnection", autospec=True))
        self.http_response = self.https.return_value.getresponse.return_value
        self.http_response.status = 200
        self.http_response.read.return_value = b'{"result":100,"trackId":2084001521}'

    def feed(self, bot=None, **event):
        self.sequence += 1
        offset = len(self.session.methods)
        self.runner.run(self.dispatcher.feed_update(bot or self.bot, Update(update_id=self.sequence, **event)))
        return self.session.methods[offset:]

    def home(self, *, actor=OWNER_ID, chat=None, bot=None):
        message = Message(
            message_id=1, date=timezone.now(), chat=chat or Chat(id=actor, type="private"),
            from_user=User(id=actor, is_bot=False, first_name="آزمایشی"), text="/start",
            entities=[MessageEntity(type="bot_command", offset=0, length=6)],
        )
        sends = [m for m in self.feed(bot, message=message) if isinstance(m, SendMessage)]
        self.assertEqual(len(sends), 1)
        return sends[0]

    def make_query(self, callback, source, *, sequence, actor, chat, bot, message_id):
        message = Message(
            message_id=message_id, date=timezone.now(), chat=chat, text=source.text, reply_markup=source.reply_markup,
            from_user=User(id=bot.id, is_bot=True, first_name="فروشگاه آزمایشی"),
        )
        return CallbackQuery(
            id=f"zibal-{sequence}", from_user=User(id=actor, is_bot=False, first_name="آزمایشی"),
            chat_instance="fixture", data=callback, message=message,
        )

    def press(self, callback, source, *, actor=OWNER_ID, chat=None, bot=None, message_id=100):
        bot = bot or self.bot
        chat = chat or Chat(id=actor, type="private")
        query = self.make_query(callback, source, sequence=self.sequence + 1, actor=actor, chat=chat,
                                bot=bot, message_id=message_id)
        calls = self.feed(bot, callback_query=query)
        self.assertEqual([m.callback_query_id for m in calls if isinstance(m, AnswerCallbackQuery)], [query.id])
        self.assertIsInstance(calls[0], AnswerCallbackQuery)
        self.assertFalse(any(isinstance(m, SendMessage) for m in calls))
        edits = [m for m in calls if isinstance(m, EditMessageText)]
        for edit in edits:
            self.assertEqual((edit.chat_id, edit.message_id), (chat.id, message_id))
        return edits[-1] if edits else None

    def buttons(self, menu):
        return [b for row in menu.reply_markup.inline_keyboard for b in row] if menu and menu.reply_markup else []

    def button(self, menu, text):
        found = [b for b in self.buttons(menu) if text in b.text]
        self.assertEqual(len(found), 1, [b.text for b in self.buttons(menu)])
        return found[0]

    def tap(self, menu, text, **context):
        return self.press(self.button(menu, text).callback_data, menu, **context)

    def summary(self, **context):
        return self.tap(self.home(**context), self.plan.product.name, **context)

    def assert_no_checkout(self):
        self.assertFalse(Order.objects.exists())
        self.assertFalse(PaymentAttempt.objects.exists())
        self.https.assert_not_called()

    def assert_no_sale(self):
        self.assertFalse(OrderSettlement.objects.exists())
        self.assertFalse(PaymentReceipt.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())
        self.assertFalse(StockUnit.objects.filter(status=StockUnit.Status.SOLD).exists())

    def assert_redacted(self, menu):
        for button in self.buttons(menu):
            self.assertNotEqual(button.text, PAY)
            self.assertNotEqual(urlsplit(button.url or "").hostname, "gateway.zibal.ir")

    def assert_checkout_url(self, menu):
        payment = self.button(menu, PAY)
        self.assertEqual(payment.text, PAY)
        self.assertIsNone(payment.callback_data)
        self.assertEqual(payment.url, URL)
        self.assertFalse(any("ساخت لینک زیبال" in button.text for button in self.buttons(menu)))
        return payment.url

    def legacy_status(self, menu, order, **context):
        button = InlineKeyboardButton(text=STATUS, callback_data=f"catalog:zibal:status:{order.pk}")
        previous = menu.model_copy(update={"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[button]])})
        return self.tap(previous, STATUS, **context)

    def assert_only_added_payment(self, catalog, checkout):
        self.assertEqual(checkout.text, catalog.text)
        self.assertEqual(checkout.entities, catalog.entities)
        self.assert_checkout_url(checkout)
        expected = [*catalog.reply_markup.inline_keyboard, [InlineKeyboardButton(text=PAY, url=URL)]]
        self.assertEqual(checkout.reply_markup.inline_keyboard, expected)

    def test_home_links_and_navigation_use_storefront_settings_in_both_modes(self):
        website = "https://store.example.test/catalog"
        support = "https://t.me/Example_Support"
        site_button = ("🌐 سایت فروشگاه", website)
        help_button = ("💬 پشتیبانی", support)
        for site, help_url, expected in (
            (website, support, [site_button, help_button]), (website, "", [site_button]),
            ("", support, [help_button]), ("http://invalid.example.test", "invalid", []),
        ):
            with self.subTest(website=site, support=help_url), override_settings(
                BOT_STORE_NAME="ویترین آزمایشی", BOT_WEBSITE_URL=site, BOT_SUPPORT_URL=help_url,
            ):
                with override_settings(ZIBAL_SANDBOX_ENABLED=False):
                    original = self.home()
                home = self.home()
                self.assertEqual((home.text, home.entities, home.reply_markup),
                                 (original.text, original.entities, original.reply_markup))
                self.assertTrue(home.text.startswith("🛍️ ویترین آزمایشی\n"))
                rows = home.reply_markup.inline_keyboard
                self.assertEqual([row[0].text for row in rows[:3]],
                                 [self.button(home, self.plan.product.name).text, "🔎 جست‌وجوی محصول", "👤 حساب من"])
                self.assertEqual(len(rows), 3 + bool(expected))
                if expected:
                    self.assertEqual([(b.text, b.url) for b in rows[-1]], expected)
                self.assert_redacted(home)
                account = self.tap(home, "👤 حساب من")
                self.assertIn("👤 حساب من", account.text)
                self.assertEqual(self.tap(account, "🏠 خانه").reply_markup, original.reply_markup)
        self.assert_no_checkout()

    def test_from_start_to_saved_checkout_repeated_tap_and_navigation(self):
        home = self.home()
        with override_settings(ZIBAL_SANDBOX_ENABLED=False):
            original = self.tap(home, self.plan.product.name)
        self.assert_no_checkout()
        offset = len(self.session.methods)

        def verify_ack_before_network(*args, **kwargs):
            self.assertIsInstance(self.session.methods[offset], AnswerCallbackQuery)
            self.assertFalse(connection.in_atomic_block)

        self.https.return_value.request.side_effect = verify_ack_before_network
        checkout = self.tap(home, self.plan.product.name)
        order = Order.objects.get()
        deadline = order.reserved_until
        self.assertIsNotNone(deadline)
        self.assertEqual(order.customer.telegram_id, OWNER_ID)
        self.assertIn("خلاصه", checkout.text)
        self.assertIn(self.plan.name, checkout.text)
        self.assertIn("۳۵۰٬۰۰۰ تومان", checkout.text)
        self.assert_only_added_payment(original, checkout)
        self.assertEqual(PaymentAttempt.objects.get().expected_amount, 3500000)
        self.assertEqual(StockUnit.objects.get(order=order).status, StockUnit.Status.RESERVED)
        refreshed = self.tap(home, self.plan.product.name)
        self.assert_checkout_url(refreshed)
        back = self.tap(refreshed, "بازگشت")
        self.assertIsNotNone(self.button(back, self.plan.product.name))
        ProductPlan.objects.filter(pk=self.plan.pk).update(price=420000)
        reopened = self.tap(back, self.plan.product.name)
        self.assertIn("۳۵۰٬۰۰۰ تومان", reopened.text)
        self.assert_checkout_url(reopened)
        order.refresh_from_db()
        self.assertEqual(order.reserved_until, deadline)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.https.return_value.request.assert_called_once()
        self.assert_no_sale()

    def test_plan_summary_to_verified_sale_and_single_private_delivery(self):
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="SYNTHETIC-NEXT-ORDER")
        home = self.home()
        checkout = self.tap(home, self.plan.product.name)
        self.tap(home, self.plan.product.name)
        checkout_url = self.assert_checkout_url(checkout)
        track_id = urlsplit(checkout_url).path.rsplit("/", 1)[1]
        gateway_post = self.https.return_value.request
        gateway_post.assert_called_once()
        self.assertEqual(gateway_post.call_args.args, ("POST", "/v1/request"))
        create = json.loads(gateway_post.call_args.kwargs["body"])
        callback = urlsplit(create["callbackUrl"])
        self.assertEqual((callback.scheme, callback.hostname), ("https", "sandbox.example.test"))
        order = Order.objects.get()
        self.assertEqual((order.customer.telegram_id, order.plan_id, order.amount), (OWNER_ID, self.plan.pk, 350000))
        self.assertEqual((create["orderId"], create["amount"]), (order.number, 3500000))
        self.assertEqual(create["merchant"], "zibal")
        self.assert_no_sale()

        self.http_response.read.return_value = json.dumps({
            "result": 100, "status": 1, "trackId": int(track_id), "orderId": order.number,
            "amount": 3500000, "paidAt": timezone.now().isoformat(), "refNumber": "00123456",
        }).encode()
        for _ in range(2):
            page = self.client.get(callback.path, {"trackId": track_id, "success": "1"},
                                   HTTP_HOST=callback.netloc, secure=True)
            self.assertContains(page, "پرداخت آزمایشی تأیید شد")
            self.assertNotContains(page, "SYNTHETIC-SANDBOX")
        # A late duplicate of the original selection cannot buy the next available unit.
        self.tap(home, self.plan.product.name)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.AVAILABLE).count(), 1)
        self.assertEqual(gateway_post.call_count, 2)
        self.assertEqual(gateway_post.call_args.args, ("POST", "/v1/verify"))
        self.assertEqual(json.loads(gateway_post.call_args.kwargs["body"]),
                         {"merchant": "zibal", "trackId": int(track_id)})

        order.refresh_from_db()
        attempt = PaymentAttempt.objects.get()
        receipt = PaymentReceipt.objects.get()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual((attempt.order_id, attempt.status, attempt.provider_reference),
                         (order.pk, PaymentAttempt.Status.CONFIRMED, track_id))
        self.assertEqual((receipt.attempt_id, receipt.reported_customer_id, receipt.outcome, receipt.settled_amount),
                         (attempt.pk, order.customer_id, PaymentReceipt.Outcome.APPLIED, 3500000))
        self.assertEqual((receipt.order_id, receipt.transaction_reference, receipt.bank_reference),
                         (order.pk, track_id, "00123456"))
        settlement = OrderSettlement.objects.get()
        self.assertEqual((settlement.order_id, settlement.reference, settlement.amount),
                         (order.pk, receipt.reference, 350000))
        sold = StockUnit.objects.get(status=StockUnit.Status.SOLD)
        self.assertEqual((sold.pk, sold.order_id), (self.unit.pk, order.pk))
        job = DeliveryJob.objects.get()
        self.assertEqual((job.order_id, job.status), (order.pk, DeliveryJob.Status.PENDING))

        worker, restarted_worker = RecordingSession(), RecordingSession()
        with patch("telegram_bot.management.commands.run_delivery_worker.make_session",
                   side_effect=[worker, restarted_worker]):
            call_command("run_delivery_worker", "--once", verbosity=0)
            call_command("run_delivery_worker", "--once", verbosity=0)
        sent, = worker.methods
        self.assertIsInstance(sent, SendMessage)
        self.assertEqual(sent.chat_id, order.customer.telegram_id)
        self.assertIn(order.number, sent.text)
        self.assertIn("SYNTHETIC-SANDBOX", sent.text)
        self.assertTrue(sent.protect_content)
        self.assertFalse(restarted_worker.methods)
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts, job.telegram_message_id), (DeliveryJob.Status.DELIVERED, 1, 100))

    def test_unauthorized_context_hides_button_and_rejects_replayed_creation(self):
        foreign_bot = Bot(token="421002:synthetic", session=self.session)
        home = self.home()
        selection = self.button(home, self.plan.product.name).callback_data
        cases = [
            ({}, {"actor": OWNER_ID + 2}),
            ({}, {"chat": Chat(id=-555, type="supergroup")}),
            ({}, {"chat": Chat(id=OWNER_ID + 9, type="private")}),
            ({}, {"bot": foreign_bot}),
            ({"SHOP_ENVIRONMENT": "production"}, {}),
            ({"ZIBAL_SANDBOX_ENABLED": False}, {}),
            ({"ZIBAL_SANDBOX_PLAN_ID": self.plan.pk + 9}, {}),
        ]
        for overrides, context in cases:
            with self.subTest(settings=list(overrides), context=list(context)):
                with override_settings(**overrides):
                    self.assert_redacted(self.press(selection, home, **context))
                    self.assert_redacted(self.summary(**context))
                self.assert_no_checkout()

    def test_second_click_is_answered_while_first_is_waiting_for_zibal(self):
        home = self.home()
        callback = self.button(home, self.plan.product.name).callback_data
        waiting, release = Event(), Event()

        def delayed_response():
            waiting.set()
            if not release.wait(10):
                raise AssertionError("Gateway mock was not released")
            return self.http_response

        self.https.return_value.getresponse.side_effect = delayed_response
        context = dict(actor=OWNER_ID, chat=Chat(id=OWNER_ID, type="private"), bot=self.bot, message_id=100)
        first, second = [Update(update_id=i, callback_query=self.make_query(callback, home, sequence=i, **context))
                         for i in (501, 502)]
        offset = len(self.session.methods)

        async def double_tap():
            answered = asyncio.Event()
            progress_shown = asyncio.Event()
            original_request = self.session.make_request

            async def observe(bot, method, timeout=None):
                result = await original_request(bot, method, timeout)
                if isinstance(method, AnswerCallbackQuery) and method.callback_query_id == second.callback_query.id:
                    answered.set()
                if isinstance(method, EditMessageText) and "در حال آماده‌کردن لینک آزمایشی…" in method.text:
                    self.assertEqual((method.chat_id, method.message_id), (OWNER_ID, 100))
                    progress_shown.set()
                return result

            with patch.object(self.session, "make_request", side_effect=observe):
                running = [asyncio.create_task(self.dispatcher.feed_update(self.bot, first))]
                try:
                    self.assertTrue(await asyncio.to_thread(waiting.wait, 5))
                    running.append(asyncio.create_task(self.dispatcher.feed_update(self.bot, second)))
                    await asyncio.wait_for(answered.wait(), timeout=5)
                    await asyncio.wait_for(progress_shown.wait(), timeout=5)
                finally:
                    release.set()
                    await asyncio.gather(*running)

        with patch("telegram_bot.handlers.CHECKOUT_PROGRESS_DELAY", 0.02):
            self.runner.run(double_tap())
        calls = self.session.methods[offset:]
        self.assertEqual([m.callback_query_id for m in calls if isinstance(m, AnswerCallbackQuery)],
                         [first.callback_query.id, second.callback_query.id])
        self.assertFalse(any(isinstance(m, SendMessage) for m in calls))
        self.assert_checkout_url([m for m in calls if isinstance(m, EditMessageText)][-1])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.https.return_value.request.assert_called_once()
        self.assert_no_sale()

    def test_browsing_multiplan_product_and_selecting_normal_plan_have_no_side_effects(self):
        self.plan.product.description = "توضیح کوتاه محصول آزمایشی"
        self.plan.product.save(update_fields=["description"])
        self.plan.sort_order = 1
        self.plan.activation_guide = "راهنمای پلن آزمایشی"
        self.plan.save(update_fields=["sort_order", "activation_guide"])
        other = ProductPlan.objects.create(product=self.plan.product, name="سه‌ماهه", price=770000, duration_days=90)
        create_stock_unit(plan=other, kind=StockUnit.Kind.CODE, payload="SYNTHETIC-OTHER-PLAN")
        with override_settings(ZIBAL_SANDBOX_ENABLED=False):
            original = self.tap(self.home(), self.plan.product.name)
            normal_summary = self.tap(original, other.name)
            test_summary = self.tap(original, self.plan.name)
        self.assert_no_checkout()
        choices = self.tap(self.home(), self.plan.product.name)
        self.assertEqual((choices.text, choices.reply_markup, choices.entities),
                         (original.text, original.reply_markup, original.entities))
        rows = choices.reply_markup.inline_keyboard
        self.assertEqual([row[0].text for row in rows[:2]], [
            f"{other.name} · ۹۰ روزه · ۷۷۰٬۰۰۰ تومان · ۱ عدد",
            f"{self.plan.name} · ۳۰ روزه · ۳۵۰٬۰۰۰ تومان · ۱ عدد",
        ])
        self.assertEqual([len(row) for row in rows[:2]], [1, 1])
        normal = self.tap(choices, other.name)
        self.assertEqual((normal.text, normal.entities, normal.reply_markup),
                         (normal_summary.text, normal_summary.entities, normal_summary.reply_markup))
        self.assert_redacted(normal)
        choices = self.tap(normal, "بازگشت")
        self.assert_no_checkout()
        enabled = self.tap(choices, self.plan.name)
        self.assert_only_added_payment(test_summary, enabled)
        self.assertIn(self.plan.product.description, enabled.text)
        self.assertIn(self.plan.activation_guide, enabled.text)
        self.assertIn("۳۰ روز", enabled.text)
        self.assertIn("۳۵۰٬۰۰۰ تومان", enabled.text)
        back = self.tap(enabled, "بازگشت")
        self.assertIsNotNone(self.button(back, other.name))
        self.assert_checkout_url(self.tap(back, self.plan.name))
        order = Order.objects.get()
        self.assertEqual((order.plan_id, order.amount), (self.plan.pk, 350000))
        attempt = PaymentAttempt.objects.get()
        self.assertEqual((attempt.order_id, attempt.expected_amount), (order.pk, 3500000))
        self.https.return_value.request.assert_called_once()
        payload = json.loads(self.https.return_value.request.call_args.kwargs["body"])
        self.assertEqual((payload["orderId"], payload["amount"]), (order.number, 3500000))

    def test_search_only_prepares_checkout_when_the_result_is_selected(self):
        home = self.home()
        self.tap(home, "جست‌وجو")
        term = self.plan.product.name
        message = Message(
            message_id=2, date=timezone.now(), chat=Chat(id=OWNER_ID, type="private"),
            from_user=User(id=OWNER_ID, is_bot=False, first_name="آزمایشی"), text=term,
        )
        results, = self.feed(message=message)
        self.assertIsInstance(results, EditMessageText)
        self.assert_no_checkout()
        checkout = self.tap(results, term)
        self.assert_checkout_url(checkout)
        back = self.tap(checkout, "بازگشت")
        self.assertIn(term, back.text)
        self.assertIsNotNone(self.button(back, term))
        self.https.return_value.request.assert_called_once()

    def test_return_from_sandbox_plan_keeps_the_selected_category(self):
        category = self.plan.product.category
        other = make_plan("other-category")
        listing = self.press(f"catalog:category:{category.pk}", self.home())
        self.assertIn(category.name, listing.text)
        self.assertFalse(any(other.product.name in b.text for b in self.buttons(listing)))
        self.assert_no_checkout()
        checkout = self.tap(listing, self.plan.product.name)
        self.assert_checkout_url(checkout)
        restored = self.tap(checkout, "بازگشت")
        self.assertEqual(restored.text, listing.text)
        self.assertIsNotNone(self.button(restored, self.plan.product.name))
        self.assertFalse(any(other.product.name in b.text for b in self.buttons(restored)))
        self.https.return_value.request.assert_called_once()

    def test_old_product_list_or_replaced_plan_button_cannot_reserve_the_new_sole_plan(self):
        other = ProductPlan.objects.create(product=self.plan.product, name="پلن قبلی", price=350000, duration_days=60)
        multi_plan_home = self.home()
        ProductPlan.objects.filter(pk=self.plan.pk).update(is_active=False)
        other_plan_home = self.home()
        ProductPlan.objects.filter(pk=self.plan.pk).update(is_active=True)
        ProductPlan.objects.filter(pk=other.pk).update(is_active=False)

        for previous in (multi_plan_home, other_plan_home):
            selection = self.tap(previous, self.plan.product.name)
            self.assert_redacted(selection)
            self.assert_no_checkout()
        self.assert_checkout_url(self.summary())

    def test_changed_price_needs_fresh_selection_and_archive_blocks_old_button(self):
        home = self.home()
        pick = self.button(home, self.plan.product.name).callback_data
        ProductPlan.objects.filter(pk=self.plan.pk).update(price=420000)
        changed = self.press(pick, home)
        self.assertIn("۴۲۰٬۰۰۰ تومان", changed.text)
        self.assertIn("تغییر", changed.text)
        self.assert_redacted(changed)
        self.assert_no_checkout()
        fresh = self.tap(changed, "بازگشت")
        ProductPlan.objects.filter(pk=self.plan.pk).update(is_active=False)
        unavailable = self.tap(fresh, self.plan.product.name)
        self.assert_redacted(unavailable)
        self.assert_no_checkout()
        ProductPlan.objects.filter(pk=self.plan.pk).update(is_active=True)
        self.assert_checkout_url(self.summary())
        self.assertEqual(PaymentAttempt.objects.get().expected_amount, 4200000)

    def test_expired_acknowledgement_does_not_start_checkout(self):
        home = self.home()
        self.session.answer_error = "Bad Request: query is too old"
        self.tap(home, self.plan.product.name)
        self.assert_no_checkout()

    def test_legacy_create_button_and_selection_absent_from_keyboard_cannot_create(self):
        home = self.home()
        legacy = InlineKeyboardButton(text="🧪 ساخت لینک زیبال", callback_data="catalog:zibal:create:legacy")
        old = home.model_copy(update={"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[legacy]])})
        self.assert_redacted(self.press(legacy.callback_data, old))
        product_button = self.button(home, self.plan.product.name)
        self.assert_redacted(self.press(product_button.callback_data, old))
        self.assert_no_checkout()

    def test_reopening_after_interruption_between_reservation_and_attempt_recovers_last_unit(self):
        home = self.home()
        with patch("orders.zibal.start_attempt", side_effect=RuntimeError("synthetic interruption")):
            with self.assertRaises(RuntimeError):
                self.tap(home, self.plan.product.name)
        order = Order.objects.get()
        self.assertEqual(StockUnit.objects.get(order=order).status, StockUnit.Status.RESERVED)
        self.assertFalse(PaymentAttempt.objects.exists())
        self.https.assert_not_called()
        checkout = self.summary()
        self.assert_checkout_url(checkout)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(PaymentAttempt.objects.get().order_id, order.pk)
        self.https.return_value.request.assert_called_once()

    def test_status_button_cannot_disclose_to_different_allowlisted_tester(self):
        checkout = self.summary()
        order = Order.objects.get()
        own_status = self.legacy_status(checkout, order)
        self.assertIn(order.number, own_status.text)
        result = self.legacy_status(checkout, order, actor=OWNER_ID + 1)
        self.assertNotIn(order.number, result.text if result else "")
        self.assert_redacted(result)
        self.assertEqual(Order.objects.count(), 1)
        self.https.return_value.request.assert_called_once()
        self.assert_no_sale()

    def test_zero_stock_and_expired_reservation_offer_navigation(self):
        home = self.home()
        archive_units(StockUnit.objects.filter(pk=self.unit.pk))
        unavailable = self.tap(home, self.plan.product.name)
        self.assertRegex(unavailable.text, "موجود|آزاد")
        self.assert_redacted(unavailable)
        self.assertIsNotNone(self.button(unavailable, "بازگشت"))
        self.assert_no_checkout()
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="SYNTHETIC-NEW")
        self.assert_checkout_url(self.summary())
        order = Order.objects.get()
        Order.objects.filter(pk=order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))
        expired = self.summary()
        self.assertRegex(expired.text, "منقضی|پایان|گذشت|اعتبار|مهلت")
        self.assertFalse(any(b.url == URL for b in self.buttons(expired)))
        self.assertIsNotNone(self.button(expired, "بازگشت"))
        self.assert_redacted(self.summary())
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.https.return_value.request.assert_called_once()
        self.assert_no_sale()

    def test_uncertain_gateway_has_owner_status_and_no_second_link(self):
        self.https.return_value.getresponse.side_effect = TimeoutError
        review = self.summary()
        self.assertIn("در حال بررسی", review.text)
        self.assertFalse(any(b.url == URL for b in self.buttons(review)))
        cache.clear()  # Recovery must read the persisted payment attempt.
        refreshed = self.legacy_status(review, Order.objects.get())
        self.assertIn("در حال بررسی", refreshed.text)
        self.assertIn(Order.objects.get().number, refreshed.text)
        reopened = self.summary()
        self.assertIn("در حال بررسی", reopened.text)
        self.assert_redacted(reopened)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(PaymentAttempt.objects.get().status, PaymentAttempt.Status.REVIEW)
        self.https.return_value.request.assert_called_once()
        self.assert_no_sale()

    def test_gateway_rejection_has_no_url_and_status_reads_the_saved_failure(self):
        self.http_response.read.return_value = b'{"result":103}'
        failed = self.summary()
        self.assertIn("رد", failed.text)
        self.assertFalse(any(b.url == URL for b in self.buttons(failed)))
        self.assertEqual(PaymentAttempt.objects.get().status, PaymentAttempt.Status.FAILED)
        refreshed = self.legacy_status(failed, Order.objects.get())
        self.assertIn("رد", refreshed.text)
        self.assertIn(Order.objects.get().number, refreshed.text)
        self.https.return_value.request.assert_called_once()
        self.assert_no_sale()
