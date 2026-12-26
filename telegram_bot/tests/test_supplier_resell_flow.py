"""End-to-end Telegram tests for /suppliers in-bot setup, upstream bot API resell delivery, fallback & 1-tap retry."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.test import TransactionTestCase, override_settings

from catalog.models import ProductPlan, StorefrontSettings, SupplierProvider
from orders.models import AdminAlertSettings, Customer, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"r" * 32).decode("ascii")
ADMIN_ID = 979797979
BUYER_ID = 878787878
ALERT_GROUP_ID = -100333444555


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramSupplierResellFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه ربات‌های همکار",
            store_credit_enabled=True,
            forced_join_enabled=False,
        )
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)
        AdminAlertSettings.objects.create(
            enabled=True,
            target_chat_id=ALERT_GROUP_ID,
            target_chat_title="گروه مدیریت فروش مجدد",
            notify_successful_purchase=True,
            notify_low_stock=True,
            low_stock_threshold=3,
        )

        self.buyer_db = Customer.objects.create(
            telegram_id=BUYER_ID,
            display_name="کیان خریدار",
            username="kian_resell",
        )
        adjust_customer_credit(
            customer=self.buyer_db,
            amount=600000,
            note="شارژ اولیه تست ربات فروش مجدد",
            reference="tg-resell-seed-1",
        )

        self.session = ForcedJoinRecordingSession()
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

    def send_command(self, user: User, full_text: str):
        cmd_token = full_text.split(maxsplit=1)[0]
        msg = Message(
            message_id=self.update_id + 1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=full_text,
            entities=[MessageEntity(type="bot_command", offset=0, length=len(cmd_token))],
        )
        return [m for m in self.feed(message=msg) if isinstance(m, SendMessage)]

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

    def tap(self, user: User, menu, label, *, msg_id: int = 100):
        button = self.find_button(menu, label)
        message = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=menu.text,
            reply_markup=menu.reply_markup,
        )
        query = CallbackQuery(
            id=f"sp-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="sp-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_admin_adds_upstream_bot_in_telegram_defines_resell_plan_auto_delivers_and_retries_fallback(self):
        admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر کل")
        buyer = User(id=BUYER_ID, is_bot=False, first_name="کیان خریدار", username="kian_resell")

        # 1. Admin opens /admin -> 🌐 تأمین‌کنندگان API و فروش مجدد -> registers external Telegram bot API!
        [admin_home] = self.send_command(admin, "/admin")
        sp_hub = next(
            m for m in self.tap(admin, admin_home, "🌐 تأمین‌کنندگان API و فروش مجدد")
            if isinstance(m, EditMessageText)
        )
        ad_picker = next(
            m for m in self.tap(admin, sp_hub, "➕ افزودن تأمین‌کننده / ربات API جدید")
            if isinstance(m, EditMessageText)
        )
        next(
            m for m in self.tap(admin, ad_picker, "وب‌سرویس استاندارد JSON / REST")
            if isinstance(m, EditMessageText)
        )
        prv_detail = next(
            m
            for m in self.send_text(
                admin,
                "ربات عمده اکانت هوش مصنوعی\nhttps://api.upstream-aibot.example/v1\nPARTNER_BOT_KEY_2026\n@UpstreamAiBot",
            )
            if isinstance(m, EditMessageText)
        )
        self.assertIn("با کلید رمزنگاری‌شده ثبت شد", prv_detail.text)
        provider = SupplierProvider.objects.get()
        self.assertEqual(provider.get_api_key(), "PARTNER_BOT_KEY_2026")
        self.assertEqual(provider.bot_username, "@UpstreamAiBot")

        # 2. Admin tests live balance & fetches remote services right from Telegram!
        def mock_upstream_discovery(*, url, method="GET", headers=None, json_body=None, form_body=None, timeout_seconds=15):
            if url.endswith("/balance"):
                return 200, {"balance": 4200000, "currency": "تومان"}
            if url.endswith("/services"):
                return 200, {
                    "services": [
                        {"service_id": "CLAUDE-PRO-30D", "name": "لایسنس کلود پرو یک‌ماهه", "price": 190000}
                    ]
                }
            raise AssertionError(f"Unexpected URL {url}")

        with patch("orders.supplier_adapters.perform_supplier_http_request", side_effect=mock_upstream_discovery):
            prv_detail = next(
                m for m in self.tap(admin, prv_detail, "🔌 تست اتصال و موجودی") if isinstance(m, EditMessageText)
            )
            self.assertIn("4,200,000 تومان", prv_detail.text)
            prv_detail = next(
                m for m in self.tap(admin, prv_detail, "📥 دریافت سرویس‌های API") if isinstance(m, EditMessageText)
            )
            self.assertIn("CLAUDE-PRO-30D", prv_detail.text)

        # 3. Admin defines a Resell Product & Plan linked to CLAUDE-PRO-30D right inside Telegram!
        rp_cat = next(
            m for m in self.tap(admin, prv_detail, "➕ تعریف محصول / پلن فروش مجدد")
            if isinstance(m, EditMessageText)
        )
        next(m for m in self.tap(admin, rp_cat, "➕ ساخت دسته‌بندی جدید") if isinstance(m, EditMessageText))
        rp_prod = next(m for m in self.send_text(admin, "هوش مصنوعی تحویل آنی") if isinstance(m, EditMessageText))
        next(m for m in self.tap(admin, rp_prod, "➕ ساخت محصول جدید") if isinstance(m, EditMessageText))
        rp_mode = next(
            m for m in self.send_text(admin, "اکانت Claude Pro اختصاصی\nتحویل آنی کد فعال‌سازی")
            if isinstance(m, EditMessageText)
        )
        next(
            m for m in self.tap(admin, rp_mode, "⚡ خیر — تحویل آنی کد / لایسنس / اکانت آماده از API")
            if isinstance(m, EditMessageText)
        )
        prv_after_plan = next(
            m
            for m in self.send_text(
                admin,
                "یک‌ماهه تحویل فوری\n۲۹۰٬۰۰۰\n۳۰\nCLAUDE-PRO-30D\n۱۹۰٬۰۰۰",
            )
            if isinstance(m, EditMessageText)
        )
        self.assertIn("ساخته شد و در ویترین فعال گردید", prv_after_plan.text)
        plan = ProductPlan.objects.get(supplier_service_id="CLAUDE-PRO-30D")
        self.assertEqual(int(plan.price), 290000)
        self.assertEqual(int(plan.supplier_cost_price), 190000)

        # 4. Buyer opens /start -> sees "تحویل آنی" (zero upstream supplier branding leaked!) -> buys Order #1 -> instant API delivery!
        [buyer_home] = self.send_command(buyer, "/start")
        first_btn_text = [b.text for b in self.buttons(buyer_home)][0]
        self.assertIn("تحویل آنی", first_btn_text)
        self.assertNotIn("UpstreamAiBot", buyer_home.text)

        summary_1 = next(
            m for m in self.tap(buyer, buyer_home, "اکانت Claude Pro اختصاصی") if isinstance(m, EditMessageText)
        )
        self.assertNotIn("UpstreamAiBot", summary_1.text)
        confirm_1 = next(
            m for m in self.tap(buyer, summary_1, "👛 پرداخت با کیف‌پول") if isinstance(m, EditMessageText)
        )

        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(200, {"ok": True, "order_id": "UP-1001", "delivery_payload": "CLAUDE-KEY-9988-AABB"}),
        ):
            paid_1_methods = self.tap(buyer, confirm_1, "✅ تأیید و پرداخت")

        self.assertEqual(int(confirmed_toman_balance(self.buyer_db.pk)), 310000)
        buyer_deliveries_1 = [
            m for m in paid_1_methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID
        ]
        self.assertEqual(len(buyer_deliveries_1), 1)
        self.assertTrue(buyer_deliveries_1[0].protect_content)
        self.assertIn("📦 سفارش شما آماده است", buyer_deliveries_1[0].text)
        self.assertIn("CLAUDE-KEY-9988-AABB", buyer_deliveries_1[0].text)

        group_alerts_1 = [
            m for m in paid_1_methods if isinstance(m, SendMessage) and int(m.chat_id) == ALERT_GROUP_ID
        ]
        self.assertEqual(len(group_alerts_1), 1)
        self.assertIn("۱۰۰٬۰۰۰ تومان", group_alerts_1[0].text)

        # 5. Upstream bot runs out of credit on Order #2 -> falls back to operator + notifies admin -> admin retries from /suppliers -> delivered!
        [buyer_home_2] = self.send_command(buyer, "/start")
        summary_2 = next(
            m for m in self.tap(buyer, buyer_home_2, "اکانت Claude Pro اختصاصی", msg_id=210)
            if isinstance(m, EditMessageText)
        )
        confirm_2 = next(
            m for m in self.tap(buyer, summary_2, "👛 پرداخت با کیف‌پول", msg_id=210)
            if isinstance(m, EditMessageText)
        )
        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(402, {"ok": False, "error": "اعتبار کیف‌پول شما در ربات مرجع تمام شده است"}),
        ):
            paid_2_methods = self.tap(buyer, confirm_2, "✅ تأیید و پرداخت", msg_id=210)

        admin_fallback_pushes = [
            m for m in paid_2_methods if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID
        ]
        self.assertEqual(len(admin_fallback_pushes), 1)
        self.assertIn("خطا در تأمین خودکار سفارش از API تأمین‌کننده", admin_fallback_pushes[0].text)

        # Admin tops up upstream bot, opens /suppliers -> 🔄 سفارش‌های خطادار -> taps 🔄 تلاش مجدد API -> buyer receives Order #2!
        [sp_hub_2] = self.send_command(admin, "/suppliers")
        issues_menu = next(
            m for m in self.tap(admin, sp_hub_2, "🔄 سفارش‌های خطادار", msg_id=310) if isinstance(m, EditMessageText)
        )
        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(200, {"ok": True, "order_id": "UP-1002", "delivery_payload": "CLAUDE-KEY-RECOVERED-7777"}),
        ):
            retry_methods = self.tap(admin, issues_menu, "🔄 تلاش مجدد API", msg_id=310)

        buyer_deliveries_2 = [
            m for m in retry_methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID
        ]
        self.assertEqual(len(buyer_deliveries_2), 1)
        self.assertIn("CLAUDE-KEY-RECOVERED-7777", buyer_deliveries_2[0].text)

        orders = list(Order.objects.order_by("pk"))
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0].supplier_fulfillment_status, Order.SupplierFulfillmentStatus.DELIVERED)
        self.assertEqual(orders[1].supplier_fulfillment_status, Order.SupplierFulfillmentStatus.DELIVERED)
