"""End-to-end Telegram tests for defining manual products in-bot, pre-payment account input, operator delivery & refund."""

import asyncio
import base64
from contextlib import ExitStack
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.test import TransactionTestCase, override_settings

from catalog.models import ProductPlan, StorefrontSettings
from orders.models import AdminAlertSettings, Customer, Order, PaymentGatewaySettings
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from telegram_bot import handlers
from telegram_bot.tests.test_forced_join_flow import ForcedJoinRecordingSession


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"n" * 32).decode("ascii")
ADMIN_ID = 949494949
BUYER_ID = 848484848
ALERT_GROUP_ID = -100555666777


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_ID}),
)
class TelegramManualFulfillmentFlowTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            store_name="فروشگاه اکانت‌های سفارشی",
            store_credit_enabled=True,
            forced_join_enabled=False,
        )
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)
        AdminAlertSettings.objects.create(
            enabled=True,
            target_chat_id=ALERT_GROUP_ID,
            target_chat_title="گروه اعلان اپراتورها",
            notify_successful_purchase=True,
            notify_low_stock=True,
            low_stock_threshold=3,
        )

        self.buyer_db = Customer.objects.create(
            telegram_id=BUYER_ID,
            display_name="مریم خریدار",
            username="maryam_plus",
        )
        adjust_customer_credit(
            customer=self.buyer_db,
            amount=360000,
            note="شارژ اولیه تست ربات تحویل دستی",
            reference="tg-manual-seed-1",
        )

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
            id=f"mn-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="mn-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def test_admin_defines_manual_plan_in_bot_buyer_submits_account_info_operator_delivers_and_refunds(self):
        admin = User(id=ADMIN_ID, is_bot=False, first_name="مدیر اپراتور")
        buyer = User(id=BUYER_ID, is_bot=False, first_name="مریم خریدار", username="maryam_plus")

        # 1. Admin opens /admin -> 👨‍💻 محصولات تحویل دستی و سفارش‌ها -> defines Category + Product + Plan with input!
        [admin_home] = self.send_command(admin, "/admin")
        manual_hub = next(
            m for m in self.tap(admin, admin_home, "👨‍💻 محصولات تحویل دستی و سفارش‌ها")
            if isinstance(m, EditMessageText)
        )
        step1_cat = next(
            m for m in self.tap(admin, manual_hub, "➕ تعریف محصول / پلن تحویل دستی جدید")
            if isinstance(m, EditMessageText)
        )
        next(m for m in self.tap(admin, step1_cat, "➕ ساخت دسته‌بندی جدید") if isinstance(m, EditMessageText))
        step2_prod = next(
            m for m in self.send_text(admin, "فعال‌سازی روی ایمیل مشتری") if isinstance(m, EditMessageText)
        )
        self.assertIn("گام ۲ از ۴", step2_prod.text)

        next(
            m for m in self.tap(admin, step2_prod, "➕ ساخت محصول جدید در این دسته") if isinstance(m, EditMessageText)
        )
        step3_mode = next(
            m
            for m in self.send_text(admin, "اشتراک ChatGPT Plus اختصاصی\nارتقای مستقیم روی اکانت شخصی شما")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("گام ۳ از ۴", step3_mode.text)

        step4_spec = next(
            m
            for m in self.tap(admin, step3_mode, "📝 بله — دریافت مشخصات اکانت از مشتری هنگام خرید")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("گام ۴ از ۴", step4_spec.text)

        created_hub = next(
            m
            for m in self.send_text(
                admin,
                "یک‌ماهه ارتقا روی ایمیل شما\n۱۸۰٬۰۰۰\n۳۰\nایمیل اکانت ChatGPT خود را وارد کنید",
            )
            if isinstance(m, EditMessageText)
        )
        self.assertIn("با موفقیت ساخته و در ویترین ربات فعال شد", created_hub.text)
        plan = ProductPlan.objects.get(name="یک‌ماهه ارتقا روی ایمیل شما")
        self.assertTrue(plan.manual_fulfillment)
        self.assertTrue(plan.requires_customer_input)
        self.assertEqual(plan.customer_input_prompt, "ایمیل اکانت ChatGPT خود را وارد کنید")

        # 2. Buyer opens /start -> sees newly created manual product (with 0 stock units!) -> payment gated on account input!
        [buyer_home] = self.send_command(buyer, "/start")
        self.assertIn("تحویل دستی", [b.text for b in self.buttons(buyer_home)][0])

        summary_gated = next(
            m for m in self.tap(buyer, buyer_home, "اشتراک ChatGPT Plus اختصاصی") if isinstance(m, EditMessageText)
        )
        gated_btn_texts = [b.text for b in self.buttons(summary_gated)]
        self.assertTrue(any("📝 ثبت مشخصات اکانت و ادامهٔ خرید" in t for t in gated_btn_texts))
        self.assertFalse(any("پرداخت با کیف‌پول" in t for t in gated_btn_texts))
        self.assertFalse(any("پرداخت با استارز" in t for t in gated_btn_texts))

        prompt_menu = next(
            m for m in self.tap(buyer, summary_gated, "📝 ثبت مشخصات اکانت و ادامهٔ خرید")
            if isinstance(m, EditMessageText)
        )
        self.assertIn("ایمیل اکانت ChatGPT خود را وارد کنید", prompt_menu.text)

        summary_ready = next(
            m for m in self.send_text(buyer, "maryam.plus@example.com") if isinstance(m, EditMessageText)
        )
        self.assertIn("maryam.plus@example.com", summary_ready.text)
        ready_btn_texts = [b.text for b in self.buttons(summary_ready)]
        self.assertTrue(any("✏️ ویرایش مشخصات اکانت" in t for t in ready_btn_texts))
        self.assertTrue(any("👛 پرداخت با کیف‌پول" in t for t in ready_btn_texts))
        self.assertTrue(any("⭐ پرداخت با استارز" in t for t in ready_btn_texts))

        # 3. Buyer pays Order #1 with Wallet -> operator & alert group immediately receive maryam.plus@example.com!
        confirm_wallet_1 = next(
            m for m in self.tap(buyer, summary_ready, "👛 پرداخت با کیف‌پول") if isinstance(m, EditMessageText)
        )
        self.assertIn("maryam.plus@example.com", confirm_wallet_1.text)
        paid_1_methods = self.tap(buyer, confirm_wallet_1, "✅ تأیید و پرداخت")
        paid_1_menu = next(m for m in paid_1_methods if isinstance(m, EditMessageText))
        self.assertIn("توسط اپراتور انجام و نتیجه در همین گفت‌وگو برایتان ارسال خواهد شد", paid_1_menu.text)
        self.assertEqual(int(confirmed_toman_balance(self.buyer_db.pk)), 180000)

        admin_pushes_1 = [
            m for m in paid_1_methods if isinstance(m, SendMessage) and int(m.chat_id) == ADMIN_ID
        ]
        self.assertEqual(len(admin_pushes_1), 1)
        self.assertIn("maryam.plus@example.com", admin_pushes_1[0].text)

        group_pushes_1 = [
            m for m in paid_1_methods if isinstance(m, SendMessage) and int(m.chat_id) == ALERT_GROUP_ID
        ]
        self.assertEqual(len(group_pushes_1), 1)
        self.assertIn("maryam.plus@example.com", group_pushes_1[0].text)

        # 4. Operator opens /manual -> completes Order #1 -> Buyer immediately receives protected delivery message!
        [op_queue_1] = self.send_command(admin, "/manual")
        self.assertIn("سفارش‌های منتظر انجام اپراتور · ۱ سفارش", op_queue_1.text)
        self.assertIn("maryam.plus@example.com", op_queue_1.text)

        ord1_detail = next(
            m for m in self.tap(admin, op_queue_1, "👨‍💻 بررسی و تحویل") if isinstance(m, EditMessageText)
        )
        self.assertIn("maryam.plus@example.com", ord1_detail.text)
        next(
            m for m in self.tap(admin, ord1_detail, "✅ ثبت تکمیل و ارسال تحویل به مشتری")
            if isinstance(m, EditMessageText)
        )
        deliver_methods = self.send_text(
            admin,
            "اشتراک ChatGPT Plus یک‌ماهه روی ایمیل maryam.plus@example.com فعال شد ✅",
        )
        buyer_deliveries = [
            m for m in deliver_methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID
        ]
        self.assertEqual(len(buyer_deliveries), 1)
        self.assertTrue(buyer_deliveries[0].protect_content)
        self.assertIn("📦 سفارش شما آماده است", buyer_deliveries[0].text)
        self.assertIn("maryam.plus@example.com فعال شد ✅", buyer_deliveries[0].text)

        # Buyer opens Account -> Purchase History -> Order #1 detail and sees saved input + 📦 دریافت دوباره button!
        [acc_menu] = self.send_command(buyer, "/wallet")
        purchases_menu = next(
            m for m in self.tap(buyer, acc_menu, "خرید", msg_id=190) if isinstance(m, EditMessageText)
        )
        purchase_detail_1 = next(
            m for m in self.tap(buyer, purchases_menu, "جزئیات ۱", msg_id=190) if isinstance(m, EditMessageText)
        )
        self.assertIn("مشخصات ثبت‌شدهٔ شما · maryam.plus@example.com", purchase_detail_1.text)
        self.find_button(purchase_detail_1, "📦 دریافت دوباره")

        # 5. Buyer places Order #2 with another email -> Operator cancels & refunds it from /manual -> wallet restored!
        [buyer_home_2] = self.send_command(buyer, "/start")
        summary_2_gated = next(
            m for m in self.tap(buyer, buyer_home_2, "اشتراک ChatGPT Plus اختصاصی", msg_id=200)
            if isinstance(m, EditMessageText)
        )
        next(
            m for m in self.tap(buyer, summary_2_gated, "📝 ثبت مشخصات اکانت و ادامهٔ خرید", msg_id=200)
            if isinstance(m, EditMessageText)
        )
        summary_2_ready = next(
            m for m in self.send_text(buyer, "already.subscribed@example.com") if isinstance(m, EditMessageText)
        )
        confirm_wallet_2 = next(
            m for m in self.tap(buyer, summary_2_ready, "👛 پرداخت با کیف‌پول", msg_id=200)
            if isinstance(m, EditMessageText)
        )
        self.tap(buyer, confirm_wallet_2, "✅ تأیید و پرداخت", msg_id=200)
        self.assertEqual(int(confirmed_toman_balance(self.buyer_db.pk)), 0)

        [op_queue_2] = self.send_command(admin, "/manual")
        self.assertIn("سفارش‌های منتظر انجام اپراتور · ۱ سفارش", op_queue_2.text)
        ord2_detail = next(
            m for m in self.tap(admin, op_queue_2, "👨‍💻 بررسی و تحویل", msg_id=300) if isinstance(m, EditMessageText)
        )
        self.assertIn("already.subscribed@example.com", ord2_detail.text)
        next(
            m for m in self.tap(admin, ord2_detail, "↩️ لغو سفارش و بازگشت وجه به کیف‌پول مشتری", msg_id=300)
            if isinstance(m, EditMessageText)
        )
        refund_methods = self.send_text(admin, "این ایمیل در حال حاضر دارای اشتراک فعال ChatGPT Plus است")
        self.assertEqual(int(confirmed_toman_balance(self.buyer_db.pk)), 180000)

        buyer_refund_pushes = [
            m for m in refund_methods if isinstance(m, SendMessage) and int(m.chat_id) == BUYER_ID
        ]
        self.assertEqual(len(buyer_refund_pushes), 1)
        self.assertIn("ℹ️ لغو سفارش و بازگشت وجه به کیف‌پول", buyer_refund_pushes[0].text)
        self.assertIn("۱۸۰٬۰۰۰ تومان", buyer_refund_pushes[0].text)

        orders = list(Order.objects.order_by("pk"))
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0].manual_fulfillment_status, Order.ManualFulfillmentStatus.DELIVERED)
        self.assertEqual(orders[1].manual_fulfillment_status, Order.ManualFulfillmentStatus.REFUNDED)
