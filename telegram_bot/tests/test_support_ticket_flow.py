"""End-to-end two-way Telegram support ticket tests between customer and admin."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, TOMAN_UNIT
from orders.models import Customer, DeliveryJob, Order, SupportTicket
from telegram_bot import handlers
from telegram_bot.catalog import render_menu
from telegram_bot.tests.test_catalog_flow import RecordingSession


ADMIN_ID = 949494949
BUYER_ID = 848484848
INTRUDER_ID = 747474747


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_ID}))
class TelegramTwoWaySupportTicketFlowTests(TransactionTestCase):
    def setUp(self):
        cat = Category.objects.create(name="اشتراک‌ها", slug="sup-subs")
        prod = Product.objects.create(category=cat, name="اکانت اسپاتیفای", slug="sup-spotify")
        ProductPlan.objects.create(product=prod, name="ماهانه", price=120000, duration_days=30)

        self.buyer_customer = Customer.objects.create(telegram_id=BUYER_ID, display_name="خریدار تیکت")
        self.order = Order.objects.create(
            customer=self.buyer_customer,
            number="ORD-TG-SUP-99",
            product_name="اکانت اسپاتیفای",
            plan_name="ماهانه",
            duration_days=30,
            unit=TOMAN_UNIT,
            amount=120000,
            status=Order.Status.CONFIRMED,
        )
        DeliveryJob.objects.create(
            order=self.order,
            status=DeliveryJob.Status.DELIVERED,
            attempts=1,
            delivered_at=datetime.now(timezone.utc),
            telegram_message_id=555,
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
            id=f"sup-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="sup-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_end_to_end_customer_order_ticket_admin_live_reply_push_followup_and_isolation(self):
        admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer_user = User(id=BUYER_ID, is_bot=False, first_name="سارینا")
        intruder_user = User(id=INTRUDER_ID, is_bot=False, first_name="غریبه")

        # 1. Admin enables two-way support tickets directly from /admin in Telegram!
        panel = self.send_command(admin_user, "/admin")
        panel = next(
            m for m in self.tap(admin_user, panel, "تیکت پشتیبانی: غیرفعال") if isinstance(m, EditMessageText)
        )
        self.assertIn("تیکت پشتیبانی دوطرفه · 🟢 فعال", panel.text)

        # Home rendering still executes in 1 single SQL query even with support_tickets_enabled=True!
        with self.assertNumQueries(1):
            home_menu = render_menu()
        self.assertTrue(any("🎫 تیکت پشتیبانی" in b.text for row in home_menu.markup.inline_keyboard for b in row))

        # 2. Buyer opens confirmed order in "🧾 خریدهای من" -> taps "🎫 ثبت تیکت برای این سفارش"!
        buyer_home = self.send_command(buyer_user, "/start")
        account = next(m for m in self.tap(buyer_user, buyer_home, "👤 حساب من") if isinstance(m, EditMessageText))
        self.find_button(account, "🎫 تیکت‌های پشتیبانی")
        purchases = next(m for m in self.tap(buyer_user, account, "🧾 خریدهای من") if isinstance(m, EditMessageText))
        order_detail = next(
            m for m in self.tap(buyer_user, purchases, "اکانت اسپاتیفای") if isinstance(m, EditMessageText)
        )
        prompt = next(
            m for m in self.tap(buyer_user, order_detail, "🎫 ثبت تیکت برای این سفارش") if isinstance(m, EditMessageText)
        )
        self.assertIn("ORD-TG-SUP-99", prompt.text)

        # Buyer types issue -> ticket created AND admin immediately receives push notification in Telegram!
        submit_methods = self.send_text(buyer_user, "سلام وقت بخیر، ایمیل دعوت اسپاتیفای هنوز برایم نیامده است.")
        buyer_ticket_view = next(m for m in submit_methods if isinstance(m, EditMessageText))
        ticket = SupportTicket.objects.get()
        self.assertIn(ticket.number, buyer_ticket_view.text)

        admin_pushes = [m for m in submit_methods if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID]
        self.assertEqual(len(admin_pushes), 1)
        self.assertIn("🔔 پیام جدید مشتری در تیکت پشتیبانی", admin_pushes[0].text)
        self.assertIn("ایمیل دعوت اسپاتیفای", admin_pushes[0].text)

        # 3. Intruder cannot view or close buyer's ticket!
        view_cb = self.find_button(admin_pushes[0], "💬 مشاهده و پاسخ سریع").callback_data.replace(
            "catalog:adm:tview:", "catalog:t:view:",
        )
        intruder_msg = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=Chat(id=intruder_user.id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text="منو",
        )
        intruder_edits = [
            m
            for m in self.feed(
                callback_query=CallbackQuery(
                    id="intruder-1",
                    from_user=intruder_user,
                    chat_instance="intruder-chat",
                    data=view_cb,
                    message=intruder_msg,
                )
            )
            if isinstance(m, EditMessageText)
        ]
        self.assertEqual(len(intruder_edits), 1)
        self.assertIn("یافت نشد", intruder_edits[0].text)
        self.assertNotIn("اسپاتیفای", intruder_edits[0].text)

        # 4. Admin taps "💬 مشاهده و پاسخ سریع" right on the push alert -> replies directly in Telegram!
        admin_ticket_view = next(
            m for m in self.tap(admin_user, admin_pushes[0], "💬 مشاهده و پاسخ سریع") if isinstance(m, EditMessageText)
        )
        self.assertIn(ticket.number, admin_ticket_view.text)
        next(
            m
            for m in self.tap(admin_user, admin_ticket_view, "✍️ ارسال پاسخ پشتیبانی به مشتری")
            if isinstance(m, EditMessageText)
        )
        reply_methods = self.send_text(admin_user, "سلام، دعوت‌نامه مجدداً به ایمیل شما ارسال شد. پوشه Spam را هم ببینید.")
        admin_updated = next(m for m in reply_methods if isinstance(m, EditMessageText))
        self.assertIn("✅ پاسخ شما ثبت و برای مشتری ارسال شد", admin_updated.text)

        # Buyer immediately receives push notification with admin's reply!
        buyer_pushes = [m for m in reply_methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(buyer_pushes), 1)
        self.assertIn("💬 پاسخ جدید از پشتیبانی فروشگاه", buyer_pushes[0].text)
        self.assertIn("پوشه Spam را هم ببینید", buyer_pushes[0].text)

        # 5. Buyer taps "💬 مشاهدهٔ تیکت و ارسال پاسخ" on the push message -> sends follow-up -> closes ticket!
        reopened_buyer_view = next(
            m for m in self.tap(buyer_user, buyer_pushes[0], "💬 مشاهدهٔ تیکت و ارسال پاسخ")
            if isinstance(m, EditMessageText)
        )
        next(
            m for m in self.tap(buyer_user, reopened_buyer_view, "✍️ ارسال پیام جدید در این تیکت")
            if isinstance(m, EditMessageText)
        )
        followup_methods = self.send_text(buyer_user, "دیدم و فعال شد، خیلی ممنونم از پاسخ سریع شما!")
        after_followup = next(m for m in followup_methods if isinstance(m, EditMessageText))
        self.assertIn("خیلی ممنونم از پاسخ سریع شما", after_followup.text)

        closed_view = next(
            m for m in self.tap(buyer_user, after_followup, "✅ بستن تیکت") if isinstance(m, EditMessageText)
        )
        self.assertIn("✅ این تیکت بسته شد", closed_view.text)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, SupportTicket.Status.CLOSED)
