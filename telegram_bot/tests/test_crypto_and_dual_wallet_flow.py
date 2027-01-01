"""End-to-end Telegram Bot tests for CryptoBot/CCPayment direct checkout, USD wallet top-up, 2-step dual-wallet currency picker, and /crypto admin."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
import json
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, TOMAN_UNIT, USD_CENTS_UNIT
from catalog.stock import create_stock_unit
from orders.models import Customer, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit, confirmed_toman_balance, confirmed_usd_cents_balance
from telegram_bot import handlers
from telegram_bot.tests.test_gateway_flow import GatewayRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"d" * 32).decode("ascii")
ADMIN_ID = 939393939
BUYER_ID = 838383838


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    SHOP_ENVIRONMENT="development",
    STORE_CREDIT_ENABLED=True,
    ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramCryptoAndDualWalletFlowTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.gw = PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            cryptobot_enabled=True,
            cryptobot_mode=PaymentGatewaySettings.GatewayMode.LIVE,
            ccpayment_enabled=True,
            ccpayment_mode=PaymentGatewaySettings.GatewayMode.LIVE,
            ccpayment_app_id="ccp_bot_app_id",
            usd_rate_source=PaymentGatewaySettings.UsdRateSource.MANUAL,
            usd_toman_manual_rate=Decimal(100_000),
            toman_price_rate_percent=110,  # 10% relative price advantage for USD/crypto!
            public_base_url="https://pay.example.test",
            auto_reconcile_enabled=True,
        )
        self.gw.set_cryptobot_api_token("112233:AA_BOT_FLOW_CRYPTOBOT_TOKEN")
        self.gw.set_ccpayment_app_secret("ccp_bot_flow_secret_key_12345")
        self.gw.save()

        self.cat = Category.objects.create(name="اشتراک‌های هوش مصنوعی", slug="bot-ai-crypto")
        self.prod = Product.objects.create(category=self.cat, name="اکانت ChatGPT Plus", slug="bot-gpt-plus")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="یک‌ماهه اختصاصی",
            usd_price=Decimal("10.00"),
            price=Decimal(1_100_000),
            duration_days=30,
        )
        for idx in range(6):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"GPT-DUAL-CODE-{idx}")

        self.buyer = User(id=BUYER_ID, is_bot=False, first_name="سارا", username="sara_crypto")
        self.admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر", username="shop_admin")

        self.session = GatewayRecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
        self.runner = self.enterContext(asyncio.Runner())
        self.addCleanup(lambda: self.runner.run(self.session.close()))
        self.worker_lifecycle = self.enterContext(ExitStack())
        self.runner.run(self.dispatcher.emit_startup(bot=self.bot))
        self.worker_lifecycle.callback(lambda: self.runner.run(self.dispatcher.emit_shutdown(bot=self.bot)))
        self._msg_seq = 100

    def feed(self, **payload):
        self.update_id += 1
        offset = len(self.session.methods)
        update = Update(update_id=self.update_id, **payload)
        self.runner.run(self.dispatcher.feed_update(self.bot, update))
        return self.session.methods[offset:]

    def send_command(self, user: User, cmd: str):
        self._msg_seq += 1
        msg = Message(
            message_id=self._msg_seq,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=cmd,
            entities=[MessageEntity(type="bot_command", offset=0, length=len(cmd.split()[0]))],
        )
        sends = [m for m in self.feed(message=msg) if isinstance(m, SendMessage)]
        self.assertGreaterEqual(len(sends), 1)
        return sends[-1]

    def send_text(self, user: User, text: str):
        self._msg_seq += 1
        msg = Message(
            message_id=self._msg_seq,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=text,
        )
        edits = [m for m in self.feed(message=msg) if isinstance(m, (EditMessageText, SendMessage))]
        self.assertGreaterEqual(len(edits), 1)
        return edits[-1]

    def buttons(self, menu):
        return [button for row in menu.reply_markup.inline_keyboard for button in row] if menu.reply_markup else []

    def find_button(self, menu, label_part: str):
        matches = [b for b in self.buttons(menu) if label_part in b.text]
        self.assertEqual(len(matches), 1, (label_part, [b.text for b in self.buttons(menu)]))
        return matches[0]

    def tap(self, user: User, source_menu, label_part: str, message_id: int = 500):
        btn = self.find_button(source_menu, label_part)
        bot_user = User(id=self.bot.id, is_bot=True, first_name="ShopBot")
        msg = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=bot_user,
            text=source_menu.text,
            reply_markup=source_menu.reply_markup,
        )
        cb = CallbackQuery(
            id=f"cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="ci-crypto",
            message=msg,
            data=btn.callback_data,
        )
        calls = self.feed(callback_query=cb)
        self.assertTrue(any(isinstance(c, AnswerCallbackQuery) for c in calls))
        edits = [c for c in calls if isinstance(c, (EditMessageText, SendMessage))]
        self.assertGreaterEqual(len(edits), 1)
        return edits[-1]

    def test_dual_wallet_display_and_two_step_currency_selection_rules(self):
        # 1. Account screen shows both separate balances & both top-up buttons
        acc = self.send_command(self.buyer, "/wallet")
        self.assertIn("اعتبار فروشگاه · ۰ تومان", acc.text)
        self.assertIn("اعتبار دلاری (کریپتو) · ۰ دلار ($0)", acc.text)
        self.find_button(acc, "➕ شارژ کیف‌پول")
        self.find_button(acc, "💵 شارژ کیف‌پول دلاری (کریپتو)")

        cust = Customer.objects.get(telegram_id=BUYER_ID)

        # 2. Credit ONLY Toman wallet (e.g. Zibal top-up): 1,200,000 Toman
        adjust_customer_credit(
            customer=cust,
            amount=1_200_000,
            note="شارژ زیبال",
            reference="zibal-tmn-1200k",
            unit=TOMAN_UNIT,
        )

        home = self.send_command(self.buyer, "/start")
        summary = self.tap(self.buyer, home, "اکانت ChatGPT Plus", message_id=601)
        # Summary shows BOTH $10 USD price and 1,100,000 Toman live price (100,000 * 110%) + CryptoBot & CCPayment buttons!
        self.assertIn("۱۰ دلار ($10)", summary.text)
        self.assertIn("۱٬۱۰۰٬۰۰۰ تومان", summary.text)
        self.find_button(summary, "💎 پرداخت کریپتو — CryptoBot ($10)")
        self.find_button(summary, "🪙 پرداخت کریپتو — CCPayment ($10)")

        # Tap "پرداخت با کیف‌پول" -> opens 2nd step currency chooser: ONLY Toman wallet is payable!
        chooser_tmn_only = self.tap(self.buyer, summary, "👛 پرداخت با کیف‌پول", message_id=601)
        self.assertIn("انتخاب موجودی کیف‌پول برای پرداخت", chooser_tmn_only.text)
        btn_texts_1 = [b.text for b in self.buttons(chooser_tmn_only)]
        self.assertTrue(any("💳 پرداخت با موجودی تومانی (۱٬۱۰۰٬۰۰۰ تومان)" in t for t in btn_texts_1))
        self.assertFalse(any("💵 پرداخت با موجودی دلاری" in t for t in btn_texts_1))
        self.assertTrue(any("➕ شارژ کیف‌پول دلاری با کریپتو" in t for t in btn_texts_1))

        # 3. Now credit USD wallet too ($15.00 = 1500 cents) -> BOTH balances are sufficient, customer can pick either!
        adjust_customer_credit(
            customer=cust,
            amount=1500,
            note="شارژ کریپتو",
            reference="crypto-usd-15",
            unit=USD_CENTS_UNIT,
        )
        home2 = self.send_command(self.buyer, "/start")
        summary2 = self.tap(self.buyer, home2, "اکانت ChatGPT Plus", message_id=602)
        chooser_both = self.tap(self.buyer, summary2, "👛 پرداخت با کیف‌پول", message_id=602)
        self.find_button(chooser_both, "💵 پرداخت با موجودی دلاری ($10)")
        self.find_button(chooser_both, "💳 پرداخت با موجودی تومانی (۱٬۱۰۰٬۰۰۰ تومان)")

        # Customer picks USD wallet to enjoy the $10 price (saving 10%!)
        paid_usd_menu = self.tap(self.buyer, chooser_both, "💵 پرداخت با موجودی دلاری ($10)", message_id=602)
        self.assertIn("✅ خرید با کیف‌پول دلاری انجام شد", paid_usd_menu.text)
        self.assertEqual(confirmed_usd_cents_balance(cust.pk), 500)  # $5.00 remaining
        self.assertEqual(confirmed_toman_balance(cust.pk), Decimal(1_200_000))  # Toman wallet untouched!

    def test_usd_crypto_topup_and_direct_ccpayment_checkout_plus_admin_crypto_panel(self):
        # 1. Admin opens /crypto, changes Toman rate percent from 110% to 105%, and disables CCPayment
        cry_hub = self.send_command(self.admin, "/crypto")
        self.assertIn("مدیریت درگاه‌های کریپتو و نرخ دلار به تومان", cry_hub.text)
        cry_after_pct_prompt = self.tap(self.admin, cry_hub, "📈 ضریب تومانی", message_id=701)
        self.assertIn("۵۰ تا ۵۰۰", cry_after_pct_prompt.text)
        cry_updated = self.send_text(self.admin, "105")
        self.assertIn("۱۰۵٪", cry_updated.text)

        # Disable CCPayment from /crypto
        cry_no_ccp = self.tap(self.admin, cry_updated, "CCPayment:", message_id=701)
        self.assertIn("غیرفعال شد", cry_no_ccp.text)

        # Buyer opens plan summary: Toman price is now 1,050,000 (105% * 100,000 * $10), CCPayment is hidden, CryptoBot is visible!
        home = self.send_command(self.buyer, "/start")
        summary = self.tap(self.buyer, home, "اکانت ChatGPT Plus", message_id=702)
        self.assertIn("۱٬۰۵۰٬۰۰۰ تومان", summary.text)
        summary_btns = [b.text for b in self.buttons(summary)]
        self.assertTrue(any("CryptoBot ($10)" in t for t in summary_btns))
        self.assertFalse(any("CCPayment" in t for t in summary_btns))

        # 2. Buyer tops up $10 into USD wallet via CryptoBot
        acc = self.send_command(self.buyer, "/wallet")
        usd_picker = self.tap(self.buyer, acc, "💵 شارژ کیف‌پول دلاری (کریپتو)", message_id=703)
        usd_ch = self.tap(self.buyer, usd_picker, "➕ $10", message_id=703)
        ch_btns = [b.text for b in self.buttons(usd_ch)]
        self.assertTrue(any("CryptoBot" in t for t in ch_btns))
        self.assertFalse(any("CCPayment" in t for t in ch_btns))

        def fake_cb_http(*, host, method, path, headers, body_bytes=None):
            if path == "/api/createInvoice":
                req = json.loads(body_bytes.decode("utf-8"))
                return {
                    "ok": True,
                    "result": {
                        "invoice_id": 990011,
                        "bot_invoice_url": "https://t.me/CryptoBot?start=IV990011",
                        "status": "active",
                    },
                }
            if path == "/api/getInvoices":
                return {
                    "ok": True,
                    "result": {
                        "items": [
                            {
                                "invoice_id": 990011,
                                "status": "paid",
                                "fiat": "USD",
                                "amount": "10.00",
                                "paid_asset": "TON",
                                "paid_amount": "2.00",
                                "paid_at": "2027-01-01T11:00:00Z",
                            }
                        ]
                    },
                }
            raise AssertionError(path)

        with patch("orders.crypto_gateways._https_crypto_request", side_effect=fake_cb_http):
            inv_menu = self.tap(self.buyer, usd_ch, "💎 پرداخت با CryptoBot", message_id=703)
            url_btn = self.find_button(inv_menu, "پرداخت با CryptoBot")
            self.assertEqual(url_btn.url, "https://t.me/CryptoBot?start=IV990011")

            settled_menu = self.tap(self.buyer, inv_menu, "🔄 بررسی وضعیت شارژ", message_id=703)
            self.assertIn("✅ کیف‌پول دلاری شما با موفقیت شارژ شد", settled_menu.text)
            self.assertIn("۱۰ دلار ($10)", settled_menu.text)

        cust = Customer.objects.get(telegram_id=BUYER_ID)
        self.assertEqual(confirmed_usd_cents_balance(cust.pk), 1000)
        self.assertEqual(confirmed_toman_balance(cust.pk), Decimal(0))

        # 3. Re-enable CCPayment and complete a direct CCPayment order checkout + status inquiry + instant delivery!
        self.tap(self.admin, cry_no_ccp, "CCPayment:", message_id=701)

        def fake_ccp_order_http(*, host, method, path, headers, body_bytes=None):
            req = json.loads(body_bytes.decode("utf-8"))
            if path == "/ccpayment/v2/createHostedPaymentOrder":
                return {
                    "code": 10000,
                    "msg": "success",
                    "data": {
                        "recordId": "ccp_direct_777",
                        "paymentUrl": "https://ccpayment.com/pay/ccp_direct_777",
                    },
                }
            if path == "/ccpayment/v2/getHostedPaymentOrderInfo":
                return {
                    "code": 10000,
                    "msg": "success",
                    "data": {
                        "recordId": "ccp_direct_777",
                        "merchantOrderId": req["merchantOrderId"],
                        "status": "Paid",
                        "productPrice": "10.00",
                        "txId": "0xccp777",
                        "symbol": "USDT",
                        "chain": "BEP20",
                    },
                }
            raise AssertionError(path)

        home3 = self.send_command(self.buyer, "/start")
        summary3 = self.tap(self.buyer, home3, "اکانت ChatGPT Plus", message_id=704)
        with patch("orders.crypto_gateways._https_crypto_request", side_effect=fake_ccp_order_http):
            ccp_inv = self.tap(self.buyer, summary3, "🪙 پرداخت کریپتو — CCPayment ($10)", message_id=704)
            ccp_url_btn = self.find_button(ccp_inv, "پرداخت با CCPayment")
            self.assertEqual(ccp_url_btn.url, "https://ccpayment.com/pay/ccp_direct_777")

            pre_idx = len(self.session.methods)
            self.tap(self.buyer, ccp_inv, "🔄 بررسی وضعیت سفارش", message_id=704)
            step_calls = self.session.methods[pre_idx:]
            status_edits = [m.text for m in step_calls if isinstance(m, EditMessageText)]
            self.assertTrue(any("✅ پرداخت سفارش تأیید شده است" in (t or "") for t in status_edits))

        confirmed_orders = Order.objects.filter(customer=cust, status=Order.Status.CONFIRMED, unit=USD_CENTS_UNIT)
        self.assertEqual(confirmed_orders.count(), 1)
        # Verify stock code was automatically delivered in private chat!
        delivered_texts = [m.text for m in self.session.methods if isinstance(m, SendMessage) and "GPT-DUAL-CODE-" in (m.text or "")]
        self.assertEqual(len(delivered_texts), 1)
