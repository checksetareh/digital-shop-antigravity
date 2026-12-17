"""End-to-end Telegram tests for /admin gateway toggles, unified Toman checkout, and Stars XTR."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, AnswerPreCheckoutQuery, EditMessageText, SendInvoice, SendMessage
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
from orders.gateways import get_gateway_runtime_config
from orders.models import Customer, Order, PaymentGatewaySettings
from telegram_bot import admin_panel, handlers
from telegram_bot.delivery_worker import process_one
from telegram_bot.tests.test_catalog_flow import RecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"s" * 32).decode("ascii")
ADMIN_ID = 909090909
BUYER_ID = 808080808


class GatewayRecordingSession(RecordingSession):
    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerPreCheckoutQuery):
            self.methods.append(method)
            return True
        if isinstance(method, SendInvoice):
            self.methods.append(method)
            return Message(
                message_id=200,
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.title,
            ).as_(bot)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    SHOP_ENVIRONMENT="development",
    ALLOWED_HOSTS=["127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramGatewayAndBotAdminFlowTests(TransactionTestCase):
    def setUp(self):
        PaymentGatewaySettings.objects.create(
            zibal_enabled=False,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            stars_enabled=False,
            toman_per_star=2000,
            public_base_url="https://pay.example.test",
        )
        self.category = Category.objects.create(name="هوش مصنوعی", slug="tg-gw-ai")
        self.product = Product.objects.create(category=self.category, name="پرپلکسیتی پرو", slug="perplexity")
        self.plan = ProductPlan.objects.create(
            product=self.product, name="یک‌ماهه", price=100000, stars_price=50, duration_days=30,
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="TG-GW-UNIT-1")
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="TG-GW-UNIT-2")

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
            id=f"gw-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="gw-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_bot_admin_panel_enables_gateways_and_customer_completes_toman_and_stars_purchases(self):
        admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer_user = User(id=BUYER_ID, is_bot=False, first_name="خریدار")

        # 1. Non-admin cannot open /admin or see admin panel button on /start.
        buyer_home = self.send_command(buyer_user, "/start")
        self.assertFalse(any("مدیریت درگاه‌ها" in b.text for b in self.buttons(buyer_home)))
        denied = self.send_command(buyer_user, "/admin")
        self.assertEqual(denied.text, admin_panel.DENIED_NOTICE)

        # 2. Authorized admin sees admin panel button on /start and toggles Zibal, Zarinpal, and Stars via /admin!
        admin_home = self.send_command(admin_user, "/start")
        self.find_button(admin_home, "⚙️ پنل مدیریت درگاه‌ها")

        panel = self.send_command(admin_user, "/admin")
        self.assertIn("⛔ درگاه آنلاین تومانی غیرفعال", panel.text)

        panel = next(m for m in self.tap(admin_user, panel, "درگاه زیبال: غیرفعال") if isinstance(m, EditMessageText))
        self.assertIn("➡️ فقط درگاه زیبال", panel.text)

        panel = next(m for m in self.tap(admin_user, panel, "درگاه زرین‌پال: غیرفعال") if isinstance(m, EditMessageText))
        self.assertIn("🔀 چرخش تصادفی بین زیبال و زرین‌پال", panel.text)

        panel = next(m for m in self.tap(admin_user, panel, "پرداخت استارز: غیرفعال") if isinstance(m, EditMessageText))
        cfg = get_gateway_runtime_config()
        self.assertTrue(cfg.zibal_enabled and cfg.zarinpal_enabled and cfg.stars_enabled)

        # Admin turns OFF Zibal inside the bot -> leaves Zarinpal + Stars active!
        panel = next(m for m in self.tap(admin_user, panel, "درگاه زیبال: فعال") if isinstance(m, EditMessageText))
        self.assertIn("➡️ فقط درگاه زرین‌پال", panel.text)

        # 3. Buyer opens plan summary -> sees unified Toman button (NEVER "Zibal vs Zarinpal") + Stars button!
        summary = next(m for m in self.tap(buyer_user, buyer_home, self.product.name) if isinstance(m, EditMessageText))
        btn_texts = [b.text for b in self.buttons(summary)]
        self.assertIn("💳 پرداخت آنلاین تومانی (۱۰۰٬۰۰۰ تومان)", btn_texts)
        self.assertIn("⭐ پرداخت با استارز (۵۰ ⭐)", btn_texts)
        self.assertFalse(any("زیبال" in t or "زرین‌پال" in t for t in btn_texts))

        # 4. Buyer completes Toman checkout (routed automatically to enabled Zarinpal) -> browser return -> delivery!
        callback_holder = {}

        def fake_zarinpal(host, path, payload):
            if path == "/pg/v4/payment/request.json":
                callback_holder["url"] = payload["callback_url"]
                return {"data": {"code": 100, "authority": "A00000000000000000000000000055554444"}}
            if path == "/pg/v4/payment/verify.json":
                return {"data": {"code": 100, "ref_id": 12345001}}
            raise AssertionError(path)

        with patch("orders.gateways._https_json_post", side_effect=fake_zarinpal):
            invoice_view = next(
                m for m in self.tap(buyer_user, summary, "💳 پرداخت آنلاین تومانی") if isinstance(m, EditMessageText)
            )
            pay_link_btn = self.find_button(invoice_view, "💳 ورود به درگاه پرداخت")
            self.assertEqual(
                pay_link_btn.url,
                "https://sandbox.zarinpal.com/pg/StartPay/A00000000000000000000000000055554444",
            )
            return_path = urlsplit(callback_holder["url"]).path
            resp = self.client.get(
                return_path,
                {"Authority": "A00000000000000000000000000055554444", "Status": "OK"},
                HTTP_HOST="pay.example.test",
            )
            self.assertEqual(resp.status_code, 200)

        self.assertTrue(async_to_sync(process_one)(self.bot))
        status_checked = next(
            m for m in self.tap(buyer_user, invoice_view, "🔄 بررسی وضعیت سفارش") if isinstance(m, EditMessageText)
        )
        self.assertIn("✅ پرداخت سفارش تأیید شده است", status_checked.text)

        # 5. Buyer buys second unit with Telegram Stars (sendInvoice -> pre_checkout_query -> successful_payment)!
        buyer_home2 = self.send_command(buyer_user, "/start")
        summary2 = next(
            m for m in self.tap(buyer_user, buyer_home2, self.product.name) if isinstance(m, EditMessageText)
        )
        stars_methods = self.tap(buyer_user, summary2, "⭐ پرداخت با استارز (۵۰ ⭐)")
        sent_invoices = [m for m in stars_methods if isinstance(m, SendInvoice)]
        self.assertEqual(len(sent_invoices), 1)
        inv = sent_invoices[0]
        self.assertEqual((inv.currency, inv.provider_token, inv.prices[0].amount), ("XTR", "", 50))

        # Telegram sends PreCheckoutQuery -> bot approves ok=True.
        pre_q = PreCheckoutQuery(
            id="pre-q-1",
            from_user=buyer_user,
            currency="XTR",
            total_amount=50,
            invoice_payload=inv.payload,
        )
        pre_answers = [m for m in self.feed(pre_checkout_query=pre_q) if isinstance(m, AnswerPreCheckoutQuery)]
        self.assertEqual(len(pre_answers), 1)
        self.assertTrue(pre_answers[0].ok)

        # Telegram delivers SuccessfulPayment message -> order confirmed + delivered!
        paid_msg = Message(
            message_id=305,
            date=datetime.now(timezone.utc),
            chat=Chat(id=buyer_user.id, type="private"),
            from_user=buyer_user,
            successful_payment=SuccessfulPayment(
                currency="XTR",
                total_amount=50,
                invoice_payload=inv.payload,
                telegram_payment_charge_id="stars_charge_xyz_999",
                provider_payment_charge_id="tg_stars_999",
            ),
        )
        confirm_sends = [m for m in self.feed(message=paid_msg) if isinstance(m, SendMessage)]
        self.assertEqual(len(confirm_sends), 1)
        self.assertIn("✅ پرداخت استارز با موفقیت تأیید شد", confirm_sends[0].text)

        self.assertTrue(async_to_sync(process_one)(self.bot))
        buyer_record = Customer.objects.get(telegram_id=BUYER_ID)
        self.assertEqual(Order.objects.filter(customer=buyer_record, status=Order.Status.CONFIRMED).count(), 2)
