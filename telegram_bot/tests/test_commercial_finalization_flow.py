"""End-to-end Telegram bot tests for all 5 final commercial features and admin toggle switchboard."""

import asyncio
import base64
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone as dt_tz
from decimal import Decimal
import gzip
import json
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import (
    DeleteMyCommands,
    EditMessageText,
    SendDocument,
    SendMessage,
    SetMyCommands,
)
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    Document,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings, TOMAN_UNIT
from catalog.stock import create_stock_unit
from orders.backups import decrypt_backup_bytes
from orders.models import (
    AdminAlertSettings,
    Customer,
    DeliveryJob,
    Order,
    OrderSettlement,
    PaymentGatewaySettings,
    PaymentReceipt,
    WarrantyReplacement,
)
from orders.wallet import adjust_customer_credit
from telegram_bot import bot_commands, handlers
from telegram_bot.tests.test_product_media_and_terms_flow import ProductMediaRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"m" * 32).decode("ascii")
ADMIN_ID = 966600001
BUYER_ID = 866600002


class CommercialFinalizationSession(ProductMediaRecordingSession):
    """Supports SendDocument (BufferedInputFile), SetMyCommands, DeleteMyCommands, and ReplyKeyboards."""

    def __init__(self):
        super().__init__()
        self.uploaded_documents: list[tuple[str, bytes, str]] = []

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, (SetMyCommands, DeleteMyCommands)):
            self.methods.append(method)
            return True
        if isinstance(method, SendDocument):
            self.methods.append(method)
            fname = "file.dat"
            raw_bytes = b""
            if isinstance(method.document, BufferedInputFile):
                fname = method.document.filename
                raw_bytes = method.document.data
            self.uploaded_documents.append((fname, raw_bytes, method.caption or ""))
            return Message(
                message_id=900 + len(self.methods),
                date=datetime.now(dt_tz.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="ربات فروشگاه"),
                document=Document(
                    file_id=f"doc_fid_{len(self.methods)}",
                    file_unique_id=f"doc_uniq_{len(self.methods)}",
                    file_name=fname,
                    file_size=len(raw_bytes),
                ),
                caption=method.caption or "",
                reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
            ).as_(bot)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
    ALLOWED_HOSTS=["pay.example.test", "testserver", "127.0.0.1", "localhost"],
)
class TelegramCommercialFinalizationFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه جامع نهایی",
            store_credit_enabled=True,
            support_tickets_enabled=True,
            forced_join_enabled=False,
            bulk_purchase_enabled=False,
            renewal_reminders_enabled=False,
            renewal_purchase_button_enabled=False,
            renewal_days_before=3,
            renewal_discount_percent=0,
            warranty_claims_enabled=True,
            warranty_auto_replace_enabled=True,
            persistent_menu_keyboard_enabled=False,
            telegram_commands_menu_enabled=True,
        )
        PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            public_base_url="https://pay.example.test",
            auto_reconcile_enabled=True,
        )
        AdminAlertSettings.objects.create(
            pk=1,
            enabled=False,
            auto_backup_enabled=False,
            backup_encrypt_archive=True,
            auto_health_report_enabled=True,
        )

        cat = Category.objects.create(name="اکانت‌های پریمیوم", slug="final-bot-cat")
        self.stock_prod = Product.objects.create(category=cat, name="اکانت نتفلیکس اختصاصی", slug="final-netflix")
        self.stock_plan = ProductPlan.objects.create(
            product=self.stock_prod,
            name="یک‌ماهه ۴K",
            duration_days=30,
            price=Decimal("300000"),
        )
        self.u1 = create_stock_unit(plan=self.stock_plan, kind=StockUnit.Kind.TEXT, payload="NETFLIX-UNIT-1-BROKEN")
        self.u2 = create_stock_unit(plan=self.stock_plan, kind=StockUnit.Kind.TEXT, payload="NETFLIX-UNIT-2-FRESH")
        self.u3 = create_stock_unit(plan=self.stock_plan, kind=StockUnit.Kind.TEXT, payload="NETFLIX-UNIT-3-SHAPARAK")

        self.manual_prod = Product.objects.create(category=cat, name="ارتقای اکانت تلگرام پریمیوم", slug="final-tg-prem")
        self.manual_plan = ProductPlan.objects.create(
            product=self.manual_prod,
            name="سه‌ماهه روی اکانت شما",
            duration_days=90,
            price=Decimal("400000"),
            manual_fulfillment=True,
            requires_customer_input=True,
            customer_input_prompt="آیدی تلگرام خود را وارد کنید:",
        )

        self._loop = asyncio.new_event_loop()
        self._stack = AsyncExitStack()
        self.session = CommercialFinalizationSession()
        self.bot = Bot(token="123456789:ABCdefGHIjklMNOpqrSTUvwxYZ123456789", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self._loop.run_until_complete(self._stack.__aenter__())
        self._stack.push_async_callback(self.session.close)
        self._loop.run_until_complete(self.dispatcher.emit_startup())
        self._stack.push_async_callback(self.dispatcher.emit_shutdown)
        self._uid = 1
        self._mid = 200

    def tearDown(self):
        try:
            self._loop.run_until_complete(self._stack.aclose())
            connections.close_all()
        finally:
            self._loop.close()

    def _user(self, uid: int, name: str = "کاربر", username: str = "shop_u") -> User:
        return User(id=uid, is_bot=False, first_name=name, username=username)

    def _feed(self, update: Update):
        before = len(self.session.methods)
        self._loop.run_until_complete(self.dispatcher.feed_update(self.bot, update))
        return self.session.methods[before:]

    def send_text(self, user: User, text: str):
        self._uid += 1
        self._mid += 1
        entities = None
        if text.startswith("/"):
            entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
        msg = Message(
            message_id=self._mid,
            date=datetime.now(dt_tz.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=text,
            entities=entities,
        )
        return self._feed(Update(update_id=self._uid, message=msg))

    def tap(self, user: User, rendered, label_substr: str, *, msg_id: int = 330):
        markup = rendered.reply_markup
        target_btn = None
        for row in markup.inline_keyboard:
            for b in row:
                if label_substr in b.text:
                    target_btn = b
                    break
            if target_btn:
                break
        if target_btn is None:
            available = [b.text for r in markup.inline_keyboard for b in r]
            self.fail(f"Button containing {label_substr!r} not found in {available}")
        self._uid += 1
        msg = Message(
            message_id=msg_id,
            date=datetime.now(dt_tz.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات"),
            text=getattr(rendered, "text", None) or getattr(rendered, "caption", None) or "menu",
            reply_markup=markup,
        )
        cq = CallbackQuery(
            id=f"cq-{self._uid}",
            from_user=user,
            chat_instance="ci-final",
            message=msg,
            data=target_btn.callback_data,
        )
        return self._feed(Update(update_id=self._uid, callback_query=cq))

    def button_labels(self, rendered) -> list[str]:
        if not rendered.reply_markup:
            return []
        return [b.text for r in rendered.reply_markup.inline_keyboard for b in r]

    def test_shaparak_closed_tab_order_is_auto_reconciled_and_delivered_on_buyer_status_tap(self):
        buyer = self._user(BUYER_ID, "خریدار زیبال")
        # Make only 1 fresh stock unit available so we verify exact delivery
        StockUnit.objects.filter(pk__in=[self.u1.pk, self.u2.pk]).update(status=StockUnit.Status.ARCHIVED)

        home = next(m for m in self.send_text(buyer, "/start") if isinstance(m, SendMessage))
        summary = next(m for m in self.tap(buyer, home, "نتفلیکس") if isinstance(m, EditMessageText))

        with patch(
            "orders.gateways._https_json_post",
            return_value={"result": 100, "trackId": 99887766},
        ):
            invoice = next(
                m for m in self.tap(buyer, summary, "پرداخت آنلاین تومانی") if isinstance(m, EditMessageText)
            )
        self.assertIn("ورود به درگاه پرداخت", " ".join(self.button_labels(invoice)))
        order = Order.objects.get(customer__telegram_id=BUYER_ID)
        self.assertEqual(order.status, Order.Status.PENDING)

        # Buyer paid on Zibal (3,000,000 Rials = 300,000 Toman) and closed their browser tab without hitting /payments/return/!
        # Buyer taps "🔄 بررسی وضعیت سفارش" inside Telegram -> bot auto-reconciles & immediately delivers account!
        with patch(
            "orders.gateways._https_json_post",
            return_value={
                "result": 100,
                "status": 1,
                "trackId": 99887766,
                "orderId": order.number,
                "amount": 3000000,
                "refNumber": "11223344",
            },
        ):
            check_methods = self.tap(buyer, invoice, "🔄 بررسی وضعیت سفارش")

        edited = next(m for m in check_methods if isinstance(m, EditMessageText))
        self.assertIn("✅ پرداخت سفارش تأیید شده است", edited.text)
        delivered_msgs = [m for m in check_methods if isinstance(m, SendMessage) and m.chat_id == BUYER_ID]
        self.assertEqual(len(delivered_msgs), 1)
        self.assertIn("NETFLIX-UNIT-3-SHAPARAK", delivered_msgs[0].text)

    def test_renewal_toggleability_prefill_discount_and_warranty_one_click_replacement_in_bot(self):
        admin_u = self._user(ADMIN_ID, "مدیر کل")
        buyer = self._user(BUYER_ID, "مشتری وفادار", "loyal_buyer")

        # Seed buyer wallet + 1 stock-backed confirmed order (for warranty test) + 1 manual-input order expiring in 2 days (for renewal test)
        self.send_text(buyer, "/start")
        customer = Customer.objects.get(telegram_id=BUYER_ID)
        adjust_customer_credit(customer=customer, amount=Decimal("1000000"), note="شارژ تست", reference="seed-w-1")

        now = timezone.now()
        stock_order = Order.objects.create(
            customer=customer,
            plan=self.stock_plan,
            number="ORD-BOT-WAR-1",
            product_name=self.stock_prod.name,
            plan_name=self.stock_plan.name,
            duration_days=30,
            quantity=1,
            unit_price_snapshot=Decimal("300000"),
            amount=Decimal("300000"),
            unit=TOMAN_UNIT,
            status=Order.Status.CONFIRMED,
            attempt_key="bot-war-1",
            reserved_until=now,
        )
        OrderSettlement.objects.create(order=stock_order, reference="set-war-1", settled_at=now - timedelta(days=2), amount=Decimal("300000"))
        PaymentReceipt.objects.create(
            order=stock_order,
            reported_customer_id=customer.pk,
            reference=f"wallet-order:{stock_order.number}",
            amount=Decimal("300000"),
            unit=stock_order.unit,
            settled_amount=Decimal("300000"),
            settled_unit=stock_order.unit,
            settled_at=now - timedelta(days=2),
            outcome=PaymentReceipt.Outcome.APPLIED,
        )
        self.u1.status = StockUnit.Status.SOLD
        self.u1.order = stock_order
        self.u1.save(update_fields=["status", "order"])
        DeliveryJob.objects.create(
            order=stock_order,
            status=DeliveryJob.Status.DELIVERED,
            attempts=1,
            delivered_at=now - timedelta(days=2),
            telegram_message_id=401,
        )

        expiring_manual_order = Order.objects.create(
            customer=customer,
            plan=self.manual_plan,
            number="ORD-BOT-REN-2",
            product_name=self.manual_prod.name,
            plan_name=self.manual_plan.name,
            duration_days=90,
            quantity=1,
            unit_price_snapshot=Decimal("400000"),
            amount=Decimal("400000"),
            unit=TOMAN_UNIT,
            status=Order.Status.CONFIRMED,
            is_manual_fulfillment=True,
            manual_fulfillment_status=Order.ManualFulfillmentStatus.DELIVERED,
            manual_delivery_note="انجام شد",
            customer_input="@my_saved_tg_account",
            attempt_key="bot-ren-2",
            reserved_until=now - timedelta(days=88),
        )
        Order.objects.filter(pk=expiring_manual_order.pk).update(placed_at=now - timedelta(days=88))
        OrderSettlement.objects.create(
            order=expiring_manual_order,
            reference="set-ren-2",
            settled_at=now - timedelta(days=88),
            amount=Decimal("400000"),
        )

        # 1. By default renewal_purchase_button_enabled=False -> "🔄 تمدید سریع" is HIDDEN in خریدهای من!
        wallet_menu = next(m for m in self.send_text(buyer, "/wallet") if isinstance(m, SendMessage))
        purchases = next(m for m in self.tap(buyer, wallet_menu, "🧾 خریدهای من") if isinstance(m, EditMessageText))
        ren_detail_hidden = next(m for m in self.tap(buyer, purchases, "تلگرام پریمیوم") if isinstance(m, EditMessageText))
        self.assertFalse(any("تمدید سریع" in lbl for lbl in self.button_labels(ren_detail_hidden)))

        # 2. Admin opens /renewals -> enables reminder + enables purchase button + sets 20% renewal discount + triggers reminder run!
        ren_hub = next(m for m in self.send_text(admin_u, "/renewals") if isinstance(m, SendMessage))
        ren_hub = next(m for m in self.tap(admin_u, ren_hub, "روشن‌کردن ارسال خودکار یادآور", msg_id=410) if isinstance(m, EditMessageText))
        ren_hub = next(m for m in self.tap(admin_u, ren_hub, "نمایش دکمهٔ تمدید سریع در «خریدهای من»", msg_id=410) if isinstance(m, EditMessageText))
        disc_prompt = next(m for m in self.tap(admin_u, ren_hub, "تخفیف تمدید", msg_id=410) if isinstance(m, EditMessageText))
        ren_hub = next(m for m in self.send_text(admin_u, "20") if isinstance(m, EditMessageText))
        self.assertIn("۲۰٪", ren_hub.text)

        run_methods = self.tap(admin_u, ren_hub, "بررسی فوری اشتراک‌های در آستانهٔ انقضا", msg_id=410)
        buyer_reminder = next(m for m in run_methods if isinstance(m, SendMessage) and m.chat_id == BUYER_ID)
        self.assertIn("یادآوری پایان اعتبار اشتراک", buyer_reminder.text)
        self.assertIn("۲۰٪ تخفیف ویژهٔ تمدید سریع", buyer_reminder.text)

        # 3. Buyer taps "🔄 تمدید سریع این اشتراک" directly on the reminder push notification!
        # Verify customer_input ("@my_saved_tg_account") is pre-filled AND 20% discount (400,000 -> 320,000) is auto-applied!
        renew_summary = next(
            m for m in self.tap(buyer, buyer_reminder, "🔄 تمدید سریع این اشتراک", msg_id=420)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("@my_saved_tg_account", renew_summary.text)
        self.assertIn("۳۲۰٬۰۰۰ تومان", " ".join(self.button_labels(renew_summary)))

        # 4. Admin turns OFF "دکمهٔ تمدید خریدها" in /features -> button immediately hides again in خریدهای من!
        feat_hub = next(m for m in self.send_text(admin_u, "/features") if isinstance(m, SendMessage))
        feat_hub = next(m for m in self.tap(admin_u, feat_hub, "دکمهٔ تمدید خریدها: نمایش", msg_id=430) if isinstance(m, EditMessageText))
        ren_detail_hidden_again = next(m for m in self.tap(buyer, purchases, "تلگرام پریمیوم") if isinstance(m, EditMessageText))
        self.assertFalse(any("تمدید سریع" in lbl for lbl in self.button_labels(ren_detail_hidden_again)))

        # 5. Warranty Claim & 1-Click Stock Replacement in Bot:
        # Buyer opens stock_order in خریدهای من -> sees "🛡️ گزارش خرابی / درخواست گارانتی اکانت"
        war_order_detail = next(m for m in self.tap(buyer, purchases, "نتفلیکس") if isinstance(m, EditMessageText))
        self.assertIn("تحت پوشش گارانتی", war_order_detail.text)
        war_prompt = next(
            m for m in self.tap(buyer, war_order_detail, "🛡️ گزارش خرابی / درخواست گارانتی اکانت", msg_id=440)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("درخواست گارانتی", war_prompt.text)
        created_ticket_view = next(
            m for m in self.send_text(buyer, "اکانت نتفلیکس لاگین نمی‌شود و خطای پسورد می‌دهد.")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("درخواست گارانتی سفارش", created_ticket_view.text)

        # Admin opens /tickets -> views warranty ticket -> taps 1-click stock replacement -> confirms!
        adm_tickets = next(m for m in self.send_text(admin_u, "/tickets") if isinstance(m, SendMessage))
        adm_tview = next(m for m in self.tap(admin_u, adm_tickets, "درخواست گارانتی", msg_id=450) if isinstance(m, EditMessageText))
        self.assertIn("تحت پوشش گارانتی", adm_tview.text)
        confirm_screen = next(
            m for m in self.tap(admin_u, adm_tview, "🔄 تعویض یک‌کلیکه با اکانت سالم از انبار", msg_id=450)
            if isinstance(m, EditMessageText)
        )
        replace_methods = self.tap(admin_u, confirm_screen, "✅ تأیید تعویض و ارسال فوری اکانت جدید", msg_id=450)

        # Buyer immediately receives BOTH the fresh encrypted account ("NETFLIX-UNIT-2-FRESH") AND ticket reply!
        buyer_deliveries = [m for m in replace_methods if isinstance(m, SendMessage) and m.chat_id == BUYER_ID]
        combined_buyer_texts = "\n".join(m.text for m in buyer_deliveries)
        self.assertIn("NETFLIX-UNIT-2-FRESH", combined_buyer_texts)
        self.assertNotIn("NETFLIX-UNIT-1-BROKEN", combined_buyer_texts)
        self.assertEqual(WarrantyReplacement.objects.filter(order=stock_order).count(), 1)
        self.u1.refresh_from_db()
        self.u2.refresh_from_db()
        self.assertEqual((self.u1.status, self.u2.status), (StockUnit.Status.ARCHIVED, StockUnit.Status.SOLD))

        # Admin toggles "🛡️ گارانتی مشتری" OFF in /features -> warranty button hides immediately for buyers!
        feat_hub2 = next(m for m in self.send_text(admin_u, "/features") if isinstance(m, SendMessage))
        self.tap(admin_u, feat_hub2, "🛡️ گارانتی مشتری: نمایش", msg_id=460)
        war_detail_off = next(m for m in self.tap(buyer, purchases, "نتفلیکس") if isinstance(m, EditMessageText))
        self.assertFalse(any("گارانتی" in lbl for lbl in self.button_labels(war_detail_off)))

    def test_persistent_reply_keyboard_official_commands_sync_and_instant_encrypted_telegram_backup(self):
        admin_u = self._user(ADMIN_ID, "ادمین اصلی")
        buyer = self._user(BUYER_ID, "خریدار کیبورد")

        # 1. Admin enables Persistent Bottom Keyboard in /features AND syncs Official Telegram Commands Menu!
        feat_hub = next(m for m in self.send_text(admin_u, "/features") if isinstance(m, SendMessage))
        feat_hub = next(
            m for m in self.tap(admin_u, feat_hub, "⌨️ کیبورد ثابت پایین ربات: غیرفعال", msg_id=510)
            if isinstance(m, EditMessageText)
        )
        sync_methods = self.tap(admin_u, feat_hub, "🔄 همگام‌سازی فوری Menu", msg_id=510)
        set_cmd_calls = [m for m in sync_methods if isinstance(m, SetMyCommands)]
        # 1 public scope + 1 admin chat scope!
        self.assertEqual(len(set_cmd_calls), 2)

        # Toggling Menu OFF calls DeleteMyCommands!
        feat_after_sync = next(m for m in sync_methods if isinstance(m, EditMessageText))
        off_methods = self.tap(admin_u, feat_after_sync, "📋 فهرست رسمی دستورات Menu: فعال", msg_id=510)
        self.assertTrue(any(isinstance(m, DeleteMyCommands) for m in off_methods))

        # 2. Buyer sends /start -> receives ReplyKeyboardMarkup shortcut bar + inline storefront!
        start_methods = self.send_text(buyer, "/start")
        kb_msgs = [m for m in start_methods if isinstance(m, SendMessage) and isinstance(m.reply_markup, ReplyKeyboardMarkup)]
        self.assertEqual(len(kb_msgs), 1)
        kb_texts = [b.text for row in kb_msgs[0].reply_markup.keyboard for b in row]
        self.assertIn(bot_commands.BTN_STOREFRONT, kb_texts)
        self.assertIn(bot_commands.BTN_ACCOUNT, kb_texts)
        self.assertIn(bot_commands.BTN_PURCHASES, kb_texts)
        self.assertNotIn(bot_commands.BTN_ADMIN, kb_texts)  # Buyer never gets admin shortcut!

        # Admin /start DOES include "⚙️ پنل مدیریت" on the persistent keyboard!
        adm_start = self.send_text(admin_u, "/start")
        adm_kb = next(m for m in adm_start if isinstance(m, SendMessage) and isinstance(m.reply_markup, ReplyKeyboardMarkup))
        adm_kb_texts = [b.text for row in adm_kb.reply_markup.keyboard for b in row]
        self.assertIn(bot_commands.BTN_ADMIN, adm_kb_texts)

        # Buyer taps persistent bottom buttons (e.g. "👤 حساب و کیف‌پول" and "🧾 خریدهای من") -> opens menus directly!
        acc_resp = next(m for m in self.send_text(buyer, bot_commands.BTN_ACCOUNT) if isinstance(m, SendMessage))
        self.assertIn("حساب من", acc_resp.text)
        purch_resp = next(m for m in self.send_text(buyer, bot_commands.BTN_PURCHASES) if isinstance(m, SendMessage))
        self.assertIn("خریدهای من", purch_resp.text)

        # Admin turns Persistent Bottom Keyboard OFF -> buyer's next /start sends ReplyKeyboardRemove!
        feat_hub3 = next(m for m in self.send_text(admin_u, "/features") if isinstance(m, SendMessage))
        self.tap(admin_u, feat_hub3, "⌨️ کیبورد ثابت پایین ربات: فعال", msg_id=520)
        buyer_start_after_off = self.send_text(buyer, "/start")
        self.assertTrue(
            any(isinstance(m, SendMessage) and isinstance(m.reply_markup, ReplyKeyboardRemove) for m in buyer_start_after_off)
        )

        # 3. Admin opens /backup -> taps "📥 دریافت فوری فایل بکاپ دیتابیس در همین گفت‌وگو" -> receives encrypted .json.gz.enc!
        bak_hub = next(m for m in self.send_text(admin_u, "/backup") if isinstance(m, SendMessage))
        self.assertIn("وضعیت سلامت فروشگاه", bak_hub.text)
        before_docs = len(self.session.uploaded_documents)
        self.tap(admin_u, bak_hub, "📥 دریافت فوری فایل بکاپ دیتابیس", msg_id=530)
        self.assertEqual(len(self.session.uploaded_documents), before_docs + 1)
        fname, raw_enc_bytes, caption = self.session.uploaded_documents[-1]
        self.assertTrue(fname.endswith(".json.gz.enc"))
        self.assertIn("فایل پشتیبان دیتابیس فروشگاه", caption)
        decrypted_json = json.loads(gzip.decompress(decrypt_backup_bytes(raw_enc_bytes)).decode("utf-8"))
        self.assertEqual(decrypted_json["format"], "agy-digital-shop-backup-v1")
        self.assertGreater(decrypted_json["total_records"], 0)
