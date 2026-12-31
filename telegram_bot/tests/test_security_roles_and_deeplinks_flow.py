"""End-to-end Telegram bot tests for Milestone 20: anti-hoarding UI, maintenance/sales pause, RBAC, deep-links, and inline mode."""

import asyncio
import base64
from contextlib import AsyncExitStack
from datetime import datetime, timezone as dt_tz
from decimal import Decimal
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import (
    AnswerCallbackQuery,
    AnswerInlineQuery,
    EditMessageText,
    GetChatMember,
    SendMessage,
    SendPhoto,
    SetMyCommands,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    InlineKeyboardMarkup,
    InlineQuery,
    Message,
    MessageEntity,
    Update,
    User,
)
from django.core.cache import cache
from django.db import connections
from django.test import TransactionTestCase, override_settings

from catalog.models import (
    Category,
    Product,
    ProductPlan,
    RequiredJoinTarget,
    StockUnit,
    StorefrontSettings,
)
from catalog.stock import create_stock_unit
from orders.bot_permissions import ROLE_C2C_OP, ROLE_OPS_ALL, ROLE_STOCK_MGR, ROLE_SUPPORT_OP
from orders.card_to_card import create_destination_bank_card
from orders.loyalty import ensure_customer_referral_code
from orders.models import Customer, LoyaltyRewardSettings, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit
from telegram_bot import bot_commands, handlers
from telegram_bot.tests.test_commercial_finalization_flow import CommercialFinalizationSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"s" * 32).decode("ascii")
OWNER_ID = 988800001
OPS_ID = 988800002
C2C_OP_ID = 988800003
STOCK_OP_ID = 988800004
BUYER_ID = 888800010
REFERRER_ID = 888800011


class Milestone20RecordingSession(CommercialFinalizationSession):
    def __init__(self):
        super().__init__()
        self.joined_user_ids: set[int] = set()

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerInlineQuery):
            self.methods.append(method)
            return True
        if isinstance(method, GetChatMember):
            self.methods.append(method)
            uid = int(method.user_id)
            u_obj = User(id=uid, is_bot=(uid == bot.id), first_name="کاربر")
            if uid in self.joined_user_ids or uid == bot.id:
                return ChatMemberMember(user=u_obj)
            return ChatMemberLeft(user=u_obj)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({OWNER_ID}),
    ALLOWED_HOSTS=["pay.example.test", "testserver", "127.0.0.1", "localhost"],
    TELEGRAM_BOT_USERNAME="ProDigitalShopBot",
)
class TelegramSecurityRolesAndDeepLinksFlowTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه حرفه‌ای اکانت",
            support_url="https://t.me/ShopSupportTest",
            store_credit_enabled=True,
            support_tickets_enabled=True,
            forced_join_enabled=False,
            bulk_purchase_enabled=False,
            persistent_menu_keyboard_enabled=False,
            telegram_commands_menu_enabled=True,
            max_active_reservations_enabled=True,
            max_active_reservations_per_customer=1,
            bot_rate_limit_enabled=False,
            maintenance_mode_enabled=False,
            sales_paused_enabled=False,
            deep_linking_enabled=True,
            inline_mode_enabled=True,
        )
        PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            card_to_card_enabled=True,
            public_base_url="https://pay.example.test",
        )
        LoyaltyRewardSettings.objects.create(pk=1, referral_enabled=True)
        create_destination_bank_card(
            card_number="6037997123456789",
            bank_name="بانک ملی",
            holder_name="فروشگاه دیجیتال",
            daily_limit_toman=0,
        )

        cat = Category.objects.create(name="اشتراک پریمیوم", slug="m20-cat")
        self.prod = Product.objects.create(
            category=cat,
            name="اکانت Midjourney Pro",
            slug="midjourney-pro",
            description="اشتراک تولید تصویر هوش مصنوعی",
            telegram_banner_file_id="AgACAgQAAxkBAAIB2m20BannerTestFileId",
        )
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="یک‌ماهه نامحدود",
            duration_days=30,
            price=Decimal("650000"),
        )
        self.plan_alt = ProductPlan.objects.create(
            product=self.prod,
            name="سه‌ماهه اقتصادی",
            duration_days=90,
            price=Decimal("1650000"),
        )
        for i in range(4):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.TEXT, payload=f"MJ-ACC-{i}")
            create_stock_unit(plan=self.plan_alt, kind=StockUnit.Kind.TEXT, payload=f"MJ-3M-ACC-{i}")

        self._loop = asyncio.new_event_loop()
        self._stack = AsyncExitStack()
        self.session = Milestone20RecordingSession()
        self.bot = Bot(token="123456789:ABCdefGHIjklMNOpqrSTUvwxYZ123456789", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self._loop.run_until_complete(self._stack.__aenter__())
        self._stack.push_async_callback(self.session.close)
        self._loop.run_until_complete(self.dispatcher.emit_startup())
        self._stack.push_async_callback(self.dispatcher.emit_shutdown)
        self._uid = 1
        self._mid = 400

    def tearDown(self):
        try:
            self._loop.run_until_complete(self._stack.aclose())
            connections.close_all()
        finally:
            self._loop.close()

    def _user(self, uid: int, name: str = "کاربر", username: str = "user_m20") -> User:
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

    def send_inline_query(self, user: User, query_text: str):
        self._uid += 1
        iq = InlineQuery(
            id=f"iq-{self._uid}",
            from_user=user,
            query=query_text,
            offset="",
        )
        return self._feed(Update(update_id=self._uid, inline_query=iq))

    def tap(self, user: User, rendered, label_substr: str, *, msg_id: int = 510):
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
        return self.tap_raw(user, target_btn.callback_data, markup=markup, msg_id=msg_id)

    def tap_raw(self, user: User, callback_data: str, *, markup=None, msg_id: int = 510):
        self._uid += 1
        msg = Message(
            message_id=msg_id,
            date=datetime.now(dt_tz.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات"),
            text="menu",
            reply_markup=markup or InlineKeyboardMarkup(inline_keyboard=[]),
        )
        cq = CallbackQuery(
            id=f"cq-m20-{self._uid}",
            from_user=user,
            chat_instance="ci-m20",
            message=msg,
            data=callback_data,
        )
        return self._feed(Update(update_id=self._uid, callback_query=cq))

    def button_labels(self, rendered) -> list[str]:
        if not rendered.reply_markup:
            return []
        return [b.text for r in rendered.reply_markup.inline_keyboard for b in r]

    def test_buyer_anti_hoarding_cap_self_service_cleanup_and_emergency_maintenance_controls(self):
        owner = self._user(OWNER_ID, "مالک ربات")
        buyer = self._user(BUYER_ID, "خریدار تست")

        # 1. Buyer uses deep-link to open plan directly (product has Telegram photo banner -> SendPhoto!)
        start_methods = self.send_text(buyer, f"/start plan_{self.plan.pk}")
        plan_card = next(m for m in start_methods if isinstance(m, SendPhoto))
        self.assertIn("Midjourney Pro", plan_card.caption)
        self.assertTrue(any("پرداخت آنلاین تومانی" in lbl for lbl in self.button_labels(plan_card)))

        # 2. Buyer opens 1st reservation (max_active_reservations_per_customer = 1)
        with patch("orders.gateways._https_json_post", return_value={"result": 100, "trackId": 55112233}):
            inv1_methods = self.tap(buyer, plan_card, "پرداخت آنلاین تومانی", msg_id=601)
        inv1 = next(m for m in inv1_methods if isinstance(m, (SendMessage, EditMessageText)))
        self.assertIn("ورود به درگاه پرداخت", " ".join(self.button_labels(inv1)))
        self.assertEqual(Order.objects.filter(customer__telegram_id=BUYER_ID, status=Order.Status.PENDING).count(), 1)

        # 3. Buyer tries to open a 2nd reservation on a different plan -> blocked with 1-click self-service cleanup button!
        start2 = self.send_text(buyer, f"/start plan_{self.plan_alt.pk}")
        plan_card2 = next(m for m in start2 if isinstance(m, SendPhoto))
        with patch("orders.gateways._https_json_post", return_value={"result": 100, "trackId": 55112244}):
            cap_methods = self.tap(buyer, plan_card2, "پرداخت آنلاین تومانی", msg_id=602)
        cap_notice = next(m for m in cap_methods if isinstance(m, (SendMessage, EditMessageText)))
        self.assertIn("سقف سفارش‌های باز هم‌زمان", cap_notice.text)
        self.assertTrue(any("مشاهده و لغو سفارش‌های ناتمام" in lbl for lbl in self.button_labels(cap_notice)))

        # 4. Buyer taps self-service open reservations view and cancels unpaid order -> stock freed & new order works!
        open_list = next(
            m for m in self.tap(buyer, cap_notice, "مشاهده و لغو سفارش‌های ناتمام", msg_id=603)
            if isinstance(m, EditMessageText)
        )
        cancelled_view = next(
            m for m in self.tap(buyer, open_list, "لغو همهٔ سفارش‌های ناتمام", msg_id=603)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("۱ سفارش ناتمام لغو شد", cancelled_view.text)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.RESERVED).count(), 0)

        # 5. Owner opens /security, toggles Sales Pause ON -> buyer can browse catalog, but checkout is paused
        sec_hub = next(m for m in self.send_text(owner, "/security") if isinstance(m, SendMessage))
        sec_paused = next(
            m for m in self.tap(owner, sec_hub, "توقف موقت فروش جدید", msg_id=700)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("توقف موقت فروش و شارژ جدید اکنون فعال شد", sec_paused.text)

        # Buyer can still browse /start, but tapping payment shows sales pause message
        browse_ok = next(m for m in self.send_text(buyer, "/start") if isinstance(m, SendMessage))
        self.assertIn("فروشگاه حرفه‌ای اکانت", browse_ok.text)
        paused_attempt = self.tap(buyer, plan_card2, "پرداخت آنلاین تومانی", msg_id=604)
        paused_msg = next(m for m in paused_attempt if isinstance(m, (SendMessage, EditMessageText)))
        self.assertIn("متوقف است", paused_msg.text)

        # 6. Owner toggles Full Maintenance Mode ON -> buyer is stopped at the front door with maintenance banner + support link,
        # while Owner still accesses /security and reopens the bot!
        sec_maint = next(
            m for m in self.tap(owner, sec_paused, "فعال‌سازی حالت تعمیرات", msg_id=700)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("حالت تعمیرات کامل ربات اکنون فعال شد", sec_maint.text)

        maint_gate = next(m for m in self.send_text(buyer, "/start") if isinstance(m, SendMessage))
        self.assertIn("فروشگاه در حال بروزرسانی", maint_gate.text)
        self.assertTrue(any("پشتیبانی" in lbl for lbl in self.button_labels(maint_gate)))

        owner_still_ok = next(m for m in self.send_text(owner, "/maintenance") if isinstance(m, SendMessage))
        self.assertIn("خروج از حالت تعمیرات", " ".join(self.button_labels(owner_still_ok)))

    def test_granular_in_bot_operator_roles_enforce_exact_panel_and_command_boundaries(self):
        owner = self._user(OWNER_ID, "مالک کل")
        ops_user = self._user(OPS_ID, "اپراتور شیفت", "shift_ops")
        c2c_user = self._user(C2C_OP_ID, "اپراتور کارت", "card_op")
        stock_user = self._user(STOCK_OP_ID, "مسئول انبار", "stock_op")

        # Register staff users as customers first
        for u in (ops_user, c2c_user, stock_user):
            self.send_text(u, "/start")

        # Owner assigns roles directly inside Telegram via /operators!
        ops_hub = next(m for m in self.send_text(owner, "/operators") if isinstance(m, SendMessage))
        ask_find = next(m for m in self.tap(owner, ops_hub, "افزودن / تغییر نقش اپراتور", msg_id=750) if isinstance(m, EditMessageText))
        self.assertIn("شناسهٔ عددی تلگرام", ask_find.text)
        picker_ops = next(m for m in self.send_text(owner, "@shift_ops") if isinstance(m, EditMessageText))
        assigned_ops = next(
            m for m in self.tap(owner, picker_ops, "اپراتور کامل روزانه", msg_id=750)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("اپراتور روزانه", assigned_ops.text)

        # Assign c2c_op and stock_mgr in DB as well
        Customer.objects.filter(telegram_id=C2C_OP_ID).update(is_bot_admin=True, bot_admin_role=ROLE_C2C_OP)
        Customer.objects.filter(telegram_id=STOCK_OP_ID).update(is_bot_admin=True, bot_admin_role=ROLE_STOCK_MGR)

        # 1. Shift operator (`ops_all`) opens /admin -> sees ONLY C2C queue, Tickets, and Manual Orders (NO financial report, NO backup, NO coupons)
        ops_panel = next(m for m in self.send_text(ops_user, "/admin") if isinstance(m, SendMessage))
        ops_labels = " | ".join(self.button_labels(ops_panel))
        self.assertIn("پنل عملیات اپراتوری", ops_panel.text)
        self.assertIn("کارت‌به‌کارت", ops_labels)
        self.assertIn("تیکت‌های پشتیبانی", ops_labels)
        self.assertIn("تحویل دستی", ops_labels)
        self.assertNotIn("گزارش مالی", ops_labels)
        self.assertNotIn("بکاپ", ops_labels)
        self.assertNotIn("تخفیف", ops_labels)

        # Direct `/report` or `/backup` or forged callback `catalog:adm:rep:30d` by `ops_all` is strictly rejected!
        rep_denied = next(m for m in self.send_text(ops_user, "/report") if isinstance(m, SendMessage))
        self.assertEqual(rep_denied.text, handlers.admin_panel.DENIED_NOTICE)
        forged_rep = next(
            m for m in self.tap_raw(ops_user, "catalog:adm:rep:30d", msg_id=760)
            if isinstance(m, EditMessageText)
        )
        self.assertIn("نقش کاربری شما مجوز دسترسی", forged_rep.text)

        # 2. C2C operator (`c2c_op`) can open `/cards` queue, but CANNOT add/toggle destination bank cards or open `/tickets`
        c2c_hub = next(m for m in self.send_text(c2c_user, "/cards") if isinstance(m, SendMessage))
        c2c_labels = " | ".join(self.button_labels(c2c_hub))
        self.assertIn("صف رسیدهای منتظر تأیید", c2c_labels)
        self.assertNotIn("افزودن کارت جدید", c2c_labels)
        forged_c2c_toggle = next(
            m for m in self.tap_raw(c2c_user, "catalog:adm:c2c:tog", msg_id=765)
            if isinstance(m, AnswerCallbackQuery)
        )
        self.assertTrue(forged_c2c_toggle.show_alert)
        self.assertIn("مجوز دسترسی", forged_c2c_toggle.text)

        tickets_denied = next(m for m in self.send_text(c2c_user, "/tickets") if isinstance(m, SendMessage))
        self.assertEqual(tickets_denied.text, handlers.admin_panel.DENIED_NOTICE)

        # 3. Stock manager (`stock_mgr`) can open `/stock` and generate channel promotional post card, but CANNOT open `/coupons`
        stk_hub = next(m for m in self.send_text(stock_user, "/stock") if isinstance(m, SendMessage))
        plan_mgr = next(m for m in self.tap(stock_user, stk_hub, "Midjourney", msg_id=770) if isinstance(m, EditMessageText))
        links_menu = next(
            m for m in self.tap(stock_user, plan_mgr, "لینک مستقیم خرید و پست آمادهٔ کانال", msg_id=770)
            if isinstance(m, EditMessageText)
        )
        self.assertIn(f"https://t.me/ProDigitalShopBot?start=plan_{self.plan.pk}", links_menu.text)
        promo_methods = self.tap(stock_user, links_menu, "ارسال پست تبلیغاتی آمادهٔ فوروارد", msg_id=770)
        promo_photo = next(m for m in promo_methods if isinstance(m, SendPhoto))
        self.assertIn("Midjourney Pro", promo_photo.caption)
        self.assertEqual(
            promo_photo.reply_markup.inline_keyboard[0][0].url,
            f"https://t.me/ProDigitalShopBot?start=plan_{self.plan.pk}",
        )

        cpn_denied = next(m for m in self.send_text(stock_user, "/coupons") if isinstance(m, SendMessage))
        self.assertEqual(cpn_denied.text, handlers.admin_panel.DENIED_NOTICE)

        # 4. Syncing Telegram BotCommand menus assigns tailored per-role commands
        sync_res = self._loop.run_until_complete(bot_commands.sync_telegram_bot_commands(self.bot))
        self.assertEqual(sync_res["admin_chats_synced"], 4)
        set_cmd_calls = [m for m in self.session.methods if isinstance(m, SetMyCommands) and getattr(m.scope, "chat_id", None) == C2C_OP_ID]
        c2c_cmd_names = [c.command for c in set_cmd_calls[-1].commands]
        self.assertIn("cards", c2c_cmd_names)
        self.assertNotIn("report", c2c_cmd_names)
        self.assertNotIn("backup", c2c_cmd_names)

    def test_forced_join_preserves_deep_link_destination_and_inline_mode_shares_referral_product_card(self):
        referrer = self._user(REFERRER_ID, "معرف فعال", "ref_master")
        new_buyer = self._user(BUYER_ID, "خریدار جدید کانال", "chan_buyer")

        # 1. Referrer starts bot and searches inline `@ProDigitalShopBot Midjourney`
        self.send_text(referrer, "/start")
        ref_cust = Customer.objects.get(telegram_id=REFERRER_ID)
        ref_code = ensure_customer_referral_code(ref_cust)

        iq_methods = self.send_inline_query(referrer, "یک‌ماهه")
        iq_ans = next(m for m in iq_methods if isinstance(m, AnswerInlineQuery))
        self.assertEqual(len(iq_ans.results), 1)
        shared_url = iq_ans.results[0].reply_markup.inline_keyboard[0][0].url
        self.assertEqual(shared_url, f"https://t.me/ProDigitalShopBot?start=plan_{self.plan.pk}_ref_{ref_code}")

        # 2. Enable Forced Join with 1 required channel
        StorefrontSettings.objects.filter(pk=1).update(forced_join_enabled=True)
        RequiredJoinTarget.objects.create(
            title="کانال رسمی فروشگاه",
            kind=RequiredJoinTarget.Kind.CHANNEL,
            chat_reference="@ShopOfficialTest",
            join_url="https://t.me/ShopOfficialTest",
            is_active=True,
        )

        # 3. New buyer clicks the combined product + referral deep-link BEFORE joining channel:
        # - Referral attribution is bound immediately so referrer never loses credit!
        # - Forced-join gate button encodes `catalog:join:ok:plan:<id>` so confirming join lands directly on the plan!
        gate_methods = self.send_text(new_buyer, f"/start plan_{self.plan.pk}_ref_{ref_code}")
        gate_msg = next(m for m in gate_methods if isinstance(m, SendMessage))
        self.assertIn("عضویت الزامی", gate_msg.text)
        buyer_cust = Customer.objects.get(telegram_id=BUYER_ID)
        self.assertEqual(buyer_cust.referred_by_id, ref_cust.pk)

        # 4. Buyer joins the channel and taps "✅ عضو شدم / بررسی عضویت" -> lands directly on Midjourney plan photo card!
        self.session.joined_user_ids.add(BUYER_ID)
        resumed_methods = self.tap(new_buyer, gate_msg, "عضو شدم", msg_id=810)
        resumed_plan = next(m for m in resumed_methods if isinstance(m, SendPhoto))
        self.assertIn("Midjourney Pro", resumed_plan.caption)
        self.assertTrue(any("پرداخت آنلاین تومانی" in lbl for lbl in self.button_labels(resumed_plan)))
