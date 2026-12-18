"""End-to-end Telegram tests for mandatory channel & group subscription gate and /joins admin panel."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetChatMember, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberAdministrator,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberRestricted,
    Message,
    MessageEntity,
    Update,
    User,
)
from django.test import TransactionTestCase, override_settings

from catalog.models import Category, Product, ProductPlan, RequiredJoinTarget, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from telegram_bot import handlers
from telegram_bot.tests.test_gateway_flow import GatewayRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"j" * 32).decode("ascii")
ADMIN_ID = 949494949
BUYER_ID = 848484848
PUBLIC_CHANNEL_REF = "@ShopMandatoryChan"
PRIVATE_GROUP_ID = -1005556667778


class ForcedJoinRecordingSession(GatewayRecordingSession):
    def __init__(self):
        super().__init__()
        self.memberships: dict[tuple[str | int, int], str] = {}

    def set_status(self, chat_id: str | int, user_id: int, status: str) -> None:
        key_chat = int(chat_id) if isinstance(chat_id, str) and chat_id.lstrip("-").isdecimal() else chat_id
        self.memberships[(key_chat, int(user_id))] = status

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetChatMember):
            self.methods.append(method)
            raw_chat = method.chat_id
            key_chat = int(raw_chat) if isinstance(raw_chat, str) and raw_chat.lstrip("-").isdecimal() else raw_chat
            uid = int(method.user_id)
            status = self.memberships.get((key_chat, uid), "left")
            member_user = User(
                id=uid,
                is_bot=(uid == bot.id),
                first_name="ربات" if uid == bot.id else "کاربر",
            )
            if status == "administrator":
                admin_kwargs = {
                    k: False
                    for k, v in ChatMemberAdministrator.model_fields.items()
                    if v.is_required() and k != "user"
                }
                admin_kwargs.update(user=member_user, can_manage_chat=True, can_invite_users=True)
                return ChatMemberAdministrator(**admin_kwargs)
            if status == "member":
                return ChatMemberMember(user=member_user)
            if status == "restricted_member":
                restricted_kwargs = {
                    k: (0 if k == "until_date" else False)
                    for k, v in ChatMemberRestricted.model_fields.items()
                    if v.is_required() and k != "user"
                }
                restricted_kwargs.update(user=member_user, is_member=True)
                return ChatMemberRestricted(**restricted_kwargs)
            return ChatMemberLeft(user=member_user)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramForcedJoinEndToEndFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه عضویت اجباری",
            store_credit_enabled=True,
            support_tickets_enabled=True,
            forced_join_enabled=True,
        )
        cat = Category.objects.create(name="اشتراک‌ها", slug="fj-subs")
        self.product = Product.objects.create(category=cat, name="چت‌جی‌پی‌تی پلاس", slug="fj-chatgpt")
        self.plan = ProductPlan.objects.create(
            product=self.product, name="ماهانه", price=150000, duration_days=30,
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="FJ-CODE-1")

        self.session = ForcedJoinRecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        # Bot itself is administrator in both required channel and required group
        self.session.set_status(PUBLIC_CHANNEL_REF, self.bot.id, "administrator")
        self.session.set_status(PRIVATE_GROUP_ID, self.bot.id, "administrator")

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
            id=f"fj-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="fj-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_admin_manages_channel_and_group_and_user_blocked_until_joined_silent_next_times_and_reblocked_if_left(self):
        admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer = User(id=BUYER_ID, is_bot=False, first_name="مشتری")

        # 1. Admin opens /admin -> 🔒 عضویت اجباری کانال و گروه -> adds 1 public Channel + 1 private Group!
        [admin_home] = self.send_command(admin, "/admin")
        joins_panel = next(
            m for m in self.tap(admin, admin_home, "🔒 عضویت اجباری کانال و گروه") if isinstance(m, EditMessageText)
        )
        next(m for m in self.tap(admin, joins_panel, "➕ افزودن کانال جدید") if isinstance(m, EditMessageText))
        after_ch = next(
            m for m in self.send_text(admin, f"کانال رسمی فروشگاه\n{PUBLIC_CHANNEL_REF}")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("با موفقیت اضافه و فعال شد", after_ch.text)

        next(m for m in self.tap(admin, after_ch, "➕ افزودن گروه جدید") if isinstance(m, EditMessageText))
        after_gr = next(
            m
            for m in self.send_text(
                admin,
                f"گروه مشتریان فروشگاه\n{PRIVATE_GROUP_ID}\nhttps://t.me/+ShopPrivateGroupInvite",
            )
            if isinstance(m, EditMessageText)
        )
        self.assertIn("۲ مورد فعال (۱ کانال، ۱ گروه)", after_gr.text)
        self.assertEqual(RequiredJoinTarget.objects.active().count(), 2)

        # Admin runs live bot permission diagnostics
        diag_panel = next(
            m for m in self.tap(admin, after_gr, "🩺 بررسی دسترسی ربات") if isinstance(m, EditMessageText)
        )
        self.assertIn("ربات ادمین است", diag_panel.text)

        # 2. First-time user sends /start -> blocked by Mandatory Join Gate showing BOTH channel and group!
        [gate_msg] = self.send_command(buyer, "/start")
        self.assertIn("🔒 عضویت الزامی پیش از استفاده از ربات", gate_msg.text)
        self.assertIn("❌ کانال · کانال رسمی فروشگاه", gate_msg.text)
        self.assertIn("❌ گروه · گروه مشتریان فروشگاه", gate_msg.text)
        ch_btn = self.find_button(gate_msg, "📢 عضویت در کانال رسمی فروشگاه")
        gr_btn = self.find_button(gate_msg, "👥 عضویت در گروه مشتریان فروشگاه")
        self.assertEqual(ch_btn.url, f"https://t.me/{PUBLIC_CHANNEL_REF[1:]}")
        self.assertEqual(gr_btn.url, "https://t.me/+ShopPrivateGroupInvite")
        self.assertNotIn(self.product.name, gate_msg.text)

        # /wallet and /support are also gated before joining
        [wallet_gate] = self.send_command(buyer, "/wallet")
        self.assertIn("🔒 عضویت الزامی پیش از استفاده از ربات", wallet_gate.text)

        # 3. User joins ONLY the Channel, forgets the Group, and taps "✅ عضو شدم / بررسی عضویت"
        self.session.set_status(PUBLIC_CHANNEL_REF, buyer.id, "member")
        partial_methods = self.tap(buyer, gate_msg, "✅ عضو شدم / بررسی عضویت")
        partial_ans = next(m for m in partial_methods if isinstance(m, AnswerCallbackQuery))
        self.assertTrue(partial_ans.show_alert)
        self.assertIn("هنوز در همهٔ کانال‌ها و گروه‌های الزامی عضو نشده‌اید", partial_ans.text)
        partial_gate = next(m for m in partial_methods if isinstance(m, EditMessageText))
        self.assertIn("✅ کانال · کانال رسمی فروشگاه (عضو شدید)", partial_gate.text)
        self.assertIn("❌ گروه · گروه مشتریان فروشگاه", partial_gate.text)
        # Channel URL button is removed; only remaining Group URL button is shown
        self.assertEqual([b for b in self.buttons(partial_gate) if b.url], [gr_btn])

        # 4. User joins the Group too (even as restricted-but-member in a moderated supergroup) -> enters Storefront!
        self.session.set_status(PRIVATE_GROUP_ID, buyer.id, "restricted_member")
        ok_methods = self.tap(buyer, partial_gate, "✅ عضو شدم / بررسی عضویت")
        ok_ans = next(m for m in ok_methods if isinstance(m, AnswerCallbackQuery))
        self.assertFalse(ok_ans.show_alert)
        self.assertIn("عضویت شما تأیید شد", ok_ans.text)
        storefront_home = next(m for m in ok_methods if isinstance(m, EditMessageText))
        self.assertIn("فروشگاه عضویت اجباری", storefront_home.text)
        self.find_button(storefront_home, self.product.name)

        # 5. Next times user visits (/start, /wallet, tapping products):
        #    Automatically checked in background -> ZERO join prompt shown!
        [second_start] = self.send_command(buyer, "/start")
        self.assertNotIn("عضویت الزامی", second_start.text)
        self.find_button(second_start, self.product.name)

        [wallet_open] = self.send_command(buyer, "/wallet")
        self.assertNotIn("عضویت الزامی", wallet_open.text)
        self.assertIn("حساب من", wallet_open.text)

        prod_summary = next(
            m for m in self.tap(buyer, second_start, self.product.name) if isinstance(m, EditMessageText)
        )
        self.assertIn("۱۵۰٬۰۰۰ تومان", prod_summary.text)

        # 6. User leaves the Channel -> immediately tries to return home or send /start -> re-blocked!
        self.session.set_status(PUBLIC_CHANNEL_REF, buyer.id, "left")
        reblock_methods = self.tap(buyer, prod_summary, "🏠 خانه")
        reblock_ans = next(m for m in reblock_methods if isinstance(m, AnswerCallbackQuery))
        self.assertTrue(reblock_ans.show_alert)
        self.assertIn("ابتدا در کانال‌ها و گروه‌های الزامی عضو شوید", reblock_ans.text)
        reblock_gate = next(m for m in reblock_methods if isinstance(m, EditMessageText))
        self.assertIn("❌ کانال · کانال رسمی فروشگاه", reblock_gate.text)
        self.assertIn("✅ گروه · گروه مشتریان فروشگاه (عضو شدید)", reblock_gate.text)

        [reblock_start] = self.send_command(buyer, "/start")
        self.assertIn("🔒 عضویت الزامی پیش از استفاده از ربات", reblock_start.text)

        # 7. Admin archives the Channel from /joins (reducing active count to 1 Group) ->
        #    buyer (already in Group) immediately passes /start without any prompt!
        [joins_cmd] = self.send_command(admin, "/joins")
        archived_ch_panel = next(
            m for m in self.tap(admin, joins_cmd, "🟢 📢 کانال رسمی فروشگاه") if isinstance(m, EditMessageText)
        )
        self.assertIn("۱ مورد فعال (۰ کانال، ۱ گروه)", archived_ch_panel.text)

        [pass_after_archive] = self.send_command(buyer, "/start")
        self.assertNotIn("عضویت الزامی", pass_after_archive.text)
        self.find_button(pass_after_archive, self.product.name)

        # Admin permanently deletes the archived Channel and turns OFF master switch -> even leaving Group passes!
        deleted_panel = next(
            m for m in self.tap(admin, archived_ch_panel, "🗑️ حذف دائم") if isinstance(m, EditMessageText)
        )
        self.assertIn("برای همیشه حذف شد", deleted_panel.text)
        off_panel = next(
            m for m in self.tap(admin, deleted_panel, "کلید اصلی عضویت اجباری: فعال")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("وضعیت کلید اصلی · 🔴 غیرفعال", off_panel.text)

        self.session.set_status(PRIVATE_GROUP_ID, buyer.id, "left")
        [pass_when_disabled] = self.send_command(buyer, "/start")
        self.assertNotIn("عضویت الزامی", pass_when_disabled.text)
        self.find_button(pass_when_disabled, self.product.name)
