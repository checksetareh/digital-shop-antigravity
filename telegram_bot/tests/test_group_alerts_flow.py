"""End-to-end Telegram tests for /bind_alerts in a group, in-bot alert settings, and live alerts."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone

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
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.alerts import get_alert_runtime_config
from orders.models import PaymentGatewaySettings
from telegram_bot import handlers
from telegram_bot.tests.test_gateway_flow import GatewayRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"z" * 32).decode("ascii")
ADMIN_ID = 969696969
BUYER_ID = 868686868
SUPERGROUP_ID = -1007778889990


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramGroupBindingAndAutomatedAlertsFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(store_name="فروشگاه گروهی", store_credit_enabled=True)
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)

        cat = Category.objects.create(name="اشتراک‌ها", slug="grp-subs")
        self.product = Product.objects.create(category=cat, name="کلود ماکس", slug="grp-claude")
        self.plan = ProductPlan.objects.create(
            product=self.product, name="یک‌ماهه", price=100000, duration_days=30,
        )
        for i in range(3):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"GRP-UNIT-{i}")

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

    def send_command(self, user: User, cmd: str, *, chat: Chat | None = None):
        target_chat = chat or Chat(id=user.id, type="private")
        msg = Message(
            message_id=self.update_id + 1,
            date=datetime.now(timezone.utc),
            chat=target_chat,
            from_user=user,
            text=cmd,
            entities=[MessageEntity(type="bot_command", offset=0, length=len(cmd))],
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
            id=f"al-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="al-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_group_bind_threshold_customization_live_topup_purchase_low_stock_and_shutoff(self):
        admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer = User(id=BUYER_ID, is_bot=False, first_name="خریدار")
        ops_group = Chat(id=SUPERGROUP_ID, type="supergroup", title="اتاق اعلان فروش")

        # 1. Non-admin sending /bind_alerts inside the supergroup is ignored!
        self.assertEqual(self.send_command(buyer, "/bind_alerts", chat=ops_group), [])
        self.assertIsNone(get_alert_runtime_config().target_chat_id)

        # 2. Authorized admin sends /bind_alerts inside the supergroup -> binds & activates!
        [bind_reply] = self.send_command(admin, "/bind_alerts", chat=ops_group)
        self.assertEqual(int(bind_reply.chat_id), SUPERGROUP_ID)
        self.assertIn("ثبت و فعال شد", bind_reply.text)
        self.assertEqual(get_alert_runtime_config().target_chat_id, SUPERGROUP_ID)

        # 3. Admin opens /admin in private chat -> sets exact low-stock threshold to Persian "۳" -> sends test alert!
        [admin_panel_msg] = self.send_command(admin, "/admin")
        alerts_panel = next(
            m for m in self.tap(admin, admin_panel_msg, "🔔 تنظیمات اعلان خودکار گروه")
            if isinstance(m, EditMessageText)
        )
        next(m for m in self.tap(admin, alerts_panel, "🔢 تغییر عدد آستانه") if isinstance(m, EditMessageText))
        updated_panel = next(m for m in self.send_text(admin, "۳") if isinstance(m, EditMessageText))
        self.assertIn("روی ۳ عدد تنظیم شد", updated_panel.text)
        self.assertEqual(get_alert_runtime_config().low_stock_threshold, 3)

        test_methods = self.tap(admin, updated_panel, "🧪 ارسال پیام تست")
        group_test_msgs = [m for m in test_methods if isinstance(m, SendMessage) and int(m.chat_id) == SUPERGROUP_ID]
        self.assertEqual(len(group_test_msgs), 1)
        self.assertIn("🧪 پیام آزمایشی اتصال سیستم اعلان خودکار", group_test_msgs[0].text)

        # 4. Buyer tops up wallet by 220,000 Toman via Stars (110 XTR) -> group immediately receives WALLET_TOPUP alert!
        [wallet_menu] = self.send_command(buyer, "/wallet")
        picker = next(m for m in self.tap(buyer, wallet_menu, "➕ شارژ کیف‌پول") if isinstance(m, EditMessageText))
        next(m for m in self.tap(buyer, picker, "✍️ وارد کردن مبلغ دلخواه") if isinstance(m, EditMessageText))
        ch_menu = next(m for m in self.send_text(buyer, "220000") if isinstance(m, EditMessageText))
        inv = next(m for m in self.tap(buyer, ch_menu, "⭐ پرداخت با استارز (۱۱۰ ⭐)") if isinstance(m, SendInvoice))

        pre_ans = [
            m
            for m in self.feed(
                pre_checkout_query=PreCheckoutQuery(
                    id="al-pre-1", from_user=buyer, currency="XTR", total_amount=110, invoice_payload=inv.payload,
                )
            )
            if isinstance(m, AnswerPreCheckoutQuery)
        ]
        self.assertTrue(pre_ans[0].ok)

        paid_methods = self.feed(
            message=Message(
                message_id=501,
                date=datetime.now(timezone.utc),
                chat=Chat(id=buyer.id, type="private"),
                from_user=buyer,
                successful_payment=SuccessfulPayment(
                    currency="XTR",
                    total_amount=110,
                    invoice_payload=inv.payload,
                    telegram_payment_charge_id="grp_wt_charge_1",
                    provider_payment_charge_id="grp_prov_1",
                ),
            )
        )
        group_topup_alerts = [m for m in paid_methods if isinstance(m, SendMessage) and int(m.chat_id) == SUPERGROUP_ID]
        self.assertEqual(len(group_topup_alerts), 1)
        self.assertIn("💳 شارژ موفق کیف‌پول مشتری", group_topup_alerts[0].text)
        self.assertIn("۲۲۰٬۰۰۰ تومان", group_topup_alerts[0].text)

        # 5. Buyer buys 1 unit of self.plan (3 -> 2 free units <= threshold 3) with Wallet ->
        #    Supergroup immediately receives BOTH PURCHASE and LOW_STOCK alerts!
        [home_msg] = self.send_command(buyer, "/start")
        summary = next(m for m in self.tap(buyer, home_msg, self.product.name) if isinstance(m, EditMessageText))
        confirm_buy = next(
            m for m in self.tap(buyer, summary, "👛 پرداخت با کیف‌پول (۱۰۰٬۰۰۰ تومان)")
            if isinstance(m, EditMessageText)
        )
        buy_methods = self.tap(buyer, confirm_buy, "✅ تأیید و پرداخت ۱۰۰٬۰۰۰ تومان")
        group_sale_alerts = [m for m in buy_methods if isinstance(m, SendMessage) and int(m.chat_id) == SUPERGROUP_ID]
        self.assertEqual(len(group_sale_alerts), 2)
        self.assertTrue(any("🟢 خرید موفق جدید در فروشگاه" in m.text for m in group_sale_alerts))
        self.assertTrue(
            any("⚠️ هشدار موجودی اندک محصول" in m.text and "۲ عدد" in m.text for m in group_sale_alerts)
        )

        # 6. Admin turns OFF master alert switch from /alerts -> next purchase sends ZERO group alerts!
        [alerts_direct] = self.send_command(admin, "/alerts")
        shutoff_panel = next(
            m for m in self.tap(admin, alerts_direct, "کلید اصلی اعلان‌ها: روشن") if isinstance(m, EditMessageText)
        )
        self.assertIn("وضعیت کلی · 🔴 خاموش (غیرفعال)", shutoff_panel.text)
        self.find_button(shutoff_panel, "کلید اصلی اعلان‌ها: خاموش")
        self.assertFalse(get_alert_runtime_config().enabled)

        [home_msg_2] = self.send_command(buyer, "/start")
        summary_2 = next(m for m in self.tap(buyer, home_msg_2, self.product.name) if isinstance(m, EditMessageText))
        confirm_buy_2 = next(
            m for m in self.tap(buyer, summary_2, "👛 پرداخت با کیف‌پول (۱۰۰٬۰۰۰ تومان)")
            if isinstance(m, EditMessageText)
        )
        buy_methods_2 = self.tap(buyer, confirm_buy_2, "✅ تأیید و پرداخت ۱۰۰٬۰۰۰ تومان")
        group_sale_alerts_2 = [
            m for m in buy_methods_2 if isinstance(m, SendMessage) and int(m.chat_id) == SUPERGROUP_ID
        ]
        self.assertEqual(group_sale_alerts_2, [])
