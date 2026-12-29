"""Domain & Django Web Admin tests for Anti-Fraud Telegram Share-Contact Phone Verification."""

import base64
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.card_to_card import (
    create_destination_bank_card,
    start_order_card_to_card_checkout,
    start_topup_card_to_card_checkout,
)
from orders.gateways import start_stars_checkout, start_toman_gateway_checkout
from orders.models import Customer, Order, PaymentGatewaySettings, WalletTopUp
from orders.phone_verification import (
    PhoneVerificationRequired,
    clear_customer_verified_phone,
    is_valid_iranian_mobile,
    normalize_e164_phone,
    toggle_customer_phone_exempt,
    verify_customer_telegram_contact,
)
from orders.wallet import adjust_customer_credit, purchase_with_wallet
from orders.wallet_topups import start_stars_wallet_topup, start_toman_wallet_topup


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"p" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class AntiFraudPhoneVerificationDomainTests(TestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه تست ضدتقلب",
            store_credit_enabled=True,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3, 5",
        )
        self.gw = PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            stars_enabled=True,
            toman_per_star=1_000,
            card_to_card_enabled=True,
            public_base_url="https://127.0.0.1:8010",
            phone_verification_enabled=True,
            phone_verification_iran_only=True,
            phone_verification_scope=PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR,
            phone_verification_min_toman=Decimal(0),
        )
        create_destination_bank_card(
            card_number="6037997123456789",
            bank_name="بانک ملی",
            holder_name="فروشگاه تست",
            daily_limit_toman=0,
        )
        cat = Category.objects.create(name="اکانت هوش مصنوعی", slug="pv-ai")
        prod = Product.objects.create(category=cat, name="اشتراک ChatGPT", slug="pv-chatgpt")
        self.plan = ProductPlan.objects.create(
            product=prod,
            name="یک‌ماهه",
            duration_days=30,
            price=Decimal(150_000),
            stars_price=150,
        )
        for idx in range(1, 5):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"PV-CODE-{idx:02d}")

        self.buyer = Customer.objects.create(
            telegram_id=501001,
            display_name="خریدار اول",
            username="buyer_one",
        )
        self.other_buyer = Customer.objects.create(
            telegram_id=501002,
            display_name="خریدار دوم",
            username="buyer_two",
        )

    def test_phone_normalization_and_iranian_mobile_validation(self):
        self.assertEqual(normalize_e164_phone("+989123456789"), "+989123456789")
        self.assertEqual(normalize_e164_phone("989123456789"), "+989123456789")
        self.assertEqual(normalize_e164_phone("09123456789"), "+989123456789")
        self.assertEqual(normalize_e164_phone("۰۰۹۸ ۹۱۲-۳۴۵-۶۷۸۹"), "+989123456789")
        self.assertEqual(normalize_e164_phone("۰۹۳۵۱۲۳۴۵۶۷"), "+989351234567")

        self.assertTrue(is_valid_iranian_mobile("+989123456789"))
        self.assertTrue(is_valid_iranian_mobile("+989981234567"))
        # Reject Tehran landline, US VoIP, UK mobile, and Telegram Fragment +888 virtual numbers
        self.assertFalse(is_valid_iranian_mobile("+982188776655"))
        self.assertFalse(is_valid_iranian_mobile("+14155550199"))
        self.assertFalse(is_valid_iranian_mobile("+447911123456"))
        self.assertFalse(is_valid_iranian_mobile("+88801234567"))

    def test_verify_contact_rejects_spoofing_forwarding_foreign_and_duplicates(self):
        # 1. Forwarded contact must be rejected even if user_id matches
        with self.assertRaises(ValidationError) as ctx_fwd:
            verify_customer_telegram_contact(
                customer=self.buyer,
                sender_telegram_id=self.buyer.telegram_id,
                contact_user_id=self.buyer.telegram_id,
                raw_phone_number="+989123456789",
                is_forwarded=True,
            )
        self.assertIn("فوروارد", " ".join(ctx_fwd.exception.messages))

        # 2. Someone else's saved phonebook contact (contact_user_id != sender) must be rejected
        with self.assertRaises(ValidationError):
            verify_customer_telegram_contact(
                customer=self.buyer,
                sender_telegram_id=self.buyer.telegram_id,
                contact_user_id=9999999,
                raw_phone_number="+989123456789",
            )
        with self.assertRaises(ValidationError):
            verify_customer_telegram_contact(
                customer=self.buyer,
                sender_telegram_id=self.buyer.telegram_id,
                contact_user_id=None,
                raw_phone_number="+989123456789",
            )

        # 3. Foreign / virtual VoIP & landline numbers rejected when iran_only=True
        for non_iran_mobile in ("+14155550199", "88801234567", "+982188776655"):
            with self.assertRaises(ValidationError):
                verify_customer_telegram_contact(
                    customer=self.buyer,
                    sender_telegram_id=self.buyer.telegram_id,
                    contact_user_id=self.buyer.telegram_id,
                    raw_phone_number=non_iran_mobile,
                )

        self.buyer.refresh_from_db()
        self.assertIsNone(self.buyer.verified_phone_number)

        # 4. Genuine self-shared Iranian mobile succeeds and normalizes to +989...
        verified = verify_customer_telegram_contact(
            customer=self.buyer,
            sender_telegram_id=self.buyer.telegram_id,
            contact_user_id=self.buyer.telegram_id,
            raw_phone_number="989123456789",
        )
        self.assertEqual(verified.verified_phone_number, "+989123456789")
        self.assertIsNotNone(verified.phone_verified_at)
        self.assertEqual(verified.masked_verified_phone, "+98912•••6789")

        # 5. Another Telegram account cannot reuse the same verified SIM
        with self.assertRaises(ValidationError) as ctx_dup:
            verify_customer_telegram_contact(
                customer=self.other_buyer,
                sender_telegram_id=self.other_buyer.telegram_id,
                contact_user_id=self.other_buyer.telegram_id,
                raw_phone_number="+989123456789",
            )
        self.assertIn("حساب کاربری دیگری", " ".join(ctx_dup.exception.messages))

    def test_fiat_irr_scope_blocks_gateway_and_c2c_without_leaking_reservations_while_allowing_stars_and_wallet(self):
        # Unverified buyer blocked on Toman gateway (order & topup) and C2C (order & topup)
        with self.assertRaises(PhoneVerificationRequired):
            start_toman_gateway_checkout(customer=self.buyer, plan_id=self.plan.pk, quoted_price=self.plan.price)
        with self.assertRaises(PhoneVerificationRequired):
            start_order_card_to_card_checkout(customer=self.buyer, plan_id=self.plan.pk, quoted_price=self.plan.price)
        with self.assertRaises(PhoneVerificationRequired):
            start_toman_wallet_topup(customer=self.buyer, amount=Decimal(100_000))
        with self.assertRaises(PhoneVerificationRequired):
            start_topup_card_to_card_checkout(customer=self.buyer, amount=Decimal(100_000))

        # Crucial invariant: zero stock units reserved and zero Order / WalletTopUp rows leaked!
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(WalletTopUp.objects.count(), 0)
        self.assertEqual(StockUnit.objects.filter(status=StockUnit.Status.RESERVED).count(), 0)

        # Under FIAT_IRR scope, Telegram Stars and pre-funded Wallet purchases remain open
        stars_order, stars_attempt, _ = start_stars_checkout(
            bot_id=777,
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
        )
        self.assertEqual(stars_order.status, Order.Status.PENDING)
        self.assertEqual(stars_attempt.provider, "telegram_stars")

        superuser = get_user_model().objects.create_superuser("adm_pv", "a@b.c", "pass123456")
        adjust_customer_credit(
            customer=self.buyer,
            amount=Decimal(200_000),
            actor=superuser,
            note="شارژ هدیه",
            reference="test-pv-wallet-seed",
        )
        w_res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            attempt_key="pv-wallet-fiat-scope",
        )
        self.assertEqual(w_res.order.status, Order.Status.CONFIRMED)

    def test_all_payments_scope_min_toman_threshold_free_coupon_bypass_and_vip_exemption(self):
        self.gw.phone_verification_scope = PaymentGatewaySettings.PhoneVerificationScope.ALL_PAYMENTS
        self.gw.phone_verification_min_toman = Decimal(200_000)
        self.gw.save()

        superuser = get_user_model().objects.create_superuser("adm_pv2", "a2@b.c", "pass123456")
        adjust_customer_credit(
            customer=self.buyer,
            amount=Decimal(600_000),
            actor=superuser,
            note="شارژ کیف‌پول",
            reference="test-pv-wallet-seed-2",
        )

        # 1. Below 200,000 threshold (1 unit = 150,000 Toman) -> passes without phone verification!
        sub_small = start_order_card_to_card_checkout(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            quantity=1,
        )
        self.assertEqual(sub_small.amount_toman, Decimal(150_000))

        # 2. At/above 200,000 threshold (3 units = 450,000 Toman) -> blocked across C2C, Stars, and Wallet!
        with self.assertRaises(PhoneVerificationRequired):
            start_order_card_to_card_checkout(
                customer=self.buyer,
                plan_id=self.plan.pk,
                quoted_price=self.plan.price,
                quantity=3,
            )
        with self.assertRaises(PhoneVerificationRequired):
            start_stars_wallet_topup(bot_id=777, customer=self.buyer, amount=Decimal(250_000))
        with self.assertRaises(PhoneVerificationRequired):
            purchase_with_wallet(
                customer=self.buyer,
                plan_id=self.plan.pk,
                quoted_price=self.plan.price,
                attempt_key="pv-wallet-blocked-bulk",
                quantity=2,
            )

        # 3. 100% Free Coupon (0 Toman payable) must NEVER require phone verification even when min_toman=0
        self.gw.phone_verification_min_toman = Decimal(0)
        self.gw.save()
        DiscountCode.objects.create(
            code="FREE100PV",
            kind=DiscountCode.Kind.PERCENT,
            value=100,
            is_active=True,
        )
        free_res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            attempt_key="pv-free-coupon-100",
            discount_code="FREE100PV",
        )
        self.assertEqual(free_res.order.amount, Decimal(0))
        self.assertEqual(free_res.order.status, Order.Status.CONFIRMED)

        # 4. Admin exemption allows trusted diaspora/partner customer to pay without +989 SIM
        toggle_customer_phone_exempt(self.buyer.pk)
        self.buyer.refresh_from_db()
        self.assertTrue(self.buyer.phone_verification_exempt)
        paid_res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            attempt_key="pv-exempt-wallet-ok",
        )
        self.assertEqual(paid_res.order.status, Order.Status.CONFIRMED)


class AntiFraudPhoneVerificationAdminWebTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin_user = User.objects.create_superuser("webadmin_pv", "pv@example.com", "StrongPass123!")
        self.client.force_login(self.admin_user)
        self.gw = PaymentGatewaySettings.objects.create(pk=1)
        self.customer = Customer.objects.create(
            telegram_id=606060,
            display_name="سارا محمدی",
            username="sara_m",
            verified_phone_number="+989129876543",
        )

    def test_gateway_settings_admin_saves_phone_policy_and_customer_moderation_actions(self):
        gw_url = reverse("admin:orders_paymentgatewaysettings_change", args=[1])
        resp = self.client.get(gw_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "احراز هویت ضدتقلب شماره موبایل")

        post_resp = self.client.post(
            gw_url,
            {
                "zibal_mode": "sandbox",
                "zarinpal_mode": "sandbox",
                "toman_per_star": 0,
                "public_base_url": "https://shop.example.com",
                "phone_verification_enabled": "on",
                "phone_verification_iran_only": "on",
                "phone_verification_scope": "all_payments",
                "phone_verification_min_toman": "250000",
                "_save": "Save",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        self.gw.refresh_from_db()
        self.assertTrue(self.gw.phone_verification_enabled)
        self.assertTrue(self.gw.phone_verification_iran_only)
        self.assertEqual(self.gw.phone_verification_scope, "all_payments")
        self.assertEqual(self.gw.phone_verification_min_toman, Decimal(250_000))

        # Search customer in Django Admin using local 0912... format
        changelist_url = reverse("admin:orders_customer_changelist")
        search_resp = self.client.get(changelist_url, {"q": "09129876543"})
        self.assertEqual(search_resp.status_code, 200)
        self.assertContains(search_resp, "سارا محمدی")
        self.assertContains(search_resp, "+989129876543")

        # Toggle exemption & reset phone from CustomerAdmin /moderate/
        mod_url = reverse("admin:orders_customer_moderate", args=[self.customer.pk])
        mod_get = self.client.get(mod_url)
        self.assertEqual(mod_get.status_code, 200)
        self.assertContains(mod_get, "+989129876543")
        token = signing.dumps([self.admin_user.pk, self.customer.pk], salt="orders.admin.customer-moderate")

        r1 = self.client.post(mod_url, {"token": token, "action": "toggle_phone_exempt"})
        self.assertEqual(r1.status_code, 302)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.phone_verification_exempt)

        r2 = self.client.post(mod_url, {"token": token, "action": "clear_verified_phone"})
        self.assertEqual(r2.status_code, 302)
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.verified_phone_number)
        self.assertIsNone(self.customer.phone_verified_at)
