from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .models import CreditEntry, Customer, Order, OrderSettlement
from .selectors import confirmed_purchases
from .services import get_credit_balance, get_or_update_customer, record_credit


@override_settings(STORE_CREDIT_ENABLED=True)
class CustomerCreditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_or_update_customer(telegram_id=5_000_000_001, display_name="مشتری اول")
        cls.other = get_or_update_customer(telegram_id=5_000_000_002, display_name="مشتری دوم")

    def test_profile_follows_telegram_id_and_keeps_first_membership(self):
        first_seen = self.owner.joined_at
        self.assertEqual(self.owner.username, "")
        for username in ("first_alias", "new_alias", None):
            current = get_or_update_customer(
                telegram_id=self.owner.telegram_id, display_name="نام تازه", username=username
            )
            self.assertEqual(current.pk, self.owner.pk)
            self.assertEqual(current.username, username or "")
            self.assertEqual(current.display_name, "نام تازه")
            self.assertEqual(current.joined_at, first_seen)
        self.assertEqual(Customer.objects.filter(telegram_id=self.owner.telegram_id).count(), 1)
        with self.assertNumQueries(1):
            get_or_update_customer(telegram_id=self.owner.telegram_id, display_name="نام تازه")

    def test_only_confirmed_toman_entries_for_the_owner_affect_the_balance(self):
        self.assertEqual(get_credit_balance(self.owner), Decimal(0))
        record_credit(customer=self.owner, reference="fund", amount=500_000, unit=CreditEntry.TOMAN)
        self.assertEqual(get_credit_balance(self.owner), Decimal(500_000))
        debit = dict(customer=self.owner, reference="debit", amount=-150_000, unit=CreditEntry.TOMAN)
        entry = record_credit(**debit)
        self.assertEqual(get_credit_balance(self.owner), Decimal(350_000))
        self.assertEqual(record_credit(**debit).pk, entry.pk)
        self.assertEqual(get_credit_balance(self.owner), Decimal(350_000))
        for reference, amount, unit, confirmed in (
            ("pending", 90, CreditEntry.TOMAN, False),
            ("rial", 4000000, "ریال", True),
            ("unknown", 11, "", True),
        ):
            record_credit(customer=self.owner, reference=reference, amount=amount, unit=unit, confirmed=confirmed)
        record_credit(customer=self.other, reference="other", amount=10, unit=CreditEntry.TOMAN)
        self.assertEqual(get_credit_balance(self.owner), Decimal(350000))
        self.assertEqual(get_credit_balance(self.other), Decimal(10))
        with override_settings(STORE_CREDIT_ENABLED=False):
            self.assertIsNone(get_credit_balance(self.owner))
        self.assertEqual(get_credit_balance(self.owner), Decimal(350000))

    def test_duplicate_reference_is_safe_and_conflicting_replays_are_rejected(self):
        event = dict(customer=self.owner, amount=200, unit=CreditEntry.TOMAN, reference="operation-1")
        entry = record_credit(**event)
        self.assertEqual(record_credit(**event).pk, entry.pk)
        for change in ({"amount": -200}, {"customer": self.other}, {"unit": "ریال"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                record_credit(**(event | change))
        self.assertEqual(CreditEntry.objects.count(), 1)
        self.assertEqual(get_credit_balance(self.owner), Decimal(200))
        self.assertEqual(get_credit_balance(self.other), Decimal(0))

    def test_fractional_amounts_are_rejected_before_postgres_can_round_them(self):
        event = dict(customer=self.owner, unit=CreditEntry.TOMAN, reference="fraction")
        for amount in (Decimal("3.01"), Decimal("-0.5"), Decimal("NaN"), Decimal("Infinity")):
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                record_credit(**event, amount=amount)
        with self.assertRaises(ValidationError), transaction.atomic():
            CreditEntry.objects.create(**event, amount=Decimal("1.25"))
        with self.assertRaises(ValidationError), transaction.atomic():
            CreditEntry.objects.bulk_create([CreditEntry(**event, amount=Decimal("1.25"))])
        self.assertFalse(CreditEntry.objects.exists())


@override_settings(STORE_CREDIT_ENABLED=True)
class ConcurrentCreditTests(TransactionTestCase):
    def test_two_deliveries_create_one_profile_and_one_credit(self):
        start = Barrier(2)
        post = Barrier(2)

        def deliver():
            try:
                start.wait(timeout=15)
                owner = get_or_update_customer(telegram_id=7_000_000_003, display_name="مشتری آزمایشی")
                post.wait(timeout=15)
                return record_credit(customer=owner, amount=100, unit=CreditEntry.TOMAN, reference="retry").pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            deliveries = [pool.submit(deliver) for _ in range(2)]
            first, second = (delivery.result() for delivery in deliveries)
        self.assertEqual(first, second)
        self.assertEqual(get_credit_balance(Customer.objects.get()), Decimal(100))


class OrderSettlementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = Customer.objects.create(telegram_id=6_000_000_123, display_name="مشتری آزمایشی")
        cls.order = Order.objects.create(
            customer=cls.customer, number="SAMPLE-0001", product_name="محصول آزمایشی",
            plan_name="ماهانه", duration_days=30, amount=350000, unit="تومان",
        )

    def test_settlement_alone_does_not_confirm_a_pending_or_cancelled_order(self):
        OrderSettlement.objects.create(order=self.order, reference="example", amount=350000, settled_at=timezone.now())
        history = confirmed_purchases(self.customer)
        self.assertFalse(history.exists())
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.CANCELLED)
        self.assertFalse(history.exists())
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.CONFIRMED)
        with self.assertNumQueries(1):
            self.assertEqual(history.get().settlement.amount, Decimal(350000))

    def test_settlement_cannot_round_fractional_money_or_refund_more_than_was_paid(self):
        fields = dict(order=self.order, reference="example", settled_at=timezone.now())
        with self.assertRaises(ValidationError), transaction.atomic():
            OrderSettlement.objects.create(**fields, amount="349999.75")
        with self.assertRaises(IntegrityError), transaction.atomic():
            OrderSettlement.objects.create(**fields, amount=350000, refunded_amount=420000)
        self.assertFalse(OrderSettlement.objects.exists())
