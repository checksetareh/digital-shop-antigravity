import base64
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit
from catalog.stock import archive_units, create_stock_unit, restore_units
from catalog.stock_crypto import open_payload
from orders.models import Customer, Order
from orders.reservations import start_purchase, cancel_purchase
from orders.payments import VerifiedPayment, finalize_payment


TEST_KEY = base64.urlsafe_b64encode(b"a" * 32).decode("ascii")


def make_plan(slug):
    category = Category.objects.create(name=slug, slug=slug)
    product = Product.objects.create(category=category, name=slug, slug=slug)
    return ProductPlan.objects.create(product=product, name="ماهانه", price=350000, duration_days=30)


def make_order(plan, reference, telegram_id):
    customer = Customer.objects.create(telegram_id=telegram_id, display_name="مشتری آزمایشی")
    return start_purchase(customer=customer, plan=plan, attempt_key=reference)


def confirm(order):
    return finalize_payment(VerifiedPayment(
        order_id=order.pk, customer_id=order.customer_id, reference=f"test:{order.pk}",
        amount=order.amount, unit=order.unit, settled_amount=order.amount,
        settled_unit=order.unit, settled_at=order.placed_at,
    ))


@override_settings(STOCK_MASTER_KEY=TEST_KEY)
class StockUnitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plan = make_plan("music")
        cls.other_plan = make_plan("other")

    def test_code_text_and_private_link_are_encrypted_and_have_safe_representations(self):
        for kind, secret in (
            (StockUnit.Kind.CODE, "SAMPLE-ONE-TIME-CODE"),
            (StockUnit.Kind.TEXT, "خط اول\nجزئیات ساختگی تحویل"),
            (StockUnit.Kind.LINK, "https://example.com/redeem/private-example"),
        ):
            with self.subTest(kind=kind):
                unit = create_stock_unit(plan=self.plan, kind=kind, payload=secret)
                unit.refresh_from_db()
                self.assertEqual(open_payload(unit.ciphertext), secret)
                self.assertEqual(unit.status, StockUnit.Status.AVAILABLE)
                self.assertIsNone(unit.order_id)
                self.assertNotIn(secret, str(StockUnit.objects.filter(pk=unit.pk).values().get()))
                for sensitive in (secret, unit.ciphertext, unit.fingerprint):
                    self.assertNotIn(sensitive, str(unit))

    def test_duplicate_is_rejected_across_plans_including_archived_stock(self):
        secret = "SAMPLE-DUPLICATE"
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=secret)
        archive_units(StockUnit.objects.filter(pk=unit.pk))
        with self.assertRaises(ValidationError) as caught:
            create_stock_unit(plan=self.other_plan, kind=StockUnit.Kind.CODE, payload=secret)
        self.assertNotIn(secret, str(caught.exception))
        with self.assertRaises(IntegrityError), transaction.atomic():
            StockUnit.objects.create(
                plan=self.other_plan, kind=StockUnit.Kind.CODE,
                fingerprint=unit.fingerprint, ciphertext=unit.ciphertext,
            )
        self.assertEqual(StockUnit.objects.count(), 1)

    def test_missing_or_wrong_key_never_returns_or_stores_the_plaintext(self):
        secret = "EXAMPLE-CONFIDENTIAL"
        with override_settings(STOCK_MASTER_KEY=""), self.assertRaises(ValidationError) as missing:
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=secret)
        self.assertNotIn(secret, str(missing.exception))
        self.assertFalse(StockUnit.objects.exists())
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=secret)
        alternate_key = base64.urlsafe_b64encode(b"b" * 32).decode("ascii")
        with override_settings(STOCK_MASTER_KEY=alternate_key), self.assertRaises(ValidationError) as wrong:
            open_payload(unit.ciphertext)
        with override_settings(STOCK_MASTER_KEY=alternate_key), self.assertRaises(ValidationError):
            create_stock_unit(plan=self.other_plan, kind=StockUnit.Kind.CODE, payload=secret)
        self.assertEqual(StockUnit.objects.count(), 1)
        for sensitive in (secret, unit.ciphertext, alternate_key):
            self.assertNotIn(sensitive, str(wrong.exception))

    def test_reservation_release_and_sale_keep_the_order_as_owner(self):
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="EXAMPLE-STOCK")
        order = make_order(self.plan, "example-1", 9_000_000_001)
        replay = start_purchase(customer=order.customer, plan=self.plan, attempt_key="example-1")
        self.assertEqual(order.pk, replay.pk)
        unit.refresh_from_db()
        self.assertEqual((unit.status, unit.order_id), (StockUnit.Status.RESERVED, order.pk))
        cancel_purchase(customer=order.customer, order_id=order.pk)
        unit.refresh_from_db()
        self.assertEqual((unit.status, unit.order_id), (StockUnit.Status.AVAILABLE, None))

        other = make_order(self.plan, "example-2", 9_000_000_002)
        confirm(other)
        confirm(other)
        unit.refresh_from_db()
        self.assertEqual((unit.status, unit.order_id), (StockUnit.Status.SOLD, other.pk))
        selected = StockUnit.objects.filter(pk=unit.pk)
        archive_units(selected)
        restore_units(selected)
        unit.refresh_from_db()
        self.assertEqual((unit.status, unit.order_id), (StockUnit.Status.SOLD, other.pk))


@override_settings(STOCK_MASTER_KEY=TEST_KEY)
class StockRaceTests(TransactionTestCase):
    @staticmethod
    def race(work):
        start = Barrier(2)

        def attempt(index):
            try:
                start.wait(timeout=15)
                work(index)
                return True
            except ValidationError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(attempt, (0, 1)))

    def test_simultaneous_duplicate_entry_adds_one_unit(self):
        plans = [make_plan("first"), make_plan("second")]

        def insert(index):
            create_stock_unit(plan=plans[index], kind=StockUnit.Kind.CODE, payload="SAMPLE-SAME")

        self.assertCountEqual(self.race(insert), [True, False])
        self.assertEqual(StockUnit.objects.count(), 1)

    def test_two_orders_cannot_reserve_the_same_available_unit(self):
        plan = make_plan("only")
        unit = create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload="SAMPLE-SINGLE")
        self.assertCountEqual(
            self.race(lambda i: make_order(plan, f"example-{i}", 8_000_000_001 + i)), [True, False]
        )
        unit.refresh_from_db()
        self.assertEqual(unit.status, StockUnit.Status.RESERVED)
        self.assertEqual(unit.order_id, Order.objects.get().pk)


@override_settings(STOCK_MASTER_KEY=TEST_KEY)
class StockAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plan = make_plan("monthly")
        cls.other_plan = make_plan("other-plan")
        cls.manager = get_user_model().objects.create_superuser(username="inventory-manager", password=None)
        cls.reader = get_user_model().objects.create_user(username="inventory-reader", is_staff=True)
        cls.reader.user_permissions.add(Permission.objects.get(
            content_type__app_label="catalog", codename="view_stockunit",
        ))
        cls.changelist = reverse("admin:catalog_stockunit_changelist")
        cls.add_url = reverse("admin:catalog_stockunit_add")

    def setUp(self):
        self.client.force_login(self.manager)

    def test_admin_accepts_secret_once_and_never_echoes_it_on_error_or_logs(self):
        secret = "SAMPLE-PRIVATE-ADMIN-CODE"
        form = {"plan": self.plan.pk, "kind": StockUnit.Kind.CODE, "payload": secret}
        self.assertEqual(self.client.post(self.add_url, form).status_code, 302)
        unit = StockUnit.objects.get()
        self.assertEqual(open_payload(unit.ciphertext), secret)
        duplicate = self.client.post(self.add_url, form | {"plan": self.other_plan.pk})
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.context["adminform"].form.errors)
        self.assertEqual(StockUnit.objects.count(), 1)
        for response in (
            duplicate, self.client.get(self.changelist),
            self.client.get(reverse("admin:catalog_stockunit_change", args=[unit.pk])),
        ):
            for sensitive in (secret, unit.ciphertext, unit.fingerprint):
                self.assertNotContains(response, sensitive)
        malformed = "invalid private link fixture"
        error = self.client.post(self.add_url, form | {"kind": StockUnit.Kind.LINK, "payload": malformed})
        self.assertNotContains(error, malformed)
        self.assertTrue(error.context["adminform"].form.errors)
        logs = list(LogEntry.objects.values_list("object_repr", "change_message"))
        self.assertTrue(logs)
        for sensitive in (secret, unit.fingerprint, unit.ciphertext):
            self.assertNotIn(sensitive, str(logs))

    def test_view_only_cannot_create_archive_or_delete_units(self):
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="EXAMPLE-READER")
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.changelist), "واحدهای موجودی")
        form = {"plan": self.plan.pk, "kind": StockUnit.Kind.CODE, "payload": "EXAMPLE-NEW"}
        self.assertEqual(self.client.post(self.add_url, form).status_code, 403)
        self.client.post(self.changelist, {"action": "archive_selected", "_selected_action": [unit.pk]})
        delete = reverse("admin:catalog_stockunit_delete", args=[unit.pk])
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 403)
        self.assertEqual(StockUnit.objects.count(), 1)
        unit.refresh_from_db()
        self.assertEqual(unit.status, StockUnit.Status.AVAILABLE)

    def test_filtered_counts_are_derived_from_the_visible_rows(self):
        for i in range(2):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"EXAMPLE-COUNT-{i}")
        make_order(self.plan, "counts", 7_000_000_001)
        create_stock_unit(plan=self.other_plan, kind=StockUnit.Kind.CODE, payload="EXAMPLE-COUNT-OTHER")
        for filters in (
            {"plan__id__exact": self.plan.pk},
            {"plan__product__id__exact": self.plan.product_id},
        ):
            with self.subTest(filters=filters):
                response = self.client.get(self.changelist, filters)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["cl"].result_count, 2)
                counts = response.context["stock_counts"]
                self.assertEqual(counts[StockUnit.Status.AVAILABLE], 1)
                self.assertEqual(counts[StockUnit.Status.RESERVED], 1)
                self.assertEqual(counts[StockUnit.Status.SOLD], 0)
        response = self.client.get(self.changelist, {"status__exact": StockUnit.Status.RESERVED})
        self.assertEqual(response.context["cl"].result_count, 1)

    def test_manager_cannot_reassign_delete_or_archive_committed_units(self):
        unit_ids = []
        for i in range(3):
            unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"EXAMPLE-{i}")
            unit_ids.append(unit.pk)
        orders = [make_order(self.plan, f"held-{i}", 6_000_000_001 + i) for i in range(2)]
        confirm(orders[1])
        original = list(StockUnit.objects.exclude(order=None).order_by("pk").values_list("pk", "status", "order_id"))
        for pk, _, _ in original:
            change = reverse("admin:catalog_stockunit_change", args=[pk])
            self.client.post(change, {"status": StockUnit.Status.AVAILABLE, "order": "", "plan": self.other_plan.pk})
            self.assertEqual(self.client.post(
                reverse("admin:catalog_stockunit_delete", args=[pk]), {"post": "yes"},
            ).status_code, 403)
        for action in ("archive_selected", "delete_selected"):
            self.client.post(self.changelist, {"action": action, "_selected_action": unit_ids, "post": "yes"})
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.ARCHIVED).count(), 1)
        self.client.post(self.changelist, {"action": "restore_selected", "_selected_action": unit_ids})
        unchanged = StockUnit.objects.exclude(order=None).order_by("pk").values_list("pk", "status", "order_id")
        self.assertEqual(list(unchanged), original)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan).count(), 3)
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.AVAILABLE).count(), 1)
