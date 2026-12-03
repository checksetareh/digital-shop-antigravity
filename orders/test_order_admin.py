import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from config.http_monitoring import SafeHttpFormatter
from .models import Customer, DeliveryJob, Order, OrderSettlement, PaymentReceipt


class OrderAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        buyer = Customer.objects.create(telegram_id=5600000001, display_name="خریدار نمونه")
        cls.order = Order.objects.create(
            customer=buyer, number="DEMO-READ-ONLY", product_name="نمونه", plan_name="ماهانه",
            duration_days=30, amount=350000, unit="تومان", status=Order.Status.CONFIRMED,
        )
        cls.operator = get_user_model().objects.create_user(username="sales-test", is_staff=True)

    def test_order_list_permission_search_and_safe_timing(self):
        self.client.force_login(self.operator)
        url = reverse("admin:orders_order_changelist")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label="orders", codename="view_order"))
        with self.assertLogs("shop.operations", level="INFO") as log:
            response = self.client.get(url, {"q": self.order.number})
        self.assertContains(response, self.order.product_name)
        self.assertEqual(response.context["cl"].result_count, 1)
        self.assertIn("event=admin.orders outcome=ok duration_ms=", log.output[0])
        self.assertNotIn(self.order.number, log.output[0])
        self.assertEqual(self.client.get(url, {"review": "1"}).context["cl"].result_count, 0)
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.PENDING, payment_unknown=True)
        self.assertEqual(self.client.get(url, {"review": "1"}).context["cl"].result_count, 1)

    def test_even_superuser_cannot_write_order_through_admin(self):
        staff = get_user_model().objects.create_superuser(username="owner-test")
        self.client.force_login(staff)
        for action in ("add", "change", "delete"):
            url = reverse(f"admin:orders_order_{action}", args=[] if action == "add" else [self.order.pk])
            self.assertEqual(self.client.post(url, {"status": Order.Status.CANCELLED, "post": "yes"}).status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CONFIRMED)

    def login_reader(self):
        self.operator.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="orders", codename__in=("view_order", "view_ordersettlement", "view_paymentreceipt"),
        ))
        self.client.force_login(self.operator)
        return reverse("admin:orders_order_changelist")

    def test_filtered_finances_separate_historical_units_refunds_and_unapplied_receipts(self):
        url = self.login_reader()
        now = timezone.now()
        OrderSettlement.objects.create(order=self.order, reference="demo", settled_at=now, amount=350000,
                                       refunded_amount=50000)
        for outcome, amount in [(PaymentReceipt.Outcome.APPLIED, 3500000), (PaymentReceipt.Outcome.REVIEW, 2500000)]:
            PaymentReceipt.objects.create(order=self.order, reference=outcome, reported_customer_id=self.order.customer_id,
                                          outcome=outcome, settled_at=now, amount=350000, unit="تومان",
                                          settled_amount=amount, settled_unit="ریال", reason="settlement_amount_mismatch")
        for number, unit, when in [("rial", "ریال", now), ("older", "تومان", now - timedelta(days=4))]:
            Order.objects.create(customer_id=self.order.customer_id, number=number, unit=unit, amount=45000,
                                 product_name=self.order.product_name, plan_name="اصلی", duration_days=1, placed_at=when)
        today = timezone.localdate().isoformat()
        filters = {"product": "مون", "date_from": today, "date_to": today, "summary": "1"}
        response = self.client.get(url, filters)
        self.assertEqual(response.context["cl"].result_count, 2)
        self.assertEqual(response.context["order_totals"], [(Order.Status.CONFIRMED.label, "۳۵۰٬۰۰۰")])
        self.assertEqual(response.context["settlement_totals"], [(Order.Status.CONFIRMED.label, "تومان", "۳۵۰٬۰۰۰", "۵۰٬۰۰۰")])
        self.assertCountEqual(response.context["receipt_totals"], [
            (PaymentReceipt.Outcome.APPLIED.label, "ریال", "۳٬۵۰۰٬۰۰۰"),
            (PaymentReceipt.Outcome.REVIEW.label, "ریال", "۲٬۵۰۰٬۰۰۰"),
        ])
        self.assertEqual(self.client.get(url, {**filters, "status__exact": Order.Status.PENDING}).context["order_totals"], [])
        self.assertEqual(self.client.get(url, {**filters, "product": "نام دیگر"}).context["cl"].result_count, 0)
        bad_range = self.client.get(url, {**filters, "date_to": "2021-01-01", "date_from": "2022-01-01"})
        self.assertContains(bad_range, "تاریخ پایان")
        self.assertEqual(bad_range.context["cl"].result_count, 0)

        DeliveryJob.objects.create(order=self.order, status=DeliveryJob.Status.FAILED, last_error="forbidden", last_error_at=now)
        detail = self.client.get(reverse("admin:orders_order_change", args=[self.order.pk]))
        for text in ("۳۵۰٬۰۰۰ تومان", "۵۰٬۰۰۰ تومان", "بازگشت بخشی از وجه", "نیازمند بررسی مالی",
                     "مغایرت مبلغ یا واحد تسویه", "ارسال به خریدار مسدود است", self.order.product_name):
            self.assertContains(detail, text)

    def test_paginated_order_list_query_count_stays_fixed(self):
        url = self.login_reader()
        DeliveryJob.objects.create(order=self.order)
        with CaptureQueriesContext(connection) as one:
            small = self.client.get(url)
        self.assertEqual(small.context["cl"].result_count, 1)
        self.assertNotIn("order_totals", small.context_data)
        with CaptureQueriesContext(connection) as expanded:
            totals = self.client.get(small.context_data["summary_toggle_url"])
        self.assertIn("order_totals", totals.context_data)
        self.assertEqual(len(expanded), len(one) + 3)
        orders = Order.objects.bulk_create([
            Order(customer_id=self.order.customer_id, number=f"B-{n}", unit="تومان", amount=0,
                  product_name="نمونه", plan_name="آزمایشی", duration_days=1) for n in range(60)
        ])
        DeliveryJob.objects.bulk_create([DeliveryJob(order=o) for o in orders])
        with CaptureQueriesContext(connection) as many:
            page = self.client.get(url)
        self.assertEqual(len(page.context["cl"].result_list), 50)
        self.assertEqual(len(many), len(one))
        page_two = self.client.get(url, {"p": 2})
        self.assertEqual(len(page_two.context["cl"].result_list), 11)

    def test_http_logs_exclude_request_line_and_traceback(self):
        record = logging.LogRecord("django.server", logging.ERROR, "", 0, "GET /?q=private", (),
                                   (ValueError, ValueError("sensitive"), None))
        record.status_code = 500
        self.assertEqual(SafeHttpFormatter().format(record), "event=http.request level=ERROR status=500")
