import base64
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendDocument, SendMessage
from aiogram.types import Chat, Message
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from telegram_bot.delivery_worker import process_one
from .delivery import claim_delivery, fail_delivery, finish_delivery, load_delivery, request_redelivery
from .models import Customer, DeliveryJob, Order
from .payments import VerifiedPayment, finalize_payment
from .reservations import start_purchase


class DeliverySession(BaseSession):
    """Record real aiogram methods without making any network requests."""

    def __init__(self):
        super().__init__()
        self.sent = []
        self.error = None
        self.reply_chat_id = None

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if not isinstance(method, (SendMessage, SendDocument)):
            raise AssertionError(f"Unexpected Telegram operation {type(method).__name__}")
        if await sync_to_async(lambda: connection.in_atomic_block)():
            raise AssertionError("Telegram send was attempted inside a DB transaction")
        self.sent.append(method)
        if self.error:
            raise self.error(method)
        return Message(
            message_id=100 + len(self.sent), date=timezone.now(),
            chat=Chat(id=self.reply_chat_id or method.chat_id, type="private"),
        ).as_(bot)

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Delivery should not download files")
        yield b""


@override_settings(STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"d" * 32).decode("ascii"))
class DeliveryTests(TransactionTestCase):
    def setUp(self):
        category = Category.objects.create(name="اشتراک", slug="delivery")
        product = Product.objects.create(category=category, name="محصول تست", slug="delivery-test")
        self.plan = ProductPlan.objects.create(
            product=product, name="ماهانه", price=350000, duration_days=30,
            activation_guide="راهنمای ساختگی فعال‌سازی",
        )
        self.customer = Customer.objects.create(telegram_id=7_000_000_101, display_name="خریدار تست")
        self.payload = "https://example.com/private/SYNTHETIC-DELIVERY"
        self.session = DeliverySession()
        self.bot = Bot("12345:synthetic", session=self.session)

    def sell(self, payload=None, attempt="delivery-test", *, customer=None):
        customer = customer or self.customer
        unit = create_stock_unit(
            plan=self.plan, kind=StockUnit.Kind.TEXT, payload=payload or self.payload,
        )
        order = start_purchase(customer=customer, plan=self.plan, attempt_key=attempt)
        payment = VerifiedPayment(
            order.pk, customer.pk, f"test:{attempt}", order.amount, order.unit,
            order.amount, order.unit, timezone.now(),
        )
        finalize_payment(payment)
        return order, unit

    def run_worker(self):
        return async_to_sync(process_one)(self.bot)

    @override_settings(TELEGRAM_BOT_TOKEN="12345:synthetic", DEBUG=True)
    def test_local_payment_then_restart_worker_command_and_periodic_expiry(self):
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="DEMO-EXPIRED")
        due = start_purchase(customer=self.customer, plan=self.plan, attempt_key="expiring")
        Order.objects.filter(pk=due.pk).update(reserved_until=timezone.now() - timedelta(minutes=1))
        operator = get_user_model().objects.create_superuser(username="delivery-operator", password=None)
        self.client.force_login(operator)
        response = self.client.post(reverse("admin:catalog_stockunit_add"), {
            "plan": self.plan.pk, "kind": StockUnit.Kind.CODE, "payload": "DEMO-DELIVER",
        })
        self.assertEqual(response.status_code, 302)
        sold = StockUnit.objects.get(plan=self.plan, status=StockUnit.Status.AVAILABLE)
        args = ["simulate_purchase", "--telegram-id", str(self.customer.telegram_id),
                "--plan-id", str(self.plan.pk), "--attempt-key", "restart"]
        output = io.StringIO()
        with override_settings(DEBUG=False), self.assertRaises(CommandError):
            call_command(*args, stdout=output)
        call_command(*args, stdout=output)
        call_command(*args, stdout=output)
        job = DeliveryJob.objects.get()
        self.assertEqual(job.status, DeliveryJob.Status.PENDING)
        self.assertEqual(Order.objects.filter(status=Order.Status.CONFIRMED).count(), 1)
        self.assertFalse(self.session.sent)
        tracking_url = reverse("admin:orders_deliveryjob_change", args=[job.pk])
        self.assertContains(self.client.get(tracking_url), "در انتظار تحویل")

        with patch("telegram_bot.management.commands.run_delivery_worker.make_session", return_value=self.session):
            call_command("run_delivery_worker", "--once", stdout=output)
            call_command("run_delivery_worker", "--once", stdout=output)
        job.refresh_from_db()
        sold.refresh_from_db()
        self.assertEqual((job.status, job.telegram_message_id), (DeliveryJob.Status.DELIVERED, 101))
        self.assertEqual((sold.status, sold.order_id), (StockUnit.Status.SOLD, job.order_id))
        sent, = self.session.sent
        self.assertEqual(sent.chat_id, self.customer.telegram_id)
        self.assertIn("DEMO-DELIVER", sent.text)
        self.assertNotIn("DEMO-EXPIRED", sent.text)
        tracking = self.client.get(tracking_url)
        self.assertContains(tracking, "تحویل شد")
        self.assertNotContains(tracking, "DEMO-DELIVER")
        self.assertNotIn("DEMO-DELIVER", output.getvalue())
        due.refresh_from_db()
        self.assertEqual(due.status, Order.Status.EXPIRED)
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.AVAILABLE).count(), 1)

    def test_sale_persists_offline_and_worker_sends_one_private_message(self):
        order, unit = self.sell()
        job = DeliveryJob.objects.get(order=order)
        self.assertEqual(job.status, DeliveryJob.Status.PENDING)
        self.assertEqual(Order.objects.get(pk=order.pk).status, Order.Status.CONFIRMED)
        self.assertEqual(StockUnit.objects.get(pk=unit.pk).status, StockUnit.Status.SOLD)
        self.assertFalse(self.session.sent)
        self.assertTrue(self.run_worker())
        sent, = self.session.sent
        self.assertEqual(sent.chat_id, self.customer.telegram_id)
        self.assertTrue(sent.text.startswith("📦 سفارش شما آماده است"))
        self.assertIn(order.number, sent.text)
        self.assertIn(self.payload, sent.text)
        self.assertIn(self.plan.activation_guide, sent.text)
        self.assertTrue(sent.link_preview_options.is_disabled)
        self.assertTrue(sent.protect_content)
        job.refresh_from_db()
        self.assertEqual((job.status, job.telegram_message_id), (DeliveryJob.Status.DELIVERED, 101))
        self.assertIsNotNone(job.delivered_at)
        self.assertFalse(self.run_worker())
        self.assertEqual(len(self.session.sent), 1)

    def test_two_workers_claim_once_and_expired_attempt_cannot_complete_new_lease(self):
        self.sell()
        start = Barrier(2)

        def claim():
            try:
                start.wait(timeout=10)
                return claim_delivery()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            claims = [future.result(timeout=10) for future in futures]
        self.assertEqual(claims.count(None), 1)
        first = next(lease for lease in claims if lease is not None)
        DeliveryJob.objects.filter(pk=first.order_id).update(lease_until=timezone.now() - timedelta(seconds=1))
        second = claim_delivery()
        self.assertEqual(first.order_id, second.order_id)
        self.assertNotEqual(first.token, second.token)
        self.assertIsNone(load_delivery(first))
        self.assertFalse(finish_delivery(first, 8))
        self.assertFalse(fail_delivery(first, "network", retry_after=30))
        self.assertTrue(finish_delivery(second, 12))
        self.assertFalse(fail_delivery(first, "forbidden"))
        job = DeliveryJob.objects.get()
        self.assertEqual((job.status, job.attempts, job.telegram_message_id), (DeliveryJob.Status.DELIVERED, 2, 12))

    def test_retry_after_and_network_outage_survive_worker_restart(self):
        self.sell()
        self.session.error = lambda method: TelegramRetryAfter(method, self.payload, retry_after=71)
        before = timezone.now()
        self.assertTrue(self.run_worker())
        job = DeliveryJob.objects.get()
        self.assertEqual(job.status, DeliveryJob.Status.PENDING)
        self.assertGreaterEqual(job.available_at, before + timedelta(seconds=71))
        self.assertFalse(self.run_worker())
        self.assertEqual(len(self.session.sent), 1)

        DeliveryJob.objects.update(available_at=timezone.now() - timedelta(seconds=1))
        self.session.error = lambda method: TelegramNetworkError(method, self.payload)
        before = timezone.now()
        self.assertTrue(self.run_worker())
        job.refresh_from_db()
        self.assertEqual(job.status, DeliveryJob.Status.PENDING)
        self.assertGreater(job.available_at, before)
        self.assertNotIn(self.payload, job.last_error)
        self.assertFalse(self.run_worker())

        DeliveryJob.objects.update(available_at=timezone.now() - timedelta(seconds=1))
        restarted = DeliverySession()
        self.assertTrue(async_to_sync(process_one)(Bot("12345:synthetic", session=restarted)))
        self.assertEqual(restarted.sent[0].text, self.session.sent[0].text)
        job.refresh_from_db()
        self.assertEqual(job.status, DeliveryJob.Status.DELIVERED)
        self.assertEqual(job.attempts, 3)

    def test_two_restarted_workers_send_abandoned_job_only_once_to_the_buyer(self):
        order, unit = self.sell()
        abandoned = claim_delivery()
        self.assertEqual(abandoned.order_id, order.pk)
        self.assertFalse(self.run_worker())
        DeliveryJob.objects.filter(pk=order.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
        start = Barrier(2)

        def restart_worker():
            session = DeliverySession()
            try:
                connection.ensure_connection()
                backend_pid = connection.connection.info.backend_pid
                start.wait(timeout=10)
                worked = async_to_sync(process_one)(Bot("12345:synthetic", session=session))
                return backend_pid, worked, session.sent
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(restart_worker) for _ in range(2)]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(len({pid for pid, _, _ in results}), 2)
        self.assertCountEqual([worked for _, worked, _ in results], [True, False])
        sent, = [method for _, _, methods in results for method in methods]
        self.assertEqual(sent.chat_id, order.customer.telegram_id)
        self.assertIn(order.number, sent.text)
        self.assertIn(self.payload, sent.text)
        self.assertFalse(fail_delivery(abandoned, "network", retry_after=5))
        job = DeliveryJob.objects.get(order=order)
        self.assertEqual((job.status, job.telegram_message_id, job.attempts), (DeliveryJob.Status.DELIVERED, 101, 2))
        self.assertEqual(StockUnit.objects.get(status=StockUnit.Status.SOLD, order=order).pk, unit.pk)

    def test_worker_skips_a_locked_job_and_takes_the_next_ready_order(self):
        first, _ = self.sell()
        second, _ = self.sell("SYNTHETIC-NEXT", "second")

        def run_claim():
            try:
                return claim_delivery()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                DeliveryJob.objects.select_for_update().get(pk=first.pk)
                lease = pool.submit(run_claim).result(timeout=10)
        self.assertEqual(lease.order_id, second.pk)
        self.assertEqual(claim_delivery().order_id, first.pk)

    def test_permanent_error_is_safe_and_owner_can_request_same_unit_again(self):
        order, unit = self.sell()
        self.session.error = lambda method: TelegramForbiddenError(method, self.payload)
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        logger = logging.getLogger()
        logger.addHandler(handler)
        try:
            self.assertTrue(self.run_worker())
        finally:
            logger.removeHandler(handler)
        job = DeliveryJob.objects.get(order=order)
        self.assertEqual(job.status, DeliveryJob.Status.FAILED)
        self.assertNotIn(self.payload, job.last_error)
        self.assertNotIn(self.payload, output.getvalue())
        self.assertFalse(self.run_worker())
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="OTHER-UNIT-SHOULD-STAY-FREE")
        self.assertTrue(request_redelivery(customer=self.customer, order_id=order.pk, expected_attempts=job.attempts))
        self.session.error = None
        self.assertTrue(self.run_worker())
        self.assertIn(self.payload, self.session.sent[-1].text)
        self.assertNotIn("OTHER-UNIT", self.session.sent[-1].text)
        self.assertEqual(StockUnit.objects.get(order=order).pk, unit.pk)
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.AVAILABLE).count(), 1)

    def test_invalid_order_owner_unit_or_group_destination_is_never_sent(self):
        order, unit = self.sell()
        other = Customer.objects.create(telegram_id=7_000_000_102, display_name="مشتری دیگر")
        # Each change simulates inconsistent persisted data before the worker starts.
        for field in ("order", "owner", "unit", "destination"):
            with self.subTest(field=field):
                Order.objects.filter(pk=order.pk).update(
                    status=Order.Status.CANCELLED if field == "order" else Order.Status.CONFIRMED,
                    customer=other if field == "owner" else self.customer,
                )
                StockUnit.objects.filter(pk=unit.pk).update(
                    status=StockUnit.Status.RESERVED if field == "unit" else StockUnit.Status.SOLD,
                )
                Customer.objects.filter(pk=self.customer.pk).update(
                    telegram_id=-10000001234 if field == "destination" else self.customer.telegram_id,
                )
                DeliveryJob.objects.update(status=DeliveryJob.Status.PENDING, available_at=timezone.now(), last_error="")
                self.assertTrue(self.run_worker())
                self.assertEqual(DeliveryJob.objects.get().status, DeliveryJob.Status.FAILED)
                self.assertFalse(self.session.sent)

    def test_success_response_for_another_chat_does_not_mark_delivery_complete(self):
        self.sell()
        self.session.reply_chat_id = self.customer.telegram_id + 1
        self.assertTrue(self.run_worker())
        job = DeliveryJob.objects.get()
        self.assertEqual(job.status, DeliveryJob.Status.FAILED)
        self.assertIsNone(job.telegram_message_id)

    def test_each_buyer_receives_only_their_sold_unit_for_the_same_plan(self):
        other = Customer.objects.create(telegram_id=7_000_000_102, display_name="خریدار دوم")
        other_payload = "SYNTHETIC-OTHER-BUYER"
        first, _ = self.sell()
        second, _ = self.sell(other_payload, "other-buyer", customer=other)
        self.assertTrue(self.run_worker())
        self.assertTrue(self.run_worker())
        self.assertFalse(self.run_worker())
        self.assertCountEqual([m.chat_id for m in self.session.sent], [self.customer.telegram_id, other.telegram_id])
        messages = {m.chat_id: m.text for m in self.session.sent}
        for order, payload, excluded in ((first, self.payload, other_payload), (second, other_payload, self.payload)):
            text = messages[order.customer.telegram_id]
            self.assertIn(order.number, text)
            self.assertIn(payload, text)
            self.assertNotIn(excluded, text)

    def test_oversized_text_is_delivered_intact_as_one_private_document(self):
        payload = "متن آزمایشی 🚀 " * 900 + "پایان"
        order, _ = self.sell(payload)
        self.assertTrue(self.run_worker())
        sent, = self.session.sent
        self.assertIsInstance(sent, SendDocument)
        self.assertTrue(sent.caption.startswith("📦 سفارش شما آماده است"))
        self.assertEqual(sent.chat_id, self.customer.telegram_id)
        self.assertTrue(sent.protect_content)
        contents = sent.document.data.decode("utf-8")
        self.assertIn(payload, contents)
        self.assertIn(self.plan.activation_guide, contents)
        self.assertIn(order.number, contents)
