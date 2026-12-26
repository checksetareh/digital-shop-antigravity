"""End-to-end Telegram bot tests for /vip 4-tier ladder, /users personal discounts, Ban/Unban gate, and VIP checkout UI."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, StorefrontSettings
from orders.models import Customer, Order, PaymentGatewaySettings, VipProgramSettings
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


ADMIN_ID = 989898989
BUYER_ID = 868686868


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_ID}))
class TelegramVipAndBanFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه هوشمند VIP",
            store_credit_enabled=True,
            support_tickets_enabled=True,
            forced_join_enabled=False,
        )
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)
        VipProgramSettings.objects.create(
            pk=1,
            vip_tiers_enabled=False,
            bronze_min_spend_toman=Decimal(1_000_000),
            bronze_discount_percent=3,
            silver_min_spend_toman=Decimal(3_000_000),
            silver_discount_percent=6,
            gold_min_spend_toman=Decimal(8_000_000),
            gold_discount_percent=9,
            diamond_min_spend_toman=Decimal(25_000_000),
            diamond_discount_percent=15,
            partner_discount_percent=20,
        )

        cat = Category.objects.create(name="اشتراک‌ها", slug="vip-subs")
        self.prod_big = Product.objects.create(category=cat, name="پکیج سازمانی", slug="enterprise-pkg")
        self.plan_10m = ProductPlan.objects.create(
            product=self.prod_big,
            name="سالیانه ۱۰ میلیونی",
            duration_days=365,
            price=Decimal(10_000_000),
            manual_fulfillment=True,
        )
        self.prod_reg = Product.objects.create(category=cat, name="اکانت چت‌جی‌پی‌تی", slug="chatgpt-plus")
        self.plan_200k = ProductPlan.objects.create(
            product=self.prod_reg,
            name="ماهانه ۲۰۰ هزار",
            duration_days=30,
            price=Decimal(200_000),
            stars_price=100,
            manual_fulfillment=True,
        )

        self.buyer_db = Customer.objects.create(
            telegram_id=BUYER_ID,
            display_name="سارا مشتری",
            username="sara_vip",
        )
        adjust_customer_credit(
            customer=self.buyer_db,
            amount=Decimal(15_000_000),
            note="شارژ اولیه تست تلگرام VIP",
            reference="tg-vip-seed-1",
        )

        self.admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر", username="root_adm")
        self.buyer_user = User(id=BUYER_ID, is_bot=False, first_name="سارا", username="sara_vip")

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
            id=f"vip-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="vip-chat",
            message=message,
            data=button.callback_data,
        )
        return self.feed(callback_query=query)

    def last_edit(self, calls):
        edits = [m for m in calls if isinstance(m, EditMessageText)]
        self.assertTrue(edits, f"Expected EditMessageText, got: {calls}")
        return edits[-1]

    def test_admin_configures_vip_ladder_and_buyer_auto_upgrades_after_10m_purchase(self):
        # 1. Admin opens /vip, turns on automatic spend ladder, and configures Gold = 10,000,000 Toman -> 10%
        vip_menu = self.send_command(self.admin_user, "/vip")[-1]
        vip_menu = self.last_edit(self.tap(self.admin_user, vip_menu, "پلکان خودکار VIP: غیرفعال", msg_id=201))
        self.assertIn("پلکان خودکار VIP: فعال", " ".join(b.text for b in self.buttons(vip_menu)))

        prompt_gold = self.last_edit(self.tap(self.admin_user, vip_menu, "ویرایش سطح طلایی", msg_id=201))
        self.assertIn("ویرایش 🥇 سطح ۳ — طلایی", prompt_gold.text)
        vip_menu = self.last_edit(self.send_text(self.admin_user, "۱۰,۰۰۰,۰۰۰ ۱۰"))
        self.assertIn("۱۰٬۰۰۰٬۰۰۰ تومان ← ۱۰٪ تخفیف", vip_menu.text)

        # 2. Buyer opens /start and buys the 10,000,000 Toman package with wallet
        home = self.send_command(self.buyer_user, "/start")[-1]
        pkg_summary = self.last_edit(self.tap(self.buyer_user, home, "پکیج سازمانی", msg_id=301))
        confirm_menu = self.last_edit(self.tap(self.buyer_user, pkg_summary, "پرداخت با کیف‌پول", msg_id=301))
        pay_calls = self.tap(self.buyer_user, confirm_menu, "تأیید و پرداخت", msg_id=301)

        # Buyer immediately receives celebratory Gold VIP promotion push notification!
        push_msgs = [m for m in pay_calls if isinstance(m, SendMessage) and m.chat_id == BUYER_ID]
        self.assertTrue(any("تبریک! ارتقای سطح کاربری" in m.text and "سطح طلایی" in m.text for m in push_msgs))

        # 3. Buyer opens the 200,000 Toman plan -> automatically sees 10% Gold discount (180,000 Toman & 90 Stars!)
        home2 = self.send_command(self.buyer_user, "/start")[-1]
        reg_summary = self.last_edit(self.tap(self.buyer_user, home2, "اکانت چت‌جی‌پی‌تی", msg_id=302))
        self.assertIn("تخفیف خودکار حساب", reg_summary.text)
        self.assertIn("۱۸۰٬۰۰۰ تومان", reg_summary.text)
        btn_labels = [b.text for b in self.buttons(reg_summary)]
        self.assertTrue(any("۱۸۰٬۰۰۰ تومان" in lbl for lbl in btn_labels))
        self.assertTrue(any("۹۰ ⭐" in lbl for lbl in btn_labels))

        # Complete discounted purchase with wallet
        confirm2 = self.last_edit(self.tap(self.buyer_user, reg_summary, "پرداخت با کیف‌پول", msg_id=302))
        self.last_edit(self.tap(self.buyer_user, confirm2, "تأیید و پرداخت", msg_id=302))
        latest_order = Order.objects.filter(customer=self.buyer_db).order_by("-pk").first()
        self.assertEqual(latest_order.amount, Decimal(180_000))
        self.assertEqual(latest_order.vip_discount_amount, Decimal(20_000))
        self.assertEqual(confirmed_toman_balance(self.buyer_db.pk), Decimal(4_820_000))

        # 4. Buyer checks /wallet (Account) -> sees Gold tier & remaining spend to Diamond!
        acc_menu = self.send_command(self.buyer_user, "/wallet")[-1]
        self.assertIn("سطح طلایی", acc_menu.text)
        self.assertIn("سطح الماسی", acc_menu.text)

    def test_admin_users_panel_personal_discount_and_ban_unban_gate(self):
        # 1. Admin opens /users, searches @sara_vip, and grants a 25% temporary 7-day personal discount
        users_hub = self.send_command(self.admin_user, "/users")[-1]
        search_prompt = self.last_edit(self.tap(self.admin_user, users_hub, "جست‌وجوی کاربر", msg_id=401))
        self.assertIn("جست‌وجوی کاربر", search_prompt.text)

        user_card = self.last_edit(self.send_text(self.admin_user, "@sara_vip"))
        self.assertIn("سارا مشتری", user_card.text)

        pdisc_menu = self.last_edit(self.tap(self.admin_user, user_card, "تخفیف اختصاصی دائمی یا موقت", msg_id=401))
        self.last_edit(self.tap(self.admin_user, pdisc_menu, "تخفیف موقت ۷ روزه", msg_id=401))
        pdisc_calls = self.send_text(self.admin_user, "25 | هدیه هفتگی")
        user_card = self.last_edit(pdisc_calls)
        self.assertIn("تخفیف اختصاصی ۲۵٪", user_card.text)
        buyer_notifs = [m for m in pdisc_calls if isinstance(m, SendMessage) and m.chat_id == BUYER_ID]
        self.assertTrue(any("تخفیف اختصاصی برای حساب کاربری شما فعال شد" in m.text for m in buyer_notifs))

        # Buyer opens plan -> sees 25% personal discount (150,000 Toman) automatically!
        home_before_ban = self.send_command(self.buyer_user, "/start")[-1]
        summary = self.last_edit(self.tap(self.buyer_user, home_before_ban, "اکانت چت‌جی‌پی‌تی", msg_id=501))
        self.assertIn("۱۵۰٬۰۰۰ تومان", summary.text)

        # 2. Admin bans buyer for 7 days via /users
        ban_menu = self.last_edit(self.tap(self.admin_user, user_card, "مسدودسازی کاربر متخلف", msg_id=401))
        self.last_edit(self.tap(self.admin_user, ban_menu, "موقت ۷ روز", msg_id=401))
        ban_calls = self.send_text(self.admin_user, "ارسال پیام‌های مکرر غیرمرتبط")
        user_card = self.last_edit(ban_calls)
        self.assertIn("کاربر با موفقیت مسدود شد", user_card.text)

        # 3. Banned buyer is blocked on /start, /wallet, /support, AND tapping any button on open menu!
        for cmd in ("/start", "/wallet", "/support"):
            replies = self.send_command(self.buyer_user, cmd)
            self.assertEqual(len(replies), 1)
            self.assertIn("دسترسی حساب کاربری شما به این فروشگاه مسدود شده است", replies[0].text)
            self.assertIn("ارسال پیام‌های مکرر غیرمرتبط", replies[0].text)

        tap_calls = self.tap(self.buyer_user, summary, "پرداخت با کیف‌پول", msg_id=501)
        alerts = [m for m in tap_calls if isinstance(m, AnswerCallbackQuery)]
        self.assertTrue(any(m.show_alert and "مسدود" in (m.text or "") for m in alerts))
        blocked_edit = self.last_edit(tap_calls)
        self.assertIn("دسترسی حساب کاربری شما به این فروشگاه مسدود شده است", blocked_edit.text)

        # 4. Admin unbans buyer in 1 tap -> buyer immediately regains access!
        unban_calls = self.tap(self.admin_user, user_card, "رفع مسدودیت کاربر", msg_id=401)
        user_card = self.last_edit(unban_calls)
        self.assertIn("مسدودیت کاربر برطرف شد", user_card.text)

        restored_home = self.send_command(self.buyer_user, "/start")[-1]
        self.assertIn("فروشگاه هوشمند VIP", restored_home.text)
