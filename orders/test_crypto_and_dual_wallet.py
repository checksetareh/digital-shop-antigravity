"""Domain, HMAC webhook, live exchange-rate, and strict dual-wallet isolation tests for Milestone 21."""

import base64
from decimal import Decimal
import hashlib
import hmac
import json
import time
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, TransactionTestCase, override_settings

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, TOMAN_UNIT, USD_CENTS_UNIT
from catalog.stock import create_stock_unit
from orders.auto_reconcile import reconcile_due_pending_web_transactions
from orders.crypto_gateways import (
    build_ccpayment_v2_signature,
    reconcile_crypto_wallet_topup,
    start_crypto_order_checkout,
    start_crypto_usd_wallet_topup,
)
from orders.exchange_rates import (
    LIVE_RATE_CACHE_KEY,
    compute_toman_price_from_usd,
    get_usd_exchange_rate_snapshot,
    refresh_live_usd_toman_rate,
    resolve_plan_toman_price,
)
from orders.gateways import toggle_gateway_flag
from orders.manual_fulfillment import refund_manual_order_to_wallet
from orders.models import CreditEntry, Customer, DeliveryJob, Order, PaymentAttempt, PaymentGatewaySettings, WalletTopUp
from orders.reporting import build_financial_dashboard_report, resolve_report_window
from orders.wallet import (
    InsufficientCredit,
    adjust_customer_credit,
    confirmed_toman_balance,
    confirmed_usd_cents_balance,
    purchase_with_wallet,
)


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"c" * 32).decode("ascii")


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    SHOP_ENVIRONMENT="development",
    STORE_CREDIT_ENABLED=True,
    ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
)
class LiveExchangeRateAndDualWalletIsolationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.gw = PaymentGatewaySettings.objects.create(
            pk=1,
            usd_rate_source=PaymentGatewaySettings.UsdRateSource.MANUAL,
            usd_toman_manual_rate=Decimal(100_000),
            toman_price_rate_percent=105,
            cryptobot_enabled=True,
            cryptobot_mode=PaymentGatewaySettings.GatewayMode.LIVE,
            ccpayment_enabled=True,
            ccpayment_mode=PaymentGatewaySettings.GatewayMode.LIVE,
            ccpayment_app_id="ccp_live_app_123",
            public_base_url="https://pay.example.test",
        )
        self.gw.set_cryptobot_api_token("998877:AA_TEST_CRYPTOBOT_LIVE_TOKEN")
        self.gw.set_ccpayment_app_secret("ccp_live_secret_key_abcdef123456")
        self.gw.save()

        self.cat = Category.objects.create(name="هوش مصنوعی", slug="ai-crypto")
        self.prod = Product.objects.create(category=self.cat, name="اکانت Claude Pro", slug="claude-pro")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="اختصاصی ۱ ماهه",
            usd_price=Decimal("10.00"),
            price=Decimal(1_050_000),
            duration_days=30,
        )
        for idx in range(5):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"CLAUDE-CRYPTO-CODE-{idx}")
        self.customer = Customer.objects.create(telegram_id=701001, display_name="خریدار کریپتو")

    def test_live_nobitex_rial_feed_and_markup_percentage_compute_dynamic_toman_price(self):
        # At 100,000 Toman manual rate and 105% markup: $10.00 -> 1,050,000 Toman
        self.assertEqual(resolve_plan_toman_price(self.plan), Decimal(1_050_000))

        # Switch to 110% markup -> $10.00 becomes 1,100,000 Toman (10% advantage for USD/Crypto!)
        self.gw.toman_price_rate_percent = 110
        self.gw.usd_rate_source = PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
        self.gw.save()

        # Simulate Nobitex returning 925,000 Rials (= 92,500 Tomans)
        with patch("orders.exchange_rates._fetch_nobitex_usdt_toman", return_value=Decimal(92_500)):
            fetched = refresh_live_usd_toman_rate(force_network=True)
        self.assertEqual(fetched, Decimal(92_500))

        snap = get_usd_exchange_rate_snapshot(allow_network=False)
        self.assertEqual(snap.base_rate_toman, Decimal(92_500))
        self.assertEqual(snap.toman_price_rate_percent, 110)
        self.assertEqual(snap.effective_rate_toman, Decimal(101_750))
        # $10.00 * 92,500 * 110% = 1,017,500 Toman
        self.assertEqual(compute_toman_price_from_usd(Decimal("10.00"), snapshot=snap), Decimal(1_017_500))
        self.assertEqual(resolve_plan_toman_price(self.plan), Decimal(1_017_500))

    def test_toman_and_usd_wallets_are_strictly_non_convertible_and_preserve_historical_snapshots(self):
        # Top up ONLY Toman wallet (e.g. via Zibal): 1,200,000 Toman, $0.00 USD
        adjust_customer_credit(
            customer=self.customer,
            amount=1_200_000,
            note="شارژ تومانی",
            reference="tmn-only-topup-1",
            unit=TOMAN_UNIT,
        )
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(1_200_000))
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 0)

        # Attempting to pay with USD wallet MUST fail even though Toman wallet has plenty of money!
        with self.assertRaises(InsufficientCredit):
            purchase_with_wallet(
                customer=self.customer,
                plan_id=self.plan.pk,
                quoted_price=1000,  # $10.00 in cents
                attempt_key="try-usd-with-toman-only",
                currency_unit=USD_CENTS_UNIT,
            )

        # Paying with Toman wallet succeeds at the 105% Toman price (1,050,000 Toman)
        tmn_res = purchase_with_wallet(
            customer=self.customer,
            plan_id=self.plan.pk,
            quoted_price=1_050_000,
            attempt_key="pay-tmn-1",
            currency_unit=TOMAN_UNIT,
        )
        self.assertEqual(tmn_res.order.unit, TOMAN_UNIT)
        self.assertEqual(tmn_res.order.amount, Decimal(1_050_000))
        self.assertEqual(tmn_res.order.exchange_rate_toman_snapshot, Decimal(100_000))
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(150_000))
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 0)

        # Now credit USD wallet with $15.00 (1500 cents); Toman wallet only has 150,000 Toman (< 1,050,000)
        adjust_customer_credit(
            customer=self.customer,
            amount=1500,
            note="شارژ کریپتو",
            reference="usd-topup-1",
            unit=USD_CENTS_UNIT,
        )
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 1500)

        # Attempting Toman wallet fails (150,000 < 1,050,000), proving USD never leaks into Toman
        with self.assertRaises(InsufficientCredit):
            purchase_with_wallet(
                customer=self.customer,
                plan_id=self.plan.pk,
                quoted_price=1_050_000,
                attempt_key="try-tmn-insufficient",
                currency_unit=TOMAN_UNIT,
            )

        # Paying with USD wallet succeeds at exact $10.00 (1000 cents) base USD price!
        usd_res = purchase_with_wallet(
            customer=self.customer,
            plan_id=self.plan.pk,
            quoted_price=1000,
            attempt_key="pay-usd-1",
            currency_unit=USD_CENTS_UNIT,
        )
        self.assertEqual(usd_res.order.unit, USD_CENTS_UNIT)
        self.assertEqual(usd_res.order.amount, Decimal(1000))
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 500)  # $5.00 left
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(150_000))  # untouched!

        # Changing USD price or FX rate later MUST NOT mutate historical order snapshots
        self.plan.usd_price = Decimal("25.00")
        self.plan.save()
        self.gw.usd_toman_manual_rate = Decimal(140_000)
        self.gw.save()
        tmn_res.order.refresh_from_db()
        usd_res.order.refresh_from_db()
        self.assertEqual(tmn_res.order.amount, Decimal(1_050_000))
        self.assertEqual(usd_res.order.amount, Decimal(1000))

    def test_manual_usd_order_refund_returns_credit_to_usd_wallet(self):
        manual_plan = ProductPlan.objects.create(
            product=self.prod,
            name="تحویل دستی دلاری",
            usd_price=Decimal("8.50"),
            price=Decimal(892_500),
            duration_days=30,
            manual_fulfillment=True,
        )
        adjust_customer_credit(
            customer=self.customer,
            amount=1000,
            note="شارژ اولیه دلاری",
            reference="usd-init-manual",
            unit=USD_CENTS_UNIT,
        )
        res = purchase_with_wallet(
            customer=self.customer,
            plan_id=manual_plan.pk,
            quoted_price=850,
            attempt_key="manual-usd-buy",
            currency_unit=USD_CENTS_UNIT,
        )
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 150)

        refund_manual_order_to_wallet(order_id=res.order.pk, reason="عدم امکان فعال‌سازی منطقه‌ای")
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 1000)
        self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(0))

    def test_discount_code_works_on_usd_wallet_purchase(self):
        DiscountCode.objects.create(
            code="CRYPTO20",
            kind=DiscountCode.Kind.PERCENT,
            value=Decimal(20),
            is_active=True,
        )
        adjust_customer_credit(
            customer=self.customer,
            amount=800,  # $8.00 — exact amount needed after 20% off $10.00!
            note="شارژ ۸ دلار",
            reference="usd-800",
            unit=USD_CENTS_UNIT,
        )
        res = purchase_with_wallet(
            customer=self.customer,
            plan_id=self.plan.pk,
            quoted_price=1000,
            attempt_key="usd-with-coupon",
            discount_code="CRYPTO20",
            currency_unit=USD_CENTS_UNIT,
        )
        self.assertEqual(res.order.amount, Decimal(800))
        self.assertEqual(res.order.discount_amount, Decimal(200))
        self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 0)


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    SHOP_ENVIRONMENT="development",
    STORE_CREDIT_ENABLED=True,
    ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
)
class CryptoGatewaysAndWebhooksTransactionTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.cb_token = "554433:AA_CRYPTOBOT_WEBHOOK_SECRET_TOKEN"
        self.ccp_app_id = "ccp_merchant_app_2027"
        self.ccp_secret = "ccp_merchant_secret_9876543210"

        self.gw = PaymentGatewaySettings.objects.create(
            pk=1,
            usd_rate_source=PaymentGatewaySettings.UsdRateSource.MANUAL,
            usd_toman_manual_rate=Decimal(95_000),
            toman_price_rate_percent=110,
            cryptobot_enabled=True,
            cryptobot_mode=PaymentGatewaySettings.GatewayMode.LIVE,
            ccpayment_enabled=True,
            ccpayment_mode=PaymentGatewaySettings.GatewayMode.LIVE,
            ccpayment_app_id=self.ccp_app_id,
            public_base_url="https://pay.example.test",
            auto_reconcile_enabled=True,
        )
        self.gw.set_cryptobot_api_token(self.cb_token)
        self.gw.set_ccpayment_app_secret(self.ccp_secret)
        self.gw.save()

        self.cat = Category.objects.create(name="سرویس‌ها", slug="crypto-tx-cat")
        self.prod = Product.objects.create(category=self.cat, name="اشتراک Midjourney", slug="mj-pro")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="پلن استاندارد",
            usd_price=Decimal("4.99"),
            price=Decimal(521_455),
            duration_days=30,
        )
        for i in range(4):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"MJ-SECRET-KEY-{i}")
        self.customer = Customer.objects.create(telegram_id=802002, display_name="آرش کریپتو")

    def test_cryptobot_direct_order_and_signed_webhook_verification(self):
        def fake_crypto_http(*, host, method, path, headers, body_bytes=None):
            self.assertEqual(host, "pay.crypt.bot")
            if path == "/api/createInvoice":
                req = json.loads(body_bytes.decode("utf-8"))
                self.assertEqual(req["fiat"], "USD")
                self.assertEqual(req["amount"], "4.99")
                return {
                    "ok": True,
                    "result": {
                        "invoice_id": 7788991,
                        "bot_invoice_url": "https://t.me/CryptoBot?start=IV7788991",
                        "status": "active",
                    },
                }
            if path == "/api/getInvoices":
                return {
                    "ok": True,
                    "result": {
                        "items": [
                            {
                                "invoice_id": 7788991,
                                "status": "paid",
                                "fiat": "USD",
                                "amount": "4.99",
                                "paid_asset": "USDT",
                                "paid_amount": "4.99",
                                "paid_at": "2027-01-01T10:00:00Z",
                            }
                        ]
                    },
                }
            raise AssertionError(f"Unexpected path {path}")

        with patch("orders.crypto_gateways._https_crypto_request", side_effect=fake_crypto_http):
            order, attempt, url = start_crypto_order_checkout(
                customer=self.customer,
                plan_id=self.plan.pk,
                provider="cryptobot",
                quoted_usd_cents=499,
            )
            self.assertEqual(order.unit, USD_CENTS_UNIT)
            self.assertEqual(order.amount, Decimal(499))
            self.assertEqual(attempt.provider, "cryptobot")
            self.assertEqual(attempt.provider_reference, "7788991")
            self.assertEqual(url, "https://t.me/CryptoBot?start=IV7788991")

            webhook_body = json.dumps(
                {"update_id": 1001, "update_type": "invoice_paid", "payload": {"invoice_id": 7788991}}
            ).encode("utf-8")

            # Forged signature MUST be rejected with 403
            bad_resp = self.client.post(
                "/payments/webhook/cryptobot/",
                data=webhook_body,
                content_type="application/json",
                HTTP_CRYPTO_PAY_API_SIGNATURE="0" * 64,
            )
            self.assertEqual(bad_resp.status_code, 403)
            order.refresh_from_db()
            self.assertEqual(order.status, Order.Status.PENDING)

            # Valid HMAC-SHA256(SHA256(token), body) settles order & enqueues delivery
            secret_key = hashlib.sha256(self.cb_token.encode("utf-8")).digest()
            valid_sig = hmac.new(secret_key, webhook_body, hashlib.sha256).hexdigest()
            ok_resp = self.client.post(
                "/payments/webhook/cryptobot/",
                data=webhook_body,
                content_type="application/json",
                HTTP_CRYPTO_PAY_API_SIGNATURE=valid_sig,
            )
            self.assertEqual(ok_resp.status_code, 200)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertTrue(DeliveryJob.objects.filter(order=order).exists())

    def test_ccpayment_direct_order_and_usd_wallet_topup_with_signed_webhook(self):
        def fake_ccp_http(*, host, method, path, headers, body_bytes=None):
            self.assertEqual(host, "ccpayment.com")
            req = json.loads(body_bytes.decode("utf-8"))
            if path == "/ccpayment/v2/createHostedPaymentOrder":
                m_id = req["merchantOrderId"]
                rec_id = "ccp_rec_ord_1" if m_id.startswith("ORD-") else "ccp_rec_top_1"
                return {
                    "code": 10000,
                    "msg": "success",
                    "data": {
                        "recordId": rec_id,
                        "paymentUrl": f"https://ccpayment.com/pay/{rec_id}",
                    },
                }
            if path == "/ccpayment/v2/getHostedPaymentOrderInfo":
                rec_id = req["recordId"]
                amt = "4.99" if rec_id == "ccp_rec_ord_1" else "12.50"
                return {
                    "code": 10000,
                    "msg": "success",
                    "data": {
                        "recordId": rec_id,
                        "merchantOrderId": req["merchantOrderId"],
                        "status": "Paid",
                        "productPrice": amt,
                        "txId": f"0xabc_{rec_id}",
                        "symbol": "USDT",
                        "chain": "TRC20",
                    },
                }
            raise AssertionError(f"Unexpected CCPayment path {path}")

        with patch("orders.crypto_gateways._https_crypto_request", side_effect=fake_ccp_http):
            # 1. Direct CCPayment order
            order, attempt, ord_url = start_crypto_order_checkout(
                customer=self.customer,
                plan_id=self.plan.pk,
                provider="ccpayment",
                quoted_usd_cents=499,
            )
            self.assertEqual(ord_url, "https://ccpayment.com/pay/ccp_rec_ord_1")

            # 2. CCPayment USD wallet top-up ($12.50 -> 1250 cents)
            topup, top_url = start_crypto_usd_wallet_topup(
                customer=self.customer,
                amount_usd="12.50",
                provider="ccpayment",
            )
            self.assertEqual(topup.credit_unit, USD_CENTS_UNIT)
            self.assertEqual(topup.credit_amount, Decimal(1250))
            self.assertEqual(top_url, "https://ccpayment.com/pay/ccp_rec_top_1")

            # Send CCPayment signed webhook for top-up
            ts = str(int(time.time()))
            wh_str = json.dumps({"type": "DirectOrder", "msg": {"recordId": "ccp_rec_top_1"}}, separators=(",", ":"))
            sig = build_ccpayment_v2_signature(
                app_id=self.ccp_app_id,
                app_secret=self.ccp_secret,
                timestamp=ts,
                body_str=wh_str,
            )
            resp = self.client.post(
                "/payments/webhook/ccpayment/",
                data=wh_str.encode("utf-8"),
                content_type="application/json",
                HTTP_APP_ID=self.ccp_app_id,
                HTTP_APP_TIMESTAMP=ts,
                HTTP_SIGN=sig,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"msg": "success"})

            # Verify ONLY USD wallet was credited ($12.50 = 1250 cents); Toman wallet is 0!
            self.assertEqual(confirmed_usd_cents_balance(self.customer.pk), 1250)
            self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(0))

            # Background auto-reconciliation settles the direct CCPayment order too!
            stats = reconcile_due_pending_web_transactions(now=order.reserved_until)
            self.assertEqual(stats["orders_confirmed"], 1)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)

        # Financial dashboard reports both crypto inflows and USD wallet liability cleanly
        rep = build_financial_dashboard_report(resolve_report_window(period="30d"))
        self.assertEqual(rep.confirmed_usd_orders_count, 1)
        self.assertEqual(rep.billed_order_sales_usd_cents, Decimal(499))
        self.assertEqual(rep.total_external_usd_inflow_cents, Decimal(1749))
        self.assertEqual(rep.wallet_liability_usd_cents, Decimal(1250))

    def test_disabling_crypto_gateways_from_panel_blocks_checkout_and_topup(self):
        toggle_gateway_flag("ccpayment_enabled")
        with self.assertRaises(ValidationError):
            start_crypto_order_checkout(
                customer=self.customer,
                plan_id=self.plan.pk,
                provider="ccpayment",
                quoted_usd_cents=499,
            )
        with self.assertRaises(ValidationError):
            start_crypto_usd_wallet_topup(
                customer=self.customer,
                amount_usd="10",
                provider="ccpayment",
            )
