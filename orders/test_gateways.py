import base64
from datetime import timedelta
from decimal import Decimal
from io import StringIO
import json
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit
from catalog.stock import create_stock_unit
from orders.gateways import (
    choose_toman_adapter_order,
    compute_plan_stars_price,
    confirm_stars_successful_payment,
    gateway_callback_url,
    get_gateway_runtime_config,
    has_active_toman_gateway,
    start_stars_checkout,
    start_toman_gateway_checkout,
    validate_stars_pre_checkout,
)
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import (
    Customer,
    DeliveryJob,
    Order,
    OrderSettlement,
    PaymentAttempt,
    PaymentGatewaySettings,
    PaymentReceipt,
)


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"g" * 32).decode("ascii")


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    SHOP_ENVIRONMENT="development",
    ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
    TELEGRAM_BOT_USERNAME="AriotestAnti_bot",
)
class MultiGatewayRoutingAndSettlementTests(TransactionTestCase):
    def setUp(self):
        call_command("setup_shop_roles", stdout=StringIO())
        self.cat = Category.objects.create(name="هوش مصنوعی", slug="gw-ai")
        self.prod = Product.objects.create(category=self.cat, name="اشتراک جمینای", slug="gw-gemini")
        self.plan = ProductPlan.objects.create(
            product=self.prod, name="ماهانه", price=200000, stars_price=100, duration_days=30,
        )
        for i in range(6):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"GW-STOCK-{i}")
        self.buyer = Customer.objects.create(telegram_id=701801901, display_name="خریدار درگاه")
        self.gateway_cfg = PaymentGatewaySettings.objects.create(
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=True,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            stars_enabled=True,
            toman_per_star=2500,
            public_base_url="https://pay.example.test",
        )

    def test_random_switching_when_both_enabled_and_single_fallback_when_one_disabled(self):
        # 1. Both enabled -> random choice covers both Zibal and Zarinpal.
        chosen_first = {
            choose_toman_adapter_order()[0].provider
            for _ in range(40)
        }
        self.assertEqual(chosen_first, {"zibal", "zarinpal"})

        # 2. Disable Zibal -> 100% of Toman checkouts route to Zarinpal.
        self.gateway_cfg.zibal_enabled = False
        self.gateway_cfg.save(update_fields=["zibal_enabled"])
        self.assertEqual([a.provider for a in choose_toman_adapter_order()], ["zarinpal"])

        with patch("orders.gateways._https_json_post") as mock_post:
            mock_post.return_value = {"data": {"code": 100, "authority": "A00000000000000000000000000012345678"}}
            order_zp, attempt_zp, url_zp = start_toman_gateway_checkout(
                customer=self.buyer, plan_id=self.plan.pk, quoted_price=200000,
            )
        self.assertEqual(attempt_zp.provider, "zarinpal")
        self.assertEqual(attempt_zp.expected_amount, Decimal(2000000))  # 200,000 Toman -> 2,000,000 Rial
        self.assertEqual(url_zp, "https://sandbox.zarinpal.com/pg/StartPay/A00000000000000000000000000012345678")

        # 3. Disable Zarinpal & Enable Zibal -> 100% route to Zibal (on a second buyer / fresh checkout).
        buyer2 = Customer.objects.create(telegram_id=701801902, display_name="خریدار دوم")
        self.gateway_cfg.zibal_enabled = True
        self.gateway_cfg.zarinpal_enabled = False
        self.gateway_cfg.save(update_fields=["zibal_enabled", "zarinpal_enabled"])
        self.assertEqual([a.provider for a in choose_toman_adapter_order()], ["zibal"])

        with patch("orders.gateways._https_json_post") as mock_post:
            mock_post.return_value = {"result": 100, "trackId": 9988776655}
            order_zb, attempt_zb, url_zb = start_toman_gateway_checkout(
                customer=buyer2, plan_id=self.plan.pk, quoted_price=200000,
            )
        self.assertEqual(attempt_zb.provider, "zibal")
        self.assertEqual(url_zb, "https://gateway.zibal.ir/start/9988776655")

        # 4. Both disabled -> no active Toman gateway.
        self.gateway_cfg.zibal_enabled = False
        self.gateway_cfg.save(update_fields=["zibal_enabled"])
        self.assertFalse(has_active_toman_gateway())
        buyer3 = Customer.objects.create(telegram_id=701801903, display_name="خریدار سوم")
        with self.assertRaisesMessage(ValidationError, "درگاه پرداخت آنلاین تومانی"):
            start_toman_gateway_checkout(customer=buyer3, plan_id=self.plan.pk, quoted_price=200000)

    def test_automatic_failover_when_first_gateway_rejects_request_and_browser_return_settlement(self):
        DiscountCode.objects.create(code="HALF50", kind=DiscountCode.Kind.PERCENT, value=50)

        def fake_gateway_http(host, path, payload):
            if host == "sandbox.zarinpal.com" and path == "/pg/v4/payment/request.json":
                # Simulate definitive pre-transaction rejection on Zarinpal -> should fail over to Zibal!
                return {"data": [], "errors": {"code": -9, "message": "Validation error"}}
            if host == "gateway.zibal.ir" and path == "/v1/request":
                self.assertEqual(payload["amount"], 1000000)  # 50% off 200,000 Toman = 100,000 Toman = 1,000,000 Rial
                return {"result": 100, "trackId": 44556677}
            if host == "gateway.zibal.ir" and path == "/v1/verify":
                return {
                    "result": 100,
                    "status": 1,
                    "amount": 1000000,
                    "trackId": 44556677,
                    "refNumber": "8899001122",
                    "paidAt": "2026-12-17T18:00:00",
                }
            raise AssertionError(f"Unexpected call: {host}{path}")

        # Force Zarinpal first (`selector=lambda items: items[1]`) to prove failover to Zibal!
        with patch("orders.gateways._https_json_post", side_effect=fake_gateway_http):
            order, attempt, url = start_toman_gateway_checkout(
                customer=self.buyer,
                plan_id=self.plan.pk,
                quoted_price=200000,
                discount_code="half50",
                selector=lambda items: items[1],
            )
            self.assertEqual(order.amount, Decimal(100000))
            self.assertEqual(order.discount_amount, Decimal(100000))
            self.assertEqual(attempt.provider, "zibal")
            self.assertEqual(url, "https://gateway.zibal.ir/start/44556677")
            self.assertEqual(order.payment_attempts.filter(provider="zarinpal", status="failed").count(), 1)

            # Simulate browser return on signed Zibal callback URL.
            return_path = urlsplit(gateway_callback_url("zibal", attempt, "https://pay.example.test")).path
            resp = self.client.get(return_path, {"trackId": "44556677"}, HTTP_HOST="pay.example.test")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "پرداخت شما با موفقیت تأیید شد")

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertTrue(OrderSettlement.objects.filter(order=order, amount=100000).exists())
        self.assertTrue(
            PaymentReceipt.objects.filter(
                order=order, provider="zibal", bank_reference="8899001122", outcome=PaymentReceipt.Outcome.APPLIED,
            ).exists()
        )
        self.assertTrue(DeliveryJob.objects.filter(order=order, status=DeliveryJob.Status.PENDING).exists())

        # Also test Zarinpal verify return flow end-to-end on a second order!
        buyer_zp = Customer.objects.create(telegram_id=701801999, display_name="خریدار زرین‌پال")

        def zarinpal_http(host, path, payload):
            if path == "/pg/v4/payment/request.json":
                return {"data": {"code": 100, "authority": "S00000000000000000000000000099887766"}}
            if path == "/pg/v4/payment/verify.json":
                self.assertEqual(payload["amount"], 2000000)
                return {"data": {"code": 100, "ref_id": 77665544}}
            raise AssertionError(path)

        with patch("orders.gateways._https_json_post", side_effect=zarinpal_http):
            ord2, att2, _ = start_toman_gateway_checkout(
                customer=buyer_zp,
                plan_id=self.plan.pk,
                quoted_price=200000,
                selector=lambda items: items[1],
            )
            zp_return = urlsplit(gateway_callback_url("zarinpal", att2, "https://pay.example.test")).path
            resp2 = self.client.get(
                zp_return,
                {"Authority": "S00000000000000000000000000099887766", "Status": "OK"},
                HTTP_HOST="pay.example.test",
            )
            self.assertEqual(resp2.status_code, 200)
            self.assertContains(resp2, "پرداخت شما با موفقیت تأیید شد")

        ord2.refresh_from_db()
        self.assertEqual(ord2.status, Order.Status.CONFIRMED)
        self.assertTrue(
            PaymentReceipt.objects.filter(order=ord2, provider="zarinpal", bank_reference="77665544").exists()
        )

    def test_stars_pricing_discount_scaling_precheckout_and_settlement(self):
        cfg = get_gateway_runtime_config()
        # Explicit plan stars_price=100 scaled by 25% discount (150k / 200k) -> 75 Stars.
        self.assertEqual(
            compute_plan_stars_price(
                plan_stars_price=100, base_toman_price=Decimal(200000), final_toman_price=Decimal(150000), cfg=cfg,
            ),
            75,
        )
        # Fallback to toman_per_star=2500 when plan_stars_price is None: 200,000 / 2,500 = 80 Stars.
        self.assertEqual(
            compute_plan_stars_price(
                plan_stars_price=None, base_toman_price=Decimal(200000), final_toman_price=Decimal(200000), cfg=cfg,
            ),
            80,
        )

        DiscountCode.objects.create(code="STAR25", kind=DiscountCode.Kind.PERCENT, value=25)
        bot_id = 123456789
        order, attempt, payload = start_stars_checkout(
            bot_id=bot_id,
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=200000,
            discount_code="STAR25",
        )
        self.assertEqual(attempt.expected_amount, Decimal(75))
        self.assertEqual(attempt.expected_unit, "XTR")
        self.assertLessEqual(len(payload.encode("utf-8")), 128)

        # Pre-checkout validation rejects wrong user or wrong amount, accepts exact owner & amount.
        ok_wrong_user, _ = validate_stars_pre_checkout(
            bot_id=bot_id, telegram_user_id=999, invoice_payload=payload, currency="XTR", total_amount=75,
        )
        self.assertFalse(ok_wrong_user)
        ok_valid, err = validate_stars_pre_checkout(
            bot_id=bot_id,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=75,
        )
        self.assertTrue(ok_valid, err)

        # Expiry rejects pre-checkout BEFORE Telegram charges Stars!
        Order.objects.filter(pk=order.pk).update(reserved_until=timezone.now() - timedelta(seconds=5))
        ok_expired, err_expired = validate_stars_pre_checkout(
            bot_id=bot_id,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=75,
        )
        self.assertFalse(ok_expired)
        self.assertIn("مهلت رزرو", err_expired)

        # Restore active reservation and confirm successful_payment (and verify replay idempotency).
        Order.objects.filter(pk=order.pk).update(reserved_until=timezone.now() + timedelta(minutes=5))
        confirmed_attempt = confirm_stars_successful_payment(
            bot_id=bot_id,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=75,
            telegram_payment_charge_id="tg_charge_abc_001",
            provider_payment_charge_id="prov_001",
        )
        self.assertEqual(confirmed_attempt.status, PaymentAttempt.Status.CONFIRMED)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertTrue(DeliveryJob.objects.filter(order=order).exists())

        replay = confirm_stars_successful_payment(
            bot_id=bot_id,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=75,
            telegram_payment_charge_id="tg_charge_abc_001",
        )
        self.assertEqual(replay.pk, confirmed_attempt.pk)
        self.assertEqual(PaymentReceipt.objects.filter(order=order).count(), 1)

    def test_web_admin_gateway_settings_permissions(self):
        changelist = reverse("admin:orders_paymentgatewaysettings_changelist")
        change_url = reverse("admin:orders_paymentgatewaysettings_change", args=[1])

        for idx, (role, expect_access) in enumerate(((SUPPORT, False), (CATALOG, False), (OPERATIONS, True))):
            user = get_user_model().objects.create_user(username=f"gw-staff-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            self.client.force_login(user)
            resp = self.client.get(changelist)
            if expect_access:
                self.assertRedirects(resp, change_url)
                post_resp = self.client.post(
                    change_url,
                    {
                        "zibal_mode": "sandbox",
                        "zarinpal_enabled": "on",
                        "zarinpal_mode": "sandbox",
                        "toman_per_star": "1500",
                        "public_base_url": "https://pay.example.test",
                        "_save": "Save",
                    },
                )
                self.assertEqual(post_resp.status_code, 302)
                self.gateway_cfg.refresh_from_db()
                self.assertFalse(self.gateway_cfg.zibal_enabled)
                self.assertTrue(self.gateway_cfg.zarinpal_enabled)
            else:
                self.assertEqual(resp.status_code, 403)
