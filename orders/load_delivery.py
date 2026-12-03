"""Reproducible outbox recovery on the isolated PostgreSQL benchmark database."""

import io
import os
import subprocess
import sys
from math import ceil
from statistics import median
from time import perf_counter, sleep
from unittest.mock import patch

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from asgiref.sync import sync_to_async
from django.core.management import call_command
from django.db import connection, connections
from django.test import override_settings
from django.utils import timezone

from catalog.models import StockUnit
from catalog.stock import create_stock_unit
from catalog.tests.test_stock import TEST_KEY, make_order, make_plan
from telegram_bot.delivery_worker import process_one

from .benchmark_load import require_test_database
from .delivery import claim_delivery, finish_delivery, request_redelivery
from .models import DeliveryJob, Order, PaymentAttempt
from .payment_adapters import FakeAdapter
from .payment_attempts import reconcile_attempt, start_attempt
from .test_delivery import DeliverySession


class WorkerStopped(BaseException):
    """Unwind the real worker loop like a stopped process, without waiting for a poll."""


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class FaultSession(DeliverySession):
    """Fake transport that knows which synthetic unit belongs to each buyer."""

    def __init__(self, sales):
        super().__init__()
        self.sales = {order.customer.telegram_id: (order.number, payload) for order, _, payload in sales}
        self.faults = {
            sales[index][0].customer.telegram_id: fault
            for index, fault in enumerate(("network", "rate_limit", "lost_reply", "forbidden"), 1)
        }
        self.injected = set()
        self.accepted = []
        self.acknowledged = set()

    async def make_request(self, bot, method, timeout=None):
        reply = await super().make_request(bot, method, timeout)
        check(isinstance(method, SendMessage) and method.chat_id in self.sales, "Unexpected delivery destination")
        number, payload = self.sales[method.chat_id]
        # Compare complete lines so a correctly included code cannot mask another buyer's code.
        lines = method.text.splitlines()
        check(lines[1] == f"شمارهٔ سفارش · {number}", "Order does not belong to this buyer")
        check(lines[lines.index("اطلاعات تحویل") + 1:] == [payload, "", "راهنمای استفاده", "راهنمای آزمایشی"],
              "Worker sent different stock or guide")
        check(method.protect_content and method.link_preview_options.is_disabled, "Private send options missing")
        fault = self.faults.get(method.chat_id)
        if fault and fault not in self.injected:
            self.injected.add(fault)
            if fault == "network":
                raise TelegramNetworkError(method, "synthetic offline")
            if fault == "rate_limit":
                raise TelegramRetryAfter(method, "synthetic throttle", retry_after=2)
            if fault == "forbidden":
                raise TelegramForbiddenError(method, "synthetic blocked")
            self.accepted.append(method.chat_id)
            raise TimeoutError("synthetic response lost after server accepted the message")
        self.accepted.append(method.chat_id)
        self.acknowledged.add(method.chat_id)
        return reply


def ms_percentiles(values):
    ordered = sorted(values)
    return {"p50": round(median(ordered), 2), "p95": round(ordered[ceil(.95 * len(ordered)) - 1], 2)}


_RESTART_BUYER = 7_870_000_100
_RESTART_PAYLOAD = "SYNTHETIC-RESTART-UNIT"
_CRASH_EXIT = 86


def _restart_child(mode, order_id):
    """Run the actual management command in a separate interpreter, with offline Telegram."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        check(cursor.fetchone()[0] == os.environ.get("SHOP_RESTART_TEST_DATABASE"), "Isolated test database required")
    order = Order.objects.get(pk=order_id, customer__telegram_id=_RESTART_BUYER)
    session = DeliverySession()

    def interrupt(lease):
        check(lease.order_id == order.pk, "Unexpected lease in isolated outbox")
        os._exit(_CRASH_EXIT)  # Terminate only this test subprocess after the claim committed.

    with patch("telegram_bot.management.commands.run_delivery_worker.make_session", return_value=session):
        if mode == "stop":
            with patch("orders.delivery.LEASE_SECONDS", 1), patch("telegram_bot.delivery_worker.load_delivery", interrupt):
                call_command("run_delivery_worker", once=True, verbosity=0)
        else:
            call_command("run_delivery_worker", once=True, verbosity=0)
            check(len(session.sent) == 1, "Restart did not send exactly once")
            sent, = session.sent
            check(sent.chat_id == _RESTART_BUYER and _RESTART_PAYLOAD in sent.text.splitlines()
                  and f"شمارهٔ سفارش · {order.number}" in sent.text.splitlines(), "Wrong restarted delivery")


@override_settings(STOCK_MASTER_KEY=TEST_KEY)
def run_worker_restart():
    require_test_database()
    plan = make_plan("worker-process-restart")
    unit = create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=_RESTART_PAYLOAD)
    order = make_order(plan, "process-restart", _RESTART_BUYER)
    gateway = FakeAdapter()
    attempt = start_attempt(order_id=order.pk, attempt_key="process-restart", adapter=gateway)
    gateway.record_payment(attempt)
    reconcile_attempt(attempt_id=attempt.pk, adapter=gateway)
    job = DeliveryJob.objects.get(order=order)
    check(job.status == "pending" and job.attempts == 0, "Offline queue did not retain the sale")
    database = connection.settings_dict["NAME"]
    child_env = dict(os.environ, DB_NAME=database, STOCK_MASTER_KEY=TEST_KEY, TELEGRAM_PROXY_URL="",
                     TELEGRAM_BOT_TOKEN="12345:synthetic", DJANGO_SETTINGS_MODULE="config.settings",
                     SHOP_RESTART_TEST_DATABASE=database)
    cmd = [sys.executable, "-c", "import django, sys; django.setup(); "
           "from orders.load_delivery import _restart_child; _restart_child(sys.argv[1], int(sys.argv[2]))"]
    stopped = subprocess.run([*cmd, "stop", str(order.pk)], env=child_env, timeout=45, check=False)
    check(stopped.returncode == _CRASH_EXIT, "Worker failed to reach the simulated crash")
    job.refresh_from_db()
    check(job.status == "processing" and job.attempts == 1, "Committed lease lost across process exit")
    sleep(max(0, (job.lease_until - timezone.now()).total_seconds()) + .02)
    subprocess.run([*cmd, "resume", str(order.pk)], env=child_env, timeout=45, check=True)
    job.refresh_from_db()
    unit.refresh_from_db()
    check(job.status == "delivered" and job.attempts == 2 and job.telegram_message_id, "Restart lost the job")
    check(unit.order_id == order.pk and unit.status == StockUnit.Status.SOLD, "Restart reassigned the stock")
    return {"processes": 2, "sales": 1, "jobs": 1, "attempts": job.attempts, "delivered": 1}


@override_settings(STOCK_MASTER_KEY=TEST_KEY, TELEGRAM_BOT_TOKEN="12345:synthetic", TELEGRAM_PROXY_URL="")
def run_delivery_load():
    """Call from a separate TransactionTestCase method; real backoff, no Telegram I/O."""
    require_test_database()
    check(not DeliveryJob.objects.exists(), "An isolated, initially empty outbox is required")
    plan = make_plan("queue-load")
    plan.activation_guide = "راهنمای آزمایشی"
    plan.save(update_fields=["activation_guide"])
    sales = []
    gateway = FakeAdapter()
    for i in range(12):
        payload = f"LOAD-FIXTURE-UNIT-{i:02d}"
        unit = create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=payload)
        order = make_order(plan, f"queue-{i}", 7_870_000_000 + i)
        attempt = start_attempt(order_id=order.pk, attempt_key="fixture", adapter=gateway)
        gateway.record_payment(attempt)
        result = reconcile_attempt(attempt_id=attempt.pk, adapter=gateway)
        check(result.status == PaymentAttempt.Status.CONFIRMED, "Synthetic sale was not confirmed")
        sales.append((order, unit, payload))

    queued = dict(DeliveryJob.objects.filter(status="pending", attempts=0).values_list("order_id", "queued_at"))
    check(len(queued) == len(sales), "Sales did not persist with the worker offline")
    session = FaultSession(sales)
    first_claimed = {}
    abandoned = []
    processes = []

    def timed_claim():
        lease = claim_delivery()
        if lease:
            first_claimed.setdefault(lease.order_id, timezone.now())
        return lease

    def worker_pid():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            return cursor.fetchone()[0]

    def run_worker():
        try:
            call_command("run_delivery_worker", stdout=io.StringIO(), verbosity=0)
        except WorkerStopped:
            return
        raise AssertionError("Worker stopped before the benchmark finished")

    # Separate invocations of the command close the worker's DB connection and session on exit.
    # Only the abandoned lease duration is shortened. Retry schedules and the polling interval are real.
    wrapper = type(connections["default"])
    connect = wrapper.connect
    connect_times = []

    def timed_connect(db):
        begin = perf_counter()
        connect(db)
        connect_times.append((perf_counter() - begin) * 1000)

    with (
        patch("telegram_bot.management.commands.run_delivery_worker.make_session", return_value=session),
        patch("telegram_bot.delivery_worker.claim_delivery", timed_claim),
        patch.object(wrapper, "connect", timed_connect),
    ):
        def stop_worker(lease):
            processes.append(worker_pid())
            abandoned.append(lease)
            raise WorkerStopped

        with patch("orders.delivery.LEASE_SECONDS", 1), patch("telegram_bot.delivery_worker.load_delivery", stop_worker):
            run_worker()
        check(len(abandoned) == 1 and not session.sent, "Stopped worker sent a message")
        lost = DeliveryJob.objects.get(order_id=abandoned[0].order_id)
        check(lost.order_id == sales[0][0].pk and lost.status == "processing", "Abandoned lease did not persist")

        recovery_at = None
        drain_ms = None
        started = perf_counter()
        initial_delays = {}

        def recover():
            # Inspect the actual failure states written by the worker before simulating remediation.
            for order, _, _ in sales[1:5]:
                job = DeliveryJob.objects.get(order=order)
                fault = session.faults[order.customer.telegram_id]
                if fault == "forbidden":
                    check((job.status, job.last_error) == ("failed", "forbidden"), "Permanent error was retried")
                    check(not request_redelivery(customer=sales[0][0].customer, order_id=order.pk,
                                                 expected_attempts=job.attempts), "Another owner requested redelivery")
                    check(request_redelivery(customer=order.customer, order_id=order.pk, expected_attempts=job.attempts,
                                             failed_only=True), "Owner could not requeue after unblocking")
                    continue
                reason, delay = ("rate_limited", 2) if fault == "rate_limit" else ("network", 5)
                check((job.status, job.last_error) == ("pending", reason), "Temporary failure misclassified")
                scheduled = (job.available_at - job.last_error_at).total_seconds()
                check(delay <= scheduled < delay + .1, "Retry deadline differs from the requested delay")
                initial_delays[fault] = round(scheduled, 3)

        async def recovery_worker(bot):
            nonlocal recovery_at, drain_ms
            if len(processes) == 1:
                processes.append(await sync_to_async(worker_pid)())
            worked = await process_one(bot)
            check(perf_counter() - started < 45, "Delivery recovery timed out")
            if recovery_at is None and len(session.injected) == len(session.faults):
                recovery_at = perf_counter()
                await sync_to_async(recover)()
            if len(session.acknowledged) == len(sales):
                check(recovery_at is not None, "A delivery bypassed a configured failure")
                drain_ms = (perf_counter() - recovery_at) * 1000
                raise WorkerStopped
            return worked

        with patch("telegram_bot.management.commands.run_delivery_worker.process_one", recovery_worker):
            run_worker()

    check(processes[0] != processes[1], "Worker restart reused its original database session")
    check(not finish_delivery(abandoned[0], 999_999), "Abandoned lease overwrote a newer attempt")
    jobs = list(DeliveryJob.objects.all())
    check(len(jobs) == len(sales) and all(j.status == "delivered" and j.telegram_message_id for j in jobs),
          "Queue did not drain to recorded successful deliveries")
    check(Order.objects.filter(pk__in=queued, status="confirmed").count() == len(sales), "Sale state changed")
    check(dict(StockUnit.objects.filter(order_id__in=queued, status="sold").values_list("order_id", "pk")) ==
          {order.pk: unit.pk for order, unit, _ in sales}, "A sold unit was reassigned")
    unknown_chat = next(chat for chat, fault in session.faults.items() if fault == "lost_reply")
    check(session.accepted.count(unknown_chat) == 2 and len(session.accepted) == len(sales) + 1,
          "Unexpected number of synthetic accepted messages")
    return {
        "sales_while_offline": len(sales), "restarted_with_new_db_session": True,
        "delivered": len(jobs), "faults": sorted(session.injected), "send_attempts": len(session.sent),
        "retry_delay_s": initial_delays, "automatic_retries": sum(j.automatic_retries for j in jobs),
        "abandoned_lease_s": 1, "stale_write_rejected": True, "manual_retry": 1,
        "db_connections_opened": len(connect_times), "total_connect_ms": round(sum(connect_times), 2),
        "duplicate_messages_after_lost_reply": 1, "remaining_jobs": 0,
        "first_claim_delay_ms": ms_percentiles([(first_claimed[pk] - when).total_seconds() * 1000
                                                for pk, when in queued.items()]),
        "enqueue_to_delivery_ms": ms_percentiles([(j.delivered_at - queued[j.pk]).total_seconds() * 1000 for j in jobs]),
        "drain_after_recovery_ms": round(drain_ms, 2),
    }
