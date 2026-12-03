"""Opt-in baseline on Django's disposable test database: manage.py test orders.benchmark_storefront."""

import base64
import math
import platform
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

import django
from psycopg import Cursor
from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.template.response import SimpleTemplateResponse
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock_crypto import seal_payload
from orders.models import Customer, DeliveryJob, Order, OrderSettlement, PaymentReceipt
from telegram_bot.catalog import PURCHASES, StorePage
from telegram_bot.handlers import create_dispatcher
from telegram_bot.tests.test_catalog_flow import RecordingSession


WARMUPS = 3
SAMPLES = 20
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Samples:
    def __init__(self):
        self.rows = []
        self.template_ms = 0
        self.query_times = []
        self.health_checks = 0

    @contextmanager
    def instrument_sql(self):
        # Django's persistent connection health check uses a psycopg cursor
        # directly. Count it along with ORM reads without retaining the SQL.
        execute = Cursor.execute

        def timed_execute(cursor, statement, *args, **kwargs):
            start = perf_counter_ns()
            try:
                return execute(cursor, statement, *args, **kwargs)
            finally:
                self.query_times.append((perf_counter_ns() - start) / 1e6)
                if statement == "SELECT 1":
                    self.health_checks += 1

        with patch.object(Cursor, "execute", timed_execute):
            yield

    @contextmanager
    def capture(self):
        self.query_times.clear()
        self.health_checks = 0
        self.template_ms = 0
        start = perf_counter_ns()
        yield
        elapsed = (perf_counter_ns() - start) / 1e6
        self.rows.append((elapsed, len(self.query_times), sum(self.query_times), self.template_ms, self.health_checks))

    def report(self, label):
        elapsed, counts, sql_ms, template_ms, checks = zip(*self.rows[WARMUPS:])
        print(
            f"{label} median_ms={median(elapsed):.3f} p95_ms={sorted(elapsed)[math.ceil(.95*SAMPLES)-1]:.3f} "
            f"queries={min(counts)}..{max(counts)} sql_median_ms={median(sql_ms):.3f} "
            f"template_median_ms={median(template_ms):.3f} health_checks={min(checks)}..{max(checks)}", flush=True,
        )
        self.rows.clear()


def inventory(plan, serial, status, order=None):
    ciphertext, fingerprint = seal_payload(f"SYNTHETIC-{status}-{serial}")
    return StockUnit(plan=plan, order=order, kind=StockUnit.Kind.CODE, status=status,
                     fingerprint=fingerprint, ciphertext=ciphertext)


@override_settings(
    DEBUG=False, BOT_STORE_NAME="فروشگاه نمونه", BOT_WEBSITE_URL="", BOT_SUPPORT_URL="",
    STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"b" * 32).decode("ascii"),
)
class StorefrontBaseline(TransactionTestCase):
    def setUp(self):
        self.assertEqual(connection.vendor, "postgresql")
        category = Category.objects.create(name="اشتراک", slug="bench")
        products = Product.objects.bulk_create([
            Product(category=category, name=f"محصول {i}", sort_order=i, slug=f"bench-{i}") for i in range(40)
        ])
        self.small, self.large = products[:2]
        plans = ProductPlan.objects.bulk_create([
            ProductPlan(product=product, name=f"پلن {n}", price=350000, duration_days=30, sort_order=n)
            for product in products for n in range(96 if product == self.large else 8)
        ])
        customers = Customer.objects.bulk_create([
            Customer(telegram_id=7_500_000_000 + i, display_name="مشتری نمونه") for i in range(65)
        ])
        self.regular, self.short_history = customers[0], customers[-1]
        orders = []
        for index, customer in enumerate(customers):
            for n in range(7 if customer == self.short_history else 64):
                serial = len(orders)
                plan = plans[serial % len(plans)]
                placed_at = EPOCH + timedelta(minutes=serial)
                orders.append(Order(
                    customer=customer, plan=plan, attempt_key=f"bench-{index}-{n}",
                    reserved_until=placed_at + timedelta(minutes=10), number=f"bench-{serial:06}",
                    placed_at=placed_at, product_name=plan.product.name, plan_name=plan.name,
                    duration_days=plan.duration_days, amount=plan.price, unit=ProductPlan.PRICE_UNIT,
                    status=Order.Status.CONFIRMED,
                ))
        Order.objects.bulk_create(orders, batch_size=500)
        units = [
            inventory(plan, f"{plan.pk}-{i}", StockUnit.Status.AVAILABLE if i < 4 else StockUnit.Status.ARCHIVED)
            for plan in plans for i in range(5)
        ]
        units.extend(inventory(order.plan, order.number, StockUnit.Status.SOLD, order) for order in orders)
        StockUnit.objects.bulk_create(units, batch_size=500)
        OrderSettlement.objects.bulk_create([
            OrderSettlement(order=order, reference=order.number, settled_at=order.placed_at, amount=order.amount)
            for order in orders
        ], batch_size=500)
        PaymentReceipt.objects.bulk_create([
            PaymentReceipt(order=order, reference=order.number, reported_customer_id=order.customer_id,
                           outcome=PaymentReceipt.Outcome.APPLIED, settled_at=order.placed_at,
                           amount=order.amount, settled_amount=order.amount, unit=order.unit, settled_unit=order.unit)
            for order in orders
        ], batch_size=500)
        DeliveryJob.objects.bulk_create([
            DeliveryJob(order=order, status=DeliveryJob.Status.DELIVERED, attempts=1,
                        telegram_message_id=100 + n, delivered_at=order.placed_at) for n, order in enumerate(orders)
        ], batch_size=500)
        operator = get_user_model().objects.create_user(username="bench-operator", is_staff=True)
        operator.user_permissions.add(Permission.objects.get(content_type__app_label="orders", codename="view_order"))
        self.client.force_login(operator)
        with connection.cursor() as cursor:
            for model in (Product, ProductPlan, StockUnit, Customer, Order, OrderSettlement, PaymentReceipt, DeliveryJob):
                cursor.execute(f"ANALYZE {connection.ops.quote_name(model._meta.db_table)}")
            cursor.execute("SHOW server_version")
            pg_version = cursor.fetchone()[0]
        print(f"system={platform.system()} {platform.release()} arch={platform.machine()} "
              f"python={platform.python_version()} django={django.get_version()} postgresql={pg_version} "
              f"products={len(products)} plans={len(plans)} stock={len(units)} customers={len(customers)} "
              f"orders={len(orders)} warmups={WARMUPS} samples={SAMPLES}", flush=True)

    def test_baseline(self):
        session = RecordingSession()
        bot = Bot("12345:benchmark-only", session=session)
        dispatcher = create_dispatcher()
        samples = Samples()
        with samples.instrument_sql():
            async_to_sync(self.measure_menus)(dispatcher, bot, session, samples)
        url = reverse("admin:orders_order_changelist")
        original = SimpleTemplateResponse.render

        def timed_render(response):
            start = perf_counter_ns()
            try:
                return original(response)
            finally:
                samples.template_ms += (perf_counter_ns() - start) / 1e6

        with patch.object(SimpleTemplateResponse, "render", timed_render), samples.instrument_sql():
            for _ in range(WARMUPS + SAMPLES):
                with samples.capture():
                    response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertGreater(len(response.context_data["cl"].result_list), 0)
        samples.report("admin_orders")

    async def measure_menus(self, dispatcher, bot, session, samples):
        await dispatcher.emit_startup(bot=bot)
        try:
            for label, data, buyer in (
                ("private_start", None, self.regular),
                ("product_8_plans", StorePage().selection(self.small.pk), self.regular),
                ("product_96_plans", StorePage().selection(self.large.pk), self.regular),
                ("purchases_64", PURCHASES, self.regular),
                ("purchases_7", PURCHASES, self.short_history),
            ):
                user = User(id=buyer.telegram_id, is_bot=False, first_name=buyer.display_name)
                message = Message(message_id=100, date=EPOCH, chat=Chat(id=user.id, type="private"),
                                  from_user=user, text="/start", entities=[MessageEntity(type="bot_command", offset=0, length=6)])
                for i in range(WARMUPS + SAMPLES):
                    if data is None:
                        update = Update(update_id=i, message=message)
                    else:
                        query = CallbackQuery(id=str(i), from_user=user, message=message, chat_instance="test", data=data)
                        update = Update(update_id=i, callback_query=query)
                    with samples.capture():
                        await dispatcher.feed_update(bot, update)
                    self.assertTrue(samples.query_times)
                    self.assertIsInstance(session.methods[-1], SendMessage if data is None else EditMessageText)
                    session.methods.clear()
                samples.report(label)
        finally:
            await dispatcher.emit_shutdown(bot=bot)
            await session.close()
