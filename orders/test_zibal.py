import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest.mock import patch
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from catalog.tests.test_stock import TEST_KEY, make_order, make_plan
from .models import Customer, DeliveryJob, Order, OrderSettlement, PaymentAttempt, PaymentReceipt
from .payment_adapters import GatewayResult
from .payment_attempts import _record_paid, reconcile_attempt, start_attempt
from .reservations import cancel_purchase, expire_purchase, start_purchase
from .zibal import ZibalSandboxAdapter, bot_checkout_state, start_bot_checkout


TESTER = 6340000901
CALLBACK = "https://staging.example.test/payments/zibal/return/"
LINK = "https://gateway.zibal.ir/start/2147484001"


@override_settings(
    STOCK_MASTER_KEY=TEST_KEY, SHOP_ENVIRONMENT="development", ALLOWED_HOSTS=["staging.example.test"],
    ZIBAL_SANDBOX_ENABLED=True, ZIBAL_SANDBOX_MERCHANT="zibal", ZIBAL_SANDBOX_CALLBACK_URL=CALLBACK,
    ZIBAL_SANDBOX_TESTER_IDS=frozenset({TESTER}), ZIBAL_SANDBOX_BOT_ID=2340001,
    TELEGRAM_BOT_TOKEN="2340001:synthetic",
    ZIBAL_SANDBOX_BOT_USERNAME="ExampleSandboxBot",
)
class ZibalSandboxTests(TransactionTestCase):
    def setUp(self):
        self.plan = make_plan("zibal-fixture")
        self.plan.price = 10000
        self.plan.save(update_fields=["price"])
        self.add_unit("first")
        self.order = make_order(self.plan, "reservation", TESTER)
        self.enterContext(override_settings(
            ZIBAL_SANDBOX_PLAN_ID=self.plan.pk, ZIBAL_SANDBOX_DB_NAME=connection.settings_dict["NAME"],
        ))
        self.adapter = ZibalSandboxAdapter()
        self.https = self.enterContext(patch("orders.zibal.HTTPSConnection", autospec=True))
        self.client_connection = self.https.return_value
        self.response = self.client_connection.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"result":100,"trackId":2147484001}'

    def add_unit(self, label):
        return create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"SYNTHETIC-{label}")

    def start(self, order=None, key="payment"):
        return start_attempt(order_id=(order or self.order).pk, attempt_key=key, adapter=self.adapter)

    def assert_unpaid(self):
        self.assertFalse(OrderSettlement.objects.exists())
        self.assertFalse(PaymentReceipt.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())
        self.assertFalse(StockUnit.objects.filter(status=StockUnit.Status.SOLD).exists())

    def test_https_request_uses_order_snapshot_and_a_single_integer_conversion(self):
        ProductPlan.objects.filter(pk=self.plan.pk).update(price=420000)
        attempt = self.start()
        self.order.refresh_from_db()
        self.assertEqual((self.order.amount, self.order.unit), (10000, "تومان"))
        self.assertEqual((attempt.expected_amount, attempt.expected_unit), (100000, "ریال"))
        self.assertEqual((attempt.channel, attempt.provider, attempt.merchant_account), ("web", "zibal", "zibal"))
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.assertEqual(attempt.provider_reference, "2147484001")
        self.assertEqual(self.adapter.checkout_url(attempt), LINK)

        args, kwargs = self.https.call_args
        self.assertEqual(args[0], "gateway.zibal.ir")
        self.assertGreater(kwargs["timeout"], 0)
        self.client_connection.request.assert_called_once()
        args, kwargs = self.client_connection.request.call_args
        self.assertEqual(args[:2], ("POST", "/v1/request"))
        body = json.loads(kwargs["body"])
        self.assertIs(type(body["amount"]), int)
        self.assertEqual((body["amount"], body["merchant"], body["orderId"]), (100000, "zibal", self.order.number))
        self.assertTrue(body["callbackUrl"].startswith(CALLBACK))
        self.assertNotEqual(body["callbackUrl"], CALLBACK)
        headers = {k.lower(): v for k, v in kwargs["headers"].items()}
        self.assertEqual(headers["content-type"].split(";")[0], "application/json")
        self.assert_unpaid()

    def test_server_command_reuses_the_reserved_order_and_stored_checkout_link(self):
        # Reserve a second synthetic unit through the operator's actual entry point.
        self.add_unit("command")
        for _ in range(2):
            output = StringIO()
            call_command("create_zibal_payment", telegram_id=TESTER, plan_id=self.plan.pk,
                         attempt_key="command-demo", stdout=output)
            self.assertIn(LINK, output.getvalue())
        attempt = PaymentAttempt.objects.get()
        self.assertNotEqual(attempt.order_id, self.order.pk)
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(StockUnit.objects.filter(order_id=attempt.order_id).count(), 1)
        self.client_connection.request.assert_called_once()
        self.assert_unpaid()

    def test_invalid_track_ids_and_malformed_success_cannot_produce_a_checkout_link(self):
        malformed = [
            b'{"result":100}', b'{"result":100,"trackId":true}', b'{"result":100,"trackId":0}',
            b'{"result":100,"trackId":"https://example.test/"}', b"broken",
        ]
        for i, raw in enumerate(malformed):
            with self.subTest(raw=raw):
                if i:
                    self.add_unit(f"invalid-{i}")
                    order = start_purchase(customer=self.order.customer, plan=self.plan, attempt_key=f"invalid-{i}")
                else:
                    order = self.order
                self.response.read.return_value = raw
                attempt = self.start(order)
                self.assertEqual(attempt.status, PaymentAttempt.Status.REVIEW)
                self.assertIsNone(attempt.provider_reference)
                self.assertIsNone(self.adapter.checkout_url(attempt))
                self.assertEqual(self.start(order).pk, attempt.pk)
                self.assertEqual(self.client_connection.request.call_count, i + 1)
        self.assert_unpaid()

    def test_definitive_rejection_returns_no_link_and_replaying_key_is_a_read(self):
        self.response.read.return_value = b'{"result":103}'
        attempt = self.start()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertIsNone(attempt.provider_reference)
        self.assertIsNone(self.adapter.checkout_url(attempt))
        self.assertEqual(self.start().pk, attempt.pk)
        self.order.refresh_from_db()
        self.assertFalse(self.order.payment_unknown)
        self.client_connection.request.assert_called_once()
        self.assert_unpaid()

    def test_redirect_cannot_redirect_the_post_or_supply_a_checkout_link(self):
        self.response.status = 307
        self.response.getheader.return_value = "https://example.test/redirect"
        attempt = self.start()
        self.assertEqual(attempt.status, PaymentAttempt.Status.REVIEW)
        self.assertIsNone(attempt.provider_reference)
        self.assertIsNone(self.adapter.checkout_url(attempt))
        self.assertEqual(self.start().pk, attempt.pk)
        self.https.assert_called_once()
        self.client_connection.request.assert_called_once()
        self.assert_unpaid()

    def test_response_timeout_blocks_second_request_and_keeps_the_reservation(self):
        self.client_connection.getresponse.side_effect = TimeoutError
        attempt = self.start()
        self.assertEqual((attempt.status, attempt.reason), (PaymentAttempt.Status.REVIEW, "create_timeout"))
        # A browser can return even though the provider's create response never reached the shop.
        request = json.loads(self.client_connection.request.call_args.kwargs["body"])
        self.assertContains(self.visit(urlsplit(request["callbackUrl"]).path, success=1), "در حال بررسی")
        attempt.refresh_from_db()
        self.assertIsNone(attempt.provider_reference)
        self.assertIsNone(self.adapter.checkout_url(attempt))
        self.assertEqual(self.start().pk, attempt.pk)
        with self.assertRaises(ValidationError):
            self.start(key="second-key")
        self.order.refresh_from_db()
        self.assertTrue(self.order.payment_unknown)
        self.assertEqual(StockUnit.objects.get(order=self.order).status, StockUnit.Status.RESERVED)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.client_connection.request.assert_called_once()
        self.assert_unpaid()

    def test_overlapping_requests_use_independent_connections_and_one_http_post(self):
        sent = Event()
        release = Event()

        def wait_for_response():
            self.assertFalse(connection.in_atomic_block)
            sent.set()
            if not release.wait(timeout=15):
                raise AssertionError("Concurrent reader did not finish")
            return self.response

        def first_request():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                return pid, self.start()
            finally:
                connections.close_all()

        self.client_connection.getresponse.side_effect = wait_for_response
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(first_request)
            try:
                self.assertTrue(sent.wait(timeout=15))
                with transaction.atomic():
                    Order.objects.select_for_update(nowait=True).get(pk=self.order.pk)
                    persisted = PaymentAttempt.objects.select_for_update(nowait=True).get(order=self.order)
                    self.assertIsNone(persisted.provider_reference)
                repeated = self.start()
                self.assertIsNone(self.adapter.checkout_url(repeated))
            finally:
                release.set()
            pid, completed = future.result(timeout=15)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            self.assertNotEqual(pid, cursor.fetchone()[0])
        self.assertEqual(completed.pk, repeated.pk)
        self.assertEqual(self.adapter.checkout_url(self.start()), LINK)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.client_connection.request.assert_called_once()

    def test_expired_order_cannot_start_and_expired_saved_link_cannot_be_returned(self):
        current_deadline = self.order.reserved_until
        Order.objects.filter(pk=self.order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(ValidationError):
            self.start()
        self.https.assert_not_called()
        Order.objects.filter(pk=self.order.pk).update(reserved_until=current_deadline)
        attempt = self.start()
        Order.objects.filter(pk=self.order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))
        attempt = PaymentAttempt.objects.get(pk=attempt.pk)
        self.assertIsNone(self.adapter.checkout_url(attempt))
        self.client_connection.request.assert_called_once()

    def test_bot_generation_is_stable_across_connections_and_retires_after_closure(self):
        free = self.add_unit("bot-concurrent")
        generation, saved = bot_checkout_state(telegram_id=TESTER, plan_id=self.plan.pk)
        self.assertIsNone(saved)
        selection = dict(telegram_id=TESTER, plan_id=self.plan.pk, generation=generation, quoted_price=10000)
        waiting, release = Event(), Event()
        self.response.read.return_value = b'{"result":103}'

        def delayed_response():
            waiting.set()
            if not release.wait(timeout=15):
                raise AssertionError("Second checkout did not complete")
            return self.response

        def first_checkout():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                return pid, start_bot_checkout(**selection)
            finally:
                connections.close_all()

        self.client_connection.getresponse.side_effect = delayed_response
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(first_checkout)
            try:
                self.assertTrue(waiting.wait(timeout=15))
                second = start_bot_checkout(**selection)
                self.assertEqual(second.status, PaymentAttempt.Status.CREATED)
            finally:
                release.set()
            pid, rejected = first.result(timeout=15)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            self.assertNotEqual(pid, cursor.fetchone()[0])
        self.assertEqual(rejected.pk, second.pk)
        self.assertEqual(rejected.status, PaymentAttempt.Status.FAILED)
        free.refresh_from_db()
        self.assertEqual(free.order_id, rejected.order_id)
        cancel_purchase(customer=rejected.order.customer, order_id=rejected.order_id)
        self.assertEqual(bot_checkout_state(telegram_id=TESTER, plan_id=self.plan.pk), (rejected.order_id, None))
        with self.assertRaises(ValidationError):
            start_bot_checkout(**selection)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.client_connection.request.assert_called_once()

    def test_closed_sale_replays_from_old_menu_and_newer_menu_can_start_a_new_purchase(self):
        self.add_unit("first-bot-sale")
        self.add_unit("next-bot-sale")
        scope = {"telegram_id": TESTER, "plan_id": self.plan.pk}
        old_menu = timezone.now() - timedelta(seconds=1)
        first = start_bot_checkout(**scope, generation=0, quoted_price=10000, menu_date=old_menu)
        self.verified_response(orderId=first.order.number)
        confirmed = reconcile_attempt(attempt_id=first.pk, adapter=self.adapter)
        self.assertEqual(confirmed.status, PaymentAttempt.Status.CONFIRMED)

        # Telegram rounds its original message timestamp to seconds. Both callbacks
        # here run without a Telegram session/cache and rely on the committed evidence.
        for date in (old_menu, confirmed.updated_at.replace(microsecond=0)):
            generation, saved = bot_checkout_state(**scope, menu_date=date)
            self.assertEqual((generation, saved.pk), (0, first.pk))
            replay = start_bot_checkout(**scope, generation=generation, quoted_price=10000, menu_date=date)
            self.assertEqual(replay.pk, saved.pk)
            self.assertIsNone(self.adapter.checkout_url(replay))
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.AVAILABLE).count(), 1)
        self.assertEqual((self.client_connection.request.call_count, DeliveryJob.objects.count()), (2, 1))

        fresh_menu = confirmed.updated_at + timedelta(seconds=1)
        generation, saved = bot_checkout_state(**scope, menu_date=fresh_menu)
        self.assertEqual((generation, saved), (first.order_id, None))
        self.response.read.return_value = b'{"result":100,"trackId":2147484002}'
        second = start_bot_checkout(**scope, generation=generation, quoted_price=10000, menu_date=fresh_menu)
        self.assertNotEqual(second.order_id, first.order_id)
        self.assertEqual(second.provider_reference, "2147484002")
        self.assertEqual(self.client_connection.request.call_count, 3)

    def test_expired_reservation_without_an_attempt_cannot_be_replaced_from_old_menu(self):
        self.add_unit("interrupted-checkout")
        scope = {"telegram_id": TESTER, "plan_id": self.plan.pk}
        date = timezone.now() - timedelta(minutes=3)
        with patch("orders.zibal.start_attempt", side_effect=RuntimeError("test interruption")):
            with self.assertRaises(RuntimeError):
                start_bot_checkout(**scope, generation=0, quoted_price=10000, menu_date=date)
        abandoned = Order.objects.exclude(pk=self.order.pk).get()
        deadline = timezone.now() - timedelta(minutes=1)
        Order.objects.filter(pk=abandoned.pk).update(placed_at=date, reserved_until=deadline)
        self.assertEqual(expire_purchase(abandoned.pk).status, Order.Status.EXPIRED)
        with self.assertRaisesMessage(ValidationError, "مهلت این رزرو پایان یافته"):
            bot_checkout_state(**scope, menu_date=deadline - timedelta(seconds=1))
        self.assertEqual(bot_checkout_state(**scope, menu_date=timezone.now()), (abandoned.pk, None))
        self.assertFalse(PaymentAttempt.objects.exists())
        self.https.assert_not_called()

    def test_sandbox_limits_apply_before_reservation_and_to_saved_links(self):
        other = Customer.objects.create(telegram_id=TESTER + 1, display_name="نمونه")
        self.add_unit("scope")
        for actor, plan_id in ((other.telegram_id, self.plan.pk), (TESTER, make_plan("outside-sandbox").pk)):
            with self.subTest(actor=actor):
                with self.assertRaises(CommandError):
                    call_command("create_zibal_payment", telegram_id=actor, plan_id=plan_id,
                                 attempt_key="outside", stdout=StringIO())
        self.assertEqual(Order.objects.count(), 1)
        self.assertFalse(PaymentAttempt.objects.exists())
        self.https.assert_not_called()
        with override_settings(ZIBAL_SANDBOX_TESTER_IDS=frozenset({other.telegram_id})):
            with self.assertRaises(ValidationError):
                self.start()
        self.https.assert_not_called()
        self.assertFalse(PaymentAttempt.objects.exists())
        attempt = self.start()
        with override_settings(ZIBAL_SANDBOX_ENABLED=False):
            with self.assertRaises((ValidationError, ImproperlyConfigured)):
                self.start()
            with self.assertRaises((ValidationError, ImproperlyConfigured)):
                self.adapter.checkout_url(attempt)
        self.client_connection.request.assert_called_once()
        self.assert_unpaid()

    def test_legacy_browser_return_never_confirms_or_delivers_an_order(self):
        attempt = self.start()
        url = reverse("zibal_sandbox_return")
        self.assertEqual(url, "/payments/zibal/return/")
        fields = {"success": "1", "status": "2", "trackId": attempt.provider_reference, "amount": "100000"}
        response = self.client.get(url, fields, HTTP_HOST="staging.example.test", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post(url, fields, HTTP_HOST="staging.example.test", secure=True).status_code, 405)
        with override_settings(ZIBAL_SANDBOX_ENABLED=False):
            self.assertEqual(self.client.get(url, HTTP_HOST="staging.example.test", secure=True).status_code, 404)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.client_connection.request.assert_called_once()
        self.assert_unpaid()

    def checkout_return(self):
        attempt = self.start()
        request = json.loads(self.client_connection.request.call_args.kwargs["body"])
        return attempt, urlsplit(request["callbackUrl"]).path

    def verified_response(self, **overrides):
        data = {"result": 100, "status": 1, "amount": 100000, "paidAt": "2026-07-14T09:30:01+03:30",
                "refNumber": "00123456", "orderId": self.order.number, **overrides}
        self.response.read.return_value = json.dumps(data).encode()

    def visit(self, path, **fields):
        return Client().get(path, {"trackId": "2147484001", **fields}, HTTP_HOST="staging.example.test", secure=True)

    def test_verify_uses_stored_track_and_only_applies_once_without_session(self):
        attempt, path = self.checkout_return()
        self.verified_response()
        response = self.visit(path, success="0", status="failed", amount="1", refNumber="browser-only")
        self.assertContains(response, "پرداخت آزمایشی تأیید شد")
        self.assertContains(response, 'href="https://t.me/ExampleSandboxBot"')
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        for value in (self.order.number, self.order.product_name, "SYNTHETIC-first", "00123456", str(TESTER)):
            self.assertNotContains(response, value)
        call = self.client_connection.request.call_args
        self.assertEqual(call.args, ("POST", "/v1/verify"))
        self.assertEqual(json.loads(call.kwargs["body"]), {"merchant": "zibal", "trackId": 2147484001})
        receipt = PaymentReceipt.objects.get(attempt=attempt)
        self.assertEqual((receipt.transaction_reference, receipt.bank_reference), ("2147484001", "00123456"))
        self.assertEqual((receipt.amount, receipt.settled_amount, receipt.settled_unit), (10000, 100000, "ریال"))
        self.response.read.return_value = b'{"result":201}'
        self.assertContains(self.visit(path), "پرداخت آزمایشی تأیید شد")
        self.assertEqual(self.client_connection.request.call_count, 2)  # create, verify, then local replay
        unit = StockUnit.objects.get(order=self.order)
        self.assertEqual((unit.status, unit.order.customer.telegram_id), (StockUnit.Status.SOLD, TESTER))
        self.assertEqual(OrderSettlement.objects.get().reference, receipt.reference)
        self.assertEqual(DeliveryJob.objects.get().order_id, self.order.pk)

    def test_201_without_matching_receipt_and_settlement_requires_review(self):
        attempt, path = self.checkout_return()
        PaymentAttempt.objects.filter(pk=attempt.pk).update(status=PaymentAttempt.Status.CONFIRMED)
        self.response.read.return_value = b'{"result":201,"status":1,"amount":100000}'
        self.assertContains(self.visit(path, success=1), "در حال بررسی")
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.reason), (PaymentAttempt.Status.REVIEW, "already_verified"))
        self.assert_unpaid()

    def test_signed_return_rechecks_tester_authorization_before_verify(self):
        attempt, path = self.checkout_return()
        self.verified_response()
        with override_settings(ZIBAL_SANDBOX_TESTER_IDS=frozenset({TESTER + 1})):
            self.assertContains(self.visit(path, success=1), "نشانی بازگشت معتبر نیست", status_code=400)
        self.client_connection.request.assert_called_once()  # creation only
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.assert_unpaid()

    def test_browser_success_with_rejected_verify_never_sells_or_queues_delivery(self):
        attempt, path = self.checkout_return()
        self.response.read.return_value = b'{"result":103}'
        self.assertContains(self.visit(path, success=1, status=1, amount=100000), "در حال بررسی")
        self.assertEqual(self.client_connection.request.call_args.args, ("POST", "/v1/verify"))
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.reason), (PaymentAttempt.Status.REVIEW, "verify_unknown"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING)
        self.assertEqual(StockUnit.objects.get(order=self.order).status, StockUnit.Status.RESERVED)
        self.assert_unpaid()

    def test_verified_response_without_optional_references_uses_stored_track(self):
        attempt, path = self.checkout_return()
        self.response.read.return_value = b'{"result":100,"amount":100000,"status":1,"paidAt":"2026-07-14T09:30:01"}'
        self.assertContains(self.visit(path, refNumber="browser-only"), "پرداخت آزمایشی تأیید شد")
        receipt = PaymentReceipt.objects.get(attempt=attempt)
        self.assertEqual((receipt.transaction_reference, receipt.bank_reference), ("2147484001", ""))
        self.assertEqual(receipt.settled_at.isoformat(), "2026-07-14T06:00:01+00:00")

    def test_201_reuses_applied_evidence_committed_while_inquiring(self):
        attempt, path = self.checkout_return()
        paid = GatewayResult(
            "paid", self.order.pk, attempt.pk, attempt.provider_reference,
            transaction_reference=attempt.provider_reference, amount=100000, unit="ریال",
            settled_at=timezone.now(), bank_reference="54321",
        )

        def finish_previous_verification():
            # A trusted completion becomes visible after the initial local evidence check.
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=self.order.pk)
                current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
                _record_paid(order, current, paid)
            return self.response

        self.client_connection.getresponse.side_effect = finish_previous_verification
        self.response.read.return_value = b'{"result":201}'
        self.assertContains(self.visit(path), "پرداخت آزمایشی تأیید شد")
        self.assertEqual(self.client_connection.request.call_args.args, ("POST", "/v1/verify"))
        self.assertEqual(PaymentReceipt.objects.get().bank_reference, "54321")
        self.assertEqual(DeliveryJob.objects.get().order_id, self.order.pk)

    def test_browser_failure_keeps_private_details_out_of_the_response(self):
        _, path = self.checkout_return()
        with patch("orders.views.reconcile_attempt", side_effect=RuntimeError("SYNTHETIC-private")):
            response = self.visit(path)
        self.assertContains(response, "کمی بعد", status_code=503)
        self.assertNotContains(response, "SYNTHETIC-private", status_code=503)
        self.assert_unpaid()

    def test_amount_mismatch_records_original_charge_for_financial_review(self):
        attempt, path = self.checkout_return()
        self.verified_response(amount=90000)
        self.assertContains(self.visit(path, amount="100000"), "در حال بررسی")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.REVIEW)
        receipt = PaymentReceipt.objects.get(attempt=attempt)
        self.assertEqual((receipt.outcome, receipt.settled_amount, receipt.bank_reference), ("review", 90000, "00123456"))
        self.assertFalse(DeliveryJob.objects.exists() or OrderSettlement.objects.exists())
        self.assertEqual(StockUnit.objects.get(order=self.order).status, StockUnit.Status.RESERVED)

    def test_unpaid_verify_can_be_checked_again_when_the_payment_arrives(self):
        attempt, path = self.checkout_return()
        self.response.read.return_value = b'{"result":202}'
        self.assertContains(self.visit(path, success=1), "هنوز تأیید نشده")
        self.assert_unpaid()
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.verified_response()
        self.assertContains(self.visit(path), "پرداخت آزمایشی تأیید شد")
        self.assertEqual(DeliveryJob.objects.get().order_id, self.order.pk)

    def test_tampering_and_cross_attempt_track_do_not_inquire_or_poison_a_valid_return(self):
        attempt, path = self.checkout_return()
        self.add_unit("other-attempt")
        other = start_purchase(customer=self.order.customer, plan=self.plan, attempt_key="other-reservation")
        self.response.read.return_value = b'{"result":100,"trackId":30000001}'
        self.start(other)
        other_path = urlsplit(json.loads(self.client_connection.request.call_args.kwargs["body"])["callbackUrl"]).path
        self.assertNotEqual(path, other_path)
        self.assertEqual(self.visit(path[:-1] + "X/").status_code, 400)
        self.assertEqual(self.visit(path, trackId=30000001).status_code, 400)
        self.assertEqual(self.visit(path, trackId=["2147484001", "30000001"]).status_code, 400)
        self.assertEqual(self.client_connection.request.call_count, 2)
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.reason), (PaymentAttempt.Status.REVIEW, "callback_track_mismatch"))
        self.verified_response()
        self.assertContains(self.visit(path), "پرداخت آزمایشی تأیید شد")
        self.assertEqual(DeliveryJob.objects.get().order_id, self.order.pk)
        self.assertEqual(StockUnit.objects.get(order=other).status, StockUnit.Status.RESERVED)

    def test_unknown_or_mismatched_verify_never_creates_receipt_or_delivery(self):
        attempt, path = self.checkout_return()
        self.client_connection.getresponse.side_effect = TimeoutError
        self.assertContains(self.visit(path), "در حال بررسی")
        self.client_connection.getresponse.side_effect = None
        self.verified_response(trackId=1)
        self.assertContains(self.visit(path), "در حال بررسی")
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.reason), (PaymentAttempt.Status.REVIEW, "verify_identity_mismatch"))
        self.assert_unpaid()

    def test_verified_after_deadline_records_charge_without_selling_reserved_unit(self):
        attempt, path = self.checkout_return()
        Order.objects.filter(pk=self.order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))
        self.verified_response()
        self.assertContains(self.visit(path), "در حال بررسی")
        self.assertEqual(PaymentReceipt.objects.get(attempt=attempt).reason, "reservation_expired")
        self.assertEqual(StockUnit.objects.get(order=self.order).status, StockUnit.Status.RESERVED)
        self.assertFalse(DeliveryJob.objects.exists() or OrderSettlement.objects.exists())

    def test_late_payment_after_release_keeps_other_buyers_unit(self):
        attempt, path = self.checkout_return()
        negative = GatewayResult("failed", self.order.pk, attempt.pk, attempt.provider_reference)
        with patch.object(self.adapter, "inquire", return_value=negative):
            reconcile_attempt(attempt_id=attempt.pk, adapter=self.adapter)
        Order.objects.filter(pk=self.order.pk).update(reserved_until=timezone.now() - timedelta(seconds=1))
        expire_purchase(self.order.pk)
        new_order = make_order(self.plan, "another-buyer", TESTER + 1)
        self.verified_response()
        self.assertContains(self.visit(path), "در حال بررسی")
        self.assertEqual(PaymentReceipt.objects.get(attempt=attempt).outcome, "review")
        unit = StockUnit.objects.get()
        self.assertEqual((unit.status, unit.order_id), (StockUnit.Status.RESERVED, new_order.pk))
        self.assertFalse(DeliveryJob.objects.exists() or OrderSettlement.objects.exists())

    def test_concurrent_browser_returns_make_one_verify_without_holding_row_locks(self):
        attempt, path = self.checkout_return()
        self.verified_response()
        waiting, release = Event(), Event()

        def delayed(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            waiting.set()
            if not release.wait(10):
                raise AssertionError("Concurrent callback did not finish")

        def first_visit():
            try:
                return self.visit(path)
            finally:
                connections.close_all()

        self.client_connection.request.side_effect = delayed
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(first_visit)
            try:
                self.assertTrue(waiting.wait(10))
                with transaction.atomic():
                    Order.objects.select_for_update(nowait=True).get(pk=self.order.pk)
                    PaymentAttempt.objects.select_for_update(nowait=True).get(pk=attempt.pk)
                self.assertContains(self.visit(path), "در حال بررسی")
            finally:
                release.set()
            self.assertContains(first.result(timeout=15), "پرداخت آزمایشی تأیید شد")
        self.assertEqual(self.client_connection.request.call_count, 2)
        self.assertEqual(PaymentReceipt.objects.count(), 1)
        self.assertEqual(DeliveryJob.objects.count(), 1)
