import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, normalize_discount_code
from catalog.services import archive_discount_codes, deletion_block_reason, restore_discount_codes
from catalog.stock import create_stock_unit
from orders.discounts import preview_discount_for_plan
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import Customer, Order
from orders.reservations import cancel_purchase, expire_purchase, start_purchase
from orders.wallet import adjust_customer_credit, confirmed_toman_balance, purchase_with_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"q" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY, STORE_CREDIT_ENABLED=True)
class DiscountEngineAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        cls.cat1 = Category.objects.create(name="هوش مصنوعی", slug="disc-ai")
        cls.cat2 = Category.objects.create(name="گرافیک", slug="disc-gfx")
        cls.prod1 = Product.objects.create(category=cls.cat1, name="چت‌بات", slug="disc-chat")
        cls.prod2 = Product.objects.create(category=cls.cat2, name="فتوشاپ", slug="disc-ps")
        cls.plan1 = ProductPlan.objects.create(product=cls.prod1, name="ماهانه", price=200000, duration_days=30)
        cls.plan2 = ProductPlan.objects.create(product=cls.prod2, name="سالانه", price=500000, duration_days=365)
        cls.buyer = Customer.objects.create(telegram_id=111222333, display_name="خریدار اول")
        cls.other_buyer = Customer.objects.create(telegram_id=444555666, display_name="خریدار دوم")
        cls.staff = {}
        for idx, role in enumerate((CATALOG, OPERATIONS, SUPPORT)):
            user = get_user_model().objects.create_user(username=f"disc-role-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            cls.staff[role] = user

    def test_normalization_constraints_and_exact_toman_calculations(self):
        self.assertEqual(normalize_discount_code("  norooz‌۱۴۰۶-vip "), "NOROOZ1406-VIP")

        # Percent with cap: 25% of 200,000 is 50,000, capped at 35,000 -> final 165,000.
        capped = DiscountCode(
            code="  off۲۵  ",
            kind=DiscountCode.Kind.PERCENT,
            value=25,
            max_discount_amount=35000,
        )
        capped.full_clean()
        capped.save()
        self.assertEqual(capped.code, "OFF25")
        quote = preview_discount_for_plan(raw_code="off25", customer=self.buyer, plan_id=self.plan1.pk)
        self.assertEqual((quote.discount_amount, quote.final_price), (Decimal(35000), Decimal(165000)))

        # Fixed exceeding plan price caps cleanly at plan price -> final 0 Toman.
        huge_fixed = DiscountCode(
            code="GIFT300",
            kind=DiscountCode.Kind.FIXED,
            value=300000,
            max_discount_amount=10000,  # Automatically cleared for FIXED kind
        )
        huge_fixed.full_clean()
        huge_fixed.save()
        self.assertIsNone(huge_fixed.max_discount_amount)
        free_quote = preview_discount_for_plan(raw_code="gift300", customer=self.buyer, plan_id=self.plan1.pk)
        self.assertEqual((free_quote.discount_amount, free_quote.final_price), (Decimal(200000), Decimal(0)))

        # Database constraints block >100% percent, multiple catalog scopes, and reversed time window.
        with self.assertRaises(ValidationError):
            DiscountCode(code="BADPCT", kind=DiscountCode.Kind.PERCENT, value=101).full_clean()
        with self.assertRaises(ValidationError):
            DiscountCode(
                code="MULTI", kind=DiscountCode.Kind.FIXED, value=1000, category=self.cat1, product=self.prod1,
            ).full_clean()
        now = timezone.now()
        with self.assertRaises(ValidationError):
            DiscountCode(
                code="BADTIME", kind=DiscountCode.Kind.FIXED, value=1000,
                starts_at=now, expires_at=now - timedelta(minutes=1),
            ).full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            DiscountCode.objects.filter(pk=capped.pk).update(value=150)

    def test_scopes_windows_quotas_and_reservation_release(self):
        now = timezone.now()
        for i in range(4):
            create_stock_unit(plan=self.plan1, kind=StockUnit.Kind.CODE, payload=f"DISC-UNIT-{i}")

        # 1. Future & expired codes rejected.
        future = DiscountCode.objects.create(
            code="FUTURE10", kind=DiscountCode.Kind.PERCENT, value=10, starts_at=now + timedelta(hours=1),
        )
        with self.assertRaisesMessage(ValidationError, "شروع نشده"):
            preview_discount_for_plan(raw_code=future.code, customer=self.buyer, plan_id=self.plan1.pk)

        expired = DiscountCode.objects.create(
            code="OLD10", kind=DiscountCode.Kind.PERCENT, value=10, expires_at=now - timedelta(minutes=1),
        )
        with self.assertRaisesMessage(ValidationError, "پایان رسیده"):
            preview_discount_for_plan(raw_code=expired.code, customer=self.buyer, plan_id=self.plan1.pk)

        # 2. Scope, min_order_amount, personal customer, and first_purchase_only enforced.
        cat2_only = DiscountCode.objects.create(
            code="GFXONLY", kind=DiscountCode.Kind.FIXED, value=50000, category=self.cat2,
        )
        with self.assertRaisesMessage(ValidationError, "شامل این محصول"):
            preview_discount_for_plan(raw_code=cat2_only.code, customer=self.buyer, plan_id=self.plan1.pk)
        self.assertEqual(
            preview_discount_for_plan(raw_code=cat2_only.code, customer=self.buyer, plan_id=self.plan2.pk).final_price,
            Decimal(450000),
        )

        high_min = DiscountCode.objects.create(
            code="MIN400", kind=DiscountCode.Kind.FIXED, value=50000, min_order_amount=400000,
        )
        with self.assertRaisesMessage(ValidationError, "حداقل"):
            preview_discount_for_plan(raw_code=high_min.code, customer=self.buyer, plan_id=self.plan1.pk)

        personal = DiscountCode.objects.create(
            code="VIPONLY", kind=DiscountCode.Kind.PERCENT, value=20, allowed_customer=self.buyer,
        )
        with self.assertRaisesMessage(ValidationError, "حساب کاربری شما"):
            preview_discount_for_plan(raw_code=personal.code, customer=self.other_buyer, plan_id=self.plan1.pk)

        # 3. Reservation holds single-use quota; cancelling or expiring releases it immediately!
        single = DiscountCode.objects.create(
            code="SINGLE50", kind=DiscountCode.Kind.FIXED, value=50000, max_total_uses=1,
        )
        reserved = start_purchase(
            customer=self.buyer, plan=self.plan1, attempt_key="disc-res-1", discount_code="single50",
        )
        self.assertEqual((reserved.amount, reserved.discount_amount, reserved.discount_code_text),
                         (Decimal(150000), Decimal(50000), "SINGLE50"))

        # While pending, nobody else can use SINGLE50.
        with self.assertRaisesMessage(ValidationError, "ظرفیت"):
            preview_discount_for_plan(raw_code="SINGLE50", customer=self.other_buyer, plan_id=self.plan1.pk)

        # Cancelling reservation frees the slot immediately!
        cancel_purchase(customer=self.buyer, order_id=reserved.pk)
        self.assertEqual(
            preview_discount_for_plan(raw_code="SINGLE50", customer=self.other_buyer, plan_id=self.plan1.pk).final_price,
            Decimal(150000),
        )

        # Expiring a reservation also frees the slot!
        reserved2 = start_purchase(
            customer=self.buyer, plan=self.plan1, attempt_key="disc-res-2", discount_code="SINGLE50",
        )
        Order.objects.filter(pk=reserved2.pk).update(reserved_until=now - timedelta(seconds=5))
        expire_purchase(reserved2.pk)

        # Confirmed wallet purchase permanently consumes the slot and blocks first-purchase codes afterwards.
        adjust_customer_credit(customer=self.buyer, amount=200000, note="شارژ", reference="disc-topup")
        paid = purchase_with_wallet(
            customer=self.buyer, plan_id=self.plan1.pk, quoted_price=200000,
            attempt_key="disc-wallet-1", discount_code="SINGLE50",
        )
        self.assertEqual(paid.order.amount, Decimal(150000))
        self.assertEqual(confirmed_toman_balance(self.buyer.pk), Decimal(50000))
        with self.assertRaisesMessage(ValidationError, "ظرفیت"):
            preview_discount_for_plan(raw_code="SINGLE50", customer=self.other_buyer, plan_id=self.plan1.pk)

        first_only = DiscountCode.objects.create(
            code="FIRSTBUY", kind=DiscountCode.Kind.PERCENT, value=30, first_purchase_only=True,
        )
        with self.assertRaisesMessage(ValidationError, "اولین خرید"):
            preview_discount_for_plan(raw_code="FIRSTBUY", customer=self.buyer, plan_id=self.plan1.pk)
        self.assertEqual(
            preview_discount_for_plan(raw_code="FIRSTBUY", customer=self.other_buyer, plan_id=self.plan1.pk).final_price,
            Decimal(140000),
        )

        # Used discount code cannot be permanently deleted even after archiving; historical order keeps snapshot.
        archive_discount_codes(DiscountCode.objects.filter(pk=single.pk))
        single.refresh_from_db()
        self.assertFalse(single.is_active)
        self.assertIn("سفارش", deletion_block_reason(single) or "")
        restore_discount_codes(DiscountCode.objects.filter(pk=single.pk))

    def test_admin_discount_crud_customer_lookup_and_role_permissions(self):
        changelist = reverse("admin:catalog_discountcode_changelist")
        add_url = reverse("admin:catalog_discountcode_add")

        # Support cannot access DiscountCodeAdmin.
        self.client.force_login(self.staff[SUPPORT])
        self.assertEqual(self.client.get(changelist).status_code, 403)

        # Catalog manager creates a personal discount code using customer Telegram ID without needing CustomerAdmin access.
        self.client.force_login(self.staff[CATALOG])
        bad_resp = self.client.post(
            add_url,
            {
                "code": "vip-test",
                "kind": "percent",
                "value": "40",
                "min_order_amount": "0",
                "is_active": "on",
                "sort_order": "0",
                "allowed_customer_telegram_id": "999999999",
                "_save": "Save",
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, "شناسهٔ تلگرام یافت نشد")

        ok_resp = self.client.post(
            add_url,
            {
                "code": "vip-test",
                "description": "کد اختصاصی مشتری اول",
                "kind": "percent",
                "value": "40",
                "max_discount_amount": "70000",
                "min_order_amount": "100000",
                "max_total_uses": "2",
                "max_uses_per_customer": "1",
                "is_active": "on",
                "sort_order": "0",
                "allowed_customer_telegram_id": str(self.buyer.telegram_id),
                "_save": "Save",
            },
        )
        self.assertEqual(ok_resp.status_code, 302)
        created = DiscountCode.objects.get(code="VIP-TEST")
        self.assertEqual(created.allowed_customer, self.buyer)

        list_page = self.client.get(changelist)
        self.assertContains(list_page, "VIP-TEST")
        self.assertContains(list_page, "۰ از ۲")

        # Operations has read-only access to DiscountCodeAdmin.
        self.client.force_login(self.staff[OPERATIONS])
        self.assertEqual(self.client.get(changelist).status_code, 200)
        self.assertEqual(self.client.post(add_url, {"code": "NOPE"}).status_code, 403)


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY, STORE_CREDIT_ENABLED=True)
class ConcurrentDiscountQuotaTests(TransactionTestCase):
    def test_concurrent_redemptions_of_single_use_coupon_allow_at_most_one_order(self):
        cat = Category.objects.create(name="دسته", slug="conc-disc-cat")
        prod = Product.objects.create(category=cat, name="محصول", slug="conc-disc-prod")
        plan = ProductPlan.objects.create(product=prod, name="ماهانه", price=200000, duration_days=30)
        create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload="CONC-COUPON-1")
        create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload="CONC-COUPON-2")
        DiscountCode.objects.create(
            code="LASTONE", kind=DiscountCode.Kind.FIXED, value=100000, max_total_uses=1,
        )
        buyers = [
            Customer.objects.create(telegram_id=810000000 + i, display_name=f"خریدار {i}")
            for i in range(2)
        ]
        for idx, b in enumerate(buyers):
            adjust_customer_credit(customer=b, amount=300000, note="شارژ", reference=f"conc-seed-{idx}")

        barrier = Barrier(2)

        def redeem(idx: int):
            try:
                barrier.wait(timeout=15)
                res = purchase_with_wallet(
                    customer=buyers[idx],
                    plan_id=plan.pk,
                    quoted_price=200000,
                    attempt_key=f"conc-coupon-{idx}",
                    discount_code="lastone",
                )
                return ("ok", res.order.amount)
            except ValidationError:
                return ("rejected", None)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [f.result() for f in (pool.submit(redeem, 0), pool.submit(redeem, 1))]

        self.assertEqual(sorted(r[0] for r in results), ["ok", "rejected"])
        self.assertEqual(Order.objects.filter(discount_code_text="LASTONE", status=Order.Status.CONFIRMED).count(), 1)
