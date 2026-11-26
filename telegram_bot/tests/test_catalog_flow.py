"""Exercise real aiogram routing and Django admin against synthetic test data."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from asgiref.sync import sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan
from telegram_bot import handlers


class RecordingSession(BaseSession):
    """Return Telegram-shaped responses without an HTTP client or network calls."""

    def __init__(self):
        super().__init__()
        self.methods = []
        self.closed = False
        self.edit_error = None
        self.answer_error = None

    async def close(self):
        self.closed = True

    async def make_request(self, bot, method, timeout=None):
        self.methods.append(method)
        if isinstance(method, EditMessageText) and self.edit_error:
            raise TelegramBadRequest(method=method, message=self.edit_error)
        if isinstance(method, AnswerCallbackQuery):
            if self.answer_error:
                raise TelegramBadRequest(method=method, message=self.answer_error)
            return True
        if isinstance(method, GetMe):
            return User(
                id=bot.id, is_bot=True, first_name="ربات آزمایشی", username="catalog_test_bot"
            )
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=getattr(method, "message_id", None) or 100,
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
                reply_markup=method.reply_markup,
            ).as_(bot)
        raise AssertionError(f"Unexpected Telegram operation: {type(method).__name__}")

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Catalog browsing must not download files")
        yield b""  # Keep this override an async generator, like BaseSession.


class CatalogBotFlowTests(TransactionTestCase):
    """Real transactions allow the worker to close old ORM connections safely."""

    def setUp(self):
        self.category = Category.objects.create(name="اشتراک‌ها", slug="subscriptions")
        self.product = Product.objects.create(
            category=self.category, name="سرویس موسیقی", slug="music",
            description="توضیح محصول آزمایشی",
        )
        self.plan = ProductPlan.objects.create(
            product=self.product, name="پلن ماهانه", price=100000, duration_days=30,
        )
        self.admin_user = get_user_model().objects.create_superuser(
            username="catalog-bot-test-admin", password=None,
        )
        self.client.force_login(self.admin_user)
        self.session = RecordingSession()
        self.bot = Bot(token="123456789:TEST_ONLY_FAKE_TOKEN", session=self.session)
        self.dispatcher = handlers.create_dispatcher()
        self.update_id = 0
        self.chat_id = 987654321
        self.telegram_user = User(id=self.chat_id, is_bot=False, first_name="کاربر آزمایشی")
        # One event loop for the whole conversation, just like the polling worker.
        self.runner = self.enterContext(asyncio.Runner())
        self.addCleanup(lambda: self.runner.run(self.session.close()))
        self.web_connection_options = (
            connection.settings_dict["CONN_MAX_AGE"], connection.settings_dict["CONN_HEALTH_CHECKS"],
        )
        self.worker_lifecycle = self.enterContext(ExitStack())
        self.runner.run(self.dispatcher.emit_startup(bot=self.bot))
        self.worker_lifecycle.callback(lambda: self.runner.run(self.dispatcher.emit_shutdown(bot=self.bot)))

    def feed(self, **payload):
        self.update_id += 1
        offset = len(self.session.methods)
        update = Update(update_id=self.update_id, **payload)
        self.runner.run(self.dispatcher.feed_update(self.bot, update))
        return self.session.methods[offset:]

    def start(self):
        methods = self.feed(message=Message(
            message_id=self.update_id + 1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"),
            from_user=self.telegram_user,
            text="/start",
            entities=[MessageEntity(type="bot_command", offset=0, length=6)],
        ))
        sends = [method for method in methods if isinstance(method, SendMessage)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].chat_id, self.chat_id)
        self.assertIsNotNone(sends[0].reply_markup)
        return sends[0]

    def make_callback(self, data, callback_id, *, source=None, with_message=True):
        message = Message(
            message_id=100,
            date=datetime.now(timezone.utc),
            chat=Chat(id=self.chat_id, type="private"),
            from_user=User(id=self.bot.id, is_bot=True, first_name="ربات آزمایشی"),
            text=source.text if source else "منوی قبلی",
            reply_markup=source.reply_markup if source else None,
        ) if with_message else None
        return CallbackQuery(
            id=callback_id, from_user=self.telegram_user, chat_instance="test-chat",
            data=data, message=message,
        )

    def callback(self, data, *, source=None, with_message=True, handled=True):
        query = self.make_callback(
            data, f"catalog-test-{self.update_id + 1}", source=source, with_message=with_message,
        )
        methods = self.feed(callback_query=query)
        answers = [method for method in methods if isinstance(method, AnswerCallbackQuery)]
        edits = [method for method in methods if isinstance(method, EditMessageText)]
        self.assertFalse(any(isinstance(method, SendMessage) for method in methods))
        if not handled:
            self.assertEqual(answers, [])
            self.assertEqual(edits, [])
            return None
        self.assertEqual([answer.callback_query_id for answer in answers], [query.id])
        if not with_message:
            self.assertTrue(answers[0].show_alert)
            self.assertIn("/start", answers[0].text)
            self.assertEqual(edits, [])
            return None
        self.assertFalse(answers[0].show_alert)
        self.assertEqual(len(edits), 1)
        self.assertLess(methods.index(answers[0]), methods.index(edits[0]))
        self.assertEqual((edits[0].chat_id, edits[0].message_id), (self.chat_id, 100))
        self.assertIsNotNone(edits[0].reply_markup)
        return edits[0]

    def buttons(self, menu):
        return [button for row in menu.reply_markup.inline_keyboard for button in row]

    def find_button(self, menu, label):
        matches = [button for button in self.buttons(menu) if label in button.text]
        self.assertEqual(len(matches), 1, (label, [button.text for button in self.buttons(menu)]))
        return matches[0]

    def tap(self, menu, label):
        return self.callback(self.find_button(menu, label).callback_data, source=menu)

    def assert_summary(self, menu, plan_name, price, duration):
        self.assertIn(plan_name, menu.text)
        self.assertIn(f"{price} تومان", menu.text)
        self.assertIn(f"{duration} روز", menu.text)

    def add_yearly_plan(self):
        return ProductPlan.objects.create(
            product=self.product, name="پلن سالانه", price=890000, duration_days=365,
        )

    def admin_action(self, instance, action):
        response = self.client.post(
            reverse(f"admin:catalog_{instance._meta.model_name}_changelist"),
            {"action": action, "_selected_action": [instance.pk]},
        )
        self.assertEqual(response.status_code, 302)
        instance.refresh_from_db()

    def assert_unavailable(self, data, source=None):
        menu = self.callback(data, source=source)
        self.assertRegex(menu.text, "دسترس|بایگانی|قابل فروش نیست|موجود نیست")
        self.assertTrue(any("بازگشت" in button.text for button in self.buttons(menu)))
        return menu

    def catalog_snapshot(self):
        return {
            model._meta.label: list(model.objects.order_by("pk").values())
            for app_label in ("catalog", "orders")
            for model in apps.get_app_config(app_label).get_models()
        }

    def test_start_lists_products_and_single_sellable_plan_opens_summary(self):
        home = self.start()
        self.assertEqual(self.find_button(home, self.product.name).text, self.product.name)
        self.assertNotIn(self.category.name, [button.text for button in self.buttons(home)])
        summary = self.tap(home, self.product.name)
        self.assertIn(self.product.name, summary.text)
        self.assert_summary(summary, self.plan.name, "۱۰۰٬۰۰۰", "۳۰")
        self.assertEqual(self.tap(summary, "بازگشت").reply_markup, home.reply_markup)

    def test_equal_product_names_have_independent_buttons_ordered_by_admin(self):
        self.product.sort_order = 10
        self.product.save(update_fields=["sort_order"])
        other_category = Category.objects.create(name="نرم‌افزار", slug="software")
        other = Product.objects.create(
            category=other_category, name=self.product.name, slug="other", sort_order=1,
        )
        other_plan = ProductPlan.objects.create(
            product=other, name="اشتراک کوتاه", price=99, duration_days=7,
        )
        home = self.start()
        rows = [row for row in home.reply_markup.inline_keyboard if row[0].text == self.product.name]
        self.assertEqual([len(row) for row in rows], [1, 1])
        first, second = [row[0].callback_data for row in rows]
        self.assertNotEqual(first, second)
        self.assert_summary(self.callback(first, source=home), other_plan.name, "۹۹", "۷")
        self.assert_summary(self.callback(second, source=home), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_multiplan_buttons_show_ordered_terms_and_stale_price_uses_admin_edit(self):
        self.plan.sort_order = 7
        self.plan.save(update_fields=["sort_order"])
        yearly = self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        monthly_button = self.find_button(choices, self.plan.name)
        yearly_button = self.find_button(choices, yearly.name)
        self.assertLess(self.buttons(choices).index(yearly_button), self.buttons(choices).index(monthly_button))
        self.assertIn("۱۰۰٬۰۰۰ تومان", monthly_button.text)
        self.assertIn("۳۰ روز", monthly_button.text)
        self.assertIn("۸۹۰٬۰۰۰ تومان", yearly_button.text)
        self.assertIn("۳۶۵ روز", yearly_button.text)
        self.assertNotEqual(monthly_button.callback_data, yearly_button.callback_data)
        response = self.client.post(
            reverse("admin:catalog_productplan_change", args=[self.plan.pk]),
            {
                "product": self.product.pk, "name": "اشتراک تازه",
                "price": "275000", "duration_days": "45", "is_active": "on",
                "sort_order": "7", "_save": "ذخیره",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.price, Decimal("275000"))

        summary = self.callback(monthly_button.callback_data, source=choices)
        self.assert_summary(summary, "اشتراک تازه", "۲۷۵٬۰۰۰", "۴۵")
        self.assertIn("قیمت", summary.text)
        self.assertIn("تغییر", summary.text)
        returned = self.tap(summary, "بازگشت")
        new_monthly = self.find_button(returned, "اشتراک تازه")
        self.assertIn("۲۷۵٬۰۰۰ تومان", new_monthly.text)
        self.assertIn("۴۵ روز", new_monthly.text)
        fresh_summary = self.callback(new_monthly.callback_data, source=returned)
        self.assertNotIn("تغییر", fresh_summary.text)

    def test_single_plan_product_rechecks_cardinality_when_opening_old_button(self):
        home = self.start()
        yearly = self.add_yearly_plan()
        choices = self.tap(home, self.product.name)
        self.assertIn("۳۶۵ روز", self.find_button(choices, yearly.name).text)
        self.admin_action(self.plan, "archive_selected")
        self.assert_unavailable(self.find_button(choices, self.plan.name).callback_data, choices)
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, yearly.name, "۸۹۰٬۰۰۰", "۳۶۵")
        self.assertEqual(self.tap(summary, "بازگشت").reply_markup, self.start().reply_markup)

    def test_single_plan_product_shows_new_price_when_reopened_from_old_storefront(self):
        old_home = self.start()
        self.plan.price = Decimal("350000")
        self.plan.save(update_fields=["price"])
        summary = self.tap(old_home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۳۵۰٬۰۰۰", "۳۰")
        self.assertIn("تغییر", summary.text)

    def test_back_from_summary_keeps_plan_list_after_only_one_choice_remains(self):
        yearly = self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        summary = self.tap(choices, self.plan.name)
        self.admin_action(yearly, "archive_selected")

        remaining = self.tap(summary, "بازگشت")
        self.assertIn("۳۰ روز", self.find_button(remaining, self.plan.name).text)
        self.assertFalse(any(yearly.name in button.text for button in self.buttons(remaining)))
        returned = self.tap(remaining, "بازگشت")
        self.assert_summary(self.tap(returned, self.product.name), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_old_plan_button_cannot_select_a_plan_moved_to_another_product(self):
        self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        old_button = self.find_button(choices, self.plan.name)
        other = Product.objects.create(category=self.category, name="محصول دوم", slug="second")
        self.plan.product = other
        self.plan.save(update_fields=["product"])

        stale = self.assert_unavailable(old_button.callback_data, choices)
        current = self.tap(stale, "بازگشت")
        self.assert_summary(self.tap(current, other.name), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_buttons_sent_before_storefront_redesign_read_the_live_catalog(self):
        legacy_category = self.callback(f"catalog:category:{self.category.pk}")
        self.find_button(legacy_category, self.product.name)
        for data in (f"catalog:product:{self.product.pk}", f"catalog:plan:{self.plan.pk}"):
            with self.subTest(data=data):
                self.assert_summary(self.callback(data), self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_back_restores_category_and_page_for_single_and_multiple_plans(self):
        high_id = 2**63 - 1
        category = Category.objects.create(pk=high_id, name="کتاب‌ها", slug="books")
        self.product.sort_order = 3
        self.product.save(update_fields=["sort_order"])
        books = []
        for index in range(10):
            book = Product.objects.create(
                pk=high_id - index, category=category, name=f"کتاب {index}", slug=f"book-{index}",
                sort_order=2 * index,
            )
            ProductPlan.objects.create(
                product=book, name="ماهانه", duration_days=30, price=120000,
            )
            books.append(book)
        for index in range(1, 9):
            ProductPlan.objects.create(
                pk=high_id - index, product=books[9], name=f"گزینه {index}", duration_days=index,
                price=999_999_999_999, sort_order=index,
            )

        home = self.start()
        self.find_button(home, self.product.name)
        self.find_button(home, books[0].name)
        page = self.callback(f"catalog:category:{category.pk}:2")
        names = [button.text for button in self.buttons(page)]
        book_names = {book.name for book in books}
        self.assertEqual([name for name in names if name in book_names], [books[8].name, books[9].name])
        self.assertNotIn(self.product.name, names)

        single = self.tap(page, books[8].name)
        self.assert_summary(single, "ماهانه", "۱۲۰٬۰۰۰", "۳۰")
        self.assertEqual(self.tap(single, "بازگشت").reply_markup, page.reply_markup)
        plans = self.tap(page, books[9].name)
        later_plans = self.tap(plans, "بعدی")
        summary = self.tap(later_plans, "گزینه 8")
        self.assert_summary(summary, "گزینه 8", "۹۹۹٬۹۹۹٬۹۹۹٬۹۹۹", "۸")
        back_to_plans = self.tap(summary, "بازگشت")
        self.assertEqual(back_to_plans.reply_markup, later_plans.reply_markup)
        self.assertEqual(self.tap(back_to_plans, "بازگشت").reply_markup, page.reply_markup)
        for menu in (page, single, plans, later_plans, summary):
            for button in self.buttons(menu):
                self.assertLessEqual(len(button.callback_data.encode("utf-8")), 64)

    def test_stale_category_buttons_recheck_membership_and_offer_a_working_return(self):
        self.add_yearly_plan()
        remaining = Product.objects.create(category=self.category, name="محصول باقی‌مانده", slug="remaining")
        ProductPlan.objects.create(product=remaining, name="روزانه", duration_days=1, price=5000)
        other_category = Category.objects.create(name="کتاب‌ها", slug="books")
        other = Product.objects.create(category=other_category, name="کتاب صوتی", slug="audio-book")
        page = self.callback(f"catalog:category:{self.category.pk}")
        product_button = self.find_button(page, self.product.name)
        plans = self.tap(page, self.product.name)
        plan_button = self.find_button(plans, self.plan.name)

        self.plan.price = Decimal("220000")
        self.plan.save(update_fields=["price"])
        repriced = self.callback(plan_button.callback_data, source=plans)
        self.assertIn("تغییر", repriced.text)
        self.assert_summary(repriced, self.plan.name, "۲۲۰٬۰۰۰", "۳۰")

        self.plan.product = other
        self.plan.save(update_fields=["product"])
        stale_plan = self.assert_unavailable(plan_button.callback_data, plans)
        recovered = self.tap(stale_plan, "بازگشت")
        self.find_button(recovered, remaining.name)
        self.assertNotIn(other.name, [button.text for button in self.buttons(recovered)])

        self.product.category = other_category
        self.product.save(update_fields=["category"])
        stale_product = self.assert_unavailable(product_button.callback_data, page)
        scoped = self.tap(stale_product, "بازگشت")
        self.find_button(scoped, remaining.name)
        self.assertNotIn(self.product.name, [button.text for button in self.buttons(scoped)])

        self.admin_action(self.category, "archive_selected")
        archived = self.assert_unavailable(product_button.callback_data, page)
        self.assertEqual(self.tap(archived, "بازگشت").reply_markup, self.start().reply_markup)

    def test_archive_and_restore_product_control_existing_buttons_and_recovery(self):
        self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        self.admin_action(self.product, "archive_selected")
        old_product = self.find_button(home, self.product.name)
        unavailable = self.assert_unavailable(old_product.callback_data, home)
        self.assert_unavailable(self.find_button(choices, self.plan.name).callback_data, choices)
        returned = self.tap(unavailable, "بازگشت")
        self.assertNotIn(self.product.name, [button.text for button in self.buttons(returned)])
        self.assertEqual(returned.reply_markup, self.start().reply_markup)
        self.admin_action(self.product, "restore_selected")
        restored = self.callback(old_product.callback_data, source=home)
        self.assertIn("۳۰ روز", self.find_button(restored, self.plan.name).text)

    def test_category_archive_invalidates_current_and_legacy_buttons(self):
        self.add_yearly_plan()
        home = self.start()
        choices = self.tap(home, self.product.name)
        self.admin_action(self.category, "archive_selected")
        self.assert_unavailable(self.find_button(choices, self.plan.name).callback_data, choices)
        for data in (
            self.find_button(home, self.product.name).callback_data,
            f"catalog:category:{self.category.pk}", f"catalog:product:{self.product.pk}",
            f"catalog:plan:{self.plan.pk}",
        ):
            with self.subTest(callback=data):
                self.assert_unavailable(data)
        self.product.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertTrue(self.product.is_active)
        self.assertTrue(self.plan.is_active)
        self.admin_action(self.category, "restore_selected")
        restored = self.tap(home, self.product.name)
        self.assertIn("۱۰۰٬۰۰۰ تومان", self.find_button(restored, self.plan.name).text)

    def test_deleted_plan_and_product_leave_recoverable_old_buttons(self):
        home = self.start()
        old_product = self.find_button(home, self.product.name)
        for instance in (self.plan, self.product):
            self.admin_action(instance, "archive_selected")
            response = self.client.post(
                reverse(f"admin:catalog_{instance._meta.model_name}_delete", args=[instance.pk]),
                {"post": "yes"},
            )
            self.assertEqual(response.status_code, 302)
            self.assertFalse(type(instance).objects.filter(pk=instance.pk).exists())
        for data in (old_product.callback_data, f"catalog:plan:{self.plan.pk}", f"catalog:product:{self.product.pk}"):
            with self.subTest(callback=data):
                self.assert_unavailable(data)

    def test_non_sellable_rows_are_hidden_and_archived_plans_do_not_prevent_shortcut(self):
        archived_category = Category.objects.create(name="دسته پنهان", slug="hidden", is_active=False)
        hidden = Product.objects.create(category=archived_category, name="محصول پنهان", slug="hidden-product")
        ProductPlan.objects.create(product=hidden, name="پلن مخفی", price=500, duration_days=1)
        empty = Product.objects.create(category=self.category, name="بدون پلن", slug="without-plan")
        archived = ProductPlan.objects.create(
            product=self.product, name="پلن بایگانی", price=75000, duration_days=20, is_active=False,
        )
        home = self.start()
        names = [button.text for button in self.buttons(home)]
        self.assertNotIn(hidden.name, names)
        self.assertNotIn(empty.name, names)
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۱۰۰٬۰۰۰", "۳۰")
        self.assertNotIn(archived.name, summary.text)
        self.assert_unavailable(f"catalog:plan:{archived.pk}")

    def test_empty_store_and_malformed_callbacks_offer_working_navigation(self):
        self.admin_action(self.product, "archive_selected")
        empty = self.start()
        self.assertTrue(empty.text)
        self.assertNotIn(self.product.name, [button.text for button in self.buttons(empty)])
        for data in (
            "catalog:", "catalog:unknown", "catalog:home:extra",
            "catalog:product:-1", "catalog:plan:999999999999999999999999",
            "catalog:P1..0", "catalog:P1.0.1", "catalog:S1.2.1.1.-1",
            "catalog:S" + "z" * 56, "catalog:P۱.۱.۰",
            "cat:!", "cat:AA==", "cat:" + "A" * 60,
        ):
            with self.subTest(data=data):
                menu = self.callback(data)
                returned = self.tap(menu, "بازگشت")
                self.assertEqual(returned.reply_markup, empty.reply_markup)

    def test_callbacks_without_catalog_data_are_safely_ignored(self):
        for data in (None, "", "unrelated:action"):
            with self.subTest(callback=data):
                self.callback(data, handled=False)

    def test_catalog_callback_without_message_is_acknowledged(self):
        self.callback("catalog:home", with_message=False)

    def test_callback_is_acknowledged_once_before_catalog_read(self):
        home = self.start()
        offset = len(self.session.methods)
        read_menu = handlers.read_menu

        async def checked_read(data):
            self.assertEqual([type(m) for m in self.session.methods[offset:]], [AnswerCallbackQuery])
            return await read_menu(data)

        with patch.object(handlers, "read_menu", new_callable=AsyncMock, side_effect=checked_read) as read:
            self.tap(home, self.product.name)
        read.assert_awaited_once()

    def test_worker_reuses_connection_for_fresh_reads_and_closes_it_at_shutdown(self):
        @sync_to_async
        def worker_connection():
            return connection.connection

        home = self.start()
        raw = self.runner.run(worker_connection())
        self.assertIsNotNone(raw)
        self.plan.price = Decimal("350000")
        self.plan.save(update_fields=["price"])
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۳۵۰٬۰۰۰", "۳۰")
        self.assertIs(self.runner.run(worker_connection()), raw)
        self.assertEqual(
            (connection.settings_dict["CONN_MAX_AGE"], connection.settings_dict["CONN_HEALTH_CHECKS"]),
            self.web_connection_options,
        )

        self.worker_lifecycle.close()
        self.assertTrue(raw.closed)
        self.assertIsNone(self.runner.run(worker_connection()))

    def test_uneditable_message_is_acknowledged_once_without_sending_a_copy(self):
        home = self.start()
        for error in ("message to edit not found", "message can't be edited"):
            with self.subTest(error=error):
                self.session.edit_error = "Bad Request: " + error
                self.tap(home, self.product.name)

    def test_expired_callback_acknowledgment_does_not_repeat_successful_edit(self):
        home = self.start()
        self.session.answer_error = "Bad Request: query is too old or query ID is invalid"
        summary = self.tap(home, self.product.name)
        self.assert_summary(summary, self.plan.name, "۱۰۰٬۰۰۰", "۳۰")

    def test_simultaneous_repeated_taps_only_edit_the_original_message(self):
        home = self.start()
        product = self.find_button(home, self.product.name)
        self.tap(home, self.product.name)
        self.session.edit_error = "Bad Request: message is not modified"
        offset = len(self.session.methods)

        async def tap_together():
            updates = []
            for _ in range(3):
                self.update_id += 1
                query = self.make_callback(product.callback_data, f"quick-{self.update_id}", source=home)
                updates.append(Update(update_id=self.update_id, callback_query=query))
            await asyncio.gather(*(self.dispatcher.feed_update(self.bot, update) for update in updates))
            return [update.callback_query.id for update in updates]

        ids = self.runner.run(tap_together())
        operations = self.session.methods[offset:]
        self.assertCountEqual(
            [method.callback_query_id for method in operations if isinstance(method, AnswerCallbackQuery)], ids,
        )
        self.assertFalse(any(isinstance(method, SendMessage) for method in operations))
        for method in operations:
            if isinstance(method, EditMessageText):
                self.assertEqual((method.chat_id, method.message_id), (self.chat_id, 100))

    def test_browsing_only_reads_catalog_and_orders_and_offers_no_checkout(self):
        self.add_yearly_plan()
        before = self.catalog_snapshot()
        home = self.start()
        choices = self.tap(home, self.product.name)
        summary = self.tap(choices, self.plan.name)
        returned = self.tap(summary, "بازگشت")
        self.assertEqual(self.catalog_snapshot(), before)
        for menu in (home, choices, summary, returned):
            for button in self.buttons(menu):
                self.assertFalse(button.pay)
                self.assertIsNone(button.url)
                self.assertTrue(button.callback_data.startswith("catalog:"))
                self.assertLessEqual(len(button.callback_data.encode("utf-8")), 64)
