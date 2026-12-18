import base64
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.broadcasts import (
    claim_broadcast_recipient,
    create_and_optionally_start_campaign,
    fail_broadcast_recipient,
    finish_broadcast_recipient,
    load_broadcast_recipient,
    pause_broadcast_campaign,
    release_broadcast_recipient_lease,
    resolve_broadcast_audience_queryset,
    start_or_resume_broadcast_campaign,
)
from orders.loyalty import (
    bind_customer_referrer_from_start,
    claim_customer_notification,
    ensure_customer_referral_code,
    finish_customer_notification,
    get_customer_referral_stats,
)
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import (
    BroadcastCampaign,
    Customer,
    CustomerNotification,
    DeliveryError,
    LoyaltyRewardSettings,
)
from orders.payments import VerifiedPayment, finalize_payment
from orders.reservations import start_purchase
from orders.wallet import adjust_customer_credit, confirmed_toman_balance, purchase_with_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"l" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class LoyaltyAndBroadcastEngineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        cls.staff = {}
        for idx, role in enumerate((CATALOG, OPERATIONS, SUPPORT)):
            user = get_user_model().objects.create_user(username=f"lb-role-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            cls.staff[role] = user

        cat = Category.objects.create(name="هوش مصنوعی", slug="lb-ai")
        cls.prod_a = Product.objects.create(category=cat, name="کلود پرو", slug="lb-claude")
        cls.plan_a = ProductPlan.objects.create(product=cls.prod_a, name="ماهانه", price=200000, duration_days=30)
        cls.prod_b = Product.objects.create(category=cat, name="گیت‌هاب کوپایلت", slug="lb-copilot")
        cls.plan_b = ProductPlan.objects.create(product=cls.prod_b, name="ماهانه", price=100000, duration_days=30)

    def setUp(self):
        StorefrontSettings.objects.create(store_name="فروشگاه وفاداری", store_credit_enabled=True)
        for i in range(6):
            create_stock_unit(plan=self.plan_a, kind=StockUnit.Kind.CODE, payload=f"LB-A-{i}")
            create_stock_unit(plan=self.plan_b, kind=StockUnit.Kind.CODE, payload=f"LB-B-{i}")

    def test_referral_attribution_guards_first_purchase_bonus_and_cashback_anti_loop(self):
        LoyaltyRewardSettings.objects.create(
            referral_enabled=True,
            referral_reward_kind=LoyaltyRewardSettings.RewardKind.PERCENT,
            referral_reward_value=Decimal(15),
            referral_max_reward_toman=Decimal(25000),
            referral_min_order_toman=Decimal(10000),
            invitee_welcome_credit_toman=Decimal(5000),
            cashback_enabled=True,
            cashback_percent=10,
            cashback_max_toman=Decimal(18000),
            cashback_min_order_toman=Decimal(10000),
            cashback_on_wallet_purchases=False,
        )

        referrer = Customer.objects.create(telegram_id=111000111, display_name="معرف اصلی")
        ref_code = ensure_customer_referral_code(referrer)

        # Self-referral is rejected both in service and DB constraint
        _, self_bound = bind_customer_referrer_from_start(
            telegram_id=referrer.telegram_id,
            display_name=referrer.display_name,
            username="",
            raw_ref_code=ref_code,
        )
        self.assertFalse(self_bound)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Customer.objects.filter(pk=referrer.pk).update(referred_by_id=referrer.pk)

        # Valid invitee attribution
        invitee, bound = bind_customer_referrer_from_start(
            telegram_id=222000222,
            display_name="دوست دعوت‌شده",
            username="friend1",
            raw_ref_code=ref_code,
        )
        self.assertTrue(bound)
        self.assertEqual(invitee.referred_by_id, referrer.pk)

        # 2-cycle (referrer trying to use invitee's code) is rejected
        inv_code = ensure_customer_referral_code(invitee)
        _, cycle_bound = bind_customer_referrer_from_start(
            telegram_id=referrer.telegram_id,
            display_name=referrer.display_name,
            username="",
            raw_ref_code=inv_code,
        )
        self.assertFalse(cycle_bound)

        # 100%-free coupon purchase ($0) does NOT mint referral bonus when min_order_toman=10000
        DiscountCode.objects.create(code="FREE100", kind=DiscountCode.Kind.PERCENT, value=Decimal(100))
        purchase_with_wallet(
            customer=invitee,
            plan_id=self.plan_b.pk,
            attempt_key="free-first-try",
            discount_code="FREE100",
        )
        self.assertEqual(confirmed_toman_balance(referrer.pk), Decimal(0))

        # Now test a fresh invitee2 whose FIRST purchase is paid externally (200,000 Toman):
        # - Referrer gets 15% = 30,000 capped at 25,000 Toman!
        # - Invitee2 gets 5,000 welcome credit + 10% = 20,000 capped at 18,000 cashback = 23,000 Toman!
        invitee2, bound2 = bind_customer_referrer_from_start(
            telegram_id=333000333,
            display_name="دوست دوم",
            username="friend2",
            raw_ref_code=ref_code,
        )
        self.assertTrue(bound2)
        ord1 = start_purchase(customer=invitee2, plan=self.plan_a, attempt_key="inv2-ord1")
        finalize_payment(
            VerifiedPayment(
                order_id=ord1.pk,
                customer_id=invitee2.pk,
                reference="ext-pay-inv2-1",
                amount=Decimal(200000),
                unit="تومان",
                settled_amount=Decimal(2000000),
                settled_unit="ریال",
                settled_at=timezone.now(),
            )
        )
        self.assertEqual(confirmed_toman_balance(referrer.pk), Decimal(25000))
        self.assertEqual(confirmed_toman_balance(invitee2.pk), Decimal(23000))
        self.assertEqual(CustomerNotification.objects.count(), 3)  # cashback + ref_bonus + inv_bonus

        # Drain reward notifications via lease-fenced outbox
        for idx in range(3):
            lease = claim_customer_notification()
            self.assertIsNotNone(lease)
            self.assertTrue(finish_customer_notification(lease, 900 + idx))
        self.assertIsNone(claim_customer_notification())

        # Second external purchase by invitee2 (100,000 Toman):
        # - Referrer gets ZERO second referral bonus (still 25,000)
        # - Invitee2 gets 10% cashback = 10,000 Toman (23,000 + 10,000 = 33,000)
        ord2 = start_purchase(customer=invitee2, plan=self.plan_b, attempt_key="inv2-ord2")
        finalize_payment(
            VerifiedPayment(
                order_id=ord2.pk,
                customer_id=invitee2.pk,
                reference="ext-pay-inv2-2",
                amount=Decimal(100000),
                unit="تومان",
                settled_amount=Decimal(1000000),
                settled_unit="ریال",
                settled_at=timezone.now(),
            )
        )
        self.assertEqual(confirmed_toman_balance(referrer.pk), Decimal(25000))
        self.assertEqual(confirmed_toman_balance(invitee2.pk), Decimal(33000))

        # Wallet purchase by invitee2 does NOT earn cashback when cashback_on_wallet_purchases=False!
        adjust_customer_credit(
            customer=invitee2,
            amount=Decimal(67000),
            note="شارژ تکمیلی",
            reference="topup-inv2-manual",
        )
        self.assertEqual(confirmed_toman_balance(invitee2.pk), Decimal(100000))
        purchase_with_wallet(customer=invitee2, plan_id=self.plan_b.pk, attempt_key="inv2-wallet-buy")
        self.assertEqual(confirmed_toman_balance(invitee2.pk), Decimal(0))

        stats = get_customer_referral_stats(referrer)
        self.assertEqual(stats.invited_count, 2)
        self.assertEqual(stats.rewarded_count, 1)
        self.assertEqual(stats.total_referral_earned_toman, Decimal(25000))

    def test_targeted_broadcast_audiences_pause_resume_and_django_admin_permissions(self):
        c_non_buyer = Customer.objects.create(telegram_id=401001, display_name="بدون خرید")
        c_buyer_a = Customer.objects.create(telegram_id=401002, display_name="خریدار کلود")
        c_buyer_b_wallet = Customer.objects.create(telegram_id=401003, display_name="خریدار کوپایلت با کیف‌پول")

        oa = start_purchase(customer=c_buyer_a, plan=self.plan_a, attempt_key="bc-oa")
        finalize_payment(
            VerifiedPayment(
                order_id=oa.pk,
                customer_id=c_buyer_a.pk,
                reference="bc-pay-a",
                amount=Decimal(200000),
                unit="تومان",
                settled_amount=Decimal(2000000),
                settled_unit="ریال",
                settled_at=timezone.now(),
            )
        )
        adjust_customer_credit(
            customer=c_buyer_b_wallet,
            amount=Decimal(150000),
            note="شارژ اولیه",
            reference="bc-topup-b",
        )
        purchase_with_wallet(customer=c_buyer_b_wallet, plan_id=self.plan_b.pk, attempt_key="bc-ob")
        # c_buyer_b_wallet still has 50,000 Toman positive wallet balance!

        self.assertEqual(
            set(resolve_broadcast_audience_queryset(audience="all").values_list("pk", flat=True)),
            {c_non_buyer.pk, c_buyer_a.pk, c_buyer_b_wallet.pk},
        )
        self.assertEqual(
            set(resolve_broadcast_audience_queryset(audience="buyers").values_list("pk", flat=True)),
            {c_buyer_a.pk, c_buyer_b_wallet.pk},
        )
        self.assertEqual(
            set(resolve_broadcast_audience_queryset(audience="non_buyers").values_list("pk", flat=True)),
            {c_non_buyer.pk},
        )
        self.assertEqual(
            set(
                resolve_broadcast_audience_queryset(
                    audience="product_buyers", target_product_id=self.prod_a.pk
                ).values_list("pk", flat=True)
            ),
            {c_buyer_a.pk},
        )
        self.assertEqual(
            set(resolve_broadcast_audience_queryset(audience="positive_wallet").values_list("pk", flat=True)),
            {c_buyer_b_wallet.pk},
        )

        # Lifecycle: create & start buyers campaign (2 recipients), pause mid-flight, resume, complete!
        camp = create_and_optionally_start_campaign(
            title="اطلاعیه خریداران",
            audience=BroadcastCampaign.Audience.BUYERS,
            body="به‌روزرسانی مهم برای خریداران",
            button_kind=BroadcastCampaign.ButtonKind.STOREFRONT,
            start_immediately=True,
        )
        self.assertEqual(camp.status, BroadcastCampaign.Status.RUNNING)
        self.assertEqual(camp.total_recipients, 2)

        lease1 = claim_broadcast_recipient()
        self.assertIsNotNone(lease1)
        pause_broadcast_campaign(camp.pk)
        # Paused campaign returns None on load and releases lease back to PENDING
        self.assertIsNone(load_broadcast_recipient(lease1))
        self.assertTrue(release_broadcast_recipient_lease(lease1))
        self.assertIsNone(claim_broadcast_recipient())

        start_or_resume_broadcast_campaign(camp.pk)
        r1 = claim_broadcast_recipient()
        self.assertTrue(finish_broadcast_recipient(r1, 701))
        r2 = claim_broadcast_recipient()
        self.assertTrue(fail_broadcast_recipient(r2, DeliveryError.FORBIDDEN))
        self.assertIsNone(claim_broadcast_recipient())

        camp.refresh_from_db()
        self.assertEqual(camp.status, BroadcastCampaign.Status.COMPLETED)
        self.assertEqual(camp.sent_count, 1)
        self.assertEqual(camp.failed_count, 1)

        # Role permissions in Django Admin
        bc_list = reverse("admin:orders_broadcastcampaign_changelist")
        ly_list = reverse("admin:orders_loyaltyrewardsettings_changelist")
        self.client.force_login(self.staff[SUPPORT])
        self.assertEqual(self.client.get(bc_list).status_code, 403)
        self.assertEqual(self.client.get(ly_list).status_code, 403)

        self.client.force_login(self.staff[OPERATIONS])
        self.assertEqual(self.client.get(bc_list).status_code, 200)
        self.assertRedirects(self.client.get(ly_list), reverse("admin:orders_loyaltyrewardsettings_add"))
