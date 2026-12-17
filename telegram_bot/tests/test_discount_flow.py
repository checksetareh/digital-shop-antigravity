"""End-to-end Telegram discount code entry, removal, wallet unlock, and 100% free coupon tests."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.services import archive_discount_codes
from catalog.stock import create_stock_unit
from orders.models import Customer, Order
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.delivery_worker import process_one
from telegram_bot.tests.test_catalog_flow import RecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"m" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class TelegramDiscountFlowTests(TransactionTestCase):
    def setUp(self):
        self.settings_row = StorefrontSettings.objects.create(
            store_name="فروشگاه تخفیف",
            store_credit_enabled=True,
        )
        self.category = Category.objects.create(name="اشتراک‌ها", slug="coupon-subs")
        self.product = Product.objects.create(
            category=self.category, name="کلود پرو", slug="claude-pro",
        )
        self.plan = ProductPlan.objects.create(
            product=self.product, name="یک‌ماهه", price=180000, duration_days=30,
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="COUPON-DELIVERY-1")
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="COUPON-DELIVERY-2")

        self.session = RecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
        self.chat_id = 333444555
        self.telegram_user = User(id=self.chat_id, is_bot=False, first_name="امیر")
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

    def send_text(self, text: str):
        msg = Message(
            message_id=self.update_id + 50,
            date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"),
            from_user=self.telegram_user,
            text=text,
        )
        methods = self.feed(message=msg)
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
        button = self.find_button(menu, label)
        message = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=menu.text,
            reply_markup=menu.reply_markup,
        )
        query = CallbackQuery(
            id=f"disc-cb-{self.update_id + 1}",
            from_user=self.telegram_user,
            chat_instance="disc-chat",
            data=button.callback_data,
            message=message,
        )
        methods = self.feed(callback_query=query)
        edits = [m for m in methods if isinstance(m, EditMessageText)]
        self.assertEqual(len(edits), 1)
        return edits[0]

    def test_coupon_unlocks_short_wallet_supports_removal_and_preserves_order_snapshot(self):
        home = self.start()
        customer = Customer.objects.get(telegram_id=self.chat_id)
        # Buyer has 140,000 Toman, while plan costs 180,000 Toman (40,000 short).
        adjust_customer_credit(customer=customer, amount=140000, note="شارژ", reference="short-seed")

        # When no active discount codes exist in DB, no coupon button clutters the summary.
        summary_no_codes = self.tap(home, self.product.name)
        self.assertFalse(any("ثبت کد تخفیف" in b.text for b in self.buttons(summary_no_codes)))

        # Admin creates an active 50,000 Toman coupon -> button appears immediately!
        coupon = DiscountCode.objects.create(code="OFF50", kind=DiscountCode.Kind.FIXED, value=50000)
        summary = self.tap(home, self.product.name)
        self.assertIn("کمبود اعتبار: ۴۰٬۰۰۰ تومان", summary.text)
        prompt = self.tap(summary, "🏷️ ثبت کد تخفیف")
        self.assertIn("کد تخفیف خود را در همین گفت‌وگو بنویسید", prompt.text)

        # Typing an invalid code keeps prompt active so user can retry directly.
        retry_prompt = self.send_text("WRONG99")
        self.assertIn("معتبر یا فعال نیست", retry_prompt.text)

        # Typing valid code with Persian digits & lowercase applies 50,000 discount -> unlocks 130,000 wallet buy!
        discounted_summary = self.send_text("  off۵۰ ")
        self.assertIn("✅ کد تخفیف OFF50 اعمال شد.", discounted_summary.text)
        self.assertIn("💳 مبلغ قابل پرداخت · ۱۳۰٬۰۰۰ تومان", discounted_summary.text)
        self.find_button(discounted_summary, "👛 پرداخت با کیف‌پول (۱۳۰٬۰۰۰ تومان)")

        # Removing the coupon restores original shortage cleanly.
        cleared_summary = self.tap(discounted_summary, "❌ حذف کد تخفیف")
        self.assertIn("کمبود اعتبار: ۴۰٬۰۰۰ تومان", cleared_summary.text)
        self.assertFalse(any("پرداخت با کیف‌پول" in b.text for b in self.buttons(cleared_summary)))

        # Re-apply coupon and complete purchase!
        self.tap(cleared_summary, "🏷️ ثبت کد تخفیف")
        ready_summary = self.send_text("OFF50")
        confirm_view = self.tap(ready_summary, "👛 پرداخت با کیف‌پول (۱۳۰٬۰۰۰ تومان)")
        self.assertIn("کد تخفیف · OFF50 (−۵۰٬۰۰۰ تومان)", confirm_view.text)
        self.assertIn("اعتبار پس از خرید · ۱۰٬۰۰۰ تومان", confirm_view.text)

        paid_view = self.tap(confirm_view, "✅ تأیید و پرداخت ۱۳۰٬۰۰۰ تومان")
        self.assertIn("✅ خرید با کیف‌پول انجام شد", paid_view.text)
        self.assertIn("تخفیف اعمال‌شده · ۵۰٬۰۰۰ تومان (OFF50)", paid_view.text)
        self.assertEqual(confirmed_toman_balance(customer.pk), Decimal(10000))

        self.assertTrue(async_to_sync(process_one)(self.bot))

        # Even after admin edits coupon value and archives it, historical purchase detail preserves exact snapshot!
        coupon.value = 10000
        coupon.save(update_fields=["value"])
        archive_discount_codes(DiscountCode.objects.filter(pk=coupon.pk))
        detail = self.tap(paid_view, "🧾 جزئیات این خرید")
        self.assertIn("مبلغ سفارش · ۱۳۰٬۰۰۰ تومان", detail.text)
        self.assertIn("تخفیف · ۵۰٬۰۰۰ تومان (OFF50)", detail.text)

    def test_hundred_percent_coupon_completes_free_order_even_when_wallet_is_disabled_and_zero(self):
        self.settings_row.store_credit_enabled = False
        self.settings_row.save(update_fields=["store_credit_enabled"])
        DiscountCode.objects.create(code="FREE100", kind=DiscountCode.Kind.PERCENT, value=100, max_total_uses=1)

        home = self.start()
        summary = self.tap(home, self.product.name)
        self.tap(summary, "🏷️ ثبت کد تخفیف")
        free_summary = self.send_text("free100")
        self.assertIn("رایگان (۰ تومان)", free_summary.text)
        confirm = self.tap(free_summary, "🎁 دریافت رایگان با کد تخفیف")
        self.assertIn("🎁 تأیید دریافت رایگان با کد تخفیف", confirm.text)

        paid = self.tap(confirm, "✅ تأیید و دریافت رایگان")
        self.assertIn("✅ سفارش رایگان با کد تخفیف ثبت شد", paid.text)
        order = Order.objects.get()
        self.assertEqual((order.amount, order.discount_amount, order.discount_code_text, order.status),
                         (Decimal(0), Decimal(180000), "FREE100", Order.Status.CONFIRMED))
        self.assertTrue(async_to_sync(process_one)(self.bot))
