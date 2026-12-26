"""End-to-end Telegram bot tests for preset & custom typed Bulk Quantity checkout, .txt delivery, and /bulk admin management."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from asgiref.sync import sync_to_async
from django.db import connections
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.models import Customer, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import delivery_worker, handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"q" * 32).decode("ascii")
ADMIN_ID = 969696969
BUYER_ID = 858585858


class BulkCapableRecordingSession(ForcedJoinRecordingSession):
    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendDocument):
            self.methods.append(method)
            return Message(
                message_id=900 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="ربات آزمایشی"),
                caption=method.caption or "",
            ).as_(bot)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramBulkQuantityFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه لایسنس تعدادی",
            store_credit_enabled=True,
            forced_join_enabled=False,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3, 5, 10",
            bulk_custom_quantity_enabled=True,
            bulk_max_quantity=100,
        )
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=1000)

        cat = Category.objects.create(name="گیفت کارت", slug="gift-cards")
        self.prod = Product.objects.create(category=cat, name="گیفت کارت ۱۰ دلاری", slug="gift-10usd")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="تحویل آنی کد",
            duration_days=365,
            price=Decimal(150_000),
            stars_price=150,
            activation_guide="کد گیفت کارت را در حساب خود Redeem کنید.",
        )
        for idx in range(1, 13):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"GIFT-CODE-{idx:02d}")

        self.buyer_db = Customer.objects.create(
            telegram_id=BUYER_ID,
            display_name="امیر خریدار",
            username="amir_bulk",
        )
        adjust_customer_credit(
            customer=self.buyer_db,
            amount=Decimal(5_000_000),
            note="شارژ تست ربات خرید تعدادی",
            reference="tg-bulk-seed-1",
        )

        self.admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر", username="bulk_admin")
        self.buyer_user = User(id=BUYER_ID, is_bot=False, first_name="امیر", username="amir_bulk")

        self.session = BulkCapableRecordingSession()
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
            id=f"blk-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="blk-chat",
            message=message,
            data=button.callback_data,
        )
        return self.feed(callback_query=query)

    def last_edit(self, calls):
        edits = [m for m in calls if isinstance(m, EditMessageText)]
        self.assertTrue(edits, f"Expected EditMessageText, got: {calls}")
        return edits[-1]

    def test_buyer_selects_preset_and_custom_quantity_pays_once_and_receives_txt_file(self):
        # 1. Buyer opens product summary -> sees default presets 1, 3, 5, 10 + custom button
        home = self.send_command(self.buyer_user, "/start")[-1]
        summary = self.last_edit(self.tap(self.buyer_user, home, "گیفت کارت ۱۰ دلاری", msg_id=301))
        btn_texts = [b.text for b in self.buttons(summary)]
        for expected in ("✅ ۱ عدد", "۳ عدد", "۵ عدد", "۱۰ عدد", "✏️ ثبت تعداد دلخواه"):
            self.assertIn(expected, btn_texts)

        # 2. Buyer taps preset "۳ عدد" -> price updates to 3 * 150,000 = 450,000 Toman & 450 Stars!
        summary = self.last_edit(self.tap(self.buyer_user, summary, "۳ عدد", msg_id=301))
        self.assertIn("تعداد انتخابی · ۳ عدد", summary.text)
        self.assertIn("۴۵۰٬۰۰۰ تومان", summary.text)
        self.assertTrue(any("۴۵۰ ⭐" in b.text for b in self.buttons(summary)))

        # 3. Buyer taps custom quantity, first types 20 (> 12 in stock -> validation error), then types Persian "۴"
        qty_prompt = self.last_edit(self.tap(self.buyer_user, summary, "ثبت تعداد دلخواه", msg_id=301))
        self.assertIn("حداکثر ۱۲ عدد", qty_prompt.text)

        err_prompt = self.last_edit(self.send_text(self.buyer_user, "20"))
        self.assertIn("موجودی آزاد فعلی این پلن ۱۲ عدد است", err_prompt.text)

        summary = self.last_edit(self.send_text(self.buyer_user, "۴"))
        self.assertIn("تعداد خرید روی ۴ عدد تنظیم شد", summary.text)
        self.assertIn("۶۰۰٬۰۰۰ تومان", summary.text)
        self.assertTrue(any("تعداد دلخواه: ۴ عدد" in b.text for b in self.buttons(summary)))

        # 4. Buyer pays 600,000 Toman in one single wallet transaction
        confirm_menu = self.last_edit(self.tap(self.buyer_user, summary, "پرداخت با کیف‌پول", msg_id=301))
        self.assertIn("تعداد · ۴ عدد", confirm_menu.text)
        receipt_menu = self.last_edit(self.tap(self.buyer_user, confirm_menu, "تأیید و پرداخت", msg_id=301))
        self.assertIn("تعداد · ۴ عدد", receipt_menu.text)
        self.assertIn("فایل txt", receipt_menu.text)

        order = Order.objects.get(customer=self.buyer_db)
        self.assertEqual(order.quantity, 4)
        self.assertEqual(order.amount, Decimal(600_000))
        self.assertEqual(confirmed_toman_balance(self.buyer_db.pk), Decimal(4_400_000))
        self.assertEqual(StockUnit.objects.filter(order=order, status=StockUnit.Status.SOLD).count(), 4)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 8)

        # 5. Delivery worker sends a single .txt file containing all 4 gift card codes!
        async def _deliver_and_cleanup():
            try:
                return await delivery_worker.process_one(self.bot)
            finally:
                await sync_to_async(connections.close_all)()

        offset = len(self.session.methods)
        self.assertTrue(self.runner.run(_deliver_and_cleanup()))
        delivered_calls = self.session.methods[offset:]
        docs = [m for m in delivered_calls if isinstance(m, SendDocument)]
        self.assertEqual(len(docs), 1)
        self.assertTrue(docs[0].document.filename.endswith("-4x.txt"))
        txt_body = docs[0].document.data.decode("utf-8")
        for idx in range(1, 5):
            self.assertIn(f"GIFT-CODE-{idx:02d}", txt_body)
        self.assertNotIn("GIFT-CODE-05", txt_body)

    def test_admin_manages_bulk_presets_and_toggles_live_from_bot(self):
        bulk_hub = self.send_command(self.admin_user, "/bulk")[-1]
        self.assertIn("۱، ۳، ۵، ۱۰", bulk_hub.text)

        # Edit presets to 1, 2, 6, 12
        self.last_edit(self.tap(self.admin_user, bulk_hub, "ویرایش اعداد ثابت", msg_id=401))
        bulk_hub = self.last_edit(self.send_text(self.admin_user, "1, 2, 6, 12"))
        self.assertIn("۱، ۲، ۶، ۱۲", bulk_hub.text)

        # Disable custom typed quantity
        bulk_hub = self.last_edit(self.tap(self.admin_user, bulk_hub, "تایپ تعداد دلخواه مشتری: فعال", msg_id=401))

        # Buyer opens product summary -> sees exact new preset buttons 1, 2, 6, 12 and NO custom quantity button!
        home = self.send_command(self.buyer_user, "/start")[-1]
        summary = self.last_edit(self.tap(self.buyer_user, home, "گیفت کارت ۱۰ دلاری", msg_id=501))
        btn_texts = [b.text for b in self.buttons(summary)]
        for expected in ("✅ ۱ عدد", "۲ عدد", "۶ عدد", "۱۲ عدد"):
            self.assertIn(expected, btn_texts)
        self.assertFalse(any("تعداد دلخواه" in lbl for lbl in btn_texts))
