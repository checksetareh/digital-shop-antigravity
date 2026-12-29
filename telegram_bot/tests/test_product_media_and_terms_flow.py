"""End-to-end Telegram bot tests for optional Product Banner Photo rendering and Pre-Purchase Account Terms Checkbox."""

import asyncio
import base64
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
import shutil
import tempfile

from PIL import Image
from aiogram import Bot
from aiogram.methods import DeleteMessage, EditMessageCaption, EditMessageText, SendMessage, SendPhoto
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    PhotoSize,
    Update,
    User,
)
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import connections
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.models import Customer, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit
from telegram_bot import handlers
from telegram_bot.tests.test_phone_verification_flow import PhoneVerificationRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"b" * 32).decode("ascii")
ADMIN_ID = 944400001
BUYER_ID = 844400002


class ProductMediaRecordingSession(PhoneVerificationRecordingSession):
    """Supports SendPhoto (file_id, URL, or BufferedInputFile), EditMessageCaption, and DeleteMessage."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, DeleteMessage):
            self.methods.append(method)
            return True
        if isinstance(method, SendPhoto):
            self.methods.append(method)
            fid = (
                f"uploaded_fid_{len(self.methods)}"
                if isinstance(method.photo, BufferedInputFile)
                else str(method.photo)
            )
            return Message(
                message_id=700 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="ربات آزمایشی"),
                photo=[
                    PhotoSize(
                        file_id=fid,
                        file_unique_id=f"uniq_{len(self.methods)}",
                        width=800,
                        height=450,
                    )
                ],
                caption=method.caption or "",
                reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
            ).as_(bot)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramProductMediaAndTermsFlowTests(TransactionTestCase):
    def setUp(self):
        self._tmp_media = tempfile.mkdtemp(prefix="shop_bot_media_")
        self.addCleanup(lambda: shutil.rmtree(self._tmp_media, ignore_errors=True))
        self._media_override = override_settings(MEDIA_ROOT=self._tmp_media)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه تست رسانه و قوانین",
            store_credit_enabled=True,
            forced_join_enabled=False,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3",
        )
        PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=False,
            zarinpal_enabled=False,
            stars_enabled=False,
            card_to_card_enabled=False,
        )

        cat = Category.objects.create(name="اشتراک ویژه", slug="bot-media-cat")

        # 1. Normal product (no banner, no terms acceptance) -> zero friction!
        self.normal_prod = Product.objects.create(
            category=cat,
            name="لایسنس ویندوز (عادی)",
            slug="win-normal",
            require_terms_acceptance=False,
        )
        self.normal_plan = ProductPlan.objects.create(
            product=self.normal_prod,
            name="دائمی",
            duration_days=365,
            price=Decimal(100_000),
        )
        create_stock_unit(plan=self.normal_plan, kind=StockUnit.Kind.CODE, payload="WIN-KEY-01")

        # 2. Sensitive shared account product (admin will configure banner & terms live via /stock in Telegram!)
        self.shared_prod = Product.objects.create(
            category=cat,
            name="اکانت اشتراکی ChatGPT Plus",
            slug="gpt-shared-sens",
            require_terms_acceptance=False,
        )
        self.shared_plan = ProductPlan.objects.create(
            product=self.shared_prod,
            name="۳۰ روزه اشتراکی",
            duration_days=30,
            price=Decimal(250_000),
        )
        create_stock_unit(plan=self.shared_plan, kind=StockUnit.Kind.CODE, payload="GPT-SHARED-01")
        create_stock_unit(plan=self.shared_plan, kind=StockUnit.Kind.CODE, payload="GPT-SHARED-02")

        self.buyer = Customer.objects.create(telegram_id=BUYER_ID, display_name="خریدار تست", username="buyer_m")
        admin_actor = get_user_model().objects.create_superuser("bot_media_adm", "bm@example.com", "pass123456")
        adjust_customer_credit(
            customer=self.buyer,
            amount=Decimal(900_000),
            actor=admin_actor,
            note="شارژ کیف‌پول تست",
            reference="seed-bot-media-wallet",
        )
        self._seq = 200

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    async def _db(self, fn, *args, **kwargs):
        def _run():
            try:
                return fn(*args, **kwargs)
            finally:
                connections.close_all()

        return await asyncio.to_thread(_run)

    def _user(self, uid: int) -> User:
        return User(id=uid, is_bot=False, first_name="ادمین" if uid == ADMIN_ID else "خریدار")

    def _find_cb(self, markup, substring: str) -> str:
        for row in markup.inline_keyboard:
            for btn in row:
                if substring in (btn.text or "") and btn.callback_data:
                    return btn.callback_data
        raise AssertionError(
            f"Button containing {substring!r} not found in {[b.text for r in markup.inline_keyboard for b in r]}"
        )

    def _has_btn(self, markup, substring: str) -> bool:
        return any(substring in (btn.text or "") for row in markup.inline_keyboard for btn in row)

    async def _send_cmd(self, dp, bot, uid: int, cmd: str):
        entities = [MessageEntity(type="bot_command", offset=0, length=len(cmd.split()[0]))]
        msg = Message(
            message_id=self._next_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid),
            text=cmd,
            entities=entities,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), message=msg))

    async def _send_text(self, dp, bot, uid: int, text: str):
        msg = Message(
            message_id=self._next_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid),
            text=text,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), message=msg))

    async def _send_photo(self, dp, bot, uid: int, file_id: str):
        msg = Message(
            message_id=self._next_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid),
            photo=[PhotoSize(file_id=file_id, file_unique_id="adm_p_uniq", width=1024, height=576)],
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), message=msg))

    async def _tap(self, dp, bot, uid: int, msg_id: int, markup, data: str, *, is_photo: bool = False, text: str = "منو"):
        extra = (
            {
                "photo": [PhotoSize(file_id="cur_photo", file_unique_id="cur_u", width=800, height=450)],
                "caption": text,
            }
            if is_photo
            else {"text": text}
        )
        bot_msg = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=User(id=bot.id, is_bot=True, first_name="Bot"),
            reply_markup=markup,
            **extra,
        )
        cq = CallbackQuery(
            id=f"cq-{self._next_id()}",
            from_user=self._user(uid),
            chat_instance=f"ci-{uid}",
            message=bot_msg,
            data=data,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), callback_query=cq))

    def test_optional_normal_product_vs_banner_and_terms_checkbox_product_end_to_end(self):
        rules_text = "تغییر رمز یا پروفایل اکانت اشتراکی باعث ابطال فوری گارانتی می‌شود."
        banner_fid = "AgACAgQAAxkBAAIB_PRODUCT_BANNER_001"

        async def scenario():
            session = ProductMediaRecordingSession()
            bot = Bot(token="12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
            dp = handlers.create_dispatcher()
            async with AsyncExitStack() as stack:
                stack.push_async_callback(session.close)
                await dp.emit_startup()
                stack.push_async_callback(dp.emit_shutdown)

                # PART A: Normal product has NO banner and NO terms checkbox -> direct payment button!
                await self._send_cmd(dp, bot, BUYER_ID, "/start")
                home_msg = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                buyer_msg_id = 501

                normal_cb = self._find_cb(home_msg.reply_markup, "لایسنس ویندوز")
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, home_msg.reply_markup, normal_cb, text=home_msg.text)
                normal_summary = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertFalse(self._has_btn(normal_summary.reply_markup, "قوانین"))
                self.assertTrue(self._has_btn(normal_summary.reply_markup, "پرداخت با کیف‌پول"))

                # Return Home
                home_cb = self._find_cb(normal_summary.reply_markup, "خانه")
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, normal_summary.reply_markup, home_cb, text=normal_summary.text)
                home_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]

                # PART B: Admin configures Photo Banner + Pre-Purchase Account Terms on shared_prod via /stock
                await self._send_cmd(dp, bot, ADMIN_ID, "/stock")
                adm_hub = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID][-1]
                adm_msg_id = 601
                plan_cb = self._find_cb(adm_hub.reply_markup, "ChatGPT")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_hub.reply_markup, plan_cb)
                adm_plan = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]

                media_terms_cb = self._find_cb(adm_plan.reply_markup, "تصویر بنر و قوانین")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_plan.reply_markup, media_terms_cb)
                adm_pmt = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]

                # Upload banner photo directly in Telegram
                ask_bn_cb = self._find_cb(adm_pmt.reply_markup, "ارسال عکس یا لینک بنر")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_pmt.reply_markup, ask_bn_cb)
                await self._send_photo(dp, bot, ADMIN_ID, banner_fid)
                adm_after_bn = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                self.assertIn("تصویر/بنر اختصاصی محصول با موفقیت", adm_after_bn.text)

                # Set pre-purchase account terms
                ask_tr_cb = self._find_cb(adm_after_bn.reply_markup, "ثبت / ویرایش متن قوانین")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_after_bn.reply_markup, ask_tr_cb)
                await self._send_text(dp, bot, ADMIN_ID, rules_text)
                adm_after_tr = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                self.assertIn("تأیید پیش از خرید برای این محصول فعال شد", adm_after_tr.text)

                # PART C: Buyer opens shared_prod -> receives Photo Banner + Terms Checkbox (payment buttons hidden!)
                shared_cb = self._find_cb(home_edit.reply_markup, "ChatGPT")
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, home_edit.reply_markup, shared_cb, text=home_edit.text)

                photo_sends = [m for m in session.methods if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID]
                self.assertEqual(len(photo_sends), 1)
                banner_msg = photo_sends[-1]
                self.assertEqual(banner_msg.photo, banner_fid)
                self.assertIn(rules_text, banner_msg.caption)
                self.assertTrue(self._has_btn(banner_msg.reply_markup, "⬜ قوانین استفاده از اکانت را خواندم و می‌پذیرم"))
                self.assertFalse(self._has_btn(banner_msg.reply_markup, "پرداخت با کیف‌پول"))

                # Old text home message was cleanly deleted during Text -> Photo transition
                deletes = [m for m in session.methods if isinstance(m, DeleteMessage) and int(m.chat_id) == BUYER_ID]
                self.assertTrue(any(int(d.message_id) == buyer_msg_id for d in deletes))

                # Compute the message_id assigned by ProductMediaRecordingSession to banner_msg
                photo_msg_id = 700 + session.methods.index(banner_msg) + 1

                # Buyer ticks the terms checkbox -> Photo -> Photo in-place EditMessageCaption reveals payment button!
                accept_cb = self._find_cb(banner_msg.reply_markup, "قوانین استفاده از اکانت را خواندم")
                await self._tap(
                    dp,
                    bot,
                    BUYER_ID,
                    photo_msg_id,
                    banner_msg.reply_markup,
                    accept_cb,
                    is_photo=True,
                    text=banner_msg.caption,
                )
                cap_edits = [m for m in session.methods if isinstance(m, EditMessageCaption) and int(m.chat_id) == BUYER_ID]
                self.assertEqual(len(cap_edits), 1)
                accepted_view = cap_edits[-1]
                self.assertIn("✅ قوانین استفاده از اکانت تأیید شد", accepted_view.caption)
                self.assertTrue(self._has_btn(accepted_view.reply_markup, "پرداخت با کیف‌پول"))

                # Buyer pays with wallet -> Photo -> Text confirmation screen -> confirms purchase!
                wallet_ask_cb = self._find_cb(accepted_view.reply_markup, "پرداخت با کیف‌پول")
                await self._tap(
                    dp,
                    bot,
                    BUYER_ID,
                    photo_msg_id,
                    accepted_view.reply_markup,
                    wallet_ask_cb,
                    is_photo=True,
                    text=accepted_view.caption,
                )
                confirm_send = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                confirm_msg_id = 100  # default message_id returned by base RecordingSession for SendMessage
                self.assertIn("تأیید خرید با کیف‌پول", confirm_send.text)

                wallet_pay_cb = self._find_cb(confirm_send.reply_markup, "تأیید و پرداخت")
                await self._tap(
                    dp,
                    bot,
                    BUYER_ID,
                    confirm_msg_id,
                    confirm_send.reply_markup,
                    wallet_pay_cb,
                    text=confirm_send.text,
                )
                receipt_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("خرید با کیف‌پول انجام شد", receipt_edit.text)

                # Verify immutable Order snapshot in PostgreSQL
                order = await self._db(lambda: Order.objects.order_by("-pk").first())
                self.assertIsNotNone(order)
                self.assertEqual(order.status, Order.Status.CONFIRMED)
                self.assertEqual(order.accepted_terms_snapshot, rules_text)
                self.assertIsNotNone(order.terms_accepted_at)

                # PART D: Admin disables terms requirement with 1 click -> buyer no longer sees checkbox!
                toggle_tr_cb = self._find_cb(adm_after_tr.reply_markup, "الزام تأیید قوانین پیش از خرید: فعال")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_after_tr.reply_markup, toggle_tr_cb)
                adm_disabled = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                self.assertIn("غیرفعال شد", adm_disabled.text)

                await self._send_cmd(dp, bot, BUYER_ID, "/start")
                home2 = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                shared_cb2 = self._find_cb(home2.reply_markup, "ChatGPT")
                await self._tap(dp, bot, BUYER_ID, 550, home2.reply_markup, shared_cb2, text=home2.text)
                banner_msg2 = [m for m in session.methods if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID][-1]
                self.assertFalse(self._has_btn(banner_msg2.reply_markup, "قوانین"))
                self.assertTrue(self._has_btn(banner_msg2.reply_markup, "پرداخت با کیف‌پول"))

        asyncio.run(scenario())

    def test_web_uploaded_banner_image_sends_buffered_file_then_reuses_cached_telegram_file_id(self):
        buf = BytesIO()
        Image.new("RGB", (80, 40), color=(16, 163, 127)).save(buf, format="PNG")
        self.normal_prod.banner_image.save("web_banner.png", ContentFile(buf.getvalue()), save=True)

        async def scenario():
            session = ProductMediaRecordingSession()
            bot = Bot(token="12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
            dp = handlers.create_dispatcher()
            async with AsyncExitStack() as stack:
                stack.push_async_callback(session.close)
                await dp.emit_startup()
                stack.push_async_callback(dp.emit_shutdown)

                await self._send_cmd(dp, bot, BUYER_ID, "/start")
                home1 = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                cb1 = self._find_cb(home1.reply_markup, "لایسنس ویندوز")
                await self._tap(dp, bot, BUYER_ID, 801, home1.reply_markup, cb1, text=home1.text)

                first_photo = [m for m in session.methods if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIsInstance(first_photo.photo, BufferedInputFile)

                # Second open reuses cached Telegram file_id instead of re-uploading disk bytes!
                await self._send_cmd(dp, bot, BUYER_ID, "/start")
                home2 = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                cb2 = self._find_cb(home2.reply_markup, "لایسنس ویندوز")
                await self._tap(dp, bot, BUYER_ID, 802, home2.reply_markup, cb2, text=home2.text)

                second_photo = [m for m in session.methods if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIsInstance(second_photo.photo, str)
                self.assertTrue(second_photo.photo.startswith("uploaded_fid_"))

        asyncio.run(scenario())
