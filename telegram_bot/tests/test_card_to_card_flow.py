"""End-to-end Telegram bot tests for Card-to-Card (کارت‌به‌کارت) receipt upload (photo & text), /cards admin, and 1-click review."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import EditMessageCaption, EditMessageText, SendDocument, SendMessage, SendPhoto
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, PhotoSize, Update, User
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.models import (
    AdminAlertSettings,
    CardToCardSubmission,
    Customer,
    DestinationBankCard,
    Order,
    PaymentGatewaySettings,
    WalletTopUp,
)
from orders.wallet import confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"k" * 32).decode("ascii")
ADMIN_ID = 989898989
BUYER_ID = 878787878
ALERT_GROUP_ID = -1009988776655


class C2CCapableRecordingSession(ForcedJoinRecordingSession):
    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendPhoto):
            self.methods.append(method)
            return Message(
                message_id=700 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="ربات آزمایشی"),
                photo=[
                    PhotoSize(
                        file_id=str(method.photo),
                        file_unique_id="uniq_" + str(len(self.methods)),
                        width=800,
                        height=1200,
                    )
                ],
                caption=method.caption or "",
                reply_markup=method.reply_markup,
            ).as_(bot)
        if isinstance(method, EditMessageCaption):
            self.methods.append(method)
            return Message(
                message_id=int(method.message_id),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="ربات آزمایشی"),
                caption=method.caption or "",
                reply_markup=method.reply_markup,
            ).as_(bot)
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
class TelegramCardToCardFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه تست کارت‌به‌کارت",
            store_credit_enabled=True,
            forced_join_enabled=False,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3, 5",
            bulk_custom_quantity_enabled=True,
            bulk_max_quantity=20,
        )
        # Complete Shaparak + Stars outage: ALL online gateways disabled!
        PaymentGatewaySettings.objects.create(
            zibal_enabled=False,
            zarinpal_enabled=False,
            stars_enabled=False,
            card_to_card_enabled=False,
        )
        AdminAlertSettings.objects.create(
            enabled=True,
            target_chat_id=ALERT_GROUP_ID,
            target_chat_title="گروه مدیریت فروشگاه",
            notify_successful_purchase=True,
            notify_wallet_topup=True,
            notify_low_stock=False,
        )

        cat = Category.objects.create(name="لایسنس نرم‌افزار", slug="c2c-soft")
        self.prod = Product.objects.create(category=cat, name="اشتراک جت‌برینز", slug="c2c-jetbrains")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="یک‌ماهه",
            duration_days=30,
            price=Decimal(150_000),
            activation_guide="کد لایسنس را در JetBrains Account وارد کنید.",
        )
        for idx in range(1, 7):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"JB-LIC-{idx:02d}")

        self.buyer_db = Customer.objects.create(
            telegram_id=BUYER_ID,
            display_name="نیما خریدار",
            username="nima_c2c",
        )
        self.admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر", username="c2c_admin")
        self.buyer_user = User(id=BUYER_ID, is_bot=False, first_name="نیما", username="nima_c2c")

        self.session = C2CCapableRecordingSession()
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

    def send_photo_receipt(self, user: User, file_id: str, caption: str = ""):
        msg = Message(
            message_id=self.update_id + 80,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            photo=[
                PhotoSize(file_id=file_id + "_thumb", file_unique_id="u1", width=320, height=480),
                PhotoSize(file_id=file_id, file_unique_id="u2", width=1080, height=1920),
            ],
            caption=caption or None,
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
            text=getattr(menu, "text", None) or "منو",
            reply_markup=menu.reply_markup,
        )
        query = CallbackQuery(
            id=f"c2c-q-{self.update_id + 1}",
            from_user=user,
            chat_instance="c2c-ci",
            message=message,
            data=button.callback_data,
        )
        return self.feed(callback_query=query)

    def tap_on_photo(self, user: User, send_photo_call: SendPhoto, label: str, *, msg_id: int = 701):
        matches = [
            b
            for row in send_photo_call.reply_markup.inline_keyboard
            for b in row
            if label in b.text
        ]
        self.assertEqual(len(matches), 1, label)
        button = matches[0]
        photo_message = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            photo=[PhotoSize(file_id=str(send_photo_call.photo), file_unique_id="up1", width=800, height=1200)],
            caption=send_photo_call.caption or "",
            reply_markup=send_photo_call.reply_markup,
        )
        query = CallbackQuery(
            id=f"c2c-pq-{self.update_id + 1}",
            from_user=user,
            chat_instance="c2c-pci",
            message=photo_message,
            data=button.callback_data,
        )
        return self.feed(callback_query=query)

    def test_admin_adds_card_via_cards_command_buyer_uploads_photo_admin_1_click_approves_bulk_order(self):
        # Non-admin denied /cards
        denied = self.send_command(self.buyer_user, "/cards")
        self.assertIn("مجوز دسترسی", denied[-1].text)

        # 1. Admin opens /cards, adds a bank card, and enables Card-to-Card live in Telegram!
        [cards_hub] = self.send_command(self.admin_user, "/cards")
        add_prompt = [m for m in self.tap(self.admin_user, cards_hub, "➕ افزودن کارت جدید", msg_id=200) if isinstance(m, EditMessageText)][-1]
        self.assertIn("شماره کارت ۱۶ رقمی", add_prompt.text)

        card_added_edits = [
            m
            for m in self.send_text(
                self.admin_user,
                "۶۱۰۴-۳۳۷۸-۱۲۳۴-۵۶۷۸ | بانک ملت | علی رضایی | ۱۰,۰۰۰,۰۰۰",
            )
            if isinstance(m, EditMessageText)
        ]
        card_detail = card_added_edits[-1]
        self.assertIn("6104-3378-1234-5678", card_detail.text)
        self.assertIn("۱۰٬۰۰۰٬۰۰۰ تومان", card_detail.text)
        self.assertEqual(DestinationBankCard.objects.active().count(), 1)

        back_hub = [m for m in self.tap(self.admin_user, card_detail, "💳 پنل کارت‌به‌کارت", msg_id=200) if isinstance(m, EditMessageText)][-1]
        enabled_hub = [m for m in self.tap(self.admin_user, back_hub, "کارت‌به‌کارت: غیرفعال", msg_id=200) if isinstance(m, EditMessageText)][-1]
        self.assertIn("🟢 فعال", enabled_hub.text)

        # 2. Buyer opens storefront while Zibal, Zarinpal, and Stars are all OFF, selects 3x quantity, and pays via Card-to-Card!
        [home] = self.send_command(self.buyer_user, "/start")
        plan_menu = [m for m in self.tap(self.buyer_user, home, "اشتراک جت‌برینز", msg_id=300) if isinstance(m, EditMessageText)][-1]
        qty3_menu = [m for m in self.tap(self.buyer_user, plan_menu, "۳ عدد", msg_id=300) if isinstance(m, EditMessageText)][-1]
        self.assertIn("💳 پرداخت کارت‌به‌کارت (۴۵۰٬۰۰۰ تومان)", [b.text for b in self.buttons(qty3_menu)])

        c2c_invoice = [m for m in self.tap(self.buyer_user, qty3_menu, "💳 پرداخت کارت‌به‌کارت", msg_id=300) if isinstance(m, EditMessageText)][-1]
        self.assertIn("6104337812345678", c2c_invoice.text)
        self.assertIn("بانک ملت", c2c_invoice.text)
        self.assertIn("۴۵۰٬۰۰۰ تومان", c2c_invoice.text)
        self.assertTrue(any(e.type == "code" for e in (c2c_invoice.entities or [])))

        # 3. Buyer uploads a receipt photo with caption!
        upload_calls = self.send_photo_receipt(
            self.buyer_user,
            "AgACAgQAAxkBAAIC_RECEIPT_PHOTO_ID",
            caption="کد پیگیری ۴۴۵۵۶۶۷۷",
        )
        buyer_edit = [m for m in upload_calls if isinstance(m, EditMessageText)][-1]
        self.assertIn("در صف تأیید است", buyer_edit.text)

        # Admin immediately receives a SendPhoto with 1-click Approve & Reject buttons right under the receipt photo!
        admin_photos = [m for m in upload_calls if isinstance(m, SendPhoto) and int(m.chat_id) == ADMIN_ID]
        self.assertEqual(len(admin_photos), 1)
        admin_photo = admin_photos[0]
        self.assertEqual(admin_photo.photo, "AgACAgQAAxkBAAIC_RECEIPT_PHOTO_ID")
        self.assertIn("۴۵۰٬۰۰۰ تومان", admin_photo.caption)
        self.assertIn("44556677", admin_photo.caption)

        # 4. Admin taps "✅ تأیید آنی پرداخت" right on the photo message!
        approve_calls = self.tap_on_photo(self.admin_user, admin_photo, "✅ تأیید آنی پرداخت", msg_id=701)

        # Photo caption updates to approved:
        caption_edits = [m for m in approve_calls if isinstance(m, EditMessageCaption)]
        self.assertEqual(len(caption_edits), 1)
        self.assertIn("تأیید و تکمیل شد", caption_edits[0].caption)

        # Buyer immediately receives confirmation SendMessage AND the bulk .txt SendDocument with all 3 license codes!
        buyer_msgs = [m for m in approve_calls if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID]
        self.assertTrue(any("پرداخت کارت‌به‌کارت شما تأیید شد" in m.text for m in buyer_msgs))

        buyer_docs = [m for m in approve_calls if isinstance(m, SendDocument) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(buyer_docs), 1)
        txt_body = buyer_docs[0].document.data.decode("utf-8")
        self.assertIn("JB-LIC-01", txt_body)
        self.assertIn("JB-LIC-02", txt_body)
        self.assertIn("JB-LIC-03", txt_body)

        # Group alert fired with Card-to-Card payment label:
        group_alerts = [m for m in approve_calls if isinstance(m, SendMessage) and int(m.chat_id) == ALERT_GROUP_ID]
        self.assertEqual(len(group_alerts), 1)
        self.assertIn("کارت‌به‌کارت بانکی", group_alerts[0].text)

        sub = CardToCardSubmission.objects.get()
        self.assertEqual(sub.status, CardToCardSubmission.Status.APPROVED)
        self.assertEqual(sub.order.status, Order.Status.CONFIRMED)
        self.assertEqual(StockUnit.objects.filter(order=sub.order, status=StockUnit.Status.SOLD).count(), 3)

    def test_wallet_topup_c2c_tracking_code_approve_and_photo_order_reject_with_reason(self):
        DestinationBankCard.objects.create(
            bank_name="بانک سامان",
            card_number="6219861099998888",
            holder_name="خزانه فروشگاه",
            is_active=True,
        )
        PaymentGatewaySettings.objects.filter(pk=1).update(card_to_card_enabled=True)

        # 1. Buyer opens /wallet while all online gateways are OFF -> "➕ شارژ کیف‌پول" is active via Card-to-Card!
        [account_menu] = self.send_command(self.buyer_user, "/wallet")
        amt_picker = [m for m in self.tap(self.buyer_user, account_menu, "➕ شارژ کیف‌پول", msg_id=400) if isinstance(m, EditMessageText)][-1]
        chan_menu = [m for m in self.tap(self.buyer_user, amt_picker, "۱۰۰٬۰۰۰ تومان", msg_id=400) if isinstance(m, EditMessageText)][-1]
        c2c_topup_inv = [m for m in self.tap(self.buyer_user, chan_menu, "💳 کارت‌به‌کارت بانکی", msg_id=400) if isinstance(m, EditMessageText)][-1]
        self.assertIn("6219861099998888", c2c_topup_inv.text)

        # Buyer sends text tracking code:
        submit_calls = self.send_text(self.buyer_user, "شماره مرجع ۸۸۷۷۶۶۵۵۴۴ ساعت ۱۴:۲۰")
        admin_pushes = [m for m in submit_calls if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID]
        self.assertEqual(len(admin_pushes), 1)
        self.assertIn("شارژ کیف‌پول", admin_pushes[0].text)

        # Admin 1-click approves the wallet top-up text notification:
        topup_ok_calls = self.tap(self.admin_user, admin_pushes[0], "✅ تأیید آنی پرداخت", msg_id=450)
        self.assertEqual(confirmed_toman_balance(self.buyer_db.pk), Decimal(100_000))
        buyer_topup_notifs = [m for m in topup_ok_calls if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID]
        self.assertTrue(any("۱۰۰٬۰۰۰ تومان" in m.text and "شارژ کیف‌پول شما تأیید شد" in m.text for m in buyer_topup_notifs))
        self.assertEqual(WalletTopUp.objects.get().status, WalletTopUp.Status.CONFIRMED)

        # 2. Buyer starts an order via C2C, uploads a blurry receipt photo -> Admin taps "❌ رد با ذکر علت" on the photo!
        avail_before = StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count()
        [home] = self.send_command(self.buyer_user, "/start")
        plan_menu = [m for m in self.tap(self.buyer_user, home, "اشتراک جت‌برینز", msg_id=500) if isinstance(m, EditMessageText)][-1]
        c2c_ord_inv = [m for m in self.tap(self.buyer_user, plan_menu, "💳 پرداخت کارت‌به‌کارت", msg_id=500) if isinstance(m, EditMessageText)][-1]
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), avail_before - 1)

        ord_upload_calls = self.send_photo_receipt(self.buyer_user, "AgACAgQAAxkB_BLURRY_PHOTO")
        admin_ord_photo = [m for m in ord_upload_calls if isinstance(m, SendPhoto) and int(m.chat_id) == ADMIN_ID][-1]

        # Admin taps "❌ رد با ذکر علت" on the photo push message -> bot asks for rejection reason:
        reject_ask_calls = self.tap_on_photo(self.admin_user, admin_ord_photo, "❌ رد با ذکر علت", msg_id=710)
        prompt_msgs = [m for m in reject_ask_calls if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID]
        self.assertEqual(len(prompt_msgs), 1)
        self.assertIn("علت رد پرداخت", prompt_msgs[0].text)

        # Admin types the rejection reason:
        reason_calls = self.send_text(self.admin_user, "تصویر رسید ناخوانا است و مبلغ واریزی مشخص نیست.")

        # Original photo caption is updated to rejected, stock is immediately released, and buyer receives exact reason!
        photo_caption_updates = [m for m in reason_calls if isinstance(m, EditMessageCaption)]
        self.assertEqual(len(photo_caption_updates), 1)
        self.assertIn("رد شد", photo_caption_updates[0].caption)

        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), avail_before)
        buyer_rej_msgs = [m for m in reason_calls if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(buyer_rej_msgs), 1)
        self.assertIn("تصویر رسید ناخوانا است", buyer_rej_msgs[0].text)
