"""Comprehensive domain, financial reporting, and Django Admin tests for customer Ban moderation, 4-tier spend-based VIP ladder, and permanent/temporary personal discounts."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import ValidationError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, DiscountCode, Product, ProductPlan, StorefrontSettings
from orders.broadcasts import resolve_broadcast_audience_queryset
from orders.discounts import preview_discount_for_plan
from orders.gateways import confirm_stars_successful_payment, start_stars_checkout
from orders.models import (
    Customer,
    CustomerNotification,
    Order,
    OrderSettlement,
    PaymentGatewaySettings,
    VipProgramSettings,
)
from orders.reporting import build_financial_dashboard_report, resolve_report_window
from orders.reservations import start_purchase
from orders.support import add_customer_ticket_reply, create_support_ticket
from orders.vip import (
    CustomerBannedError,
    ban_customer,
    resolve_customer_vip_profile,
    set_customer_manual_vip_tier,
    set_customer_personal_discount,
    unban_customer,
)
from orders.wallet import adjust_customer_credit, confirmed_toman_balance, purchase_with_wallet
from orders.wallet_topups import start_stars_wallet_topup, start_toman_wallet_topup


SUPER_ADMIN_TG_ID = 900900900


@override_settings(BOT_ADMIN_IDS=frozenset({SUPER_ADMIN_TG_ID}))
class VipPricingAndModerationDomainTests(TestCase):
    def setUp(self):
        self.storefront = StorefrontSettings.objects.create(
            store_name="فروشگاه تست VIP",
            store_credit_enabled=True,
            support_tickets_enabled=True,
        )
        self.gw = PaymentGatewaySettings.objects.create(
            stars_enabled=True,
            toman_per_star=1000,
        )
        self.vip_settings = VipProgramSettings.objects.create(
            pk=1,
            vip_tiers_enabled=True,
            bronze_min_spend_toman=Decimal(1_000_000),
            bronze_discount_percent=5,
            silver_min_spend_toman=Decimal(3_000_000),
            silver_discount_percent=8,
            gold_min_spend_toman=Decimal(10_000_000),
            gold_discount_percent=10,
            diamond_min_spend_toman=Decimal(25_000_000),
            diamond_discount_percent=15,
            partner_discount_percent=20,
            allow_stacking_with_coupon=True,
        )

        self.cat = Category.objects.create(name="سرویس هوش مصنوعی", slug="ai-vip")
        self.prod = Product.objects.create(category=self.cat, name="اشتراک ویژه", slug="pro-sub")
        self.big_plan = ProductPlan.objects.create(
            product=self.prod,
            name="پکیج سازمانی ۱۰ میلیونی",
            duration_days=365,
            price=Decimal(10_000_000),
            manual_fulfillment=True,
        )
        self.regular_plan = ProductPlan.objects.create(
            product=self.prod,
            name="پلن ماهانه",
            duration_days=30,
            price=Decimal(200_000),
            stars_price=200,
            manual_fulfillment=True,
        )

        self.buyer = Customer.objects.create(
            telegram_id=710001,
            display_name="آرش خریدار",
            username="arash_vip",
        )
        adjust_customer_credit(
            customer=self.buyer,
            amount=Decimal(30_000_000),
            note="شارژ تست VIP",
            reference="vip-seed-1",
        )

    def test_automatic_4_tier_spend_promotion_refund_deduction_and_immutable_snapshots(self):
        # Initially 0 spend -> normal tier, 0% discount
        prof0 = resolve_customer_vip_profile(self.buyer)
        self.assertEqual(prof0.tier_key, "none")
        self.assertEqual(prof0.effective_discount_percent, 0)
        self.assertEqual(prof0.next_tier_key, "bronze")
        self.assertEqual(prof0.remaining_to_next_tier_toman, Decimal(1_000_000))

        # Buyer purchases 10,000,000 Toman plan -> promoted automatically to Gold (10%)!
        res1 = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.big_plan.pk,
            quoted_price=self.big_plan.price,
            attempt_key="vip-buy-10m",
        )
        self.assertEqual(res1.order.amount, Decimal(10_000_000))
        self.assertEqual(res1.order.vip_discount_amount, Decimal(0))

        # Celebratory upgrade notification enqueued
        notif = CustomerNotification.objects.filter(
            customer=self.buyer,
            kind=CustomerNotification.Kind.VIP_TIER_UPGRADE,
        ).first()
        self.assertIsNotNone(notif)
        self.assertIn("سطح طلایی", notif.text)
        self.assertIn("۱۰٪", notif.text)

        prof_gold = resolve_customer_vip_profile(self.buyer)
        self.assertEqual(prof_gold.tier_key, "gold")
        self.assertEqual(prof_gold.effective_discount_percent, 10)
        self.assertEqual(prof_gold.next_tier_key, "diamond")
        self.assertEqual(prof_gold.remaining_to_next_tier_toman, Decimal(15_000_000))

        # Next 200,000 Toman purchase automatically gets 10% Gold discount -> 180,000 Toman!
        res2 = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.regular_plan.pk,
            quoted_price=self.regular_plan.price,
            attempt_key="vip-buy-gold-auto",
        )
        order2 = res2.order
        self.assertEqual(order2.amount, Decimal(180_000))
        self.assertEqual(order2.vip_tier_snapshot, "gold")
        self.assertEqual(order2.vip_discount_percent_snapshot, 10)
        self.assertEqual(order2.vip_discount_amount, Decimal(20_000))
        self.assertEqual(order2.discount_amount, Decimal(20_000))

        # Financial report verifies gross == billed + discount exactly
        rep = build_financial_dashboard_report(resolve_report_window(period="30d"))
        self.assertEqual(rep.gross_catalog_sales_toman, Decimal(10_200_000))
        self.assertEqual(rep.total_discount_toman, Decimal(20_000))
        self.assertEqual(rep.billed_order_sales_toman, Decimal(10_180_000))

        # Changing VIP settings or archiving plan later never mutates historical order snapshots
        self.vip_settings.gold_discount_percent = 12
        self.vip_settings.save(update_fields=["gold_discount_percent"])
        order2.refresh_from_db()
        self.assertEqual(order2.amount, Decimal(180_000))
        self.assertEqual(order2.vip_discount_percent_snapshot, 10)

        # Refunding 8,000,000 Toman from the 10M order reduces net spend to 2,180,000 -> Bronze tier!
        OrderSettlement.objects.filter(order=res1.order).update(refunded_amount=Decimal(8_000_000))
        prof_after_refund = resolve_customer_vip_profile(self.buyer)
        self.assertEqual(prof_after_refund.net_spend_toman, Decimal(2_180_000))
        self.assertEqual(prof_after_refund.tier_key, "bronze")
        self.assertEqual(prof_after_refund.effective_discount_percent, 5)

    def test_personal_permanent_and_temporary_discounts_partner_tier_and_coupon_stacking(self):
        # Grant temporary 25% personal discount for 5 days
        set_customer_personal_discount(
            customer_id=self.buyer.pk,
            percent=25,
            duration_days=5,
            note="هدیه مشتری خاص",
        )
        self.buyer.refresh_from_db()
        self.assertTrue(
            CustomerNotification.objects.filter(
                customer=self.buyer,
                kind=CustomerNotification.Kind.VIP_PERSONAL_GRANT,
            ).exists()
        )

        # Even if manual partner tier (20%) is also set, max(20%, 25%) == 25% wins!
        set_customer_manual_vip_tier(customer_id=self.buyer.pk, tier=Customer.ManualVipTier.PARTNER)
        self.buyer.refresh_from_db()
        prof = resolve_customer_vip_profile(self.buyer)
        self.assertEqual(prof.effective_discount_percent, 25)
        self.assertEqual(prof.effective_source_key, "personal")

        # Combine 25% personal discount (200,000 -> 150,000) with 10% coupon (150,000 -> 135,000)
        coupon = DiscountCode.objects.create(
            code="EXTRA10",
            kind=DiscountCode.Kind.PERCENT,
            value=10,
            is_active=True,
        )
        quote = preview_discount_for_plan(raw_code="EXTRA10", customer=self.buyer, plan_id=self.regular_plan.pk)
        self.assertEqual(quote.discount_amount, Decimal(15_000))
        self.assertEqual(quote.final_price, Decimal(135_000))

        res_stacked = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.regular_plan.pk,
            quoted_price=self.regular_plan.price,
            attempt_key="vip-stacked-1",
            discount_code=coupon.code,
        )
        self.assertEqual(res_stacked.order.amount, Decimal(135_000))
        self.assertEqual(res_stacked.order.vip_discount_amount, Decimal(50_000))
        self.assertEqual(res_stacked.order.discount_amount, Decimal(65_000))

        # Disable coupon stacking -> coupon rejected when VIP discount is active
        self.vip_settings.allow_stacking_with_coupon = False
        self.vip_settings.save(update_fields=["allow_stacking_with_coupon"])
        with self.assertRaises(ValidationError):
            preview_discount_for_plan(raw_code="EXTRA10", customer=self.buyer, plan_id=self.regular_plan.pk)

        # Expire the temporary 25% personal discount -> falls back automatically to Partner 20%!
        Customer.objects.filter(pk=self.buyer.pk).update(
            personal_discount_expires_at=timezone.now() - timedelta(minutes=1)
        )
        self.buyer.refresh_from_db()
        prof_after_exp = resolve_customer_vip_profile(self.buyer)
        self.assertEqual(prof_after_exp.personal_discount_percent, 0)
        self.assertEqual(prof_after_exp.effective_discount_percent, 20)
        self.assertEqual(prof_after_exp.effective_source_key, "partner")

        # 100% permanent personal discount works even when store_credit_enabled=False!
        self.storefront.store_credit_enabled = False
        self.storefront.save(update_fields=["store_credit_enabled"])
        set_customer_personal_discount(customer_id=self.buyer.pk, percent=100, duration_days=None, note="رایگان کامل")
        res_free = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.regular_plan.pk,
            quoted_price=self.regular_plan.price,
            attempt_key="vip-free-100",
        )
        self.assertEqual(res_free.order.amount, Decimal(0))
        self.assertEqual(res_free.order.vip_discount_amount, Decimal(200_000))
        self.assertEqual(res_free.order.status, Order.Status.CONFIRMED)

    def test_customer_ban_blocks_all_actions_excludes_broadcasts_and_auto_expires(self):
        # Super-admin cannot be banned
        super_cust = Customer.objects.create(telegram_id=SUPER_ADMIN_TG_ID, display_name="مدیر کل")
        with self.assertRaises(ValidationError):
            ban_customer(customer_id=super_cust.pk, reason="تست")

        # Bot admin cannot be banned before revoking is_bot_admin
        bot_adm = Customer.objects.create(telegram_id=710099, display_name="ادمین ربات", is_bot_admin=True)
        with self.assertRaises(ValidationError):
            ban_customer(customer_id=bot_adm.pk, reason="تست")

        # Ticket created before ban so we can also test reply blocking
        ticket, _ = create_support_ticket(customer=self.buyer, body="سؤال پیش از مسدودیت")

        # Ban buyer for 24 hours
        ban_customer(customer_id=self.buyer.pk, reason="تخلف از قوانین فروشگاه", duration_hours=24)
        self.buyer.refresh_from_db()
        self.assertTrue(self.buyer.is_currently_banned())

        # Banned user excluded from broadcast audiences
        audience_ids = list(resolve_broadcast_audience_queryset(audience="all").values_list("pk", flat=True))
        self.assertNotIn(self.buyer.pk, audience_ids)

        # Blocked across reservation, wallet checkout, wallet topups, and support tickets
        with self.assertRaises(CustomerBannedError):
            start_purchase(customer=self.buyer, plan=self.regular_plan, attempt_key="ban-res-1")
        with self.assertRaises(CustomerBannedError):
            purchase_with_wallet(customer=self.buyer, plan_id=self.regular_plan.pk, attempt_key="ban-wal-1")
        with self.assertRaises(CustomerBannedError):
            start_toman_wallet_topup(customer=self.buyer, amount=100_000)
        with self.assertRaises(CustomerBannedError):
            start_stars_wallet_topup(bot_id=12345, customer=self.buyer, amount=100_000)
        with self.assertRaises(CustomerBannedError):
            create_support_ticket(customer=self.buyer, body="پیام جدید در زمان بن")
        with self.assertRaises(CustomerBannedError):
            add_customer_ticket_reply(customer=self.buyer, ticket_id=ticket.pk, body="پاسخ در زمان بن")

        # Timed ban expires automatically when banned_until passes
        Customer.objects.filter(pk=self.buyer.pk).update(banned_until=timezone.now() - timedelta(seconds=5))
        self.buyer.refresh_from_db()
        self.assertFalse(self.buyer.is_currently_banned())
        self.assertIn(
            self.buyer.pk,
            list(resolve_broadcast_audience_queryset(audience="all").values_list("pk", flat=True)),
        )

        # Permanent ban + explicit unban
        ban_customer(customer_id=self.buyer.pk, reason="مسدود دائمی")
        self.buyer.refresh_from_db()
        self.assertTrue(self.buyer.is_currently_banned())
        unban_customer(customer_id=self.buyer.pk)
        self.buyer.refresh_from_db()
        self.assertFalse(self.buyer.is_currently_banned())

    def test_django_admin_vip_settings_and_customer_moderation_views(self):
        User = get_user_model()
        staff = User.objects.create_superuser(username="vip_root", email="vip@example.com", password="pw")
        self.client.force_login(staff)

        # Singleton changelist redirects to pk=1 change page
        resp_cl = self.client.get(reverse("admin:orders_vipprogramsettings_changelist"))
        self.assertEqual(resp_cl.status_code, 302)

        resp_vip = self.client.get(reverse("admin:orders_vipprogramsettings_change", args=[1]))
        self.assertEqual(resp_vip.status_code, 200)
        self.assertContains(resp_vip, "سطح ۳ — طلایی")

        # Customer moderation view GET + signed POST actions
        mod_url = reverse("admin:orders_customer_moderate", args=[self.buyer.pk])
        resp_mod = self.client.get(mod_url)
        self.assertEqual(resp_mod.status_code, 200)
        token = signing.dumps([staff.pk, self.buyer.pk], salt="orders.admin.customer-moderate")

        # 1. Set manual tier to diamond
        self.client.post(mod_url, {"token": token, "action": "set_tier", "manual_vip_tier": "diamond"})
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.manual_vip_tier, "diamond")

        # 2. Set temporary 30% personal discount for 10 days
        self.client.post(
            mod_url,
            {
                "token": token,
                "action": "set_personal_discount",
                "personal_percent": "30",
                "personal_duration_mode": "custom_days",
                "personal_duration_days": "10",
                "personal_note": "تخفیف پنل وب",
            },
        )
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.personal_discount_percent, 30)
        self.assertIsNotNone(self.buyer.personal_discount_expires_at)

        # 3. Ban & Unban via web admin
        self.client.post(mod_url, {"token": token, "action": "ban", "ban_mode": "7d", "ban_reason": "تست پنل"})
        self.buyer.refresh_from_db()
        self.assertTrue(self.buyer.is_currently_banned())

        self.client.post(mod_url, {"token": token, "action": "unban"})
        self.buyer.refresh_from_db()
        self.assertFalse(self.buyer.is_currently_banned())


class StarsCheckoutVipDiscountTransactionTests(TransactionTestCase):
    def test_stars_checkout_scales_price_with_vip_discount_and_settles_cleanly(self):
        StorefrontSettings.objects.create(store_name="فروشگاه استارز VIP", store_credit_enabled=True)
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=1000)
        VipProgramSettings.objects.create(pk=1, vip_tiers_enabled=True, partner_discount_percent=25)

        cat = Category.objects.create(name="استارز", slug="stars-vip")
        prod = Product.objects.create(category=cat, name="اشتراک استارز", slug="stars-sub")
        plan = ProductPlan.objects.create(
            product=prod,
            name="پلن ۲۰۰ استارزی",
            duration_days=30,
            price=Decimal(200_000),
            stars_price=200,
            manual_fulfillment=True,
        )
        buyer = Customer.objects.create(
            telegram_id=720001,
            display_name="همکار استارز",
            manual_vip_tier=Customer.ManualVipTier.PARTNER,
        )

        order, attempt, payload = start_stars_checkout(
            bot_id=555001,
            customer=buyer,
            plan_id=plan.pk,
            quoted_price=plan.price,
        )
        # 25% partner discount -> 150,000 Toman and 150 Stars!
        self.assertEqual(order.amount, Decimal(150_000))
        self.assertEqual(order.vip_discount_amount, Decimal(50_000))
        self.assertEqual(int(attempt.expected_amount), 150)

        settled = confirm_stars_successful_payment(
            bot_id=555001,
            telegram_user_id=buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=150,
            telegram_payment_charge_id="stars-vip-charge-1",
        )
        self.assertIsNotNone(settled)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(confirmed_toman_balance(buyer.pk), Decimal(0))
