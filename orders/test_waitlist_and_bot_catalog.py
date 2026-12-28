"""Domain & Django Web Admin tests for '🔔 موجود شد خبرم کن!' waitlist and in-bot stock/price/coupon management services."""

import base64
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, StorefrontSettings, TOMAN_UNIT
from catalog.services import archive_plans
from orders.bot_catalog_admin import (
    create_auto_stock_plan_from_spec,
    create_discount_code_from_spec,
    cycle_discount_per_customer_limit,
    restock_plan_from_raw_input,
    set_discount_product_scope,
    toggle_discount_code_active,
    toggle_discount_first_purchase_only,
    toggle_plan_active_state,
    update_plan_activation_guide,
    update_plan_duration_days,
    update_plan_price_toman,
    update_plan_stars_price,
)
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import Customer, CustomerNotification, Order, StockWaitlistEntry
from orders.vip import ban_customer
from orders.waitlist import (
    is_customer_waiting_for_plan,
    subscribe_back_in_stock,
    unsubscribe_back_in_stock,
)
from orders.wallet import adjust_customer_credit, purchase_with_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"w" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class WaitlistAndBotCatalogAdminDomainTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        StorefrontSettings.objects.create(store_name="فروشگاه تست انبار و خبرم کن", store_credit_enabled=True)

        cls.cat = Category.objects.create(name="اکانت هوش مصنوعی", slug="wl-ai")
        cls.prod = Product.objects.create(category=cls.cat, name="اکانت Claude Pro", slug="wl-claude")
        cls.plan = ProductPlan.objects.create(
            product=cls.prod,
            name="یک‌ماهه اختصاصی",
            duration_days=30,
            price=Decimal(150_000),
        )

        cls.buyer1 = Customer.objects.create(telegram_id=611000111, display_name="منتظر اول", username="waiter1")
        cls.buyer2 = Customer.objects.create(telegram_id=611000222, display_name="منتظر دوم", username="waiter2")
        cls.buyer_banned = Customer.objects.create(telegram_id=611000333, display_name="منتظر مسدود", username="waiter_ban")

        cls.cat_staff = get_user_model().objects.create_user(username="wl-cat-staff", password="pw", is_staff=True)
        cls.cat_staff.groups.add(Group.objects.get(name=CATALOG))

        cls.ops_staff = get_user_model().objects.create_user(username="wl-ops-staff", password="pw", is_staff=True)
        cls.ops_staff.groups.add(Group.objects.get(name=OPERATIONS))

        cls.sup_staff = get_user_model().objects.create_user(username="wl-sup-staff", password="pw", is_staff=True)
        cls.sup_staff.groups.add(Group.objects.get(name=SUPPORT))

    def test_waitlist_lifecycle_dedup_ban_skip_and_resubscribe_after_second_sellout(self):
        # 1. Subscribe, duplicate guard, unsubscribe + re-subscribe:
        e1, st1 = subscribe_back_in_stock(customer=self.buyer1, plan_id=self.plan.pk)
        self.assertEqual(st1, "subscribed")
        self.assertTrue(is_customer_waiting_for_plan(telegram_id=self.buyer1.telegram_id, plan_id=self.plan.pk))

        e1_dup, st1_dup = subscribe_back_in_stock(customer=self.buyer1, plan_id=self.plan.pk)
        self.assertEqual((e1.pk, st1_dup), (e1_dup.pk, "already_waiting"))

        subscribe_back_in_stock(customer=self.buyer2, plan_id=self.plan.pk)
        self.assertTrue(unsubscribe_back_in_stock(customer=self.buyer2, plan_id=self.plan.pk))
        self.assertFalse(is_customer_waiting_for_plan(telegram_id=self.buyer2.telegram_id, plan_id=self.plan.pk))
        subscribe_back_in_stock(customer=self.buyer2, plan_id=self.plan.pk)

        # Subscribe buyer_banned BEFORE banning -> must NOT receive notification once banned!
        subscribe_back_in_stock(customer=self.buyer_banned, plan_id=self.plan.pk)
        ban_customer(customer_id=self.buyer_banned.pk, reason="تخلف تستی")

        # 2. Restock 2 unique accounts + 1 duplicate line in batch:
        res = restock_plan_from_raw_input(
            plan_id=self.plan.pk,
            raw_payload="\nclaude1@mail.test:PassA1\nclaude2@mail.test:PassB2\nclaude1@mail.test:PassA1\n\n",
            kind=StockUnit.Kind.CODE,
        )
        self.assertEqual(res.added_count, 2)
        self.assertEqual(res.skipped_duplicates, 1)
        self.assertEqual(res.available_after, 2)
        self.assertEqual(res.waitlist_notified_count, 2)

        # Buyer 1 & Buyer 2 receive BACK_IN_STOCK notifications with target_plan=self.plan; banned buyer is skipped!
        notifs = list(
            CustomerNotification.objects.filter(
                kind=CustomerNotification.Kind.BACK_IN_STOCK,
                target_plan=self.plan,
            ).values_list("chat_id", flat=True)
        )
        self.assertCountEqual(notifs, [self.buyer1.telegram_id, self.buyer2.telegram_id])
        self.assertEqual(
            StockWaitlistEntry.objects.get(customer=self.buyer_banned, plan=self.plan).status,
            StockWaitlistEntry.Status.CANCELLED,
        )

        # Subscribing while stock is available returns "already_in_stock":
        _e_live, st_live = subscribe_back_in_stock(customer=self.buyer1, plan_id=self.plan.pk)
        self.assertEqual(st_live, "already_in_stock")

        # 3. Sell out all 2 units -> Buyer 1 can subscribe to waitlist AGAIN for the next restock!
        adjust_customer_credit(customer=self.buyer1, amount=Decimal(500_000), note="شارژ", reference="wl-buy-all")
        purchase_with_wallet(customer=self.buyer1, plan_id=self.plan.pk, quoted_price=150_000, attempt_key="wl-buy-1")
        purchase_with_wallet(customer=self.buyer1, plan_id=self.plan.pk, quoted_price=150_000, attempt_key="wl-buy-2")

        e_again, st_again = subscribe_back_in_stock(customer=self.buyer1, plan_id=self.plan.pk)
        self.assertEqual(st_again, "subscribed")
        self.assertIsNotNone(e_again)
        self.assertEqual(
            StockWaitlistEntry.objects.filter(customer=self.buyer1, plan=self.plan).count(),
            2,  # 1 historical NOTIFIED + 1 active WAITING
        )

    def test_archived_plan_defers_waitlist_alert_until_restored_and_web_admin_stock_add_notifies(self):
        subscribe_back_in_stock(customer=self.buyer1, plan_id=self.plan.pk)

        # Archive plan first, then add stock while archived -> must NOT notify while plan is archived!
        archive_plans(ProductPlan.objects.filter(pk=self.plan.pk))
        res = restock_plan_from_raw_input(
            plan_id=self.plan.pk,
            raw_payload="archived-restock@mail.test:Secret1",
            kind=StockUnit.Kind.CODE,
        )
        self.assertEqual(res.added_count, 1)
        self.assertEqual(res.waitlist_notified_count, 0)
        self.assertTrue(is_customer_waiting_for_plan(telegram_id=self.buyer1.telegram_id, plan_id=self.plan.pk))

        # Restoring the stocked plan immediately dispatches the waiting alert!
        restored_plan, notified_on_restore = toggle_plan_active_state(plan_id=self.plan.pk)
        self.assertTrue(restored_plan.is_active)
        self.assertEqual(notified_on_restore, 1)
        self.assertFalse(is_customer_waiting_for_plan(telegram_id=self.buyer1.telegram_id, plan_id=self.plan.pk))

        # Test Django Web Admin StockUnitAdmin single-add also triggers back-in-stock notifications:
        StockUnit.objects.filter(plan=self.plan).delete()
        subscribe_back_in_stock(customer=self.buyer2, plan_id=self.plan.pk)

        self.client.force_login(self.cat_staff)
        add_stock_url = reverse("admin:catalog_stockunit_add")
        resp = self.client.post(
            add_stock_url,
            {
                "plan": str(self.plan.pk),
                "kind": StockUnit.Kind.CODE,
                "payload": "WEB-ADMIN-STOCK-CODE-01",
                "_save": "Save",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(is_customer_waiting_for_plan(telegram_id=self.buyer2.telegram_id, plan_id=self.plan.pk))
        self.assertTrue(
            CustomerNotification.objects.filter(
                customer=self.buyer2,
                kind=CustomerNotification.Kind.BACK_IN_STOCK,
                target_plan=self.plan,
            ).exists()
        )

        # Waitlist admin changelist accessible to SUPPORT (read-only) and OPERATIONS:
        wl_list_url = reverse("admin:orders_stockwaitlistentry_changelist")
        self.client.force_login(self.sup_staff)
        self.assertEqual(self.client.get(wl_list_url).status_code, 200)
        self.client.force_login(self.ops_staff)
        self.assertEqual(self.client.get(wl_list_url).status_code, 200)

    def test_bot_plan_creation_price_editing_immutability_and_coupon_creation_rules(self):
        # Create new auto-stock plan from spec & sell 1 unit at 200,000 Toman:
        new_plan = create_auto_stock_plan_from_spec(
            "اشتراک موسیقی | اکانت اسپاتیفای | پریمیوم یک‌ماهه | ۳۰ | ۲۰۰,۰۰۰ | ایمیل و رمز را وارد کنید."
        )
        self.assertEqual(new_plan.price, Decimal(200_000))
        self.assertEqual(new_plan.duration_days, 30)
        restock_plan_from_raw_input(plan_id=new_plan.pk, raw_payload="spot1@mail.test:Pass1")

        adjust_customer_credit(customer=self.buyer1, amount=Decimal(300_000), note="شارژ", reference="price-hist-1")
        hist_res = purchase_with_wallet(
            customer=self.buyer1,
            plan_id=new_plan.pk,
            quoted_price=200_000,
            attempt_key="hist-ord-1",
        )

        # Edit Toman price, Stars price, duration, and guide -> historical order snapshot stays 200,000 Toman!
        update_plan_price_toman(plan_id=new_plan.pk, raw_price="۳۵۰,۰۰۰")
        update_plan_stars_price(plan_id=new_plan.pk, raw_stars="۲۲۰")
        update_plan_duration_days(plan_id=new_plan.pk, raw_days="۹۰")
        update_plan_activation_guide(plan_id=new_plan.pk, raw_guide="راهنمای جدید ویرایش‌شده")

        new_plan.refresh_from_db()
        self.assertEqual(new_plan.price, Decimal(350_000))
        self.assertEqual(new_plan.stars_price, 220)
        self.assertEqual(new_plan.duration_days, 90)
        self.assertEqual(new_plan.activation_guide, "راهنمای جدید ویرایش‌شده")

        update_plan_stars_price(plan_id=new_plan.pk, raw_stars="0")
        new_plan.refresh_from_db()
        self.assertIsNone(new_plan.stars_price)

        hist_order = Order.objects.get(pk=hist_res.order.pk)
        self.assertEqual(hist_order.amount, Decimal(200_000))
        self.assertEqual(hist_order.unit_price_snapshot, Decimal(200_000))
        self.assertEqual(hist_order.duration_days, 30)

        # Coupon creation specs:
        with self.assertRaises(ValidationError):
            # Ambiguous 25 without '%' must ask admin to clarify % vs Toman!
            create_discount_code_from_spec("AMBIG25 | 25")

        cpn_pct = create_discount_code_from_spec("spring25 | ۲۵٪ | ۵۰ | ۷ | ۱۲۰,۰۰۰")
        self.assertEqual(cpn_pct.code, "SPRING25")
        self.assertEqual(cpn_pct.kind, DiscountCode.Kind.PERCENT)
        self.assertEqual(cpn_pct.value, Decimal(25))
        self.assertEqual(cpn_pct.max_total_uses, 50)
        self.assertEqual(cpn_pct.max_discount_amount, Decimal(120_000))
        self.assertIsNotNone(cpn_pct.expires_at)

        cpn_fix = create_discount_code_from_spec("GIFT60 | 60000 | 10 | 0 | 200000")
        self.assertEqual(cpn_fix.kind, DiscountCode.Kind.FIXED)
        self.assertEqual(cpn_fix.value, Decimal(60_000))
        self.assertEqual(cpn_fix.min_order_amount, Decimal(200_000))
        self.assertIsNone(cpn_fix.expires_at)

        cpn_fix = toggle_discount_first_purchase_only(cpn_fix.pk)
        self.assertTrue(cpn_fix.first_purchase_only)
        cpn_fix = cycle_discount_per_customer_limit(cpn_fix.pk)
        self.assertEqual(cpn_fix.max_uses_per_customer, 1)
        cpn_fix = set_discount_product_scope(cpn_fix.pk, new_plan.product_id)
        self.assertEqual(cpn_fix.product_id, new_plan.product_id)
        cpn_fix = toggle_discount_code_active(cpn_fix.pk)
        self.assertFalse(cpn_fix.is_active)
