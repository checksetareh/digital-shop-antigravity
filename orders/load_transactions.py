"""Contention scenarios for the isolated PostgreSQL load-test suite."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from math import ceil
from threading import Barrier
from time import perf_counter

from django.db import DatabaseError, connection, connections
from django.test import override_settings
from django.utils import timezone

from catalog.models import StockUnit
from catalog.stock import create_stock_unit
from catalog.tests.test_stock import TEST_KEY, make_plan
from .benchmark_load import require_test_database
from .delivery import claim_delivery, finish_delivery, load_delivery
from .models import Customer, DeliveryJob, Order, OrderSettlement, PaymentAttempt, PaymentReceipt
from .payment_adapters import FakeAdapter
from .payment_attempts import reconcile_attempt, start_attempt
from .reservations import OutOfStock, ReservationBusy, expire_purchase, start_purchase


def _race(total, concurrency, operation):
    """Keep one private PG session per worker and observe only this race's backends."""
    batch_start = []
    ready = Barrier(concurrency + 1, action=lambda: batch_start.append(perf_counter()), timeout=30)
    sessions = [None] * concurrency
    connect_ms = [None] * concurrency
    results = [None] * total
    elapsed_ms = [None] * total
    finished_at = [None] * concurrency

    def worker(slot):
        try:
            started = perf_counter()
            connection.ensure_connection()
            connect_ms[slot] = (perf_counter() - started) * 1000
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                sessions[slot], = cursor.fetchone()
            ready.wait()
            for index in range(slot, total, concurrency):
                started = perf_counter()
                results[index] = operation(index)
                elapsed_ms[index] = (perf_counter() - started) * 1000
            finished_at[slot] = perf_counter()
        finally:
            connections.close_all()

    samples = peak_waiters = samples_with_lock = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker, slot) for slot in range(concurrency)]
        ready.wait()
        assert len(set(sessions)) == concurrency, "Concurrent workers shared a PostgreSQL session"
        with connection.cursor() as cursor:
            pending = futures
            while pending:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s) AND wait_event_type = 'Lock'",
                    [sessions],
                )
                waiting, = cursor.fetchone()
                samples += 1
                samples_with_lock += int(waiting > 0)
                peak_waiters = max(peak_waiters, waiting)
                _, pending = wait(pending, timeout=0.01)
        for future in futures:
            future.result()
    duration = max(finished_at) - batch_start[0]
    return results, {
        "operations": total, "sessions": concurrency, "duration_ms": round(duration * 1000, 2),
        "ops_per_s": round(total / duration, 2),
        "p50_ms": round(sorted(elapsed_ms)[ceil(total * 0.50) - 1], 2),
        "p95_ms": round(sorted(elapsed_ms)[ceil(total * 0.95) - 1], 2),
        "connect_p95_ms": round(sorted(connect_ms)[ceil(concurrency * 0.95) - 1], 2),
        "lock_samples": samples, "samples_with_lock": samples_with_lock, "peak_lock_waiters": peak_waiters,
    }


def _stock_fixture(label, capacity, buyers, first_id):
    plan = make_plan(f"tx-load-{label}")
    for index in range(capacity):
        create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=f"TEST-LOAD-{label}-{index}")
    customers = Customer.objects.bulk_create([
        Customer(telegram_id=first_id + index, display_name="مشتری آزمون بار") for index in range(buyers)
    ])
    return plan, customers


def _ready_to_confirm(order, gateway):
    attempt = start_attempt(order_id=order.pk, attempt_key="load-payment", adapter=gateway)
    gateway.record_payment(attempt)
    return attempt


def _capacity(label, capacity, buyers, concurrency, first_id):
    plan, customers = _stock_fixture(label, capacity, buyers, first_id)

    def reserve(index):
        try:
            order = start_purchase(customer=customers[index], plan=plan, attempt_key=f"load-{index}")
        except OutOfStock:
            return "unavailable", None
        except ReservationBusy as exc:
            # PostgreSQL uses 55P03 for both a lock timeout and NOWAIT contention.
            return ("retry_db_contention" if exc.__cause__ else "retry_stock_locked"), None
        except DatabaseError:
            return "technical_error", None
        return "reserved", order

    results, reservation_load = _race(buyers, concurrency, reserve)
    counts = Counter(outcome for outcome, _ in results)
    winners = [order for outcome, order in results if outcome == "reserved"]
    winner_ids = sorted(order.pk for order in winners)
    assert len(set(winner_ids)) == len(winners) == capacity
    assert all(order.customer_id == customer.pk for customer, (_, order) in zip(customers, results) if order)
    stock = StockUnit.objects.filter(plan=plan)
    assert stock.count() == capacity
    reserved_by_unit = dict(stock.filter(status=StockUnit.Status.RESERVED).values_list("pk", "order_id"))
    assert sorted(reserved_by_unit.values()) == winner_ids
    assert sorted(Order.objects.filter(plan=plan).values_list("pk", flat=True)) == winner_ids

    gateway = FakeAdapter()
    attempts = [_ready_to_confirm(order, gateway) for order in winners]

    def confirm(index):
        return reconcile_attempt(attempt_id=attempts[index % capacity].pk, adapter=gateway).status

    # Two concurrent deliveries of the same provider result per winning order.
    states, confirmation_load = _race(2 * capacity, 2 * capacity, confirm)
    assert states == [PaymentAttempt.Status.CONFIRMED] * len(states)
    sold = stock.filter(status=StockUnit.Status.SOLD)
    assert dict(sold.values_list("pk", "order_id")) == reserved_by_unit
    settlements = OrderSettlement.objects.filter(order__plan=plan)
    jobs = DeliveryJob.objects.filter(order__plan=plan)
    receipts = PaymentReceipt.objects.filter(order__plan=plan, outcome=PaymentReceipt.Outcome.APPLIED)
    for rows in (sold, settlements, jobs, receipts):
        assert sorted(rows.values_list("order_id", flat=True)) == winner_ids
    assert Order.objects.filter(pk__in=winner_ids, status=Order.Status.CONFIRMED).count() == capacity

    report = {
        "buyers": buyers, "capacity": capacity, "reserved": counts["reserved"], "unavailable": counts["unavailable"],
        "retry": counts["retry_db_contention"] + counts["retry_stock_locked"],
        "retry_db_contention": counts["retry_db_contention"], "retry_stock_locked": counts["retry_stock_locked"],
        "sales": settlements.count(), "outbox": jobs.count(), "technical_errors": counts["technical_error"],
        "reservation_load": reservation_load, "duplicate_confirmations": confirmation_load,
    }
    if capacity == 1:
        leases, claim_load = _race(2, 2, lambda _: claim_delivery())
        owned = [lease for lease in leases if lease is not None]
        assert len(owned) == 1 and owned[0].order_id == winners[0].pk
        delivery = load_delivery(owned[0])
        assert delivery.chat_id == winners[0].customer.telegram_id and delivery.payload == f"TEST-LOAD-{label}-0"
        assert finish_delivery(owned[0], message_id=1)
        assert jobs.get().attempts == 1
        report["two_workers"] = {"claimed": len(owned), "idle": leases.count(None), "load": claim_load}
    return report


def _expiry_race(expired, first_id):
    label = "past-deadline" if expired else "before-deadline"
    plan, (buyer,) = _stock_fixture(label, 1, 1, first_id)
    order = start_purchase(customer=buyer, plan=plan, attempt_key=label)
    gateway = FakeAdapter()
    attempt = _ready_to_confirm(order, gateway)
    if expired:
        Order.objects.filter(pk=order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))

    def process(index):
        if index == 0:
            return reconcile_attempt(attempt_id=attempt.pk, adapter=gateway).status
        return expire_purchase(order.pk).status

    _, load = _race(2, 2, process)
    order.refresh_from_db()
    receipt = PaymentReceipt.objects.get(order=order)
    unit = StockUnit.objects.get(plan=plan)
    assert unit.order_id == order.pk
    if expired:
        # A managed payment in doubt holds the unit for financial review.
        assert order.payment_unknown and receipt.reason == "reservation_expired"
        assert (order.status, unit.status, receipt.outcome) == (
            Order.Status.PENDING, StockUnit.Status.RESERVED, PaymentReceipt.Outcome.REVIEW,
        )
    else:
        assert (order.status, unit.status, receipt.outcome) == (
            Order.Status.CONFIRMED, StockUnit.Status.SOLD, PaymentReceipt.Outcome.APPLIED,
        )
    jobs = DeliveryJob.objects.filter(order=order).count()
    assert OrderSettlement.objects.filter(order=order).count() == jobs == int(not expired)
    return {"payment": receipt.outcome, "stock": unit.status, "outbox": jobs, "load": load}


@override_settings(STOCK_MASTER_KEY=TEST_KEY, RESERVATION_TTL_MINUTES=10)
def run_transactions():
    """Run inside a fresh Django TransactionTestCase, independently of other fixtures."""
    require_test_database()
    if DeliveryJob.objects.exists():
        raise RuntimeError("The worker race needs an empty test outbox.")
    return {
        "two_buyers": _capacity("last", 1, 2, 2, 84_000_000_000),
        "hundred_buyers": _capacity("hundred", 10, 100, 20, 84_000_001_000),
        "before_deadline": _expiry_race(False, 84_000_002_000),
        "past_deadline": _expiry_race(True, 84_000_003_000),
    }
