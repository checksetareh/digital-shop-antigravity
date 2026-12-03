import base64
from datetime import timedelta
from uuid import uuid4

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from .delivery import claim_delivery, delayed_deliveries, fail_delivery
from .models import Customer, DeliveryJob, Order, PaymentReceipt
from .payments import VerifiedPayment, finalize_payment
from .reservations import start_purchase


@override_settings(STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"r" * 32).decode())
class DeliveryAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        category = Category.objects.create(name="دسته", slug="delivery")
        product = Product.objects.create(name="محصول", slug="demo", category=category)
        plan = ProductPlan.objects.create(product=product, name="پلن", price=350000, duration_days=30)
        cls.buyer = Customer.objects.create(telegram_id=6100000341, display_name="آزمایشی")
        cls.unit = create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload="DEMO-PRIVATE-341")
        cls.order = start_purchase(customer=cls.buyer, plan=plan, attempt_key="demo")
        finalize_payment(VerifiedPayment(cls.order.pk, cls.buyer.pk, "retry-demo", cls.order.amount,
                                         cls.order.unit, cls.order.amount, cls.order.unit, timezone.now()))
        lease = claim_delivery()
        fail_delivery(lease, DeliveryJob.Error.FORBIDDEN)
        cls.viewer = get_user_model().objects.create_user(username="support-demo", is_staff=True)
        cls.operator = get_user_model().objects.create_user(username="ops-demo", is_staff=True)
        view = Permission.objects.get(content_type__app_label="orders", codename="view_deliveryjob")
        retry = Permission.objects.get(content_type__app_label="orders", codename="retry_deliveryjob")
        cls.viewer.user_permissions.add(view)
        cls.operator.user_permissions.add(view, retry)
        cls.url = reverse("admin:orders_deliveryjob_retry", args=[cls.order.pk])
        cls.detail = reverse("admin:orders_deliveryjob_change", args=[cls.order.pk])

    def test_confirmed_retry_keeps_sale_records_and_logs_stale_replay(self):
        self.client.force_login(self.operator)
        confirmation = self.client.get(self.url)
        self.assertContains(confirmation, self.order.number)
        self.assertNotContains(confirmation, "DEMO-PRIVATE")
        job = DeliveryJob.objects.get(pk=self.order.pk)
        self.assertIsNotNone(job.last_error_at)
        self.assertEqual(job.status, DeliveryJob.Status.FAILED)
        self.assertEqual(self.client.post(self.url).status_code, 400)
        form = {"token": confirmation.context["token"]}
        self.assertRedirects(self.client.post(self.url, form), self.detail)
        self.assertRedirects(self.client.post(self.url, form), self.detail)
        self.unit.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(job.status, DeliveryJob.Status.PENDING)
        self.assertEqual(job.attempts, 1)
        self.assertEqual((self.unit.status, self.unit.order_id), (StockUnit.Status.SOLD, self.order.pk))
        logs = list(LogEntry.objects.filter(user=self.operator, object_id=str(job.pk)).order_by("pk"))
        self.assertEqual(len(logs), 2)
        self.assertIn("در صف ثبت شد", logs[0].change_message)
        self.assertIn("ثبت نشد", logs[1].change_message)
        for log in logs:
            self.assertIn(self.operator.username, log.change_message)
            self.assertIsNotNone(log.action_time)
        history = self.client.get(reverse("admin:orders_deliveryjob_history", args=[job.pk]))
        self.assertContains(history, "ثبت نشد")

    def test_viewer_cannot_retry_by_url_and_confirmation_is_bound_to_operator(self):
        self.client.force_login(self.operator)
        form = {"token": self.client.get(self.url).context["token"]}
        self.client.force_login(self.viewer)
        self.assertNotContains(self.client.get(self.detail), self.url)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, form).status_code, 403)
        self.viewer.user_permissions.add(Permission.objects.get(codename="retry_deliveryjob"))
        self.assertEqual(self.client.post(self.url, form).status_code, 403)
        self.assertEqual(DeliveryJob.objects.get(pk=self.order.pk).status, DeliveryJob.Status.FAILED)

    def test_retry_rechecks_verified_payment_ownership(self):
        self.client.force_login(self.operator)
        form = {"token": self.client.get(self.url).context["token"]}
        PaymentReceipt.objects.filter(order=self.order).update(reported_customer_id=self.buyer.pk + 100)
        self.assertRedirects(self.client.post(self.url, form), self.detail)
        self.assertEqual(DeliveryJob.objects.get(pk=self.order.pk).status, DeliveryJob.Status.FAILED)
        self.assertEqual(StockUnit.objects.get(order=self.order).pk, self.unit.pk)

    def test_late_filter_includes_only_actionable_delay(self):
        now = timezone.now()
        self.client.force_login(self.operator)
        url = reverse("admin:orders_deliveryjob_changelist")
        self.client.get(url, {"delayed": "1"})
        with CaptureQueriesContext(connection) as one:
            response = self.client.get(url, {"delayed": "1"})
        self.assertEqual(response.context["cl"].result_count, 1)
        jobs = []
        for status, minutes in [
            ("pending", -8), ("processing", -1), ("pending", -1), ("pending", 15), ("processing", 1)
        ]:
            order = Order.objects.create(customer=self.buyer, number=f"delay-{len(jobs)}", product_name="نمونه",
                                         plan_name="پلن", duration_days=30, amount=350000, unit="تومان")
            when = now + timedelta(minutes=minutes)
            processing = status == DeliveryJob.Status.PROCESSING
            jobs.append(DeliveryJob.objects.create(
                order=order, status=status, available_at=when,
                lease_until=when if processing else None, lease_token=uuid4() if processing else None,
            ))
        expected = {self.order.pk, jobs[0].pk, jobs[1].pk}
        self.assertSetEqual(set(delayed_deliveries().values_list("pk", flat=True)), expected)
        with CaptureQueriesContext(connection) as several:
            response = self.client.get(url, {"delayed": "1"})
        self.assertSetEqual({job.pk for job in response.context["cl"].result_list}, expected)
        self.assertEqual(len(several), len(one))
