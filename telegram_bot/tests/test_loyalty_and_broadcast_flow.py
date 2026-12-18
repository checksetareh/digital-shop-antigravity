"""End-to-end Telegram tests for Referral + Forced-Join interaction, Cashback push alerts, and /broadcast."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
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

from catalog.models import Category, Product, ProductPlan, RequiredJoinTarget, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.models import BroadcastCampaign, Customer, PaymentGatewaySettings
from orders.wallet import confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"m" * 32).decode("ascii")
ADMIN_ID = 939393939
REFERRER_ID = 818181818
INVITEE_ID = 828282828
BLOCKED_NONBUYER_ID = 838383838
MANDATORY_CHANNEL = "@ShopVipJoinChan"


class LoyaltyBroadcastSession(ForcedJoinRecordingSession):
    def __init__(self):
        super().__init__()
        self.blocked_user_ids: set[int] = set()

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage) and int(method.chat_id) in self.blocked_user_ids:
            self.methods.append(method)
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramLoyaltyAndBroadcastFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه رشد هوشمند",
            store_credit_enabled=True,
            forced_join_enabled=True,
        )
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)
        RequiredJoinTarget.objects.create(
            title="کانال رسمی",
            kind=RequiredJoinTarget.Kind.CHANNEL,
            chat_reference=MANDATORY_CHANNEL,
            join_url="https://t.me/ShopVipJoinChan",
            is_active=True,
        )

        cat = Category.objects.create(name="اشتراک‌ها", slug="ly-subs")
        self.product = Product.objects.create(category=cat, name="اسپاتیفای پریمیوم", slug="ly-spotify")
        self.plan = ProductPlan.objects.create(
            product=self.product, name="سه‌ماهه", price=200000, stars_price=100, duration_days=90,
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="LY-SPOT-1")
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="LY-SPOT-2")

        self.session = LoyaltyBroadcastSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.session.set_status(MANDATORY_CHANNEL, self.bot.id, "administrator")
        self.session.set_status(MANDATORY_CHANNEL, ADMIN_ID, "administrator")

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
            id=f"ly-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="ly-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_referral_survives_forced_join_credits_both_wallets_and_admin_sends_targeted_broadcast(self):
        admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        referrer_user = User(id=REFERRER_ID, is_bot=False, first_name="سارا معرف")
        invitee_user = User(id=INVITEE_ID, is_bot=False, first_name="علی دعوت‌شده")
        non_buyer_user = User(id=BLOCKED_NONBUYER_ID, is_bot=False, first_name="کاربر بدون خرید")

        # 1. Admin opens /admin -> 🎁 دعوت از دوستان و کش‌بک -> enables Referral (15% + 10,000 gift) & Cashback (5%)!
        [admin_home] = self.send_command(admin, "/admin")
        ly_panel = next(
            m for m in self.tap(admin, admin_home, "🎁 دعوت از دوستان و کش‌بک") if isinstance(m, EditMessageText)
        )
        ly_panel = next(
            m for m in self.tap(admin, ly_panel, "دعوت از دوستان: غیرفعال") if isinstance(m, EditMessageText)
        )
        next(m for m in self.tap(admin, ly_panel, "🔢 مقدار پاداش") if isinstance(m, EditMessageText))
        ly_panel = next(m for m in self.send_text(admin, "۱۵") if isinstance(m, EditMessageText))

        next(m for m in self.tap(admin, ly_panel, "🎀 هدیه دعوت‌شده") if isinstance(m, EditMessageText))
        ly_panel = next(m for m in self.send_text(admin, "10000") if isinstance(m, EditMessageText))

        ly_panel = next(
            m for m in self.tap(admin, ly_panel, "کش‌بک خرید: غیرفعال") if isinstance(m, EditMessageText)
        )
        self.assertIn("کش‌بک خرید · 🟢 فعال", ly_panel.text)

        # 2. Referrer joins channel, opens /start -> 👤 حساب من -> 🎁 دعوت از دوستان و دریافت هدیه -> gets ref link!
        self.session.set_status(MANDATORY_CHANNEL, referrer_user.id, "member")
        [ref_home] = self.send_command(referrer_user, "/start")
        ref_acc = next(m for m in self.tap(referrer_user, ref_home, "👤 حساب من") if isinstance(m, EditMessageText))
        ref_hub = next(
            m for m in self.tap(referrer_user, ref_acc, "🎁 دعوت از دوستان و دریافت هدیه")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("?start=ref_", ref_hub.text)
        referrer_db = Customer.objects.get(telegram_id=REFERRER_ID)
        self.assertTrue(bool(referrer_db.referral_code))

        # 3. Invitee clicks `/start ref_<CODE>` BEFORE joining @ShopVipJoinChan!
        #    Forced Join Gate blocks /start, THEN invitee joins channel and taps "✅ عضو شدم" -> attribution kept!
        [join_gate] = self.send_command(invitee_user, f"/start ref_{referrer_db.referral_code}")
        self.assertIn("🔒 عضویت الزامی پیش از استفاده از ربات", join_gate.text)
        self.session.set_status(MANDATORY_CHANNEL, invitee_user.id, "member")
        inv_home = next(
            m for m in self.tap(invitee_user, join_gate, "✅ عضو شدم / بررسی عضویت")
            if isinstance(m, EditMessageText)
        )
        invitee_db = Customer.objects.get(telegram_id=INVITEE_ID)
        self.assertEqual(invitee_db.referred_by_id, referrer_db.pk)

        # Another non-buyer user joins and starts, then later blocks the bot
        self.session.set_status(MANDATORY_CHANNEL, non_buyer_user.id, "member")
        self.send_command(non_buyer_user, "/start")

        # 4. Invitee buys self.plan (200,000 Toman = 100 XTR) via Telegram Stars:
        #    - Referrer immediately receives 30,000 Toman (15%) + Telegram push notification!
        #    - Invitee immediately receives 10,000 Toman cashback (5%) + 10,000 Toman welcome gift = 20,000 Toman!
        summary = next(
            m for m in self.tap(invitee_user, inv_home, self.product.name) if isinstance(m, EditMessageText)
        )
        inv_msg = next(
            m for m in self.tap(invitee_user, summary, "⭐ پرداخت با استارز (۱۰۰ ⭐)") if isinstance(m, SendInvoice)
        )
        pre = [
            m
            for m in self.feed(
                pre_checkout_query=PreCheckoutQuery(
                    id="ly-pre-1",
                    from_user=invitee_user,
                    currency="XTR",
                    total_amount=100,
                    invoice_payload=inv_msg.payload,
                )
            )
            if isinstance(m, AnswerPreCheckoutQuery)
        ]
        self.assertTrue(pre[0].ok)

        paid_methods = self.feed(
            message=Message(
                message_id=601,
                date=datetime.now(timezone.utc),
                chat=Chat(id=invitee_user.id, type="private"),
                from_user=invitee_user,
                successful_payment=SuccessfulPayment(
                    currency="XTR",
                    total_amount=100,
                    invoice_payload=inv_msg.payload,
                    telegram_payment_charge_id="ly_stars_chg_1",
                    provider_payment_charge_id="ly_prov_1",
                ),
            )
        )
        self.assertEqual(int(confirmed_toman_balance(referrer_db.pk)), 30000)
        self.assertEqual(int(confirmed_toman_balance(invitee_db.pk)), 20000)

        referrer_pushes = [
            m for m in paid_methods if isinstance(m, SendMessage) and int(m.chat_id) == REFERRER_ID
        ]
        self.assertEqual(len(referrer_pushes), 1)
        self.assertIn("۳۰٬۰۰۰ تومان", referrer_pushes[0].text)

        invitee_pushes = [
            m for m in paid_methods if isinstance(m, SendMessage) and int(m.chat_id) == INVITEE_ID
        ]
        # 1 receipt confirmation + 1 cashback push + 1 welcome bonus push = 3 messages to invitee
        self.assertEqual(len(invitee_pushes), 3)
        self.assertTrue(any("هدیهٔ کش‌بک خرید" in m.text for m in invitee_pushes))
        self.assertTrue(any("هدیهٔ خوش‌آمد دعوت" in m.text for m in invitee_pushes))

        # Referrer checks /invite -> sees live stats updated!
        [ref_stats_msg] = self.send_command(referrer_user, "/invite")
        self.assertIn("افراد دعوت‌شده با لینک شما · ۱ نفر", ref_stats_msg.text)
        self.assertIn("دعوت‌های منجر به خرید · ۱ نفر", ref_stats_msg.text)
        self.assertIn("۳۰٬۰۰۰ تومان", ref_stats_msg.text)

        # 5. Admin sends a targeted broadcast from /broadcast ONLY to "کاربران بدون خرید" (referrer + non_buyer_user;
        #    non_buyer_user has blocked the bot -> gracefully marked failed_count=1, referrer delivered sent_count=1,
        #    and buyer invitee_user receives NOTHING!)
        self.session.blocked_user_ids.add(BLOCKED_NONBUYER_ID)
        [bc_hub] = self.send_command(admin, "/broadcast")
        aud_picker = next(
            m for m in self.tap(admin, bc_hub, "➕ ساخت و ارسال پیام همگانی جدید") if isinstance(m, EditMessageText)
        )
        # Note: admin wasn't registered as a Customer row yet; referrer & non_buyer_user are the 2 non-buyers!
        self.assertIn("کاربران بدون خرید (۲ نفر)", [b.text for b in self.buttons(aud_picker)][2])
        next(m for m in self.tap(admin, aud_picker, "🆕 کاربران بدون خرید") if isinstance(m, EditMessageText))

        btn_picker = next(
            m
            for m in self.send_text(admin, "🎁 کد تخفیف ویژه اولین خرید شما: FIRST20")
            if isinstance(m, EditMessageText)
        )
        preview = next(
            m for m in self.tap(admin, btn_picker, "🛍️ دکمهٔ «مشاهده محصولات فروشگاه»")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("FIRST20", preview.text)

        send_methods = self.tap(admin, preview, "🚀 تأیید نهایی و شروع ارسال")
        delivered_to_referrer = [
            m for m in send_methods if isinstance(m, SendMessage) and int(m.chat_id) == REFERRER_ID
        ]
        delivered_to_buyer = [
            m for m in send_methods if isinstance(m, SendMessage) and int(m.chat_id) == INVITEE_ID
        ]
        self.assertEqual(len(delivered_to_referrer), 1)
        self.assertIn("FIRST20", delivered_to_referrer[0].text)
        self.find_button(delivered_to_referrer[0], "🛍️ مشاهده محصولات فروشگاه")
        self.assertEqual(delivered_to_buyer, [])

        camp = BroadcastCampaign.objects.get()
        self.assertEqual(camp.status, BroadcastCampaign.Status.COMPLETED)
        self.assertEqual(camp.total_recipients, 2)
        self.assertEqual(camp.sent_count, 1)
        self.assertEqual(camp.failed_count, 1)
