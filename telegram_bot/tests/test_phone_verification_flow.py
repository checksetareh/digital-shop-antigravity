"""End-to-end Telegram bot tests for Anti-Fraud Iranian Mobile Phone Verification (Share Contact + /phone + /users)."""

import asyncio
import base64
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    Contact,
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

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.card_to_card import create_destination_bank_card
from orders.models import CardToCardSubmission, Customer, Order, PaymentGatewaySettings
from telegram_bot import handlers
from telegram_bot.tests.test_card_to_card_flow import C2CCapableRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"v" * 32).decode("ascii")
ADMIN_ID = 955500001
BUYER_ID = 855500002


class PhoneVerificationRecordingSession(C2CCapableRecordingSession):
    """Emulates Telegram Bot API returning `Message(reply_markup=None)` when `SendMessage` carries ReplyKeyboardMarkup/Remove."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage) and method.reply_markup is not None and not isinstance(
            method.reply_markup, InlineKeyboardMarkup
        ):
            self.methods.append(method)
            return Message(
                message_id=800 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="ربات آزمایشی"),
                text=method.text or "",
                reply_markup=None,
            ).as_(bot)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramPhoneVerificationFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه تست احراز موبایل",
            store_credit_enabled=True,
            forced_join_enabled=False,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3, 5",
        )
        PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=False,
            zarinpal_enabled=False,
            stars_enabled=False,
            card_to_card_enabled=True,
            phone_verification_enabled=False,
            phone_verification_iran_only=True,
            phone_verification_scope=PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR,
            phone_verification_min_toman=Decimal(0),
        )
        create_destination_bank_card(
            card_number="6219861012345678",
            bank_name="بانک سامان",
            holder_name="فروشگاه دیجیتال",
            daily_limit_toman=0,
        )
        cat = Category.objects.create(name="اشتراک پریمیوم", slug="pv-bot-cat")
        self.prod = Product.objects.create(category=cat, name="اکانت Claude Pro", slug="pv-bot-claude")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="۳۰ روزه",
            duration_days=30,
            price=Decimal(320_000),
        )
        for idx in range(1, 5):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"CLAUDE-PV-{idx:02d}")

        self._seq = 100

    async def _db(self, fn, *args, **kwargs):
        def _run():
            try:
                return fn(*args, **kwargs)
            finally:
                connections.close_all()

        return await asyncio.to_thread(_run)

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def _user(self, uid: int, name: str = "کاربر تست", username: str = "test_user") -> User:
        return User(id=uid, is_bot=False, first_name=name, username=username)

    def _find_cb(self, markup, substring: str) -> str:
        for row in markup.inline_keyboard:
            for btn in row:
                if substring in (btn.text or "") and btn.callback_data:
                    return btn.callback_data
        raise AssertionError(
            f"Button containing {substring!r} not found in {[b.text for r in markup.inline_keyboard for b in r]}"
        )

    async def _send_cmd(self, dp, bot, uid: int, cmd: str):
        entities = [MessageEntity(type="bot_command", offset=0, length=len(cmd.split()[0]))]
        msg = Message(
            message_id=self._next_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid, "ادمین" if uid == ADMIN_ID else "خریدار"),
            text=cmd,
            entities=entities,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), message=msg))

    async def _send_text(self, dp, bot, uid: int, text: str):
        msg = Message(
            message_id=self._next_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid, "ادمین" if uid == ADMIN_ID else "خریدار"),
            text=text,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), message=msg))

    async def _send_contact(
        self,
        dp,
        bot,
        uid: int,
        *,
        phone_number: str,
        contact_user_id: int | None,
        forwarded: bool = False,
    ):
        extra = {}
        if forwarded:
            extra["forward_date"] = datetime.now(timezone.utc)
            extra["forward_sender_name"] = "Other Person"
        msg = Message(
            message_id=self._next_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid, "خریدار"),
            contact=Contact(
                phone_number=phone_number,
                first_name="خریدار",
                user_id=contact_user_id,
            ),
            **extra,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), message=msg))

    async def _tap(self, dp, bot, uid: int, msg_id: int, markup, data: str, text: str = "منو"):
        bot_msg = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=User(id=bot.id, is_bot=True, first_name="Bot"),
            text=text,
            reply_markup=markup,
        )
        cq = CallbackQuery(
            id=f"cq-{self._next_id()}",
            from_user=self._user(uid, "ادمین" if uid == ADMIN_ID else "خریدار"),
            chat_instance=f"ci-{uid}",
            message=bot_msg,
            data=data,
        )
        await dp.feed_update(bot, Update(update_id=self._next_id(), callback_query=cq))

    def test_end_to_end_admin_phone_config_anti_spoofing_share_contact_and_auto_checkout_resume(self):
        async def scenario():
            session = PhoneVerificationRecordingSession()
            bot = Bot(token="12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
            dp = handlers.create_dispatcher()
            async with AsyncExitStack() as stack:
                stack.push_async_callback(session.close)
                await dp.emit_startup()
                stack.push_async_callback(dp.emit_shutdown)

                # 1. Admin opens /phone and enables anti-fraud Iranian mobile verification + sets min_toman = 100,000
                await self._send_cmd(dp, bot, ADMIN_ID, "/phone")
                adm_send = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID][-1]
                adm_msg_id = 501
                self.assertIn("تنظیمات احراز هویت شماره موبایل", adm_send.text)

                enable_cb = self._find_cb(adm_send.reply_markup, "احراز موبایل پیش از پرداخت: غیرفعال")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_send.reply_markup, enable_cb)
                adm_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                self.assertIn("فعال شد", adm_edit.text)

                min_cb = self._find_cb(adm_edit.reply_markup, "حداقل مبلغ")
                await self._tap(dp, bot, ADMIN_ID, adm_msg_id, adm_edit.reply_markup, min_cb)
                adm_min_prompt = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                await self._send_text(dp, bot, ADMIN_ID, "100000")
                adm_after_min = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                self.assertIn("۱۰۰٬۰۰۰", adm_after_min.text)

                gw = await self._db(PaymentGatewaySettings.objects.get, pk=1)
                self.assertTrue(gw.phone_verification_enabled)
                self.assertTrue(gw.phone_verification_iran_only)
                self.assertEqual(gw.phone_verification_min_toman, Decimal(100_000))

                # 2. Unverified buyer opens /start -> selects Claude Pro plan -> selects quantity 3 -> taps Card-to-Card
                await self._send_cmd(dp, bot, BUYER_ID, "/start")
                buyer_home = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                buyer_msg_id = 601

                prod_cb = self._find_cb(buyer_home.reply_markup, "Claude Pro")
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, buyer_home.reply_markup, prod_cb, buyer_home.text)
                plan_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]

                # Select bulk quantity = 3 (to verify checkout state survives phone verification!)
                qty3_cb = self._find_cb(plan_edit.reply_markup, "۳ عدد")
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, plan_edit.reply_markup, qty3_cb, plan_edit.text)
                plan_qty3_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("۹۶۰٬۰۰۰", plan_qty3_edit.text)

                c2c_cb = self._find_cb(plan_qty3_edit.reply_markup, "پرداخت کارت‌به‌کارت")
                before_tap_sends = len([m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID])
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, plan_qty3_edit.reply_markup, c2c_cb, plan_qty3_edit.text)

                # Must NOT create any Order or C2C submission yet!
                self.assertEqual(await self._db(Order.objects.count), 0)
                self.assertEqual(await self._db(CardToCardSubmission.objects.count), 0)

                # Inline menu shows anti-fraud phone prompt AND a SendMessage pops up ReplyKeyboardMarkup(request_contact=True)
                pv_inline = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("احراز هویت یک‌بارهٔ شماره موبایل", pv_inline.text)
                buyer_sends = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID]
                self.assertEqual(len(buyer_sends), before_tap_sends + 1)
                kb_msg = buyer_sends[-1]
                self.assertIsInstance(kb_msg.reply_markup, ReplyKeyboardMarkup)
                self.assertTrue(kb_msg.reply_markup.keyboard[0][0].request_contact)

                # 3. Buyer attempts manual typing "09123456789" -> rejected!
                await self._send_text(dp, bot, BUYER_ID, "09123456789")
                typed_rej = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("تایپ دستی شماره موبایل", typed_rej.text)
                buyer_row = await self._db(Customer.objects.get, telegram_id=BUYER_ID)
                self.assertIsNone(buyer_row.verified_phone_number)

                # 4. Buyer sends someone else's contact card (user_id != BUYER_ID) -> rejected!
                await self._send_contact(dp, bot, BUYER_ID, phone_number="+989121112233", contact_user_id=7777777)
                spoof_rej = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("خودِ اکانت تلگرام شما", spoof_rej.text)

                # 5. Buyer forwards a contact message -> rejected!
                await self._send_contact(dp, bot, BUYER_ID, phone_number="+989121112233", contact_user_id=BUYER_ID, forwarded=True)
                fwd_rej = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("فوروارد", fwd_rej.text)

                # 6. Buyer shares a virtual US VoIP number (+14155550199) -> rejected!
                await self._send_contact(dp, bot, BUYER_ID, phone_number="14155550199", contact_user_id=BUYER_ID)
                voip_rej = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("+989", voip_rej.text)

                # 7. Buyer shares genuine self-owned Iranian mobile ("989123456789") -> verified, keyboard removed, checkout resumed!
                await self._send_contact(dp, bot, BUYER_ID, phone_number="989123456789", contact_user_id=BUYER_ID)
                ok_msg = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("✅ شماره موبایل شما (+98912•••6789) با موفقیت تأیید شد", ok_msg.text)
                self.assertIsInstance(ok_msg.reply_markup, ReplyKeyboardRemove)

                buyer_row = await self._db(Customer.objects.get, telegram_id=BUYER_ID)
                self.assertEqual(buyer_row.verified_phone_number, "+989123456789")

                # Interrupted plan summary on buyer_msg_id was automatically restored with bulk quantity=3 (960,000 Toman)!
                resumed_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertEqual(int(resumed_edit.message_id), buyer_msg_id)
                self.assertIn("۹۶۰٬۰۰۰", resumed_edit.text)

                # Tapping Card-to-Card now immediately issues the C2C invoice without asking for phone verification again!
                c2c_cb_after = self._find_cb(resumed_edit.reply_markup, "پرداخت کارت‌به‌کارت")
                await self._tap(dp, bot, BUYER_ID, buyer_msg_id, resumed_edit.reply_markup, c2c_cb_after, resumed_edit.text)
                c2c_invoice = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("بانک سامان", c2c_invoice.text)
                self.assertEqual(await self._db(CardToCardSubmission.objects.count), 1)

                # 8. Check buyer's "حساب من" displays masked verified phone badge
                await self._send_cmd(dp, bot, BUYER_ID, "/wallet")
                acct_msg = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("تأییدشده (+98912•••6789) ✅", acct_msg.text)

                # 9. Admin searches buyer by local phone "09123456789" in /users and toggles exemption
                await self._send_cmd(dp, bot, ADMIN_ID, "/users")
                usr_hub = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID][-1]
                usr_msg_id = 701
                find_cb = self._find_cb(usr_hub.reply_markup, "جست‌وجوی کاربر")
                await self._tap(dp, bot, ADMIN_ID, usr_msg_id, usr_hub.reply_markup, find_cb, usr_hub.text)
                await self._send_text(dp, bot, ADMIN_ID, "09123456789")
                usr_detail = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == ADMIN_ID][-1]
                self.assertIn("+989123456789", usr_detail.text)

                exempt_cb = self._find_cb(usr_detail.reply_markup, "معافیت احراز موبایل")
                await self._tap(dp, bot, ADMIN_ID, usr_msg_id, usr_detail.reply_markup, exempt_cb, usr_detail.text)
                buyer_row = await self._db(Customer.objects.get, telegram_id=BUYER_ID)
                self.assertTrue(buyer_row.phone_verification_exempt)

        asyncio.run(scenario())

    def test_account_voluntary_verification_cancel_removes_reply_keyboard_and_topup_resumes(self):
        PaymentGatewaySettings.objects.filter(pk=1).update(
            phone_verification_enabled=True,
            phone_verification_iran_only=True,
        )

        async def scenario():
            session = PhoneVerificationRecordingSession()
            bot = Bot(token="12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
            dp = handlers.create_dispatcher()
            async with AsyncExitStack() as stack:
                stack.push_async_callback(session.close)
                await dp.emit_startup()
                stack.push_async_callback(dp.emit_shutdown)

                # 1. Buyer opens /wallet -> sees "📱 تأیید شماره موبایل حساب" button -> taps it -> taps "↩️ انصراف و بازگشت"
                await self._send_cmd(dp, bot, BUYER_ID, "/wallet")
                acct_send = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                acct_msg_id = 610
                self.assertIn("تأییدنشده", acct_send.text)
                open_pv_cb = self._find_cb(acct_send.reply_markup, "تأیید شماره موبایل حساب")

                await self._tap(dp, bot, BUYER_ID, acct_msg_id, acct_send.reply_markup, open_pv_cb, acct_send.text)
                pv_edit = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                cancel_cb = self._find_cb(pv_edit.reply_markup, "انصراف")

                await self._tap(dp, bot, BUYER_ID, acct_msg_id, pv_edit.reply_markup, cancel_cb, pv_edit.text)
                cancel_kb_msg = [m for m in session.methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIsInstance(cancel_kb_msg.reply_markup, ReplyKeyboardRemove)
                restored_acct = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("حساب من", restored_acct.text)

                # 2. Buyer initiates 100,000 Toman wallet top-up via C2C -> verifies phone -> automatically returns to 100,000 Toman top-up screen!
                topup_cb = self._find_cb(restored_acct.reply_markup, "شارژ کیف‌پول")
                await self._tap(dp, bot, BUYER_ID, acct_msg_id, restored_acct.reply_markup, topup_cb, restored_acct.text)
                amt_picker = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                amt100_cb = self._find_cb(amt_picker.reply_markup, "۱۰۰٬۰۰۰")
                await self._tap(dp, bot, BUYER_ID, acct_msg_id, amt_picker.reply_markup, amt100_cb, amt_picker.text)
                ch_picker = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                pay_c2c_cb = self._find_cb(ch_picker.reply_markup, "کارت‌به‌کارت")

                await self._tap(dp, bot, BUYER_ID, acct_msg_id, ch_picker.reply_markup, pay_c2c_cb, ch_picker.text)
                await self._send_contact(dp, bot, BUYER_ID, phone_number="+989351112233", contact_user_id=BUYER_ID)
                resumed_topup = [m for m in session.methods if isinstance(m, EditMessageText) and int(m.chat_id) == BUYER_ID][-1]
                self.assertIn("۱۰۰٬۰۰۰", resumed_topup.text)
                self.assertIn("انتخاب روش پرداخت شارژ کیف‌پول", resumed_topup.text)

        asyncio.run(scenario())
