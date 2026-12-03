import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from .models import Customer, DeliveryJob, Order, OrderSettlement, PaymentReceipt
from .payments import VerifiedPayment, finalize_payment
from .reservations import (
    OutOfStock, ReservationBusy, cancel_purchase, expire_purchase,
    mark_payment_unknown, resolve_unpaid, start_purchase,
)


@override_settings(STOCK_MASTER_KEY="YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE=", RESERVATION_TTL_MINUTES=10)
class CheckoutTests(TransactionTestCase):
    def setUp(self):
        self.category = Category.objects.create(name="دسته", slug="demo")
        self.product = Product.objects.create(category=self.category, name="محصول", slug="product")
        self.plan = ProductPlan.objects.create(product=self.product, name="ماهانه", duration_days=30, price=350000)
        self.unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="TEST-CODE")
        self.a = Customer.objects.create(telegram_id=9000000011, display_name="اول")
        self.b = Customer.objects.create(telegram_id=9000000012, display_name="دوم")

    def buy(self, customer=None):
        return start_purchase(customer=customer or self.a, plan=self.plan, attempt_key="stable-attempt")

    def verified(self, order):
        return VerifiedPayment(
            order.pk, order.customer_id, "demo:txn", 350000, "تومان", 3500000, "ریال", timezone.now(),
        )

    def overdue(self, order):
        Order.objects.filter(pk=order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))

    def parallel(self, operation, workers=2):
        barrier = Barrier(workers)

        def run(index):
            try:
                # Establish the PostgreSQL sessions before releasing the buyers together.
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid, = cursor.fetchone()
                barrier.wait(timeout=30)
                return pid, operation(index)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run, range(workers)))
        self.assertEqual(len({pid for pid, _ in results}), workers)
        return [result for _, result in results]

    def test_snapshot_retry_and_timeout(self):
        before = timezone.now()
        order = self.buy()
        self.assertLessEqual(before + timedelta(minutes=10), order.reserved_until)
        self.assertLessEqual(order.reserved_until, timezone.now() + timedelta(minutes=10))
        ProductPlan.objects.filter(pk=self.plan.pk).update(price=420000, is_active=False)
        again = self.buy()
        self.assertEqual((again.pk, again.amount, again.unit, again.reserved_until),
                         (order.pk, 350000, "تومان", order.reserved_until))
        self.overdue(order)
        call_command("expire_reservations", verbosity=0)
        self.assertEqual(self.buy().status, Order.Status.EXPIRED)
        self.unit.refresh_from_db()
        self.assertEqual((self.unit.order_id, self.unit.status), (None, StockUnit.Status.AVAILABLE))

    def test_each_archived_parent_blocks_purchase(self):
        for record in (self.category, self.product, self.plan):
            with self.subTest(model=record._meta.model_name):
                record.is_active = False
                record.save(update_fields=["is_active"])
                with self.assertRaises(ValidationError):
                    self.buy()
                self.assertFalse(Order.objects.exists())
                record.is_active = True
                record.save(update_fields=["is_active"])

    @override_settings(RESERVATION_TTL_MINUTES=3)
    def test_cancellation_is_owner_scoped_and_retries_keep_the_terminal_order(self):
        before = timezone.now()
        order = self.buy()
        self.assertLessEqual(before + timedelta(minutes=3), order.reserved_until)
        self.assertLessEqual(order.reserved_until, timezone.now() + timedelta(minutes=3))
        with self.assertRaises(Order.DoesNotExist):
            cancel_purchase(customer=self.b, order_id=order.pk)
        self.assertEqual(StockUnit.objects.get().order_id, order.pk)
        cancel_purchase(customer=self.a, order_id=order.pk)
        replacement = self.buy(self.b)
        retry = self.buy()
        self.assertEqual((retry.pk, retry.status), (order.pk, Order.Status.CANCELLED))
        receipt = finalize_payment(self.verified(order))
        self.assertEqual(receipt.outcome, PaymentReceipt.Outcome.REVIEW)
        self.assertEqual(StockUnit.objects.get().order_id, replacement.pk)
        self.assertFalse(DeliveryJob.objects.exists())

    def test_concurrent_same_attempt_returns_one_order_and_one_deadline(self):
        rows = self.parallel(lambda _: self.buy())
        self.assertEqual((rows[0].pk, rows[0].reserved_until), (rows[1].pk, rows[1].reserved_until))
        self.assertEqual(Order.objects.count(), 1)

    def reserve_competing_buyers(self, customers):
        def compete(i):
            try:
                order = start_purchase(customer=customers[i], plan=self.plan, attempt_key=f"race-{i}")
            except OutOfStock:
                return "unavailable", None
            except ReservationBusy:
                return "retry", None
            return "reserved", order.pk

        results = self.parallel(compete, workers=len(customers))
        counts = Counter(status for status, _ in results)
        logging.getLogger("orders.tests.capacity").info(
            "attempts=%d reserved=%d unavailable=%d retry=%d",
            len(customers), counts["reserved"], counts["unavailable"], counts["retry"],
        )
        return [
            (order_id, customer.pk)
            for (status, order_id), customer in zip(results, customers) if status == "reserved"
        ]

    def test_competing_buyers_and_definitive_no_stock(self):
        winners = self.reserve_competing_buyers([self.a, self.b])
        order = Order.objects.get()
        self.assertEqual(winners, [(order.pk, order.customer_id)])
        loser = self.b if order.customer_id == self.a.pk else self.a
        with self.assertRaises(OutOfStock):
            self.buy(loser)
        self.unit.refresh_from_db()
        self.assertEqual((self.unit.status, self.unit.order_id), (StockUnit.Status.RESERVED, order.pk))

        payment = self.verified(order)
        replies = self.parallel(lambda _: finalize_payment(payment))
        receipt = PaymentReceipt.objects.get()
        self.assertEqual([reply.pk for reply in replies], [receipt.pk, receipt.pk])
        self.assertEqual((receipt.order_id, receipt.outcome), (order.pk, PaymentReceipt.Outcome.APPLIED))
        order.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual((self.unit.status, self.unit.order_id), (StockUnit.Status.SOLD, order.pk))
        self.assertEqual(OrderSettlement.objects.get().order_id, order.pk)
        self.assertEqual(DeliveryJob.objects.get().order_id, order.pk)

    def test_twenty_buyers_reserve_five_units_without_duplicate_allocations(self):
        for i in range(4):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"DEMO-CAPACITY-{i}")
        customers = [self.a, self.b] + Customer.objects.bulk_create([
            Customer(telegram_id=9_100_000_000 + i, display_name="خریدار آزمایشی") for i in range(18)
        ])
        winners = self.reserve_competing_buyers(customers)
        self.assertEqual(len(winners), 5)
        self.assertCountEqual(Order.objects.values_list("pk", "customer_id"), winners)
        self.assertEqual(Order.objects.filter(plan=self.plan, status=Order.Status.PENDING).count(), 5)
        reserved = StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.RESERVED)
        self.assertCountEqual(reserved.values_list("order_id", flat=True), [pk for pk, _ in winners])
        self.assertEqual(StockUnit.objects.count(), 5)

    def test_visible_but_locked_last_unit_is_busy(self):
        def attempt():
            try:
                with self.assertRaises(ReservationBusy):
                    self.buy()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                StockUnit.objects.select_for_update().get(pk=self.unit.pk)
                pool.submit(attempt).result(timeout=10)
        self.assertFalse(Order.objects.exists())
        self.assertEqual(self.buy().status, Order.Status.PENDING)

    def test_unknown_payment_is_held_until_a_definitive_inquiry(self):
        order = self.buy()
        mark_payment_unknown(order_id=order.pk)
        self.overdue(order)
        self.assertEqual(expire_purchase(order.pk).status, Order.Status.PENDING)
        with self.assertRaises(ValidationError):
            cancel_purchase(customer=self.a, order_id=order.pk)
        self.assertEqual(StockUnit.objects.get().order_id, order.pk)
        resolve_unpaid(order_id=order.pk)
        self.assertIsNone(StockUnit.objects.get().order_id)

    def test_late_confirmation_before_cleanup_and_after_reallocation(self):
        order = self.buy()
        self.overdue(order)
        receipt = finalize_payment(self.verified(order))
        self.assertEqual(receipt.outcome, "review")
        self.assertEqual(StockUnit.objects.get().status, StockUnit.Status.RESERVED)
        expire_purchase(order.pk)
        replacement = self.buy(self.b)
        late = replace(self.verified(order), reference="demo:late")
        receipt = finalize_payment(late)
        self.assertEqual(receipt.outcome, "review")
        self.assertEqual(receipt.pk, finalize_payment(late).pk)
        cancel_purchase(customer=self.a, order_id=order.pk)
        self.assertEqual(StockUnit.objects.get().order_id, replacement.pk)
        self.assertFalse(OrderSettlement.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())

    def test_validation_does_not_sell_or_enqueue(self):
        order = self.buy()
        verified = self.verified(order)
        changes_to_review = [
            {"amount": 420000}, {"unit": "ریال"}, {"settled_amount": 350000},
            {"settled_unit": "USD"}, {"customer_id": self.b.pk},
        ]
        for i, changes in enumerate(changes_to_review):
            with self.subTest(changes=changes):
                event = replace(verified, reference=f"demo:{i}", **changes)
                self.assertEqual(finalize_payment(event).outcome, "review")
        self.assertEqual(PaymentReceipt.objects.count(), len(changes_to_review))
        self.assertEqual(StockUnit.objects.get().status, StockUnit.Status.RESERVED)
        self.assertFalse(OrderSettlement.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())

    def test_concurrent_confirmation_and_additional_reference(self):
        order = self.buy()
        payment = self.verified(order)
        receipts = self.parallel(lambda _: finalize_payment(payment))
        self.assertEqual(receipts[0].pk, receipts[1].pk)
        self.assertEqual(receipts[0].outcome, "applied")
        self.assertEqual(receipts[0].settled_amount, 3500000)
        self.assertEqual(receipts[0].settled_unit, "ریال")
        self.assertEqual(OrderSettlement.objects.get(order=order).amount, 350000)
        self.assertEqual(StockUnit.objects.get(order=order).status, StockUnit.Status.SOLD)
        self.assertEqual(DeliveryJob.objects.get().order_id, order.pk)
        self.assertEqual(finalize_payment(replace(payment, reference="demo:second")).outcome, "review")
        with self.assertRaises(ValidationError):
            finalize_payment(replace(payment, customer_id=self.b.pk))
        self.assertEqual((OrderSettlement.objects.count(), DeliveryJob.objects.count()), (1, 1))

    def test_outbox_failure_rolls_back_every_sale_write(self):
        order = self.buy()
        event = self.verified(order)
        with patch.object(DeliveryJob.objects, "create", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            finalize_payment(event)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING)
        self.assertEqual(StockUnit.objects.get(order=order).status, StockUnit.Status.RESERVED)
        self.assertFalse(PaymentReceipt.objects.exists())
        self.assertFalse(OrderSettlement.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())
        self.assertEqual(finalize_payment(event).outcome, "applied")

    def test_two_orders_cannot_consume_one_payment_reference(self):
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="SECOND-TEST-UNIT")
        first, second = self.buy(self.a), self.buy(self.b)
        payment = self.verified(first)
        events = [payment, replace(payment, order_id=second.pk, customer_id=self.b.pk)]

        def confirm(index):
            try:
                return finalize_payment(events[index]).order_id
            except ValidationError:
                return None

        replies = self.parallel(confirm)
        receipt = PaymentReceipt.objects.get(reference=payment.reference)
        self.assertCountEqual(replies, [receipt.order_id, None])
        self.assertEqual(receipt.outcome, PaymentReceipt.Outcome.APPLIED)
        self.assertEqual(Order.objects.get(status=Order.Status.CONFIRMED).pk, receipt.order_id)
        self.assertEqual(StockUnit.objects.get(status=StockUnit.Status.SOLD).order_id, receipt.order_id)
        self.assertEqual(OrderSettlement.objects.get().order_id, receipt.order_id)
        self.assertEqual(DeliveryJob.objects.get().order_id, receipt.order_id)
        other = Order.objects.get(status=Order.Status.PENDING)
        self.assertEqual(StockUnit.objects.get(status=StockUnit.Status.RESERVED).order_id, other.pk)

    def test_cancel_and_confirmation_race_has_one_consistent_result(self):
        order = self.buy()
        event = self.verified(order)

        def act(index):
            if index == 0:
                return finalize_payment(event)
            return cancel_purchase(customer=self.a, order_id=order.pk)

        receipt, _ = self.parallel(act)
        order.refresh_from_db()
        self.unit.refresh_from_db()
        sold = receipt.outcome == PaymentReceipt.Outcome.APPLIED
        self.assertEqual(order.status, Order.Status.CONFIRMED if sold else Order.Status.CANCELLED)
        self.assertEqual(self.unit.order_id, order.pk if sold else None)
        self.assertEqual(self.unit.status, StockUnit.Status.SOLD if sold else StockUnit.Status.AVAILABLE)
        self.assertEqual(DeliveryJob.objects.filter(order=order).exists(), sold)
        self.assertEqual(OrderSettlement.objects.filter(order=order).exists(), sold)

    def test_expiry_and_confirmation_race_on_both_sides_of_the_deadline(self):
        for expired, buyer in ((True, self.a), (False, self.b)):
            with self.subTest(expired=expired):
                order = self.buy(buyer)
                event = replace(self.verified(order), reference=f"expiry-race:{order.pk}")
                if expired:
                    self.overdue(order)
                ready = Barrier(2)

                def compete(index):
                    with transaction.atomic():
                        # Both transactions observe the pending order before either can advance it.
                        status = Order.objects.values_list("status", flat=True).get(pk=order.pk)
                        self.assertEqual(status, Order.Status.PENDING)
                        ready.wait(timeout=10)
                        if index == 0:
                            return finalize_payment(event)
                        return expire_purchase(order.pk)

                receipt, _ = self.parallel(compete)
                order.refresh_from_db()
                self.unit.refresh_from_db()
                self.assertEqual(PaymentReceipt.objects.get(order=order).reference, event.reference)
                self.assertEqual(finalize_payment(event).pk, receipt.pk)
                if expired:
                    self.assertEqual(receipt.outcome, PaymentReceipt.Outcome.REVIEW)
                    self.assertEqual(order.status, Order.Status.EXPIRED)
                    self.assertEqual((self.unit.status, self.unit.order_id), (StockUnit.Status.AVAILABLE, None))
                    self.assertFalse(OrderSettlement.objects.filter(order=order).exists())
                    self.assertFalse(DeliveryJob.objects.filter(order=order).exists())
                else:
                    self.assertEqual(receipt.outcome, PaymentReceipt.Outcome.APPLIED)
                    self.assertEqual(order.status, Order.Status.CONFIRMED)
                    self.assertEqual((self.unit.status, self.unit.order_id), (StockUnit.Status.SOLD, order.pk))
                    self.assertEqual(OrderSettlement.objects.get(order=order).amount, order.amount)
                    self.assertEqual(DeliveryJob.objects.filter(order=order).count(), 1)
