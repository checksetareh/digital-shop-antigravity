from unittest.mock import patch

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from catalog.models import ProductPlan, StockUnit
from catalog.selectors import low_stock_plans
from catalog.stock import create_stock_unit
from .test_stock import TEST_KEY, confirm, make_order, make_plan


@override_settings(STOCK_MASTER_KEY=TEST_KEY)
class InventoryOperationsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = get_user_model().objects.create_user(username="catalog-fixture", is_staff=True)
        cls.reader = get_user_model().objects.create_user(username="support-fixture", is_staff=True)
        plan_perm = Permission.objects.get(content_type__app_label="catalog", codename="view_productplan")
        cls.reader.user_permissions.add(plan_perm)
        cls.manager.user_permissions.add(plan_perm, *Permission.objects.filter(
            content_type__app_label="catalog", codename__in=("view_stockunit", "add_stockunit", "change_stockunit"),
        ))
        cls.plan = make_plan("fixture-one")
        cls.other = make_plan("fixture-other")
        cls.url = reverse("admin:catalog_stockunit_import")
        cls.plans = reverse("admin:catalog_productplan_changelist")

    def setUp(self):
        self.client.force_login(self.manager)

    def test_inventory_archive_audit_and_no_csv_export(self):
        code = "SYNTHETIC-PRIVATE-AUDIT"
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=code)
        url = reverse("admin:catalog_stockunit_changelist")
        for action in ("archive_selected", "archive_selected", "restore_selected"):
            self.client.post(url, {"action": action, "_selected_action": [unit.pk]})
        events = LogEntry.objects.filter(user=self.manager, object_id=str(unit.pk), action_flag=CHANGE)
        self.assertEqual(list(events.order_by("pk").values_list("change_message", flat=True)),
                         ["بایگانی واحد آزاد", "بازگردانی واحد بایگانی‌شده"])
        self.assertEqual(list(events.order_by("pk").values_list("object_repr", flat=True)),
                         [f"واحد {unit.pk} — بایگانی‌شده", f"واحد {unit.pk} — آزاد"])
        for query, expected_status in (({}, 200), ({"format": "csv"}, 400)):
            response = self.client.get(url, query, follow=True)
            self.assertEqual(response.status_code, expected_status)
            self.assertTrue(response["Content-Type"].startswith("text/html"))
            for value in (code, unit.ciphertext, unit.fingerprint):
                self.assertNotContains(response, value, status_code=expected_status)
                self.assertNotIn(value, str(list(events.values_list("object_repr", "change_message"))))

    @override_settings(DEBUG=True)
    def test_private_form_exception_stays_out_of_body_and_operational_log(self):
        marker = "SYNTHETIC-PRIVATE-FAILURE"
        for url, function in [(self.url, "preview_stock_codes"),
                              (reverse("admin:catalog_stockunit_add"), "prepare_stock_unit")]:
            with patch(f"catalog.admin.{function}", side_effect=RuntimeError(marker)), self.assertLogs("shop.operations", "ERROR") as audit:
                response = self.client.post(url, {"plan": self.plan.pk, "kind": "code", "payload": marker})
            self.assertEqual(response.status_code, 500)
            self.assertNotIn(marker.encode(), response.content)
            self.assertNotIn(marker, str(audit.output))
            self.assertIsNone(audit.records[0].exc_info)

    def test_batch_preview_rechecks_access_and_cannot_partially_insert_or_replay(self):
        codes = ["EXAMPLE-001", "EXAMPLE-002"]
        def preview(lines):
            response = self.client.post(self.url, {"plan": self.plan.pk, "payload": "\n".join(lines)})
            for value in codes:
                self.assertNotContains(response, value)
            return response

        self.assertContains(preview(codes + [codes[0]]), "ردیف 3")
        token = preview(codes).context["token"]
        self.assertFalse(StockUnit.objects.exists())
        create_stock_unit(plan=self.other, kind=StockUnit.Kind.CODE, payload=codes[1])
        self.assertContains(self.client.post(self.url, {"confirm": token}), "ردیف 2")
        self.assertFalse(StockUnit.objects.filter(plan=self.plan).exists())
        token = preview([codes[0]]).context["token"]
        self.assertEqual(self.client.post(self.url, {"confirm": token}).status_code, 302)
        self.assertContains(self.client.post(self.url, {"confirm": token}), "منقضی")
        self.assertEqual(StockUnit.objects.filter(plan=self.plan).count(), 1)
        self.assertEqual(LogEntry.objects.filter(user=self.manager, change_message="ثبت گروهی کد").count(), 1)
        self.client.force_login(self.reader)
        for data in ({"plan": self.plan.pk, "payload": codes[0]}, {"confirm": token}):
            self.assertEqual(self.client.post(self.url, data).status_code, 403)

    def test_plan_counts_links_and_query_count_do_not_grow_with_rows(self):
        for n in range(3):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"FIX-{n}")
        make_order(self.plan, "held", 7310000004)
        confirm(make_order(self.plan, "sold", 7310000005))
        for n in range(3):
            create_stock_unit(plan=self.other, kind=StockUnit.Kind.CODE, payload=f"FULL-{n}")
        self.assertEqual(list(low_stock_plans()), [self.plan])
        response = self.client.get(self.plans, {"stock": "low"})
        [plan] = response.context["cl"].result_list
        self.assertEqual((plan.available_total, plan.reserved_total, plan.sold_total), (1, 1, 1))
        self.assertContains(response, reverse("admin:catalog_stockunit_add", query={"plan": plan.pk}))
        def query_count(url):
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self.client.get(url).status_code, 200)
            return len(captured)
        urls = (self.plans, reverse("admin:catalog_stockunit_changelist"))
        counts = [query_count(url) for url in urls]
        for n in range(55):
            plan = ProductPlan.objects.create(product=self.plan.product, name=f"پلن {n}", price=1, duration_days=1)
            create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=f"PAGE-FIXTURE-{n}")
        self.assertEqual([query_count(url) for url in urls], counts)
        for url in urls:
            self.assertEqual(len(self.client.get(url).context["cl"].result_list), 50)
        self.plan.product.category.is_active = False
        self.plan.product.category.save()
        self.assertFalse(low_stock_plans().exists())
        self.client.force_login(self.reader)
        self.assertNotContains(self.client.get(self.plans), "رزروشده")
        self.assertEqual(self.client.get(self.plans, {"stock": "low"}).status_code, 403)
