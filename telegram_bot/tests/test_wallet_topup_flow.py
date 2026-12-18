"""End-to-end Telegram tests for wallet top-up via random Toman router and Telegram Stars."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.methods import AnswerPreCheckoutQuery, EditMessageText, SendInvoice, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    Message,
    MessageEntity,
    PreCheckoutQuery,
    SuccessfulPayment,
    Update,
    User,
)
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from orders.models import Customer, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.delivery_worker import process_one
from telegram_bot.tests.test_gateway_flow import GatewayRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"w" * 32).decode("ascii")
ADMIN_ID = 919191919
BUYER_ID = 818181818


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    SHOP_ENVIRONMENT="development",
    ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramWalletTopUpFlowTests(TransactionTestCase):
    def setUp(self):
        PaymentGatewaySettings.objects.create(
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=True,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            stars_enabled=True,
            toman_per_star=2000,
            public_base_url="https://pay.example.test",
        )
        self.category = Category.objects.create(name="اشتراک‌ها", slug="topup-subs")
        self.product = Product.objects.create(category=self.category, name="چت‌جی‌پی‌تی پلاس", slug="topup-gpt")
        self.plan = ProductPlan.objects.create(
            product=self.product, name="یک‌ماهه", price=100000, duration_days=30,
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="TOPUP-UNLOCKED-UNIT-1")

        self.session = GatewayRecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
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

    def send_command(self, user: User, cmd: str):
        msg = Message(
            message_id=self.update_id + 1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=cmd,
            entities=[MessageEntity(type="bot_command", offset=0, length=len(cmd))],
        )
        sends = [m for m in self.feed(message=msg) if isinstance(m, SendMessage)]
        self.assertEqual(len(sends), 1)
        return sends[0]

    def send_text(self, user: User, text: str):
        msg = Message(
            message_id=self.update_id + 50,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=text,
        )
        return self.feed(message=msg)

    def buttons(self, menu):
        return [button for row in menu.reply_markup.inline_keyboard for button in row] if menu.reply_markup else []

    def find_button(self, menu, label):
        matches = [button for button in self.buttons(menu) if label in button.text]
        self.assertEqual(len(matches), 1, (label, [button.text for button in self.buttons(menu)]))
        return matches[0]

    def tap(self, user: User, menu, label):
        button = self.find_button(menu, label)
        message = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=menu.text,
            reply_markup=menu.reply_markup,
        )
        query = CallbackQuery(
            id=f"wt-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="wt-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_admin_enables_wallet_shortage_topup_via_toman_unlocks_plan_and_custom_stars_topup(self):
        admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer_user = User(id=BUYER_ID, is_bot=False, first_name="خریدار")

        # 1. Admin enables store wallet directly from in-bot /admin panel!
        panel = self.send_command(admin_user, "/admin")
        panel = next(
            m for m in self.tap(admin_user, panel, "کیف‌پول فروشگاه: غیرفعال") if isinstance(m, EditMessageText)
        )
        self.assertIn("کیف‌پول فروشگاه · 🟢 فعال", panel.text)

        # 2. Buyer starts with 40,000 Toman credit and opens 100,000 Toman plan -> 60,000 shortage CTA!
        buyer_home = self.send_command(buyer_user, "/start")
        customer = Customer.objects.get(telegram_id=BUYER_ID)
        adjust_customer_credit(customer=customer, amount=40000, note="اعتبار اولیه", reference="seed-40k")

        summary = next(
            m for m in self.tap(buyer_user, buyer_home, self.product.name) if isinstance(m, EditMessageText)
        )
        self.assertIn("کمبود اعتبار: ۶۰٬۰۰۰ تومان", summary.text)
        picker = next(
            m for m in self.tap(buyer_user, summary, "➕ شارژ کیف‌پول (تکمیل کسری ۶۰٬۰۰۰ تومان)")
            if isinstance(m, EditMessageText)
        )
        channel_menu = next(
            m for m in self.tap(buyer_user, picker, "⚡ تکمیل کسری خرید (۶۰٬۰۰۰ تومان)")
            if isinstance(m, EditMessageText)
        )
        channel_labels = [b.text for b in self.buttons(channel_menu)]
        self.assertIn("💳 پرداخت آنلاین تومانی (۶۰٬۰۰۰ تومان)", channel_labels)
        self.assertIn("⭐ پرداخت با استارز (۳۰ ⭐)", channel_labels)
        self.assertFalse(any("زیبال" in t or "زرین‌پال" in t for t in channel_labels))

        # 3. Buyer tops up 60,000 Toman via unified Toman online gateway -> returns to plan -> buys with wallet!
        cb_holder = {}

        def fake_gateway(host, path, payload):
            if host == "gateway.zibal.ir" and path == "/v1/request":
                cb_holder["provider"] = "zibal"
                cb_holder["url"] = payload["callbackUrl"]
                return {"result": 100, "trackId": 5556667}
            if host == "gateway.zibal.ir" and path == "/v1/verify":
                return {"result": 100, "status": 1, "amount": 600_000, "refNumber": 990011}
            if host == "sandbox.zarinpal.com" and path == "/pg/v4/payment/request.json":
                cb_holder["provider"] = "zarinpal"
                cb_holder["url"] = payload["callback_url"]
                return {"data": {"code": 100, "authority": "A00000000000000000000000000077778888"}}
            if host == "sandbox.zarinpal.com" and path == "/pg/v4/payment/verify.json":
                return {"data": {"code": 100, "ref_id": 990022}}
            raise AssertionError((host, path))

        with patch("orders.wallet_topups._https_json_post", side_effect=fake_gateway):
            topup_invoice = next(
                m for m in self.tap(buyer_user, channel_menu, "💳 پرداخت آنلاین تومانی")
                if isinstance(m, EditMessageText)
            )
            self.find_button(topup_invoice, "💳 ورود به درگاه پرداخت (۶۰٬۰۰۰ تومان)")
            return_path = urlsplit(cb_holder["url"]).path
            params = (
                {"trackId": "5556667"}
                if cb_holder["provider"] == "zibal"
                else {"Authority": "A00000000000000000000000000077778888", "Status": "OK"}
            )
            resp = self.client.get(return_path, params, HTTP_HOST="pay.example.test")
            self.assertEqual(resp.status_code, 200)

        checked = next(
            m for m in self.tap(buyer_user, topup_invoice, "🔄 بررسی وضعیت شارژ")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("✅ کیف‌پول شما با موفقیت شارژ شد", checked.text)
        self.assertIn("اعتبار فعلی کیف‌پول · ۱۰۰٬۰۰۰ تومان", checked.text)

        # Buyer taps "↩️ ادامهٔ خرید" -> lands directly back on the product summary with unlocked wallet button!
        resumed_summary = next(
            m for m in self.tap(buyer_user, checked, "↩️ ادامهٔ خرید") if isinstance(m, EditMessageText)
        )
        confirm_buy = next(
            m for m in self.tap(buyer_user, resumed_summary, "👛 پرداخت با کیف‌پول (۱۰۰٬۰۰۰ تومان)")
            if isinstance(m, EditMessageText)
        )
        paid_buy = next(
            m for m in self.tap(buyer_user, confirm_buy, "✅ تأیید و پرداخت ۱۰۰٬۰۰۰ تومان")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("✅ خرید با کیف‌پول انجام شد", paid_buy.text)
        self.assertEqual(confirmed_toman_balance(customer.pk), Decimal(0))
        self.assertEqual(Order.objects.filter(customer=customer, status=Order.Status.CONFIRMED).count(), 1)
        self.assertTrue(async_to_sync(process_one)(self.bot))

        # 4. Buyer opens /wallet -> custom amount input -> Persian digits "۱۲۰,۰۰۰" -> pays with Telegram Stars!
        account_menu = self.send_command(buyer_user, "/wallet")
        picker2 = next(
            m for m in self.tap(buyer_user, account_menu, "➕ شارژ کیف‌پول") if isinstance(m, EditMessageText)
        )
        custom_prompt = next(
            m for m in self.tap(buyer_user, picker2, "✍️ وارد کردن مبلغ دلخواه") if isinstance(m, EditMessageText)
        )
        self.assertIn("مبلغ دلخواه شارژ کیف‌پول", custom_prompt.text)

        # Invalid below-minimum input keeps prompt active with error notice.
        invalid_edit = next(m for m in self.send_text(buyer_user, "۵۰۰۰") if isinstance(m, EditMessageText))
        self.assertIn("بین ۱۰٬۰۰۰ تا ۵۰٬۰۰۰٬۰۰۰ تومان", invalid_edit.text)

        # Valid Persian number transitions to channel selection (120,000 Toman = 60 Stars at 2,000 Toman/Star).
        custom_channels = next(m for m in self.send_text(buyer_user, "۱۲۰,۰۰۰") if isinstance(m, EditMessageText))
        stars_methods = self.tap(buyer_user, custom_channels, "⭐ پرداخت با استارز (۶۰ ⭐)")
        invoices = [m for m in stars_methods if isinstance(m, SendInvoice)]
        self.assertEqual(len(invoices), 1)
        inv = invoices[0]
        self.assertEqual((inv.currency, inv.provider_token, inv.prices[0].amount), ("XTR", "", 60))

        # Pre-checkout query approved.
        pre_q = PreCheckoutQuery(
            id="wt-pre-1",
            from_user=buyer_user,
            currency="XTR",
            total_amount=60,
            invoice_payload=inv.payload,
        )
        pre_ans = [m for m in self.feed(pre_checkout_query=pre_q) if isinstance(m, AnswerPreCheckoutQuery)]
        self.assertEqual(len(pre_ans), 1)
        self.assertTrue(pre_ans[0].ok)

        # Successful payment credits 120,000 Toman immediately!
        paid_msg = Message(
            message_id=410,
            date=datetime.now(timezone.utc),
            chat=Chat(id=buyer_user.id, type="private"),
            from_user=buyer_user,
            successful_payment=SuccessfulPayment(
                currency="XTR",
                total_amount=60,
                invoice_payload=inv.payload,
                telegram_payment_charge_id="wt_stars_charge_777",
                provider_payment_charge_id="wt_prov_777",
            ),
        )
        paid_sends = [m for m in self.feed(message=paid_msg) if isinstance(m, SendMessage)]
        self.assertEqual(len(paid_sends), 1)
        self.assertIn("✅ کیف‌پول شما با موفقیت شارژ شد", paid_sends[0].text)
        self.assertIn("اعتبار فعلی کیف‌پول · ۱۲۰٬۰۰۰ تومان", paid_sends[0].text)
        self.assertEqual(confirmed_toman_balance(customer.pk), Decimal(120000))
