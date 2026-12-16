"""End-to-end Telegram wallet purchase tests from plan summary to delivery worker."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.models import Customer, DeliveryJob, Order
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import handlers, wallet_checkout
from telegram_bot.delivery_worker import process_one
from telegram_bot.tests.test_catalog_flow import RecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"k" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class TelegramWalletFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه کیف‌پول",
            store_credit_enabled=True,
        )
        self.category = Category.objects.create(name="اشتراک‌ها", slug="wallet-subs")
        self.product = Product.objects.create(
            category=self.category, name="اکانت چت‌جی‌پی‌تی پلاس", slug="chatgpt-plus",
        )
        self.plan = ProductPlan.objects.create(
            product=self.product, name="یک‌ماهه", price=100000, duration_days=30,
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="DELIVERY-WALLET-CODE-1")
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="DELIVERY-WALLET-CODE-2")

        self.session = RecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
        self.chat_id = 555666777
        self.telegram_user = User(id=self.chat_id, is_bot=False, first_name="سارا")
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

    def callback(self, data, *, source=None, chat=None):
        message = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=chat or Chat(id=self.chat_id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=source.text if source else "منوی قبلی",
            reply_markup=source.reply_markup if source else None,
        )
        query = CallbackQuery(
            id=f"wallet-cb-{self.update_id + 1}",
            from_user=self.telegram_user,
            chat_instance="wallet-chat",
            data=data,
            message=message,
        )
        return self.feed(callback_query=query)

    def buttons(self, menu):
        return [button for row in menu.reply_markup.inline_keyboard for button in row]

    def find_button(self, menu, label):
        matches = [button for button in self.buttons(menu) if label in button.text]
        self.assertEqual(len(matches), 1, (label, [button.text for button in self.buttons(menu)]))
        return matches[0]

    def tap(self, menu, label):
        methods = self.callback(self.find_button(menu, label).callback_data, source=menu)
        edits = [m for m in methods if isinstance(m, EditMessageText)]
        self.assertEqual(len(edits), 1)
        return edits[0]

    def test_end_to_end_wallet_checkout_cancel_double_tap_delivery_and_repeat_purchase(self):
        home = self.start()
        customer = Customer.objects.get(telegram_id=self.chat_id)

        # 1. Insufficient balance: shows shortage notice and omits wallet buy button.
        adjust_customer_credit(customer=customer, amount=40000, note="شارژ ناقص", reference="topup-partial")
        short_summary = self.tap(home, self.product.name)
        self.assertIn("کمبود اعتبار: ۶۰٬۰۰۰ تومان", short_summary.text)
        self.assertFalse(any("پرداخت با کیف‌پول" in b.text for b in self.buttons(short_summary)))

        # 2. Sufficient balance: shows wallet buy CTA -> 2-step confirmation -> cancel returns to summary.
        adjust_customer_credit(customer=customer, amount=200000, note="شارژ کامل", reference="topup-full")
        summary = self.tap(home, self.product.name)
        self.assertIn("👛 اعتبار کیف‌پول شما · ۲۴۰٬۰۰۰ تومان", summary.text)
        confirm_screen = self.tap(summary, "👛 پرداخت با کیف‌پول")
        self.assertIn("👛 تأیید خرید با کیف‌پول", confirm_screen.text)
        self.assertIn("اعتبار پس از خرید · ۱۴۰٬۰۰۰ تومان", confirm_screen.text)

        cancelled = self.tap(confirm_screen, "↩️ انصراف و بازگشت")
        self.assertIn("🧾 خلاصهٔ انتخاب", cancelled.text)
        self.assertEqual(confirmed_toman_balance(customer.pk), Decimal(240000))
        self.assertEqual(Order.objects.count(), 0)

        # 3. Confirm payment (and replay exact callback to verify double-tap idempotency!).
        confirm_screen = self.tap(cancelled, "👛 پرداخت با کیف‌پول")
        pay_button = self.find_button(confirm_screen, "✅ تأیید و پرداخت")
        first_methods = self.callback(pay_button.callback_data, source=confirm_screen)
        paid_view = next(m for m in first_methods if isinstance(m, EditMessageText))
        self.assertIn("✅ خرید با کیف‌پول انجام شد", paid_view.text)
        self.assertIn("اعتبار باقی‌مانده · ۱۴۰٬۰۰۰ تومان", paid_view.text)

        # Double-tap replay with same confirmation message does NOT create a second order or debit twice!
        second_methods = self.callback(pay_button.callback_data, source=confirm_screen)
        replay_view = next(m for m in second_methods if isinstance(m, EditMessageText))
        self.assertIn("اعتبار باقی‌مانده · ۱۴۰٬۰۰۰ تومان", replay_view.text)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(confirmed_toman_balance(customer.pk), Decimal(140000))

        # 4. Delivery worker delivers the sold unit directly to the buyer's private chat.
        offset = len(self.session.methods)
        delivered = async_to_sync(process_one)(self.bot)
        self.assertTrue(delivered)
        delivery_messages = [
            m for m in self.session.methods[offset:] if isinstance(m, SendMessage)
        ]
        self.assertEqual(len(delivery_messages), 1)
        self.assertIn("📦 سفارش شما آماده است", delivery_messages[0].text)
        self.assertIn("DELIVERY-WALLET-CODE-1", delivery_messages[0].text)

        # 5. Purchase detail button opens confirmed history showing "تحویل شد".
        detail_view = self.tap(paid_view, "🧾 جزئیات این خرید")
        self.assertIn("تحویل شد", detail_view.text)

        # 6. Fresh purchase of the second unit succeeds and deducts remaining credit cleanly.
        home2 = self.start()
        summary2 = self.tap(home2, self.product.name)
        confirm2 = self.tap(summary2, "👛 پرداخت با کیف‌پول")
        paid2 = self.tap(confirm2, "✅ تأیید و پرداخت")
        self.assertIn("اعتبار باقی‌مانده · ۴۰٬۰۰۰ تومان", paid2.text)
        self.assertEqual(Order.objects.filter(customer=customer, status=Order.Status.CONFIRMED).count(), 2)
        self.assertEqual(DeliveryJob.objects.count(), 2)

    def test_wallet_callbacks_are_rejected_outside_owners_private_chat(self):
        group_chat = Chat(id=-100999888, type="supergroup")
        methods = self.callback(f"{wallet_checkout.ASK_PREFIX}1.100", chat=group_chat)
        self.assertEqual([type(m) for m in methods], [AnswerCallbackQuery])
        self.assertTrue(methods[0].show_alert)
        self.assertIn("خصوصی", methods[0].text)
