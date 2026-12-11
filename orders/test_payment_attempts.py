from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from catalog.tests.test_stock import TEST_KEY, make_order, make_plan
from .models import DeliveryJob, Order, OrderSettlement, PaymentAttempt, PaymentReceipt
from .payment_adapters import CreationRejected, FakeAdapter
from .payment_attempts import reconcile_attempt, start_attempt
from .reservations import cancel_purchase, expire_purchase


@override_settings(STOCK_MASTER_KEY=TEST_KEY)
class PaymentAttemptTests(TransactionTestCase):
    def setUp(self):
        self.plan = make_plan("gateway-tests")
        self.unit = self.add_unit("ONE")
        self.order = make_order(self.plan, "reservation-one", 6100000901)
        self.gateway = FakeAdapter(unit="ریال")

    def start(self, adapter=None, *, order=None, key="payment-one"):
        return start_attempt(order_id=(order or self.order).pk, attempt_key=key,
                             adapter=adapter or self.gateway)

    def inquire(self, attempt, adapter=None):
        return reconcile_attempt(attempt_id=attempt.pk, adapter=adapter or self.gateway)

    def add_unit(self, suffix):
        return create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"DEMO-UNIT-{suffix}")

    def assert_no_sale(self, order):
        self.assertFalse(OrderSettlement.objects.filter(order=order).exists())
        self.assertFalse(DeliveryJob.objects.filter(order=order).exists())

    def assert_one_sale(self, order, stock):
        order.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual((stock.order_id, stock.status), (order.pk, StockUnit.Status.SOLD))
        self.assertEqual(OrderSettlement.objects.get(order=order).amount, order.amount)
        self.assertEqual(PaymentReceipt.objects.filter(order=order, outcome=PaymentReceipt.Outcome.APPLIED).count(), 1)
        self.assertEqual(DeliveryJob.objects.filter(order=order).count(), 1)

    def concurrent_calls(self, operation):
        ready = Barrier(2)

        def worker():
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                ready.wait(timeout=15)
                return pid, operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]
        self.assertNotEqual(results[0][0], results[1][0])
        return [value for _, value in results]

    def test_gateway_quote_from_snapshot_and_no_second_conversion_on_retry(self):
        ProductPlan.objects.filter(pk=self.plan.pk).update(price=420000)
        self.assertEqual(FakeAdapter(unit="تومان").quote(self.order), 350000)
        self.assertEqual(self.gateway.quote(self.order), 3500000)
        self.assertIs(type(self.gateway.quote(self.order)), int)
        with patch.object(self.gateway, "create", wraps=self.gateway.create) as create:
            attempt = self.start()
            repeated = self.start()
            create.assert_called_once()
        self.assertEqual(repeated.pk, attempt.pk)
        self.assertEqual((attempt.expected_amount, attempt.expected_unit), (3500000, "ریال"))
        self.assertEqual((attempt.channel, attempt.provider, attempt.environment, attempt.merchant_account),
                         ("web", "fake", "test", self.gateway.merchant_account))
        self.assertEqual(self.inquire(attempt).status, PaymentAttempt.Status.PENDING)
        self.assert_no_sale(self.order)
        self.gateway.record_payment(attempt)
        self.assertEqual(self.inquire(attempt).status, PaymentAttempt.Status.CONFIRMED)
        receipt = PaymentReceipt.objects.get(attempt=attempt)
        self.assertEqual((receipt.amount, receipt.unit, receipt.settled_amount, receipt.settled_unit),
                         (350000, "تومان", 3500000, "ریال"))
        self.assert_one_sale(self.order, self.unit)
        self.assertEqual((self.order.amount, self.order.unit), (350000, "تومان"))

    def test_toman_provider_amount_passes_through_unchanged(self):
        adapter = FakeAdapter(unit="تومان")
        attempt = self.start(adapter)
        self.assertEqual((attempt.expected_amount, attempt.expected_unit), (350000, "تومان"))
        adapter.record_payment(attempt)
        self.inquire(attempt, adapter)
        receipt = PaymentReceipt.objects.get(attempt=attempt)
        self.assertEqual((receipt.settled_amount, receipt.settled_unit), (350000, "تومان"))
        self.assert_one_sale(self.order, self.unit)

    def test_operator_can_find_charge_in_read_only_admin(self):
        attempt = self.start()
        paid = self.gateway.record_payment(attempt)
        self.inquire(attempt)
        staff = get_user_model().objects.create_user(username="demo-reviewer", is_staff=True)
        self.client.force_login(staff)
        listing = reverse("admin:orders_paymentattempt_changelist")
        self.assertEqual(self.client.get(listing).status_code, 403)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="orders", codename="view_paymentattempt"))
        results = self.client.get(listing, {"q": paid.transaction_reference})
        self.assertEqual(results.context["cl"].result_count, 1)
        detail = reverse("admin:orders_paymentattempt_change", args=[attempt.pk])
        self.assertContains(self.client.get(detail), paid.transaction_reference)
        self.assertEqual(self.client.post(detail, {"status": "failed"}).status_code, 403)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.CONFIRMED)

    def test_wrong_amount_unit_and_double_conversion_are_reviewed(self):
        cases = [(3499999, "ریال"), (3500000, "تومان"), (35000000, "ریال")]
        for i, (amount, unit) in enumerate(cases):
            with self.subTest(amount=amount, unit=unit):
                if i:
                    self.add_unit(f"MISMATCH-{i}")
                    order = make_order(self.plan, "reserve-mismatch", 6100000901 + i)
                else:
                    order = self.order
                attempt = self.start(order=order)
                paid = self.gateway.record_payment(attempt)
                with patch.object(self.gateway, "inquire", return_value=replace(paid, amount=amount, unit=unit)):
                    self.assertEqual(self.inquire(attempt).status, PaymentAttempt.Status.REVIEW)
                receipt = PaymentReceipt.objects.get(attempt=attempt)
                self.assertEqual((receipt.settled_amount, receipt.settled_unit, receipt.outcome),
                                 (amount, unit, PaymentReceipt.Outcome.REVIEW))
                self.assert_no_sale(order)
                self.assertEqual(StockUnit.objects.get(order=order).status, StockUnit.Status.RESERVED)

    def test_stars_uses_independent_integer_price_and_toman_history(self):
        stars = FakeAdapter(unit="XTR", stars_price=42)
        attempt = self.start(stars)
        self.assertEqual((attempt.channel, attempt.expected_amount, attempt.expected_unit), ("telegram", 42, "XTR"))
        stars.record_payment(attempt)
        self.inquire(attempt, stars)
        receipt = PaymentReceipt.objects.get(attempt=attempt)
        self.assertEqual((receipt.settled_amount, receipt.settled_unit), (42, "XTR"))
        self.assertEqual((receipt.amount, receipt.unit), (350000, "تومان"))
        self.assert_one_sale(self.order, self.unit)

    def test_create_timeout_leaves_one_findable_attempt_and_blocks_another_route(self):
        def network_timeout(attempt):
            self.assertFalse(connection.in_atomic_block)
            raise TimeoutError

        with patch.object(self.gateway, "create", side_effect=network_timeout) as create:
            ambiguous = self.start()
            self.assertEqual(self.start().pk, ambiguous.pk)
            create.assert_called_once()
        self.assertEqual(ambiguous.status, PaymentAttempt.Status.PENDING)
        other = FakeAdapter(merchant_account="other", unit="تومان")
        with patch.object(other, "create", wraps=other.create) as create:
            with self.assertRaises(ValidationError):
                self.start(other, key="different")
            create.assert_not_called()
        self.order.refresh_from_db()
        self.assertTrue(self.order.payment_unknown)
        self.assertEqual(PaymentAttempt.objects.filter(order=self.order).count(), 1)
        self.assert_no_sale(self.order)

    def test_inquiry_timeout_then_failed_result_allows_new_gateway_attempt(self):
        pending = self.start()
        with patch.object(self.gateway, "inquire", side_effect=TimeoutError):
            self.assertEqual(self.inquire(pending).status, PaymentAttempt.Status.PENDING)
        self.order.refresh_from_db()
        self.assertTrue(self.order.payment_unknown)
        # A browser return and subsequent polling alone cannot confirm payment.
        self.assertEqual(self.inquire(pending).status, PaymentAttempt.Status.PENDING)
        self.assert_no_sale(self.order)
        self.gateway.record_failure(pending)
        self.assertEqual(self.inquire(pending).status, PaymentAttempt.Status.FAILED)
        self.order.refresh_from_db()
        self.assertFalse(self.order.payment_unknown)
        replacement = self.start(FakeAdapter(merchant_account="next"), key="replacement")
        self.assertNotEqual(replacement.pk, pending.pk)
        self.assert_no_sale(self.order)

    def test_definitively_rejected_creation_allows_a_fresh_attempt(self):
        with patch.object(self.gateway, "create", side_effect=CreationRejected):
            attempt = self.start()
        self.assertIsNone(attempt.provider_reference)
        self.assertEqual((attempt.status, attempt.reason), (PaymentAttempt.Status.FAILED, "creation_rejected"))
        self.assertEqual(self.start().pk, attempt.pk)
        replacement = self.start(key="retry-after-rejection")
        self.assertEqual(replacement.status, PaymentAttempt.Status.PENDING)
        self.assert_no_sale(self.order)

    def test_late_money_after_definitive_failure_expiry_and_reallocation(self):
        attempt = self.start()
        self.gateway.record_failure(attempt)
        self.inquire(attempt)
        Order.objects.filter(pk=self.order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))
        expire_purchase(self.order.pk)
        next_order = make_order(self.plan, "reservation-next", 6100000902)
        paid = self.gateway.record_payment(attempt)
        self.assertEqual(self.inquire(attempt).status, PaymentAttempt.Status.REVIEW)
        self.inquire(attempt)
        receipt = PaymentReceipt.objects.get(order=self.order)
        self.assertEqual((receipt.transaction_reference, receipt.outcome), (paid.transaction_reference, "review"))
        self.unit.refresh_from_db()
        self.assertEqual((self.unit.order_id, self.unit.status), (next_order.pk, StockUnit.Status.RESERVED))
        self.assert_no_sale(self.order)

    def test_repeated_confirmation_and_distinct_reference_for_sold_order(self):
        attempt = self.start()
        paid = self.gateway.record_payment(attempt)
        first = self.inquire(attempt)
        self.assertEqual(self.inquire(attempt).status, first.status)
        duplicate_charge = replace(paid, transaction_reference="second-demo-charge")
        with patch.object(self.gateway, "inquire", return_value=duplicate_charge):
            self.inquire(attempt)
            self.inquire(attempt)
        self.assertEqual(PaymentAttempt.objects.get(pk=attempt.pk).status, PaymentAttempt.Status.CONFIRMED)
        self.assertEqual(PaymentReceipt.objects.get(attempt=attempt, outcome="review").transaction_reference,
                         "second-demo-charge")
        self.assert_one_sale(self.order, self.unit)

    def test_concurrent_starts_and_confirmations_have_one_effect(self):
        with patch.object(self.gateway, "create", wraps=self.gateway.create) as create:
            attempts = self.concurrent_calls(self.start)
            create.assert_called_once()
        self.assertEqual(attempts[0].pk, attempts[1].pk)
        attempt = PaymentAttempt.objects.get(order=self.order)
        self.gateway.record_payment(attempt)
        results = self.concurrent_calls(lambda: self.inquire(attempt))
        self.assertEqual([r.status for r in results], [PaymentAttempt.Status.CONFIRMED]*2)
        self.assert_one_sale(self.order, self.unit)

    def test_provider_reference_is_scoped_to_merchant(self):
        a = self.start()
        first = self.gateway.record_payment(a)
        self.inquire(a)
        second_stock = self.add_unit("SECOND")
        second_order = make_order(self.plan, "second-order", 6100000902)
        other = FakeAdapter(unit="ریال", merchant_account="other-test-account")
        with patch.object(other, "create", return_value=a.provider_reference):
            b = self.start(other, order=second_order)
        second = replace(other.record_payment(b), transaction_reference=first.transaction_reference)
        with patch.object(other, "inquire", return_value=second):
            self.inquire(b, other)
        self.assert_one_sale(self.order, self.unit)
        self.assert_one_sale(second_order, second_stock)
        self.assertEqual(PaymentReceipt.objects.filter(transaction_reference=first.transaction_reference).count(), 2)

    def test_failed_response_bound_to_other_order_cannot_unlock_this_order(self):
        attempt = self.start()
        wrong = replace(self.gateway.inquire(attempt), status="failed", order_id=self.order.pk + 100)
        with patch.object(self.gateway, "inquire", return_value=wrong):
            self.inquire(attempt)
        self.order.refresh_from_db()
        self.assertTrue(self.order.payment_unknown)
        with self.assertRaises(ValidationError):
            cancel_purchase(customer=self.order.customer, order_id=self.order.pk)
        self.assert_no_sale(self.order)

    def test_create_response_lost_after_provider_accepts_is_recovered_by_inquiry(self):
        create = self.gateway.create

        def interrupted_create(attempt):
            create(attempt)
            self.gateway.record_payment(attempt)
            raise TimeoutError

        with patch.object(self.gateway, "create", side_effect=interrupted_create) as calls:
            attempt = self.start()
            self.assertIsNone(attempt.provider_reference)
            self.assertEqual(self.start().pk, attempt.pk)
            recovered = self.inquire(attempt)
            calls.assert_called_once()
        self.assertEqual(recovered.status, PaymentAttempt.Status.CONFIRMED)
        self.assertEqual(recovered.provider_reference, self.gateway.inquire(attempt).provider_reference)
        self.assert_one_sale(self.order, self.unit)

    def test_unknown_provider_status_preserves_reservation_until_verified(self):
        attempt = self.start()
        unknown = replace(self.gateway.inquire(attempt), status="unknown", provider_reference="")
        with patch.object(self.gateway, "inquire", return_value=unknown):
            pending = self.inquire(attempt)
        self.assertEqual((pending.status, pending.reason), (PaymentAttempt.Status.PENDING, "inquiry_unknown"))
        with self.assertRaises(ValidationError):
            self.start(key="second-link")
        self.gateway.record_payment(attempt)
        self.inquire(attempt)
        self.assert_one_sale(self.order, self.unit)

    def test_foreign_result_does_not_consume_the_actual_buyers_reference(self):
        first = self.start()
        stock = self.add_unit("OWNER")
        owner_order = make_order(self.plan, "owner-order", 6100000902)
        owner_attempt = self.start(order=owner_order)
        paid = self.gateway.record_payment(owner_attempt)
        with patch.object(self.gateway, "inquire", return_value=paid):
            self.assertEqual(self.inquire(first).reason, "attempt_mismatch")
        self.assertFalse(PaymentReceipt.objects.filter(transaction_reference=paid.transaction_reference).exists())
        self.inquire(owner_attempt)
        self.assert_one_sale(owner_order, stock)
        self.assert_no_sale(self.order)

    def test_scoped_charge_cannot_fund_two_orders_on_the_same_merchant(self):
        first = self.start()
        paid = self.gateway.record_payment(first)
        self.inquire(first)
        self.add_unit("CONFLICT")
        other_order = make_order(self.plan, "conflict-order", 6100000902)
        other = self.start(order=other_order)
        conflict = replace(self.gateway.record_payment(other), transaction_reference=paid.transaction_reference)
        with patch.object(self.gateway, "inquire", return_value=conflict):
            reviewed = self.inquire(other)
        self.assertEqual((reviewed.status, reviewed.reason), (PaymentAttempt.Status.REVIEW, "transaction_conflict"))
        self.assertEqual(PaymentReceipt.objects.filter(transaction_reference=paid.transaction_reference).count(), 1)
        self.assert_one_sale(self.order, self.unit)
        self.assert_no_sale(other_order)

    def test_delivery_write_failure_rolls_back_receipt_attempt_and_sale(self):
        attempt = self.start()
        self.gateway.record_payment(attempt)
        with patch.object(DeliveryJob.objects, "create", side_effect=RuntimeError("test rollback")):
            with self.assertRaises(RuntimeError):
                self.inquire(attempt)
        self.assert_no_sale(self.order)
        self.assertFalse(PaymentReceipt.objects.filter(attempt=attempt).exists())
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.status, StockUnit.Status.RESERVED)
        self.inquire(attempt)
        self.assert_one_sale(self.order, self.unit)


class PaymentAttemptMigrationTests(TransactionTestCase):
    def test_legacy_paid_order_keeps_receipt_and_toman_settlement(self):
        before = [("orders", "0006_delivery_operator_retry")]
        after = [("orders", "0008_receipt_bank_reference")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        owner = old.get_model("orders", "Customer").objects.create(telegram_id=6100000991, display_name="آزمایشی")
        order = old.get_model("orders", "Order").objects.create(
            customer=owner, number="DEMO-HISTORY", product_name="نمونه", plan_name="ماهانه",
            duration_days=30, amount=350000, unit="تومان", status="confirmed",
        )
        settled_at = timezone.now()
        old.get_model("orders", "OrderSettlement").objects.create(
            order=order, reference="legacy-demo", settled_at=settled_at, amount=350000,
        )
        old.get_model("orders", "PaymentReceipt").objects.create(
            order=order, reported_customer_id=owner.pk, reference="legacy-demo", settled_at=settled_at,
            amount=350000, unit="تومان", settled_amount=3500000, settled_unit="ریال", outcome="applied",
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        upgraded = executor.loader.project_state(after).apps
        receipt = upgraded.get_model("orders", "PaymentReceipt").objects.get(order_id=order.pk)
        self.assertEqual((receipt.reference, receipt.settled_amount, receipt.settled_unit),
                         ("legacy-demo", 3500000, "ریال"))
        self.assertIsNone(receipt.attempt_id)
        self.assertIsNone(receipt.transaction_reference)
        self.assertEqual(receipt.bank_reference, "")
        self.assertEqual((receipt.provider, receipt.environment, receipt.merchant_account), ("", "", ""))
        self.assertEqual((receipt.order.amount, receipt.order.unit, receipt.order.status), (350000, "تومان", "confirmed"))
        self.assertEqual(upgraded.get_model("orders", "OrderSettlement").objects.get(order_id=order.pk).amount, 350000)
        self.assertFalse(upgraded.get_model("orders", "PaymentAttempt").objects.exists())
