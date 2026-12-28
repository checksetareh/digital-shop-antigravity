"""End-to-end Telegram bot tests for '🔔 موجود شد خبرم کن!' waitlist + /stock (.txt & text restock, price edit) + /coupons."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Document, Message, MessageEntity, Update, User
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, StorefrontSettings
from orders.models import Customer, Order, StockWaitlistEntry
from orders.wallet import adjust_customer_credit
from telegram_bot import handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"z" * 32).decode("ascii")
ADMIN_ID = 949494949
BUYER_ID = 838383838


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramWaitlistAndStockCatalogAdminFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه اکانت حرفه‌ای",
            store_credit_enabled=True,
            forced_join_enabled=False,
        )
        cat = Category.objects.create(name="اشتراک پریمیوم", slug="prem-cat")
        self.prod = Product.objects.create(category=cat, name="اکانت اسپاتیفای پریمیوم", slug="spotify-prem")
        # Starts OUT OF STOCK (0 StockUnits)!
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="یک‌ماهه قانونی",
            duration_days=30,
            price=Decimal(120_000),
            activation_guide="با ایمیل و رمز تحویلی وارد اپ Spotify شوید.",
        )

        self.buyer_db = Customer.objects.create(
            telegram_id=BUYER_ID,
            display_name="سارا خریدار",
            username="sara_waiter",
        )
        adjust_customer_credit(
            customer=self.buyer_db,
            amount=Decimal(500_000),
            note="شارژ کیف‌پول تست",
            reference="wl-bot-seed-1",
        )

        self.admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر", username="stock_admin")
        self.buyer_user = User(id=BUYER_ID, is_bot=False, first_name="سارا", username="sara_waiter")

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

    def send_txt_document(self, user: User, filename: str, content: str):
        raw_bytes = content.encode("utf-8")
        doc = Document(
            file_id="BQACAgQAAxkB_STOCK_TXT_FILE",
            file_unique_id="uniq_stock_txt",
            file_name=filename,
            mime_type="text/plain",
            file_size=len(raw_bytes),
        )
        msg = Message(
            message_id=self.update_id + 70,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            document=doc,
        )

        async def _fake_download(_file, destination):
            destination.write(raw_bytes)
            return destination

        with patch.object(Bot, "download", side_effect=_fake_download):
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
            text=getattr(menu, "text", None) or "منو",
            reply_markup=menu.reply_markup,
        )
        query = CallbackQuery(
            id=f"wl-q-{self.update_id + 1}",
            from_user=user,
            chat_instance="wl-ci",
            message=message,
            data=button.callback_data,
        )
        return self.feed(callback_query=query)

    def test_customer_waitlist_then_admin_price_edit_coupon_create_and_txt_file_restock_triggers_instant_purchase(self):
        # Non-admin denied /stock and /coupons
        self.assertIn("مجوز دسترسی", self.send_command(self.buyer_user, "/stock")[-1].text)
        self.assertIn("مجوز دسترسی", self.send_command(self.buyer_user, "/coupons")[-1].text)

        # 1. Buyer views out-of-stock Spotify plan and taps "🔔 موجود شد به من خبر بده":
        [home] = self.send_command(self.buyer_user, "/start")
        oos_summary = [m for m in self.tap(self.buyer_user, home, "اکانت اسپاتیفای پریمیوم", msg_id=110) if isinstance(m, EditMessageText)][-1]
        self.assertIn("ناموجود", oos_summary.text)
        self.assertIn("🔔 موجود شد به من خبر بده", [b.text for b in self.buttons(oos_summary)])

        subscribed_menu = [m for m in self.tap(self.buyer_user, oos_summary, "🔔 موجود شد به من خبر بده", msg_id=110) if isinstance(m, EditMessageText)][-1]
        self.assertIn("درخواست شما ثبت شد", subscribed_menu.text)
        self.assertIn("🔕 لغو یادآور (در لیست انتظار هستید ✅)", [b.text for b in self.buttons(subscribed_menu)])
        self.assertEqual(StockWaitlistEntry.objects.filter(status=StockWaitlistEntry.Status.WAITING).count(), 1)

        # 2. Admin opens /coupons and creates a 25% discount code live in Telegram!
        [coupons_hub] = self.send_command(self.admin_user, "/coupons")
        cpn_prompt = [m for m in self.tap(self.admin_user, coupons_hub, "➕ ساخت سریع کد تخفیف جدید", msg_id=210) if isinstance(m, EditMessageText)][-1]
        self.assertIn("SPRING30", cpn_prompt.text)

        cpn_detail = [m for m in self.send_text(self.admin_user, "RESTOCK25 | ۲۵٪ | ۲۰ | ۷") if isinstance(m, EditMessageText)][-1]
        self.assertIn("RESTOCK25", cpn_detail.text)
        self.assertTrue(DiscountCode.objects.filter(code="RESTOCK25", is_active=True).exists())

        # 3. Admin opens /stock, sees 🔔۱ waiting badge on Spotify plan, updates price to 160,000 Toman, and uploads a .txt stock file!
        [stock_hub] = self.send_command(self.admin_user, "/stock")
        self.assertTrue(any("🔔۱" in b.text for b in self.buttons(stock_hub)))

        plan_adm = [m for m in self.tap(self.admin_user, stock_hub, "اکانت اسپاتیفای", msg_id=310) if isinstance(m, EditMessageText)][-1]
        price_prompt = [m for m in self.tap(self.admin_user, plan_adm, "💰 تغییر قیمت تومانی", msg_id=310) if isinstance(m, EditMessageText)][-1]
        self.assertIn("قیمت جدید", price_prompt.text)

        plan_repriced = [m for m in self.send_text(self.admin_user, "۱۶۰,۰۰۰") if isinstance(m, EditMessageText)][-1]
        self.assertIn("۱۶۰٬۰۰۰ تومان", plan_repriced.text)

        restock_prompt = [m for m in self.tap(self.admin_user, plan_repriced, "📥 شارژ سریع اکانت/کد", msg_id=310) if isinstance(m, EditMessageText)][-1]
        self.assertIn("فایل `.txt`", restock_prompt.text)

        # Admin uploads a .txt file with 3 accounts (and 1 duplicate line):
        upload_calls = self.send_txt_document(
            self.admin_user,
            "spotify_accounts.txt",
            "spot_a@mail.test:Pass111\nspot_b@mail.test:Pass222\nspot_c@mail.test:Pass333\nspot_a@mail.test:Pass111\n",
        )
        restock_done_menu = [m for m in upload_calls if isinstance(m, EditMessageText)][-1]
        self.assertIn("۳ واحد جدید با موفقیت رمزنگاری و به انبار اضافه شد", restock_done_menu.text)
        self.assertIn("۱ مورد تکراری نادیده گرفته شد", restock_done_menu.text)
        self.assertIn("اعلان موجود شدن برای ۱ مشتری منتظر ارسال شد", restock_done_menu.text)

        # 4. Buyer IMMEDIATELY received the back-in-stock push notification with a direct 1-click purchase button!
        buyer_alerts = [m for m in upload_calls if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(buyer_alerts), 1)
        alert_msg = buyer_alerts[0]
        self.assertIn("دوباره موجود شد", alert_msg.text)
        self.assertIn("۱۶۰٬۰۰۰ تومان", alert_msg.text)

        # 5. Buyer taps "🛒 مشاهده و خرید فوری این محصول" right on the push notification, applies RESTOCK25 coupon, and buys with wallet!
        live_plan_menu = [
            m
            for m in self.tap(self.buyer_user, alert_msg, "🛒 مشاهده و خرید فوری این محصول", msg_id=410)
            if isinstance(m, EditMessageText)
        ][-1]
        self.assertIn("موجودی قابل خرید · ۳ عدد", live_plan_menu.text)

        ask_cpn = [m for m in self.tap(self.buyer_user, live_plan_menu, "🏷️ ثبت کد تخفیف", msg_id=410) if isinstance(m, EditMessageText)][-1]
        self.assertIn("کد تخفیف", ask_cpn.text)
        discounted_menu = [m for m in self.send_text(self.buyer_user, "restock25") if isinstance(m, EditMessageText)][-1]
        # 160,000 - 25% = 120,000 Toman!
        self.assertIn("۱۲۰٬۰۰۰ تومان", discounted_menu.text)

        confirm_menu = [m for m in self.tap(self.buyer_user, discounted_menu, "👛 پرداخت با کیف‌پول", msg_id=410) if isinstance(m, EditMessageText)][-1]
        paid_calls = self.tap(self.buyer_user, confirm_menu, "✅ تأیید", msg_id=410)
        paid_menu = [m for m in paid_calls if isinstance(m, EditMessageText)][-1]
        self.assertIn("۱۲۰٬۰۰۰ تومان", paid_menu.text)

        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.amount, Decimal(120_000))
        self.assertEqual(order.discount_code_text, "RESTOCK25")
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 2)
