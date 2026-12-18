from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import StorefrontSettings, TOMAN_UNIT
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import CreditEntry, Customer, PaymentGatewaySettings, WalletTopUp
from orders.wallet import confirmed_toman_balance
from orders.wallet_topups import (
    clean_topup_toman_amount,
    confirm_stars_wallet_topup,
    start_stars_wallet_topup,
    start_toman_wallet_topup,
    validate_stars_topup_pre_checkout,
)


@override_settings(
    SHOP_ENVIRONMENT="development",
    ALLOWED_HOSTS=["testserver", "127.0.0.1", "localhost", "pay.example.test"],
    PAYMENT_PUBLIC_BASE_URL="https://pay.example.test",
    TELEGRAM_BOT_USERNAME="AriotestAnti_bot",
)
class WalletTopUpEngineAndAdminTests(TransactionTestCase):
    def setUp(self):
        call_command("setup_shop_roles", stdout=StringIO())
        self.storefront = StorefrontSettings.objects.create(
            store_name="فروشگاه شارژ کیف‌پول",
            store_credit_enabled=True,
        )
        self.gateway_cfg = PaymentGatewaySettings.objects.create(
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=True,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            stars_enabled=True,
            toman_per_star=2000,
            public_base_url="https://pay.example.test",
        )
        self.customer = Customer.objects.create(telegram_id=612712812, display_name="کاربر کیف‌پول")

    def test_clean_topup_amount_parses_persian_digits_and_enforces_bounds(self):
        self.assertEqual(clean_topup_toman_amount("  ۱۲۵,۰۰۰ "), Decimal(125000))
        self.assertEqual(clean_topup_toman_amount("۵۰٬۰۰۰"), Decimal(50000))
        for invalid in ("9999", "0", "-50000", "50000001", "abc", ""):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                clean_topup_toman_amount(invalid)

    def test_toman_topup_zibal_and_zarinpal_browser_return_replay_and_mismatch_protection(self):
        callbacks = {"zibal_seq": 0, "zibal_amounts": []}

        def fake_post(host, path, payload):
            if host == "gateway.zibal.ir" and path == "/v1/request":
                callbacks["zibal_seq"] += 1
                callbacks["zibal_url"] = payload["callbackUrl"]
                callbacks["zibal_amounts"].append(payload["amount"])
                return {"result": 100, "trackId": 9876500 + callbacks["zibal_seq"]}
            if host == "gateway.zibal.ir" and path == "/v1/verify":
                return {"result": 100, "status": 1, "amount": 1_500_000, "refNumber": 777111}
            if host == "sandbox.zarinpal.com" and path == "/pg/v4/payment/request.json":
                callbacks["zarinpal_url"] = payload["callback_url"]
                self.assertEqual(payload["amount"], 2_000_000)  # 200,000 Toman -> 2,000,000 Rial
                return {"data": {"code": 100, "authority": "A00000000000000000000000000099991111"}}
            if host == "sandbox.zarinpal.com" and path == "/pg/v4/payment/verify.json":
                return {"data": {"code": 100, "ref_id": 888222}}
            raise AssertionError((host, path))

        with patch("orders.wallet_topups._https_json_post", side_effect=fake_post):
            # 1. Route first top-up to Zibal (and verify active link reuse on repeated tap).
            topup_zibal, url_zibal = start_toman_wallet_topup(
                customer=self.customer, amount=150000, selector=lambda items: items[0],
            )
            self.assertEqual(callbacks["zibal_amounts"], [1_500_000])
            self.assertEqual((topup_zibal.provider, url_zibal), ("zibal", "https://gateway.zibal.ir/start/9876501"))
            reused, reused_url = start_toman_wallet_topup(customer=self.customer, amount=150000)
            self.assertEqual((reused.pk, reused_url), (topup_zibal.pk, url_zibal))

            # Browser return settles and credits 150,000 Toman; replay does NOT double-credit.
            zibal_path = urlsplit(callbacks["zibal_url"]).path
            resp1 = self.client.get(zibal_path, {"trackId": "9876501"}, HTTP_HOST="pay.example.test")
            self.assertEqual(resp1.status_code, 200)
            self.assertContains(resp1, "کیف‌پول شما با موفقیت شارژ شد")
            self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(150000))

            resp_replay = self.client.get(zibal_path, {"trackId": "9876501"}, HTTP_HOST="pay.example.test")
            self.assertEqual(resp_replay.status_code, 200)
            self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(150000))
            self.assertEqual(CreditEntry.objects.filter(customer=self.customer).count(), 1)

            # 2. Route second top-up to Zarinpal.
            topup_zp, url_zp = start_toman_wallet_topup(
                customer=self.customer, amount=200000, selector=lambda items: items[1],
            )
            self.assertEqual(
                (topup_zp.provider, url_zp),
                ("zarinpal", "https://sandbox.zarinpal.com/pg/StartPay/A00000000000000000000000000099991111"),
            )
            zp_path = urlsplit(callbacks["zarinpal_url"]).path
            resp2 = self.client.get(
                zp_path,
                {"Authority": "A00000000000000000000000000099991111", "Status": "OK"},
                HTTP_HOST="pay.example.test",
            )
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(350000))

            # 3. Mismatched callback trackId flags REVIEW without crediting.
            topup_bad, _ = start_toman_wallet_topup(
                customer=self.customer, amount=50000, selector=lambda items: items[0],
            )
            bad_path = urlsplit(callbacks["zibal_url"]).path
            mismatch_resp = self.client.get(bad_path, {"trackId": "1112223"}, HTTP_HOST="pay.example.test")
            self.assertEqual(mismatch_resp.status_code, 400)
            topup_bad.refresh_from_db()
            self.assertEqual((topup_bad.status, topup_bad.reason), (WalletTopUp.Status.REVIEW, "callback_track_mismatch"))
            self.assertEqual(confirmed_toman_balance(self.customer.pk), Decimal(350000))

    def test_toman_topup_fails_over_when_primary_gateway_rejects_creation(self):
        def zibal_rejects_zarinpal_succeeds(host, path, payload):
            if host == "gateway.zibal.ir" and path == "/v1/request":
                return {"result": 102}  # Zibal merchant inactive rejection
            if host == "sandbox.zarinpal.com" and path == "/pg/v4/payment/request.json":
                return {"data": {"code": 100, "authority": "A00000000000000000000000000033334444"}}
            raise AssertionError((host, path))

        with patch("orders.wallet_topups._https_json_post", side_effect=zibal_rejects_zarinpal_succeeds):
            topup, url = start_toman_wallet_topup(
                customer=self.customer, amount=100000, selector=lambda items: items[0],
            )
            self.assertEqual(topup.provider, "zarinpal")
            self.assertIn("StartPay/A00000000000000000000000000033334444", url)
            self.assertEqual(
                WalletTopUp.objects.filter(customer=self.customer, provider="zibal", status=WalletTopUp.Status.FAILED).count(),
                1,
            )

    def test_stars_wallet_topup_precheckout_confirmation_replay_and_mismatch(self):
        bot_id = 777888999
        topup, payload = start_stars_wallet_topup(bot_id=bot_id, customer=self.customer, amount=100000)
        self.assertEqual((topup.expected_amount, topup.expected_unit), (Decimal(50), "XTR"))

        # Valid pre-checkout succeeds; wrong amount or wrong user fails.
        ok, err = validate_stars_topup_pre_checkout(
            bot_id=bot_id,
            telegram_user_id=self.customer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=50,
        )
        self.assertTrue(ok, err)
        bad_ok, _ = validate_stars_topup_pre_checkout(
            bot_id=bot_id,
            telegram_user_id=self.customer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=49,
        )
        self.assertFalse(bad_ok)

        # Successful payment credits 100,000 Toman atomically; replay is idempotent.
        settled, balance = confirm_stars_wallet_topup(
            bot_id=bot_id,
            telegram_user_id=self.customer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=50,
            telegram_payment_charge_id="stars_topup_charge_01",
            provider_payment_charge_id="prov_01",
        )
        self.assertEqual((settled.status, balance), (WalletTopUp.Status.CONFIRMED, Decimal(100000)))
        self.assertEqual(settled.credit_entry.amount, Decimal(100000))
        self.assertEqual(settled.credit_entry.unit, TOMAN_UNIT)

        replay, balance2 = confirm_stars_wallet_topup(
            bot_id=bot_id,
            telegram_user_id=self.customer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=50,
            telegram_payment_charge_id="stars_topup_charge_01",
        )
        self.assertEqual((replay.pk, balance2), (settled.pk, Decimal(100000)))
        self.assertEqual(CreditEntry.objects.filter(customer=self.customer).count(), 1)

    def test_wallet_topup_admin_permissions_and_links(self):
        topup, payload = start_stars_wallet_topup(bot_id=123, customer=self.customer, amount=60000)
        confirm_stars_wallet_topup(
            bot_id=123,
            telegram_user_id=self.customer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=30,
            telegram_payment_charge_id="admin_check_charge_1",
        )
        changelist = reverse("admin:orders_wallettopup_changelist")
        detail = reverse("admin:orders_wallettopup_change", args=[topup.pk])

        for idx, (role, expect_ok) in enumerate(((SUPPORT, False), (CATALOG, False), (OPERATIONS, True))):
            staff = get_user_model().objects.create_user(username=f"topup-staff-{idx}", is_staff=True)
            staff.groups.add(Group.objects.get(name=role))
            self.client.force_login(staff)
            r_list = self.client.get(changelist)
            if expect_ok:
                self.assertEqual(r_list.status_code, 200)
                self.assertContains(r_list, topup.number)
                r_detail = self.client.get(detail)
                self.assertEqual(r_detail.status_code, 200)
                self.assertContains(r_detail, "گردش #")
            else:
                self.assertEqual(r_list.status_code, 403)
