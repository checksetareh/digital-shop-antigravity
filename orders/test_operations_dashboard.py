from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import Customer, DeliveryJob, Order


class OperationsDashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        category = Category.objects.create(name="دسته", slug="demo")
        product = Product.objects.create(name="محصول", slug="demo", category=category)
        cls.plan = ProductPlan.objects.create(product=product, name="پلن", price=350000, duration_days=30)
        cls.buyer = Customer.objects.create(telegram_id=101000101, display_name="آزمایشی")
        for i, unknown in enumerate((True, False)):
            Order.objects.create(
                number=f"TEST-{i}", status=Order.Status.PENDING, amount=350000, unit="تومان",
                plan=cls.plan, customer=cls.buyer, product_name=product.name, plan_name=cls.plan.name,
                duration_days=30, attempt_key=f"demo-{i}", payment_unknown=unknown,
                reserved_until=timezone.now() - timedelta(hours=1),
            )
        sale = Order.objects.create(
            customer=cls.buyer, number="DEMO-SOLD", status=Order.Status.CONFIRMED,
            product_name=product.name, plan_name=cls.plan.name, duration_days=30, amount=350000, unit="تومان",
        )
        DeliveryJob.objects.create(order=sale, status=DeliveryJob.Status.FAILED)
        cls.staff = {}
        for index, role in enumerate((CATALOG, OPERATIONS, SUPPORT)):
            user = get_user_model().objects.create_user(username=f"staff-{index}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            cls.staff[role] = user

    def test_role_cards_match_actual_destinations(self):
        for role, expected in ((SUPPORT, {"delayed", "review", "due"}), (CATALOG, {"stock"}),
                               (OPERATIONS, {"delayed", "review", "due", "stock"})):
            with self.subTest(role=role):
                self.client.force_login(self.staff[role])
                dashboard = self.client.get(reverse("admin:index"))
                cards = dashboard.context["operation_cards"]
                self.assertEqual({card["url"].split("?")[1].split("=")[0] for card in cards}, expected)
                for card in cards:
                    self.assertContains(dashboard, card["url"])
                    result = self.client.get(card["url"])
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.context["cl"].result_count, card["count"])
                    self.assertEqual(card["count"], 1)

    def test_roles_enforced_on_direct_requests_and_sync_keeps_memberships(self):
        call_command("setup_shop_roles", stdout=StringIO())
        self.client.force_login(self.staff[SUPPORT])
        self.assertNotContains(self.client.get(reverse("admin:orders_order_changelist")), "آمار مالی سفارش‌های این فهرست")
        job = DeliveryJob.objects.get()
        delivery_url = reverse("admin:orders_deliveryjob_change", args=[job.pk])
        order_url = reverse("admin:orders_order_change", args=[job.pk])
        self.assertContains(self.client.get(order_url), delivery_url)
        self.assertContains(self.client.get(delivery_url), order_url)
        self.assertEqual(self.client.post(reverse("admin:catalog_stockunit_add")).status_code, 403)
        self.client.force_login(self.staff[CATALOG])
        self.assertEqual(self.client.get(reverse("admin:orders_order_changelist")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:catalog_stockunit_add")).status_code, 200)
        self.client.force_login(self.staff[OPERATIONS])
        self.assertContains(self.client.get(reverse("admin:orders_order_changelist")), "آمار مالی سفارش‌های این فهرست")
        self.assertEqual(self.client.post(reverse("admin:catalog_stockunit_add")).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin:catalog_productplan_change", args=[self.plan.pk]),
                                          {"price": "1"}).status_code, 403)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.price, 350000)

    def test_dashboard_query_count_is_independent_of_order_volume(self):
        self.client.force_login(self.staff[OPERATIONS])
        url = reverse("admin:index")
        self.client.get(url)
        with CaptureQueriesContext(connection) as before:
            self.client.get(url)
        Order.objects.bulk_create([
            Order(customer=self.buyer, number=f"BULK-{n}", status=Order.Status.PENDING, payment_unknown=True,
                  product_name="نمونه", plan_name="نمونه", duration_days=1, amount=1000, unit="تومان")
            for n in range(60)
        ])
        with CaptureQueriesContext(connection) as after:
            dashboard = self.client.get(url)
        self.assertEqual(len(before), len(after))
        counts = {card["label"]: card["count"] for card in dashboard.context["operation_cards"]}
        self.assertEqual(counts["سفارش نیازمند بررسی"], 61)
