import io
import json
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .delivery import claim_delivery, fail_delivery
from .models import Customer, DeliveryJob, Order, PaymentReceipt


class ShopHealthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = Customer.objects.create(telegram_id=5234567890, display_name="خریدار آزمایشی")

    def order(self, number, *, unknown=False):
        return Order.objects.create(customer=self.customer, number=number, amount=1000, unit="تومان",
                                    duration_days=1, product_name="نمونه", plan_name="نمونه", payment_unknown=unknown)

    def read_metrics(self):
        out = io.StringIO()
        with self.assertNumQueries(2):
            call_command("shop_health", stdout=out)
        self.assertNotIn(self.customer.display_name, out.getvalue())
        self.assertNotIn(str(self.customer.telegram_id), out.getvalue())
        return json.loads(out.getvalue())

    def test_empty_queue_and_union_of_financial_review_orders(self):
        overlap = self.order("overlap", unknown=True)
        self.order("unknown", unknown=True)
        review = self.order("review")
        for index, order in enumerate((overlap, review, review)):
            PaymentReceipt.objects.create(
                order=order, reported_customer_id=self.customer.pk, reference=f"demo-{index}",
                amount=1000, unit="تومان", settled_amount=1000, settled_unit="تومان",
                settled_at=timezone.now(), outcome=PaymentReceipt.Outcome.REVIEW,
            )
        metrics = self.read_metrics()
        self.assertEqual(metrics["financial_review_orders"], 3)
        self.assertIsNone(metrics["oldest_pending_age_seconds"])
        self.assertEqual(metrics["delivery_jobs"], dict.fromkeys(DeliveryJob.Status.values, 0))
        self.assertEqual(metrics["automatic_retries_scheduled_total"], 0)

    def test_age_survives_backoff_and_retry_scheduling_is_fenced(self):
        since = timezone.now() - timedelta(minutes=10)
        job = DeliveryJob.objects.create(order=self.order("job"), queued_at=since)
        lease = claim_delivery()
        self.assertTrue(fail_delivery(lease, "network", retry_after=90))
        self.assertFalse(fail_delivery(lease, "network", retry_after=90))
        metrics = self.read_metrics()
        self.assertEqual(metrics["pending_ready"], 0)
        self.assertEqual(metrics["delivery_jobs"]["pending"], 1)
        self.assertGreaterEqual(metrics["oldest_pending_age_seconds"], 600)
        self.assertEqual(metrics["automatic_retries_scheduled_total"], 1)

        DeliveryJob.objects.filter(pk=job.pk).update(available_at=since)
        claim_delivery()
        DeliveryJob.objects.filter(pk=job.pk).update(lease_until=since)
        self.assertEqual(self.read_metrics()["expired_leases"], 1)
        claim_delivery()
        metrics = self.read_metrics()
        self.assertEqual(metrics["expired_leases"], 0)
        self.assertEqual(metrics["automatic_retries_scheduled_total"], 2)
        self.assertIsNone(metrics["oldest_pending_age_seconds"])
        job.refresh_from_db()
        self.assertEqual(job.queued_at, since)

    def test_legacy_job_with_unknown_entry_time_does_not_fabricate_age(self):
        DeliveryJob.objects.create(order=self.order("legacy"), queued_at=None)
        DeliveryJob.objects.create(order=self.order("new"))
        metrics = self.read_metrics()
        self.assertEqual(metrics["pending_age_unknown"], 1)
        self.assertIsNone(metrics["oldest_pending_age_seconds"])
        self.assertIsNotNone(metrics["oldest_known_pending_age_seconds"])
