import base64
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import StringIO
from threading import Barrier

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import CreditEntry, Customer, DeliveryJob, Order, OrderSettlement, PaymentReceipt
from orders.reservations import OutOfStock
from orders.wallet import (
    InsufficientCredit,
    PriceChanged,
    WalletDisabled,
    adjust_customer_credit,
    confirmed_toman_balance,
    purchase_with_wallet,
)


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"w" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY, STORE_CREDIT_ENABLED=True)
class WalletServiceAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        cls.category = Category.objects.create(name="هوش مصنوعی", slug="wallet-ai")
        cls.product = Product.objects.create(category=cls.category, name="اشتراک ویژه", slug="wallet-pro")
        cls.plan = ProductPlan.objects.create(product=cls.product, name="ماهانه", price=180000, duration_days=30)
        cls.customer = Customer.objects.create(
            telegram_id=900100200, display_name="خریدار کیف‌پول", username="wallet_buyer",
        )
        cls.staff = {}
        for idx, role in enumerate((CATALOG, OPERATIONS, SUPPORT)):
            user = get_user_model().objects.create_user(username=f"wallet-role-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            cls.staff[role] = user

    def test_adjust_customer_credit_topup_deduction_idempotency_and_nonnegative_invariant(self):
        entry, balance = adjust_customer_credit(
            customer=self.customer,
            amount=350000,
            note="  شارژ کارت‌به‌کارت مرجع ۱۰۱  ",
            reference="manual-topup-1",
            actor=self.staff[OPERATIONS],
        )
        self.assertEqual(entry.kind, CreditEntry.Kind.TOPUP)
        self.assertEqual(entry.note, "شارژ کارت‌به‌کارت مرجع ۱۰۱")
        self.assertEqual(entry.actor, self.staff[OPERATIONS])
        self.assertEqual(balance, Decimal(350000))

        # Idempotent replay with same reference returns the exact entry without double-crediting.
        replay_entry, replay_balance = adjust_customer_credit(
            customer=self.customer,
            amount=350000,
            note="تکرار درخواست",
            reference="manual-topup-1",
            actor=self.staff[OPERATIONS],
        )
        self.assertEqual(replay_entry.pk, entry.pk)
        self.assertEqual(replay_balance, Decimal(350000))

        # Conflicting replay on same reference is rejected.
        with self.assertRaises(ValidationError):
            adjust_customer_credit(
                customer=self.customer, amount=100000, note="مغایر", reference="manual-topup-1",
            )

        # Valid partial deduction succeeds.
        deduct, after_deduct = adjust_customer_credit(
            customer=self.customer, amount=-150000, note="اصلاح مانده", reference="manual-deduct-1",
        )
        self.assertEqual(deduct.kind, CreditEntry.Kind.DEDUCTION)
        self.assertEqual(after_deduct, Decimal(200000))

        # Deducting more than current balance is rejected cleanly.
        with self.assertRaises(InsufficientCredit):
            adjust_customer_credit(
                customer=self.customer, amount=-250000, note="بیش از موجودی", reference="manual-deduct-over",
            )
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(200000))

    def test_wallet_purchase_atomically_settles_allocates_stock_and_enqueues_delivery(self):
        unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="WALLET-UNIT-001")
        adjust_customer_credit(
            customer=self.customer, amount=300000, note="شارژ اولیه", reference="seed-wallet-1",
        )

        # Price mismatch rolls back without reserving stock or deducting credit.
        with self.assertRaises(PriceChanged):
            purchase_with_wallet(
                customer=self.customer, plan_id=self.plan.pk, quoted_price=150000, attempt_key="price-mismatch",
            )
        unit.refresh_from_db()
        self.assertEqual(unit.status, StockUnit.Status.AVAILABLE)
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(300000))

        # Disabled wallet rejects purchase cleanly.
        StorefrontSettings.objects.create(store_credit_enabled=False)
        with self.assertRaises(WalletDisabled):
            purchase_with_wallet(
                customer=self.customer, plan_id=self.plan.pk, quoted_price=180000, attempt_key="disabled-try",
            )
        StorefrontSettings.objects.filter(pk=1).update(store_credit_enabled=True)

        # Successful atomic purchase.
        result = purchase_with_wallet(
            customer=self.customer, plan_id=self.plan.pk, quoted_price=180000, attempt_key="wallet-buy-01",
        )
        self.assertTrue(result.created)
        self.assertEqual(result.remaining_balance, Decimal(120000))
        order = result.order
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.amount, Decimal(180000))
        unit.refresh_from_db()
        self.assertEqual(unit.status, StockUnit.Status.SOLD)
        self.assertEqual(unit.order_id, order.pk)
        self.assertTrue(OrderSettlement.objects.filter(order=order, amount=180000).exists())
        self.assertTrue(
            PaymentReceipt.objects.filter(order=order, outcome=PaymentReceipt.Outcome.APPLIED, amount=180000).exists()
        )
        self.assertTrue(DeliveryJob.objects.filter(order=order, status=DeliveryJob.Status.PENDING).exists())
        self.assertTrue(
            CreditEntry.objects.filter(
                order=order, kind=CreditEntry.Kind.PURCHASE, amount=-180000, confirmed=True,
            ).exists()
        )

        # Replaying the exact attempt_key is idempotent even when no more stock exists.
        replay = purchase_with_wallet(
            customer=self.customer, plan_id=self.plan.pk, quoted_price=180000, attempt_key="wallet-buy-01",
        )
        self.assertFalse(replay.created)
        self.assertEqual(replay.order.pk, order.pk)
        self.assertEqual(replay.remaining_balance, Decimal(120000))

        # Insufficient balance for a second fresh purchase fails before touching stock.
        second_unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="WALLET-UNIT-002")
        with self.assertRaises(InsufficientCredit):
            purchase_with_wallet(
                customer=self.customer, plan_id=self.plan.pk, quoted_price=180000, attempt_key="wallet-buy-02",
            )
        second_unit.refresh_from_db()
        self.assertEqual(second_unit.status, StockUnit.Status.AVAILABLE)

        # Out-of-stock with sufficient credit raises OutOfStock cleanly.
        adjust_customer_credit(
            customer=self.customer, amount=200000, note="شارژ مجدد", reference="seed-wallet-2",
        )
        second_unit.status = StockUnit.Status.ARCHIVED
        second_unit.save(update_fields=["status"])
        with self.assertRaises(OutOfStock):
            purchase_with_wallet(
                customer=self.customer, plan_id=self.plan.pk, quoted_price=180000, attempt_key="wallet-buy-03",
            )
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(320000))

    def test_admin_customer_wallet_permissions_double_submit_and_fixed_queries(self):
        customer_list = reverse("admin:orders_customer_changelist")
        credit_url = reverse("admin:orders_customer_credit", args=[self.customer.pk])
        ledger_list = reverse("admin:orders_creditentry_changelist")

        # Catalog manager cannot view customers or credit ledger.
        self.client.force_login(self.staff[CATALOG])
        self.assertEqual(self.client.get(customer_list).status_code, 403)
        self.assertEqual(self.client.get(credit_url).status_code, 403)
        self.assertEqual(self.client.get(ledger_list).status_code, 403)

        # Support can view customers but cannot view wallet balances/ledger or adjust credit.
        self.client.force_login(self.staff[SUPPORT])
        support_resp = self.client.get(customer_list)
        self.assertEqual(support_resp.status_code, 200)
        self.assertNotContains(support_resp, "شارژ / کسر اعتبار")
        self.assertEqual(self.client.get(credit_url).status_code, 403)
        self.assertEqual(self.client.get(ledger_list).status_code, 403)

        # Operations manager can view wallet balances, submit top-up/deduction with single-use token, and audit ledger.
        self.client.force_login(self.staff[OPERATIONS])
        form_page = self.client.get(credit_url)
        self.assertEqual(form_page.status_code, 200)
        token = form_page.context["form"]["token"].value()

        post_data = {
            "operation": "topup",
            "amount": "500000",
            "note": "واریز بانکی فیش ۹۹۸۸",
            "token": token,
        }
        resp1 = self.client.post(credit_url, post_data)
        self.assertEqual(resp1.status_code, 302)
        # Double-submit with exact same signed token is idempotent and does not double-credit!
        resp2 = self.client.post(credit_url, post_data)
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(500000))
        self.assertEqual(CreditEntry.objects.filter(customer=self.customer).count(), 1)
        self.assertTrue(
            LogEntry.objects.filter(
                user=self.staff[OPERATIONS], action_flag=CHANGE, object_id=str(self.customer.pk),
            ).exists()
        )

        # Deducting more than current balance shows clean Persian form error without mutating balance.
        form_page2 = self.client.get(credit_url)
        over_resp = self.client.post(
            credit_url,
            {
                "operation": "deduction",
                "amount": "600000",
                "note": "تلاش کسر بیش از حد",
                "token": form_page2.context["form"]["token"].value(),
            },
        )
        self.assertEqual(over_resp.status_code, 200)
        self.assertContains(over_resp, "بیش از اعتبار فعلی")
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(500000))

        # Verify zero Cartesian join multiplication when a customer has multiple orders AND multiple credit entries.
        adjust_customer_credit(
            customer=self.customer, amount=100000, note="شارژ دوم", reference="second-admin-topup",
        )
        for idx in range(3):
            Order.objects.create(
                customer=self.customer,
                number=f"HIST-{idx}",
                status=Order.Status.CONFIRMED,
                product_name="نمونه",
                plan_name="ماهانه",
                duration_days=30,
                amount=50000,
                unit="تومان",
            )
        with CaptureQueriesContext(connection) as q_before:
            list_resp = self.client.get(customer_list)
        row_customer = next(c for c in list_resp.context["cl"].result_list if c.pk == self.customer.pk)
        self.assertEqual(row_customer.confirmed_balance, Decimal(600000))
        self.assertEqual(row_customer.confirmed_orders_total, 3)

        Customer.objects.bulk_create([
            Customer(telegram_id=910000000 + n, display_name=f"مشتری {n}") for n in range(30)
        ])
        with CaptureQueriesContext(connection) as q_after:
            self.client.get(customer_list)
        self.assertEqual(len(q_before), len(q_after))

        ledger_resp = self.client.get(ledger_list, {"customer__id__exact": self.customer.pk})
        self.assertEqual(ledger_resp.status_code, 200)
        self.assertContains(ledger_resp, "واریز بانکی فیش ۹۹۸۸")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY, STORE_CREDIT_ENABLED=True)
class ConcurrentWalletCheckoutTests(TransactionTestCase):
    def test_concurrent_wallet_purchases_serialize_and_prevent_double_spend(self):
        cat = Category.objects.create(name="اشتراک", slug="race-cat")
        prod = Product.objects.create(category=cat, name="سرویس هم‌زمان", slug="race-prod")
        plan = ProductPlan.objects.create(product=prod, name="ماهانه", price=150000, duration_days=30)
        create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload="RACE-STOCK-1")
        create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload="RACE-STOCK-2")
        buyer = Customer.objects.create(telegram_id=777888999, display_name="خریدار هم‌زمان")
        adjust_customer_credit(customer=buyer, amount=200000, note="اعتبار اولیه", reference="race-seed")

        barrier = Barrier(2)

        def worker(idx: int):
            try:
                barrier.wait(timeout=15)
                res = purchase_with_wallet(
                    customer=buyer, plan_id=plan.pk, quoted_price=150000, attempt_key=f"race-key-{idx}",
                )
                return ("ok", res.order.pk)
            except InsufficientCredit:
                return ("insufficient", None)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [f.result() for f in (pool.submit(worker, 1), pool.submit(worker, 2))]

        statuses = sorted(kind for kind, _ in outcomes)
        self.assertEqual(statuses, ["insufficient", "ok"])
        self.assertEqual(confirmed_toman_balance(buyer.pk), Decimal(50000))
        self.assertEqual(Order.objects.filter(customer=buyer, status=Order.Status.CONFIRMED).count(), 1)
        self.assertEqual(StockUnit.objects.filter(plan=plan, status=StockUnit.Status.SOLD).count(), 1)
        self.assertEqual(StockUnit.objects.filter(plan=plan, status=StockUnit.Status.AVAILABLE).count(), 1)
        self.assertEqual(StockUnit.objects.filter(plan=plan, status=StockUnit.Status.RESERVED).count(), 0)
