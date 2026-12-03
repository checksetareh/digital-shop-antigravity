"""Reproducible mixed read traffic on a disposable Django test database."""

import asyncio
import base64
import math
import platform
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from threading import Event, Thread
from time import perf_counter
from unittest.mock import patch

import django
from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.core.handlers.wsgi import WSGIHandler
from django.db import connection, connections
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from psycopg import Cursor

from catalog.models import Category, Product, ProductPlan, StockUnit
from telegram_bot import handlers
from telegram_bot.catalog import ACCOUNT, HOME, StorePage
from telegram_bot.tests.test_catalog_flow import RecordingSession
from .benchmark_load import require_test_database
from .benchmark_storefront import EPOCH, inventory
from .models import CreditEntry, Customer, DeliveryJob, Order, OrderSettlement, PaymentReceipt


ROUTES = ("storefront", "search", "product", "account", "admin_orders")
# Closed-loop users. One cycle visits each route exactly once, in staggered order.
PHASES = (
    ("normal", 5, 3), ("ramp15", 15, 1), ("ramp30", 30, 1), ("ramp50", 50, 1),
    ("pre_spike", 5, 1), ("spike", 50, 1), ("recovery", 5, 3),
)
STORE = "فروشگاه آزمایش بار"
TERM = "هوش مصنوعی"
ACTIVE = ContextVar("load_read_sample", default=None)


@dataclass
class Sample:
    route: str
    ms: float = 0
    queries: int = 0
    sql_ms: float = 0
    connect_ms: float = 0
    connections: int = 0
    dispatch_wait_ms: float = 0
    error: str = ""
    reply: str = ""


def _ms(start):
    return (perf_counter() - start) * 1000


def _percentile(samples, attr, fraction):
    ordered = sorted(getattr(sample, attr) for sample in samples)
    return round(ordered[math.ceil(len(ordered) * fraction) - 1], 2)


def _summary(samples, wall):
    return {
        "n": len(samples), "rps": round(len(samples) / wall, 2),
        "p50_ms": _percentile(samples, "ms", .50), "p95_ms": _percentile(samples, "ms", .95),
        "queries_mean": round(sum(row.queries for row in samples) / len(samples), 2),
        "queries_range": [min(row.queries for row in samples), max(row.queries for row in samples)],
        "sql_p95_ms": _percentile(samples, "sql_ms", .95),
        "connections": sum(row.connections for row in samples),
        "connect_p95_ms": _percentile(samples, "connect_ms", .95),
        "dispatch_wait_p95_ms": _percentile(samples, "dispatch_wait_ms", .95),
        "errors": sum(bool(row.error) for row in samples),
        "error_types": dict(Counter(row.error for row in samples if row.error)),
    }


@contextmanager
def _instrument(loop):
    # A ContextVar follows each update through asgiref and each HTTP request through
    # to_thread. Count psycopg SQL (including health probes), never retain its text.
    execute = Cursor.execute
    connect = DatabaseWrapper.get_new_connection
    submit = loop.run_in_executor

    def execute_sql(cursor, *args, **kwargs):
        sample = ACTIVE.get()
        start = perf_counter()
        try:
            return execute(cursor, *args, **kwargs)
        finally:
            if sample:
                sample.queries += 1
                sample.sql_ms += _ms(start)

    def open_connection(db, params):
        start = perf_counter()
        try:
            return connect(db, params)
        finally:
            sample = ACTIVE.get()
            if sample:
                sample.connections += 1
                sample.connect_ms += _ms(start)

    def enqueue(executor, func, *args):
        sample = ACTIVE.get()
        if not sample:
            return submit(executor, func, *args)
        start = perf_counter()

        def run():
            sample.dispatch_wait_ms += _ms(start)
            return func(*args)

        return submit(executor, run)

    with patch.object(Cursor, "execute", execute_sql), patch.object(DatabaseWrapper, "get_new_connection", open_connection), patch.object(loop, "run_in_executor", enqueue):
        yield


class ActivityMonitor:
    """Sample client backends in this test DB. Sampling can miss short lock waits."""

    def __init__(self):
        self.samples = []
        self.stop = Event()
        self.ready = Event()
        self.failure = None
        self.thread = Thread(target=self._sample)

    def _sample(self):
        try:
            with connection.cursor() as cursor:
                while not self.stop.is_set():
                    cursor.execute("""
                        SELECT count(*), count(*) FILTER (WHERE wait_event_type = 'Lock')
                        FROM pg_stat_activity WHERE datname=current_database()
                          AND backend_type='client backend' AND pid<>pg_backend_pid()
                    """)
                    self.samples.append((perf_counter(), *cursor.fetchone()))
                    self.ready.set()
                    self.stop.wait(.04)
        except Exception as exc:
            self.failure = exc
        finally:
            self.ready.set()
            connections.close_all()

    def __enter__(self):
        self.thread.start()
        self.ready.wait()
        if self.failure:
            raise self.failure
        return self

    def __exit__(self, *exc_info):
        self.stop.set()
        self.thread.join()
        if self.failure:
            raise self.failure


def _seed():
    category = Category.objects.create(name=TERM, slug="load-read")
    products = Product.objects.bulk_create([
        Product(category=category, name=f"{TERM} {i:03d}", slug=f"load-read-{i}", sort_order=i)
        for i in range(80)
    ])
    plans = ProductPlan.objects.bulk_create([
        ProductPlan(product=product, name=f"پلن {j}", duration_days=30, price=350000 + j, sort_order=j)
        for product in products for j in range(8)
    ])
    buyers = Customer.objects.bulk_create([
        Customer(telegram_id=7_800_000_000 + i, display_name="مشتری آزمایشی") for i in range(50)
    ])
    CreditEntry.objects.bulk_create([
        CreditEntry(customer=buyer, reference=f"load-read-credit-{i}", amount=350000, unit=CreditEntry.TOMAN)
        for i, buyer in enumerate(buyers)
    ])
    orders = []
    for i in range(2000):
        plan = plans[i % len(plans)]
        orders.append(Order(customer=buyers[i % len(buyers)], plan=plan, attempt_key=f"load-read-{i}",
                            number=f"load-read-{i:06d}", product_name=plan.product.name, plan_name=plan.name,
                            duration_days=plan.duration_days, amount=plan.price, unit=ProductPlan.PRICE_UNIT,
                            status=Order.Status.CONFIRMED, placed_at=EPOCH + timedelta(minutes=i),
                            reserved_until=EPOCH + timedelta(minutes=i + 10)))
    Order.objects.bulk_create(orders, batch_size=500)
    units = [inventory(plan, f"load-free-{i}", StockUnit.Status.AVAILABLE) for i, plan in enumerate(plans)]
    units.extend(inventory(order.plan, order.number, StockUnit.Status.SOLD, order) for order in orders)
    StockUnit.objects.bulk_create(units, batch_size=500)
    OrderSettlement.objects.bulk_create([
        OrderSettlement(order=order, reference=order.number, settled_at=order.placed_at, amount=order.amount)
        for order in orders
    ], batch_size=500)
    PaymentReceipt.objects.bulk_create([
        PaymentReceipt(order=order, reference=order.number, reported_customer_id=order.customer_id,
                       amount=order.amount, unit=order.unit, settled_amount=order.amount, settled_unit=order.unit,
                       settled_at=order.placed_at, outcome=PaymentReceipt.Outcome.APPLIED)
        for order in orders
    ], batch_size=500)
    DeliveryJob.objects.bulk_create([
        DeliveryJob(order=order, status=DeliveryJob.Status.DELIVERED, attempts=1,
                    delivered_at=order.placed_at, telegram_message_id=i + 100)
        for i, order in enumerate(orders)
    ], batch_size=500)
    operator = get_user_model().objects.create_user(username="load-reader", is_staff=True)
    operator.user_permissions.add(*Permission.objects.filter(
        content_type__app_label="orders", codename__in=["view_order", "view_ordersettlement", "view_paymentreceipt"],
    ))
    client = Client()
    client.force_login(operator)
    with connection.cursor() as cursor:
        for model in (Category, Product, ProductPlan, StockUnit, Customer, CreditEntry, Order,
                      OrderSettlement, PaymentReceipt, DeliveryJob):
            cursor.execute(f"ANALYZE {connection.ops.quote_name(model._meta.db_table)}")
    cookie = "; ".join(f"{key}={value.coded_value}" for key, value in client.cookies.items())
    return products, buyers, cookie


class LoadSession(RecordingSession):
    async def make_request(self, bot, method, timeout=None):
        sample = ACTIVE.get()
        if sample and isinstance(method, (SendMessage, EditMessageText)):
            sample.reply = method.text
        return await super().make_request(bot, method, timeout)


class Routes:
    def __init__(self, products, buyers, cookie):
        self.products = products
        self.buyers = buyers
        self.cookie = cookie
        self.admin_url = reverse("admin:orders_order_changelist")
        self.app = WSGIHandler()
        self.session = LoadSession()
        self.bot = Bot("10001:load-test-only", session=self.session)
        self.dispatcher = handlers.create_dispatcher()

    def admin(self):
        request = RequestFactory().get(self.admin_url, HTTP_HOST="testserver", HTTP_COOKIE=self.cookie)
        response = self.app(request.environ, lambda status, headers: None)
        try:
            if response.status_code != 200 or len(response.context_data["cl"].result_list) != 50:
                raise AssertionError("Unexpected authenticated orders page")
            if not response.context_data.get("show_financial_summary"):
                raise AssertionError("Missing operator totals")
        finally:
            response.close()

    async def visit(self, operation, actor, serial):
        if operation == "admin_orders":
            await asyncio.to_thread(self.admin)
            return
        buyer = self.buyers[actor]
        user = User(id=buyer.telegram_id, is_bot=False, first_name=buyer.display_name)
        message = Message(message_id=serial + 1, date=EPOCH, chat=Chat(id=user.id, type="private"), from_user=user)
        if operation == "storefront":
            command = MessageEntity(type="bot_command", offset=0, length=6)
            payload = {"message": message.model_copy(update={"text": "/start", "entities": [command]})}
            expected = STORE
        elif operation == "search":
            # Start at the text-input step, exactly as if this buyer had opened the search prompt.
            cache.set(handlers._pending_key(message.as_(self.bot)), (message.message_id, HOME), handlers.SEARCH_TTL)
            payload = {"message": message.model_copy(update={"text": TERM})}
            expected = "نتایج جست‌وجو"
        else:
            product = self.products[actor % len(self.products)]
            data = ACCOUNT if operation == "account" else StorePage().selection(product.pk)
            expected = "اعتبار فروشگاه" if operation == "account" else product.name
            payload = {"callback_query": CallbackQuery(id=str(serial), chat_instance="load", from_user=user,
                                                       message=message, data=data)}
        await self.dispatcher.feed_update(self.bot, Update(update_id=serial, **payload))
        if expected not in ACTIVE.get().reply:
            raise AssertionError("Unexpected storefront response")


async def _run_phases(routes, http_threads, monitor):
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=http_threads, thread_name_prefix="load-http"))
    await routes.dispatcher.emit_startup(bot=routes.bot)
    serial = 0

    async def phase(name, users, cycles):
        active = 0
        peak = 0
        rows = []

        async def actor(index):
            nonlocal serial, active, peak
            for step in range(cycles * len(ROUTES)):
                route = ROUTES[(index + step) % len(ROUTES)]
                sample = Sample(route)
                token = ACTIVE.set(sample)
                serial += 1
                active += 1
                peak = max(peak, active)
                start = perf_counter()
                try:
                    await routes.visit(route, index, serial)
                    if not sample.queries:
                        raise AssertionError("Missing SQL measurements")
                except Exception as exc:
                    sample.error = type(exc).__name__
                finally:
                    sample.ms = _ms(start)
                    active -= 1
                    ACTIVE.reset(token)
                    rows.append(sample)

        start = perf_counter()
        await asyncio.gather(*(actor(i) for i in range(users)))
        end = perf_counter()
        wall = end - start
        sampled = [(count, locks) for t, count, locks in monitor.samples if start <= t <= end]
        aggregated = {op: _summary([row for row in rows if row.route == op], wall) for op in ROUTES}
        aggregated["all"] = _summary(rows, wall)
        routes.session.methods.clear()
        return {
            "phase": name, "users": users, "peak_in_flight": peak, "samples": len(rows),
            "wall_s": round(wall, 4), "db_samples": len(sampled),
            "db_peak": max((count for count, _ in sampled), default=None),
            "lock_peak": max((locks for _, locks in sampled), default=None),
            "lock_sample_pct": round(sum(locks > 0 for _, locks in sampled) * 100 / len(sampled), 2) if sampled else None,
            "routes": aggregated,
        }

    try:
        with _instrument(loop):
            warm = await phase("warmup", 5, 1)
            if warm["routes"]["all"]["errors"]:
                raise AssertionError(f"Read workload warmup errors: {warm['routes']}")
            return [await phase(*settings_) for settings_ in PHASES]
    finally:
        await routes.dispatcher.emit_shutdown(bot=routes.bot)
        await routes.session.close()


@override_settings(DEBUG=False, BOT_STORE_NAME=STORE, BOT_WEBSITE_URL="", BOT_SUPPORT_URL="",
                   STORE_CREDIT_ENABLED=True, STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"r" * 32).decode())
def run_read_load():
    """Call from Django's test runner with committed synthetic rows (TransactionTestCase)."""
    require_test_database()
    with connection.cursor() as cursor:
        cursor.execute("""SELECT current_setting('server_version'), current_setting('max_connections')::int,
                          (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend')""")
        pg, maximum, occupied = cursor.fetchone()
    http_threads = min(12, maximum - occupied - 8)
    if http_threads < 1:
        raise RuntimeError("Insufficient PostgreSQL connection capacity for this load scenario.")
    products, buyers, cookie = _seed()
    routes = Routes(products, buyers, cookie)
    with ActivityMonitor() as monitor:
        phases = asyncio.run(_run_phases(routes, http_threads, monitor))
    return {
        "environment": {
            "os": platform.platform(), "python": platform.python_version(), "django": django.get_version(),
            "postgresql": pg, "max_connections": maximum, "http_threads": http_threads, "monitor_interval_ms": 40,
        },
        "dataset": {"categories": 1, "products": len(products), "plans": 640, "free_units": 640,
                    "customers": len(buyers), "orders": 2000, "sold_units": 2000, "admin_page_size": 50},
        "phases": phases,
    }
