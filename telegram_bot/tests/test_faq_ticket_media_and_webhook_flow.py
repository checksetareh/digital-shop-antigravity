"""End-to-end Telegram tests for pre-ticket FAQ (/faq), ticket photo screenshots, and Telegram Webhook mode."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMyCommands,
    DeleteWebhook,
    EditMessageText,
    GetMe,
    GetWebhookInfo,
    SendDocument,
    SendMessage,
    SendPhoto,
    SetMyCommands,
    SetWebhook,
)
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    Document,
    Message,
    MessageEntity,
    PhotoSize,
    Update,
    User,
    WebhookInfo,
)
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings, SupportFaqItem, TOMAN_UNIT
from catalog.selectors import get_storefront_config
from catalog.stock import create_stock_unit
from orders.models import Customer, Order, SupportMessage, SupportTicket
from orders.payments import VerifiedPayment, finalize_payment
from orders.reservations import start_purchase
from orders.support import reply_to_support_ticket
from orders.test_faq_ticket_media_and_webhook import MINIMAL_PNG_BYTES
from telegram_bot import handlers, support_worker
from telegram_bot.tests.test_catalog_flow import RecordingSession
from telegram_bot.webhook_views import (
    WEBHOOK_SECRET_HEADER,
    resolve_telegram_webhook_secret,
    set_webhook_runtime_for_testing,
)


ADMIN_ID = 959595959
BUYER_ID = 858585858
FAKE_TOKEN = "123456789:TEST_ONLY_FAKE_TOKEN"


class PhotoAwareRecordingSession(RecordingSession):
    """Extend RecordingSession to record SendPhoto and SendDocument calls in addition to text methods."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendDocument):
            self.methods.append(method)
            fname = method.document.filename if isinstance(method.document, BufferedInputFile) else "items.txt"
            size = len(method.document.data) if isinstance(method.document, BufferedInputFile) else 64
            return Message(
                message_id=300 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                caption=method.caption,
                document=Document(
                    file_id=f"doc_fid_{len(self.methods)}",
                    file_unique_id=f"doc_uniq_{len(self.methods)}",
                    file_name=fname,
                    file_size=size,
                ),
            ).as_(bot)
        if isinstance(method, SendPhoto):
            self.methods.append(method)
            return Message(
                message_id=200 + len(self.methods),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                caption=method.caption,
                photo=[
                    PhotoSize(
                        file_id="AgACAgQAAxkBAAIBReturnedPhotoId",
                        file_unique_id=" uniq_ret_photo",
                        width=800,
                        height=600,
                    )
                ],
                reply_markup=method.reply_markup,
            ).as_(bot)
        return await super().make_request(bot, method, timeout=timeout)


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_ID}), SUPPORT_TICKETS_ENABLED=True)
class TelegramFaqAndPhotoTicketFlowTests(TransactionTestCase):
    def setUp(self):
        self.temp_media = tempfile.mkdtemp(prefix="agy_bot_ticket_media_")
        self.addCleanup(lambda: shutil.rmtree(self.temp_media, ignore_errors=True))
        self.enterContext(override_settings(MEDIA_ROOT=Path(self.temp_media)))

        self.cat = Category.objects.create(name="هوش مصنوعی", slug="bot-faq-ai")
        self.prod = Product.objects.create(category=self.cat, name="اکانت کلود پرو", slug="bot-faq-claude")
        self.plan = ProductPlan.objects.create(product=self.prod, name="ماهانه", price=390000, duration_days=30)
        StorefrontSettings.objects.create(
            pk=1,
            support_tickets_enabled=True,
            warranty_claims_enabled=True,
            support_faq_enabled=True,
        )

        self.buyer_customer = Customer.objects.create(telegram_id=BUYER_ID, display_name="مشتری تست FAQ")
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="CLAUDE-PRO-ACCOUNT-01")
        started = start_purchase(
            customer=self.buyer_customer,
            plan=self.plan,
            attempt_key="faq-war-attempt-77",
        )
        finalize_payment(
            VerifiedPayment(
                order_id=started.pk,
                customer_id=self.buyer_customer.pk,
                reference="TX-FAQ-WAR-77",
                amount=Decimal("390000"),
                unit=TOMAN_UNIT,
                settled_amount=Decimal("390000"),
                settled_unit=TOMAN_UNIT,
                settled_at=datetime.now(timezone.utc),
            )
        )
        self.order = Order.objects.get(pk=started.pk)

        self.session = PhotoAwareRecordingSession()
        self.bot = Bot(token=FAKE_TOKEN, session=self.session)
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
        sends = [m for m in self.feed(message=msg) if isinstance(m, SendMessage)]
        self.assertEqual(len(sends), 1)
        return sends[0]

    def send_text(self, user: User, text: str):
        msg = Message(
            message_id=self.update_id + 50,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=text,
        )
        return self.feed(message=msg)

    def send_photo(self, user: User, file_id: str, caption: str | None = None):
        msg = Message(
            message_id=self.update_id + 80,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            caption=caption,
            photo=[
                PhotoSize(file_id=f"{file_id}_thumb", file_unique_id=f"u1_{file_id}", width=160, height=120),
                PhotoSize(file_id=file_id, file_unique_id=f"u2_{file_id}", width=1280, height=720),
            ],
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
            text=getattr(menu, "text", None) or getattr(menu, "caption", None) or "منوی قبلی",
            reply_markup=menu.reply_markup,
        )
        query = CallbackQuery(
            id=f"faq-cb-{self.update_id + 1}",
            from_user=user,
            chat_instance="faq-chat",
            data=button.callback_data,
            message=message,
        )
        return self.feed(callback_query=query)

    def last_edit(self, methods):
        edits = [m for m in methods if isinstance(m, EditMessageText)]
        self.assertTrue(edits, f"Expected EditMessageText in {[type(m).__name__ for m in methods]}")
        return edits[-1]

    def test_admin_manages_faq_text_and_count_in_bot_and_customer_uses_pre_ticket_and_warranty_faq(self):
        admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer_user = User(id=BUYER_ID, is_bot=False, first_name="خریدار")

        # 1. Admin opens /faq and customizes intro text + max displayed count (2) + adds 3 FAQs
        faq_hub = self.send_command(admin_user, "/faq")
        self.assertIn("مدیریت سؤالات پرتکرار پیش از تیکت", faq_hub.text)

        prompt_intro = self.last_edit(self.tap(admin_user, faq_hub, "متن راهنمای بالای صفحه"))
        faq_hub = self.last_edit(self.send_text(admin_user, "لطفاً پیش از ارسال پیام به پشتیبانی، موارد زیر را ببینید:"))
        self.assertIn("لطفاً پیش از ارسال پیام به پشتیبانی", faq_hub.text)

        prompt_max = self.last_edit(self.tap(admin_user, faq_hub, "سقف تعداد نمایش"))
        self.assertIn("حداکثر تعداد", prompt_max.text)
        faq_hub = self.last_edit(self.send_text(admin_user, "2"))
        self.assertEqual(get_storefront_config().support_faq_max_items, 2)

        # Add 3 general/all FAQs + 1 warranty FAQ
        for q_text, a_text, scope_btn in (
            ("چگونه کد تخفیف بزنم؟", "در صفحهٔ خلاصهٔ سفارش دکمهٔ ثبت کد تخفیف را بزنید.", "همهٔ بخش‌ها"),
            ("زمان تحویل سفارش چقدر است؟", "سفارش‌های خودکار در کمتر از ۳ ثانیه تحویل می‌شوند.", "فقط پیش از ثبت تیکت عمومی"),
            ("آیا امکان خرید تعدادی هست؟", "بله، تا سقف مشخص‌شده در پنل.", "فقط پیش از ثبت تیکت عمومی"),
            ("اکانت خطای محدودیت ریجن می‌دهد", "لطفاً IP خود را روی سرور اروپا یا آمریکا قرار دهید.", "فقط پیش از درخواست گارانتی"),
        ):
            scope_menu = self.last_edit(self.tap(admin_user, faq_hub, "افزودن سؤال پرتکرار جدید"))
            add_prompt = self.last_edit(self.tap(admin_user, scope_menu, scope_btn))
            self.assertIn("عنوان سؤال", add_prompt.text)
            detail_menu = self.last_edit(self.send_text(admin_user, f"{q_text}\n{a_text}"))
            self.assertIn(q_text, detail_menu.text)
            faq_hub = self.last_edit(self.tap(admin_user, detail_menu, "فهرست سؤالات پرتکرار"))

        self.assertEqual(SupportFaqItem.objects.active().count(), 4)

        # 2. Customer opens /support -> sees both '➕ ثبت تیکت جدید' and '❓ سؤالات پرتکرار و راهنمای فوری'
        sup_hub = self.send_command(buyer_user, "/support")
        btn_texts = [b.text for b in self.buttons(sup_hub)]
        self.assertTrue(any("سؤالات پرتکرار" in t for t in btn_texts))

        # Tapping '➕ ثبت تیکت جدید' opens the pre-ticket FAQ gate with custom intro and MAX 2 FAQ buttons!
        pre_faq = self.last_edit(self.tap(buyer_user, sup_hub, "ثبت تیکت جدید"))
        self.assertIn("لطفاً پیش از ارسال پیام به پشتیبانی، موارد زیر را ببینید:", pre_faq.text)
        faq_buttons = [b.text for b in self.buttons(pre_faq) if b.text.startswith("❓ ")]
        self.assertEqual(len(faq_buttons), 2)
        self.assertIn("چگونه کد تخفیف بزنم؟", faq_buttons[0])
        self.assertIn("زمان تحویل سفارش چقدر است؟", faq_buttons[1])

        # Customer taps an FAQ button, sees instant answer, then taps 'پاسخ را نیافتم — ادامه و ثبت تیکت'
        ans_menu = self.last_edit(self.tap(buyer_user, pre_faq, "چگونه کد تخفیف بزنم؟"))
        self.assertIn("در صفحهٔ خلاصهٔ سفارش دکمهٔ ثبت کد تخفیف را بزنید.", ans_menu.text)
        topic_picker = self.last_edit(self.tap(buyer_user, ans_menu, "پاسخ را نیافتم — ادامه و ثبت تیکت"))
        self.assertIn("انتخاب موضوع تیکت جدید", topic_picker.text)

        # 3. Warranty flow on buyer's order also shows warranty-scoped pre-ticket FAQ first!
        wallet_menu = self.send_command(buyer_user, "/wallet")
        purchases_menu = self.last_edit(self.tap(buyer_user, wallet_menu, "خریدهای من"))
        ord_detail = self.last_edit(self.tap(buyer_user, purchases_menu, "جزئیات ۱ · اکانت کلود پرو"))
        war_faq = self.last_edit(self.tap(buyer_user, ord_detail, "درخواست گارانتی"))
        self.assertIn("راهنمای فوری عیب‌یابی پیش از ثبت گارانتی", war_faq.text)
        war_btn_texts = [b.text for b in self.buttons(war_faq)]
        self.assertTrue(any("اکانت خطای محدودیت ریجن می‌دهد" in t for t in war_btn_texts))
        war_prompt = self.last_edit(self.tap(buyer_user, war_faq, "مشکل پابرجاست — ادامه و ثبت درخواست گارانتی"))
        self.assertIn("ثبت درخواست گارانتی و تعویض اکانت", war_prompt.text)

        # 4. Admin toggles pre-ticket FAQ OFF -> '➕ ثبت تیکت جدید' goes straight to topic picker
        faq_hub = self.send_command(admin_user, "/faq")
        faq_hub = self.last_edit(self.tap(admin_user, faq_hub, "نمایش پیش از تیکت: فعال"))
        self.assertFalse(get_storefront_config().support_faq_enabled)

        sup_hub2 = self.send_command(buyer_user, "/support")
        direct_topics = self.last_edit(self.tap(buyer_user, sup_hub2, "ثبت تیکت جدید"))
        self.assertIn("انتخاب موضوع تیکت جدید", direct_topics.text)

    def test_photo_screenshot_tickets_two_way_telegram_and_web_admin_delivery(self):
        admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")
        buyer_user = User(id=BUYER_ID, is_bot=False, first_name="خریدار")

        # 0 active FAQs -> '➕ ثبت تیکت جدید' opens topic picker directly
        sup_hub = self.send_command(buyer_user, "/support")
        topics = self.last_edit(self.tap(buyer_user, sup_hub, "ثبت تیکت جدید"))
        prompt = self.last_edit(self.tap(buyer_user, topics, "پیگیری سفارش و تحویل"))
        self.assertIn("اسکرین‌شات", prompt.text)

        # 1. Buyer sends a PHOTO screenshot with caption to open the ticket
        methods = self.send_photo(
            buyer_user,
            file_id="AgACAgQAAxkBAAIBBuyerErrorShot01",
            caption="اسکرین‌شات خطای ورود اکانت کلود",
        )
        ticket_view = self.last_edit(methods)
        ticket = SupportTicket.objects.get(customer=self.buyer_customer)
        self.assertIn(ticket.number, ticket_view.text)

        # Admin immediately receives a SendPhoto notification with the buyer's screenshot!
        admin_photos = [m for m in methods if isinstance(m, SendPhoto) and int(m.chat_id) == ADMIN_ID]
        self.assertEqual(len(admin_photos), 1)
        self.assertEqual(admin_photos[0].photo, "AgACAgQAAxkBAAIBBuyerErrorShot01")
        self.assertIn("اسکرین‌شات خطای ورود اکانت کلود", admin_photos[0].caption)

        # 2. Admin taps 'مشاهده و پاسخ سریع' on the photo notification and replies with a PHOTO screenshot (no caption!)
        adm_ticket_view = self.last_edit(self.tap(admin_user, admin_photos[0], "مشاهده و پاسخ سریع"))
        self.assertIn("مشاهدهٔ تصاویر پیوست تیکت", [b.text for b in self.buttons(adm_ticket_view)][1])
        adm_reply_prompt = self.last_edit(self.tap(admin_user, adm_ticket_view, "ارسال پاسخ پشتیبانی به مشتری"))
        self.assertIn("تصویر راهنما", adm_reply_prompt.text)

        adm_reply_methods = self.send_photo(
            admin_user,
            file_id="AgACAgQAAxkBAAIBAdminGuideShot02",
            caption=None,
        )
        buyer_photos = [m for m in adm_reply_methods if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(buyer_photos), 1)
        self.assertEqual(buyer_photos[0].photo, "AgACAgQAAxkBAAIBAdminGuideShot02")
        self.assertIn(ticket.number, buyer_photos[0].caption)

        # 3. Staff replies from Django Web Panel with a local uploaded PNG image -> support_worker sends SendPhoto!
        uploaded = SimpleUploadedFile("web_fix.png", MINIMAL_PNG_BYTES, content_type="image/png")
        reply_to_support_ticket(
            ticket_id=ticket.pk,
            body="تصویر تنظیمات درست از پنل وب پیوست شد.",
            attachment_image=uploaded,
        )
        offset = len(self.session.methods)
        flushed = self.runner.run(support_worker.flush_support_notifications(self.bot))
        self.assertEqual(flushed, 1)
        web_to_tg_photos = [
            m for m in self.session.methods[offset:] if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID
        ]
        self.assertEqual(len(web_to_tg_photos), 1)
        self.assertIn("تصویر تنظیمات درست از پنل وب پیوست شد.", web_to_tg_photos[0].caption)

        # 4. Buyer taps '🖼️ مشاهدهٔ تصاویر پیوست' inside ticket detail -> receives all 3 attached images in chat
        buyer_ticket_detail = self.last_edit(self.tap(buyer_user, buyer_photos[0], "مشاهدهٔ تیکت"))
        gallery_methods = self.tap(buyer_user, buyer_ticket_detail, "مشاهدهٔ تصاویر پیوست")
        gallery_photos = [m for m in gallery_methods if isinstance(m, SendPhoto) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(gallery_photos), 3)
        self.assertEqual(SupportMessage.objects.filter(ticket=ticket).count(), 3)

    def test_multi_unit_bulk_order_warranty_requires_explicit_unit_selection_and_preserves_healthy_units(self):
        from orders.support import create_support_ticket
        from orders.warranty import issue_warranty_stock_replacement

        admin_user = User(id=ADMIN_ID, is_bot=False, first_name="مدیر")

        bulk_prod = Product.objects.create(category=self.cat, name="اشتراک اسپاتیفای گروهی", slug="bulk-war-spot")
        bulk_plan = ProductPlan.objects.create(product=bulk_prod, name="یک‌ماهه", price=150000, duration_days=30)
        u1 = create_stock_unit(plan=bulk_plan, kind=StockUnit.Kind.CODE, payload="SPOT-UNIT-1-HEALTHY")
        u2 = create_stock_unit(plan=bulk_plan, kind=StockUnit.Kind.CODE, payload="SPOT-UNIT-2-BROKEN")
        u3 = create_stock_unit(plan=bulk_plan, kind=StockUnit.Kind.CODE, payload="SPOT-UNIT-3-HEALTHY")
        u4 = create_stock_unit(plan=bulk_plan, kind=StockUnit.Kind.CODE, payload="SPOT-UNIT-4-REPLACEMENT")
        u5 = create_stock_unit(plan=bulk_plan, kind=StockUnit.Kind.CODE, payload="SPOT-UNIT-5-SPARE")

        bulk_order = start_purchase(
            customer=self.buyer_customer,
            plan=bulk_plan,
            attempt_key="bulk-war-3x-attempt",
            quantity=3,
        )
        finalize_payment(
            VerifiedPayment(
                order_id=bulk_order.pk,
                customer_id=self.buyer_customer.pk,
                reference="TX-BULK-WAR-3X",
                amount=Decimal("450000"),
                unit=TOMAN_UNIT,
                settled_amount=Decimal("450000"),
                settled_unit=TOMAN_UNIT,
                settled_at=datetime.now(timezone.utc),
            )
        )
        bulk_order.refresh_from_db()

        # Domain guard: calling replacement on a multi-unit order WITHOUT specifying faulty unit(s) MUST fail!
        with self.assertRaises(ValidationError):
            issue_warranty_stock_replacement(order_id=bulk_order.pk)

        ticket, _ = create_support_ticket(
            customer=self.buyer_customer,
            body="از ۳ اکانت اسپاتیفای، کد دوم (SPOT-UNIT-2-BROKEN) کار نمی‌کند.",
            category=SupportTicket.Category.ORDER,
            order=bulk_order,
        )

        # Admin opens the ticket in Telegram and taps the warranty replace button
        tickets_hub = self.send_command(admin_user, "/tickets")
        adm_ticket = self.last_edit(self.tap(admin_user, tickets_hub, ticket.number))
        picker = self.last_edit(self.tap(admin_user, adm_ticket, "تعویض یک‌کلیکه با اکانت سالم از انبار"))

        # None of the 3 units are pre-selected (all 3 have '⬜', none have '☑️')
        unit_btns = [b.text for b in self.buttons(picker) if "SPOT-UNIT-" in b.text]
        self.assertEqual(len(unit_btns), 3)
        self.assertTrue(all(t.startswith("⬜") for t in unit_btns), unit_btns)

        # Tapping confirm before selecting any faulty unit refuses to touch unit #1!
        still_picker = self.last_edit(self.tap(admin_user, picker, "ابتدا واحد(های) معیوب را از فهرست بالا تیک بزنید"))
        self.assertIn("حداقل یک اکانت/کد معیوب را از فهرست تیک بزنید", still_picker.text)
        u1.refresh_from_db()
        self.assertEqual(u1.status, StockUnit.Status.SOLD)

        # Admin explicitly checks ONLY unit #2 ('SPOT-UNIT-2-BROKEN') and confirms replacement
        checked_picker = self.last_edit(self.tap(admin_user, still_picker, "SPOT-UNIT-2-BROKEN"))
        confirm_methods = self.tap(admin_user, checked_picker, "تعویض ۱ واحد انتخاب‌شده و ارسال فوری از انبار")
        done_view = self.last_edit(confirm_methods)
        self.assertIn("تخصیص یافت", done_view.text)

        # Unit #1 and Unit #3 remain untouched SOLD on bulk_order; ONLY Unit #2 is ARCHIVED, and Unit #4 took its place!
        for obj in (u1, u2, u3, u4, u5):
            obj.refresh_from_db()
        self.assertEqual((u1.status, u1.order_id), (StockUnit.Status.SOLD, bulk_order.pk))
        self.assertEqual((u2.status, u2.order_id), (StockUnit.Status.ARCHIVED, None))
        self.assertEqual((u3.status, u3.order_id), (StockUnit.Status.SOLD, bulk_order.pk))
        self.assertEqual((u4.status, u4.order_id), (StockUnit.Status.SOLD, bulk_order.pk))
        self.assertEqual((u5.status, u5.order_id), (StockUnit.Status.AVAILABLE, None))

        # Updated .txt delivery sent to buyer contains u1, u3, and u4 — and NOT the broken u2!
        docs = [m for m in confirm_methods if isinstance(m, SendDocument) and int(m.chat_id) == BUYER_ID]
        self.assertEqual(len(docs), 1)
        delivered_txt = docs[0].document.data.decode("utf-8")
        self.assertIn("SPOT-UNIT-1-HEALTHY", delivered_txt)
        self.assertIn("SPOT-UNIT-3-HEALTHY", delivered_txt)
        self.assertIn("SPOT-UNIT-4-REPLACEMENT", delivered_txt)
        self.assertNotIn("SPOT-UNIT-2-BROKEN", delivered_txt)


@override_settings(TELEGRAM_BOT_TOKEN=FAKE_TOKEN)
class TelegramWebhookViewAndCommandTests(TransactionTestCase):
    def setUp(self):
        self.cat = Category.objects.create(name="ابزارها", slug="wh-tools")
        self.prod = Product.objects.create(category=self.cat, name="سرویس وب‌هوک", slug="wh-prod")
        ProductPlan.objects.create(product=self.prod, name="ماهانه", price=150000, duration_days=30)

        self.session = PhotoAwareRecordingSession()
        self.bot = Bot(token=FAKE_TOKEN, session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.runner = self.enterContext(asyncio.Runner())
        self.addCleanup(lambda: self.runner.run(self.session.close()))
        self.worker_lifecycle = self.enterContext(ExitStack())
        self.runner.run(self.dispatcher.emit_startup(bot=self.bot))
        self.worker_lifecycle.callback(lambda: self.runner.run(self.dispatcher.emit_shutdown(bot=self.bot)))
        set_webhook_runtime_for_testing(self.bot, self.dispatcher)
        self.addCleanup(lambda: set_webhook_runtime_for_testing(None, None))

    def test_webhook_returns_404_when_disabled_403_on_bad_secret_and_200_on_valid_signed_update(self):
        wh_url = reverse("telegram_webhook")
        start_payload = {
            "update_id": 5001,
            "message": {
                "message_id": 10,
                "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": BUYER_ID, "type": "private"},
                "from": {"id": BUYER_ID, "is_bot": False, "first_name": "کاربر وب‌هوک"},
                "text": "/start",
                "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
            },
        }

        # 1. Default TELEGRAM_WEBHOOK_ENABLED=False -> 404 Not Found
        with self.settings(TELEGRAM_WEBHOOK_ENABLED=False):
            r404 = self.client.post(wh_url, data=json.dumps(start_payload), content_type="application/json")
            self.assertEqual(r404.status_code, 404)

        # 2. TELEGRAM_WEBHOOK_ENABLED=True -> enforces POST and X-Telegram-Bot-Api-Secret-Token
        with self.settings(TELEGRAM_WEBHOOK_ENABLED=True, TELEGRAM_WEBHOOK_SECRET="My_Valid_Webhook-Secret_2027"):
            r405 = self.client.get(wh_url)
            self.assertEqual(r405.status_code, 405)

            r403_missing = self.client.post(wh_url, data=json.dumps(start_payload), content_type="application/json")
            self.assertEqual(r403_missing.status_code, 403)

            r403_wrong = self.client.post(
                wh_url,
                data=json.dumps(start_payload),
                content_type="application/json",
                headers={WEBHOOK_SECRET_HEADER: "wrong-token"},
            )
            self.assertEqual(r403_wrong.status_code, 403)
            self.assertEqual(len(self.session.methods), 0)

            # Valid secret token -> 200 OK and dispatches /start SendMessage!
            r200 = self.client.post(
                wh_url,
                data=json.dumps(start_payload),
                content_type="application/json",
                headers={WEBHOOK_SECRET_HEADER: "My_Valid_Webhook-Secret_2027"},
            )
            self.assertEqual(r200.status_code, 200)
            self.assertEqual(r200.json(), {"ok": True})
            sends = [m for m in self.session.methods if isinstance(m, SendMessage)]
            self.assertEqual(len(sends), 1)
            btn_labels = [btn.text for row in sends[0].reply_markup.inline_keyboard for btn in row]
            self.assertTrue(any("سرویس وب‌هوک" in lbl for lbl in btn_labels), btn_labels)


@override_settings(
    TELEGRAM_BOT_TOKEN=FAKE_TOKEN,
    TELEGRAM_PROXY_URL="",
    PAYMENT_PUBLIC_BASE_URL="https://shop.example.com",
    TELEGRAM_WEBHOOK_BASE_URL="",
    TELEGRAM_WEBHOOK_PATH="/telegram/webhook/",
)
class ConfigureTelegramWebhookCommandTests(SimpleTestCase):
    def setUp(self):
        self.identity = User(id=123456789, is_bot=True, first_name="فروشگاه", username="shop_prod_bot")
        self.webhook_info = WebhookInfo(url="", has_custom_certificate=False, pending_update_count=0)
        self.called_methods = []
        self.enterContext(patch.object(AiohttpSession, "make_request", side_effect=self._fake_telegram_api))

    async def _fake_telegram_api(self, bot, method, timeout=None):
        self.called_methods.append(method)
        if isinstance(method, GetMe):
            return self.identity
        if isinstance(method, GetWebhookInfo):
            return self.webhook_info
        if isinstance(method, (SetWebhook, DeleteWebhook, SetMyCommands, DeleteMyCommands)):
            return True
        self.fail(f"Unexpected Telegram method: {type(method).__name__}")

    def test_configure_webhook_set_info_delete_and_runbot_guard(self):
        out = StringIO()
        call_command("configure_telegram_webhook", "--set", "--drop-pending", stdout=out)
        set_calls = [m for m in self.called_methods if isinstance(m, SetWebhook)]
        self.assertEqual(len(set_calls), 1)
        self.assertEqual(set_calls[0].url, "https://shop.example.com/telegram/webhook/")
        self.assertEqual(set_calls[0].secret_token, resolve_telegram_webhook_secret())
        self.assertTrue(set_calls[0].drop_pending_updates)
        self.assertIn("https://shop.example.com/telegram/webhook/", out.getvalue())

        # --info reports current webhook
        self.webhook_info = WebhookInfo(
            url="https://shop.example.com/telegram/webhook/",
            has_custom_certificate=False,
            pending_update_count=2,
        )
        info_out = StringIO()
        call_command("configure_telegram_webhook", "--info", stdout=info_out)
        self.assertIn("@shop_prod_bot", info_out.getvalue())
        self.assertIn("https://shop.example.com/telegram/webhook/", info_out.getvalue())

        # When TELEGRAM_WEBHOOK_ENABLED=True, `runbot` refuses to start Long Polling
        with self.settings(TELEGRAM_WEBHOOK_ENABLED=True):
            with self.assertRaisesRegex(CommandError, "TELEGRAM_WEBHOOK_ENABLED"):
                call_command("runbot", stdout=StringIO())

        # --delete removes the webhook cleanly
        del_out = StringIO()
        call_command("configure_telegram_webhook", "--delete", stdout=del_out)
        self.assertTrue(any(isinstance(m, DeleteWebhook) for m in self.called_methods))
        self.assertIn("حذف شد", del_out.getvalue())
