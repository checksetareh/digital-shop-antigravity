"""Telegram tests for in-bot /report & /admin financial reporting dashboard."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.test import TransactionTestCase, override_settings
from django.utils import timezone as dj_timezone

from catalog.models import DiscountCode, TOMAN_UNIT
from orders.models import Customer, Order, OrderSettlement, PaymentAttempt, PaymentReceipt, WalletTopUp
from telegram_bot import admin_panel, handlers
from telegram_bot.tests.test_catalog_flow import RecordingSession


ADMIN_ID = 939393939
USER_ID = 838383838


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_ID}))
class TelegramAdminFinancialReportTests(TransactionTestCase):
    def setUp(self):
        now = dj_timezone.now()
        buyer = Customer.objects.create(telegram_id=USER_ID, display_name="مشتری گزارش ربات")

        spot40 = DiscountCode.objects.create(code="SPOT40", kind=DiscountCode.Kind.FIXED, value=40000)
        order = Order.objects.create(
            customer=buyer,
            number="BOT-FIN-1",
            product_name="اشتراک اسپاتیفای",
            plan_name="یک‌ماهه",
            duration_days=30,
            placed_at=now,
            unit=TOMAN_UNIT,
            amount=160000,
            discount_amount=40000,
            discount_code=spot40,
            discount_code_text="SPOT40",
            status=Order.Status.CONFIRMED,
        )
        attempt = PaymentAttempt.objects.create(
            order=order,
            attempt_key="bot-fin-att-1",
            channel=PaymentAttempt.Channel.WEB,
            provider="zibal",
            environment="sandbox",
            merchant_account="zibal-sandbox",
            expected_amount=1600000,
            expected_unit="ریال",
            provider_reference="321654",
            status=PaymentAttempt.Status.CONFIRMED,
        )
        PaymentReceipt.objects.create(
            order=order,
            attempt=attempt,
            provider="zibal",
            environment="sandbox",
            merchant_account="zibal-sandbox",
            transaction_reference="321654",
            reported_customer_id=buyer.pk,
            reference="bot-fin-ref-1",
            amount=160000,
            unit=TOMAN_UNIT,
            settled_amount=1600000,
            settled_unit="ریال",
            settled_at=now,
            outcome=PaymentReceipt.Outcome.APPLIED,
        )
        OrderSettlement.objects.create(order=order, reference="bot-fin-ref-1", settled_at=now, amount=160000)

        topup = WalletTopUp.objects.create(
            customer=buyer,
            number="BOT-WT-1",
            credit_amount=90000,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            environment="sandbox",
            merchant_account="bot:123456789",
            expected_amount=45,
            expected_unit="XTR",
            provider_reference="stars-topup-bot-1",
            transaction_reference="stars_charge_bot_1",
            status=WalletTopUp.Status.CONFIRMED,
            settled_at=now,
        )
        buyer.credit_entries.create(
            wallet_topup=topup,
            kind="topup",
            amount=90000,
            unit=TOMAN_UNIT,
            confirmed=True,
            reference="wallet-topup:BOT-WT-1",
            note="شارژ آزمایشی",
        )

        self.session = RecordingSession()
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
            id=f"rep-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="rep-chat",
            data=button.callback_data,
            message=message,
        )
        edits = [m for m in self.feed(callback_query=query) if isinstance(m, EditMessageText)]
        self.assertEqual(len(edits), 1)
        return edits[0]

    def test_non_admin_denied_and_admin_navigates_financial_report_periods(self):
        regular = User(id=USER_ID, is_bot=False, first_name="کاربر")
        admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")

        self.assertEqual(self.send_command(regular, "/report").text, admin_panel.DENIED_NOTICE)

        # Admin opens /report directly and inspects exact figures.
        rep_30d = self.send_command(admin, "/report")
        self.assertIn("📊 گزارش مالی فروشگاه · ۳۰ روز اخیر", rep_30d.text)
        self.assertIn("فروش نهایی · ۱۶۰٬۰۰۰ تومان", rep_30d.text)
        self.assertIn("تخفیف اعمال‌شده · ۴۰٬۰۰۰ تومان", rep_30d.text)
        self.assertIn("زیبال · ۱۶۰٬۰۰۰ تومان", rep_30d.text)
        self.assertIn("تلگرام استارز · ۴۵ ⭐", rep_30d.text)
        self.assertIn("ماندهٔ کل اعتبار مشتریان · ۹۰٬۰۰۰ تومان", rep_30d.text)
        self.assertIn("اشتراک اسپاتیفای", rep_30d.text)

        # Switch period to "امروز" -> back to gateway settings -> reopen report from /admin button!
        rep_today = self.tap(admin, rep_30d, "امروز")
        self.assertIn("📊 گزارش مالی فروشگاه · امروز", rep_today.text)
        settings_panel = self.tap(admin, rep_today, "⚙️ تنظیمات درگاه‌ها و کیف‌پول")
        self.assertIn("⚙️ پنل مدیریت درگاه‌های پرداخت", settings_panel.text)
        reopened = self.tap(admin, settings_panel, "📊 گزارش مالی و آمار فروش")
        self.assertIn("۱۶۰٬۰۰۰ تومان", reopened.text)
