"""Domain, accounting CSV, encrypted backup, warranty replacement, renewal, and Shaparak auto-reconcile tests."""

import base64
from datetime import timedelta
from decimal import Decimal
import gzip
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings, TOMAN_UNIT
from catalog.stock import create_stock_unit
from orders.auto_reconcile import (
    auto_reconcile_order_if_needed,
    auto_reconcile_topup_if_needed,
    reconcile_due_pending_web_transactions,
)
from orders.backups import build_backup_archive_bundle, decrypt_backup_bytes
from orders.csv_exports import sanitize_csv_cell
from orders.delivery import claim_delivery, load_delivery
from orders.gateways import start_toman_gateway_checkout
from orders.models import (
    AdminAlertSettings,
    CreditEntry,
    Customer,
    CustomerNotification,
    DeliveryJob,
    Order,
    OrderSettlement,
    PaymentAttempt,
    PaymentGatewaySettings,
    PaymentReceipt,
    SupportTicket,
    WalletTopUp,
    WarrantyReplacement,
)
from orders.renewals import (
    enqueue_due_subscription_renewal_reminders,
    prepare_renewal_coupon_for_order,
)
from orders.reservations import expire_due_reservations
from orders.support import create_support_ticket
from orders.wallet import adjust_customer_credit, confirmed_toman_balance
from orders.wallet_topups import has_applied_topup_credit, start_toman_wallet_topup
from orders.warranty import issue_warranty_stock_replacement


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"k" * 32).decode("ascii")
OTHER_STOCK_KEY = base64.urlsafe_b64encode(b"z" * 32).decode("ascii")


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    ALLOWED_HOSTS=["pay.example.test", "testserver", "127.0.0.1", "localhost"],
    BOT_ADMIN_IDS=frozenset({955500001}),
)
class ShaparakAutoReconcileTests(TransactionTestCase):
    def setUp(self):
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه تست استعلام خودکار",
            store_credit_enabled=True,
            forced_join_enabled=False,
        )
        self.gw_settings = PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=False,
            zarinpal_enabled=True,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            public_base_url="https://pay.example.test",
            auto_reconcile_enabled=True,
        )
        cat = Category.objects.create(name="اشتراک هوش مصنوعی", slug="auto-rec-cat")
        prod = Product.objects.create(category=cat, name="اکانت چت‌جی‌پی‌تی پلاس", slug="auto-rec-prod")
        self.plan = ProductPlan.objects.create(
            product=prod,
            name="یک‌ماهه",
            duration_days=30,
            price=Decimal("250000"),
        )
        self.unit = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.TEXT, payload="GPT-LOGIN:pass-001")
        self.buyer = Customer.objects.create(telegram_id=855500001, display_name="خریدار شاپرک", username="shaparak_u")

    def test_unpaid_zarinpal_probe_keeps_checkout_link_alive_and_paid_probe_rescues_before_expiry(self):
        # 1. Create Zarinpal web order checkout
        with patch(
            "orders.gateways._https_json_post",
            return_value={"data": {"code": 100, "authority": "A00000000000000000000000000012345678"}},
        ):
            order, attempt, url = start_toman_gateway_checkout(
                customer=self.buyer,
                plan_id=self.plan.pk,
                quoted_price=self.plan.price,
            )
        self.assertIn("StartPay/A00000000000000000000000000012345678", url)

        # 2. Buyer hasn't paid yet (Zarinpal verify returns -51); auto_reconcile must NOT kill the active attempt!
        with patch(
            "orders.gateways._https_json_post",
            return_value={"data": [], "errors": {"code": -51, "message": "Session is not active paid try"}},
        ):
            still_pending = auto_reconcile_order_if_needed(order.pk)
        self.assertEqual(still_pending.status, Order.Status.PENDING)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)

        # 3. Buyer pays on Shaparak and closes their browser tab (order placed >= 15s ago, reservation still active)!
        Order.objects.filter(pk=order.pk).update(placed_at=timezone.now() - timedelta(seconds=45))

        # 4. When auto_reconcile_enabled is toggled OFF, zero gateway inquiries happen!
        PaymentGatewaySettings.objects.filter(pk=1).update(auto_reconcile_enabled=False)
        with patch("orders.gateways._https_json_post") as no_call_mock:
            stats_off = reconcile_due_pending_web_transactions()
            self.assertEqual(stats_off["orders_checked"], 0)
            no_call_mock.assert_not_called()

        # 5. Re-enable auto_reconcile_enabled -> background sweep automatically reconciles & confirms the paid order!
        PaymentGatewaySettings.objects.filter(pk=1).update(auto_reconcile_enabled=True)
        with patch(
            "orders.gateways._https_json_post",
            return_value={"data": {"code": 100, "ref_id": 987654321}},
        ):
            stats_on = reconcile_due_pending_web_transactions()
        self.assertEqual((stats_on["orders_checked"], stats_on["orders_confirmed"]), (1, 1))

        # Running expire_due_reservations afterwards expires 0 orders because it was rescued!
        self.assertEqual(expire_due_reservations(), (0, 0))
        order.refresh_from_db()
        self.unit.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(self.unit.status, StockUnit.Status.SOLD)
        self.assertTrue(OrderSettlement.objects.filter(order=order, amount=Decimal("250000")).exists())
        self.assertTrue(DeliveryJob.objects.filter(order=order, status=DeliveryJob.Status.PENDING).exists())

    def test_closed_tab_wallet_topup_is_rescued_by_auto_reconcile(self):
        PaymentGatewaySettings.objects.filter(pk=1).update(
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
        )
        with patch(
            "orders.wallet_topups._https_json_post",
            return_value={"result": 100, "trackId": 77889900},
        ):
            topup, url = start_toman_wallet_topup(customer=self.buyer, amount=Decimal("120000"))
        self.assertIn("77889900", url)

        # Unpaid Zibal 202 keeps topup PENDING
        with patch("orders.wallet_topups._https_json_post", return_value={"result": 202}):
            unchanged = auto_reconcile_topup_if_needed(topup.pk)
        self.assertEqual(unchanged.status, WalletTopUp.Status.PENDING)
        self.assertFalse(has_applied_topup_credit(unchanged))

        # Buyer pays on Zibal (1,200,000 Rials = 120,000 Toman) and closes browser tab
        with patch(
            "orders.wallet_topups._https_json_post",
            return_value={
                "result": 100,
                "status": 1,
                "trackId": 77889900,
                "orderId": f"W-{topup.number}",
                "amount": 1200000,
                "refNumber": "445566",
            },
        ):
            rescued = auto_reconcile_topup_if_needed(topup.pk)
        self.assertTrue(has_applied_topup_credit(rescued))
        self.assertEqual(confirmed_toman_balance(self.buyer.pk), Decimal("120000"))


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({955500001}),
)
class RenewalWarrantyCsvAndBackupTests(TestCase):
    def setUp(self):
        self.storefront = StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه حرفه‌ای تست نهایی",
            store_credit_enabled=True,
            support_tickets_enabled=True,
            forced_join_enabled=False,
            renewal_reminders_enabled=False,
            renewal_days_before=3,
            renewal_notify_on_expiry_day=True,
            renewal_purchase_button_enabled=False,
            renewal_discount_percent=15,
            warranty_claims_enabled=True,
            warranty_auto_replace_enabled=True,
            web_csv_export_enabled=True,
        )
        AdminAlertSettings.objects.create(
            pk=1,
            enabled=False,
            auto_backup_enabled=True,
            auto_backup_interval_hours=24,
            backup_encrypt_archive=True,
            auto_health_report_enabled=True,
        )
        cat = Category.objects.create(name="سرویس‌های اشتراکی", slug="comm-cat")
        prod = Product.objects.create(category=cat, name="اکانت اسپاتیفای پریمیوم", slug="comm-prod")
        self.plan = ProductPlan.objects.create(
            product=prod,
            name="۳۰ روزه",
            duration_days=30,
            price=Decimal("200000"),
        )
        self.u1 = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.TEXT, payload="SPOT-FAULTY-SECRET-111")
        self.u2 = create_stock_unit(plan=self.plan, kind=StockUnit.Kind.TEXT, payload="SPOT-HEALTHY-REPLACEMENT-222")

        self.customer = Customer.objects.create(
            telegram_id=855500010,
            display_name="=CMD|' /C calc'!A0 علی رضایی",
            username="ali_rezaei",
            verified_phone_number="+989121234567",
        )
        User = get_user_model()
        self.admin_user = User.objects.create_superuser("boss_admin", "boss@example.com", "StrongPass!123")

    def _create_confirmed_stock_order(self, *, number: str, placed_at, unit: StockUnit | None = None) -> Order:
        order = Order.objects.create(
            customer=self.customer,
            plan=self.plan,
            number=number,
            product_name=self.plan.product.name,
            plan_name=self.plan.name,
            duration_days=self.plan.duration_days,
            quantity=1,
            unit_price_snapshot=self.plan.price,
            amount=self.plan.price,
            unit=TOMAN_UNIT,
            status=Order.Status.CONFIRMED,
            attempt_key=f"test-ord-{number}",
            reserved_until=placed_at + timedelta(minutes=15),
        )
        Order.objects.filter(pk=order.pk).update(placed_at=placed_at)
        order.refresh_from_db()
        OrderSettlement.objects.create(
            order=order,
            reference=f"settle-{number}",
            settled_at=placed_at,
            amount=order.amount,
        )
        PaymentReceipt.objects.create(
            order=order,
            reported_customer_id=self.customer.pk,
            reference=f"wallet-order:{order.number}",
            amount=order.amount,
            unit=order.unit,
            settled_amount=order.amount,
            settled_unit=order.unit,
            settled_at=placed_at,
            outcome=PaymentReceipt.Outcome.APPLIED,
        )
        if unit is not None:
            unit.status = StockUnit.Status.SOLD
            unit.order = order
            unit.save(update_fields=["status", "order"])
            DeliveryJob.objects.create(
                order=order,
                status=DeliveryJob.Status.DELIVERED,
                attempts=1,
                delivered_at=placed_at,
                telegram_message_id=501,
            )
        return order

    def test_renewal_reminders_respect_admin_toggle_deduplicate_and_skip_already_renewed_orders(self):
        now = timezone.now()
        # Order expiring in 2 days (within renewal_days_before=3)
        expiring_soon_order = self._create_confirmed_stock_order(
            number="ORD-SOON-01",
            placed_at=now - timedelta(days=28),
        )
        # Order expired 5 hours ago (within 48h expiry-day window)
        expired_today_order = self._create_confirmed_stock_order(
            number="ORD-EXPTODAY-02",
            placed_at=now - timedelta(days=30, hours=5),
        )
        #WAIT: expired_today_order has a newer order (expiring_soon_order) on the same plan for self.customer!
        # Let's create a second customer for expired_today_order so both cases are tested independently AND
        # we ALSO prove that having a newer order on the same plan suppresses stale reminders!
        second_customer = Customer.objects.create(telegram_id=855500011, display_name="مریم محمدی")
        Order.objects.filter(pk=expired_today_order.pk).update(customer=second_customer)

        # Older order for self.customer that WAS already renewed by expiring_soon_order -> MUST BE SKIPPED!
        already_renewed_old = self._create_confirmed_stock_order(
            number="ORD-OLD-RENEWED",
            placed_at=now - timedelta(days=30, hours=3),
        )

        # 1. While renewal_reminders_enabled=False -> 0 reminders enqueued!
        res_disabled = enqueue_due_subscription_renewal_reminders(now=now)
        self.assertEqual((res_disabled["soon_enqueued"], res_disabled["expired_enqueued"]), (0, 0))
        self.assertEqual(CustomerNotification.objects.count(), 0)

        # 2. Admin enables renewal_reminders_enabled=True -> exactly 1 soon + 1 expired enqueued, skipping already_renewed_old!
        StorefrontSettings.objects.filter(pk=1).update(renewal_reminders_enabled=True)
        res_enabled = enqueue_due_subscription_renewal_reminders(now=now)
        self.assertEqual((res_enabled["soon_enqueued"], res_enabled["expired_enqueued"]), (1, 1))
        self.assertTrue(
            CustomerNotification.objects.filter(
                order=expiring_soon_order,
                kind=CustomerNotification.Kind.SUBSCRIPTION_EXPIRY_SOON,
            ).exists()
        )
        self.assertTrue(
            CustomerNotification.objects.filter(
                order=expired_today_order,
                kind=CustomerNotification.Kind.SUBSCRIPTION_EXPIRED,
            ).exists()
        )
        self.assertFalse(CustomerNotification.objects.filter(order=already_renewed_old).exists())

        # 3. Running again is 100% idempotent (0 duplicate reminders)!
        res_dup = enqueue_due_subscription_renewal_reminders(now=now)
        self.assertEqual((res_dup["soon_enqueued"], res_dup["expired_enqueued"]), (0, 0))

        # 4. Mint single-use renewal coupon (15%) for expiring_soon_order, whereas already_renewed_old gets None!
        self.assertIsNone(prepare_renewal_coupon_for_order(already_renewed_old, discount_percent=15, now=now))
        coupon = prepare_renewal_coupon_for_order(expiring_soon_order, discount_percent=15, now=now)
        self.assertIsNotNone(coupon)
        self.assertEqual((coupon.code, int(coupon.value), coupon.allowed_customer_id, coupon.plan_id), (
            f"RENEW-{expiring_soon_order.pk}",
            15,
            self.customer.pk,
            self.plan.pk,
        ))

    def test_one_click_warranty_replacement_swaps_stock_without_double_counting_revenue_and_works_in_web_admin(self):
        now = timezone.now()
        order = self._create_confirmed_stock_order(
            number="ORD-WAR-100",
            placed_at=now - timedelta(days=5),
            unit=self.u1,
        )
        ticket, _ = create_support_ticket(
            customer=self.customer,
            body="رمز اکانت کار نمی‌کند، لطفاً گارانتی را اعمال کنید.",
            category=SupportTicket.Category.ORDER,
            order=order,
            subject=f"🛡️ درخواست گارانتی سفارش {order.number}",
        )

        # 1. When warranty_auto_replace_enabled=False -> blocked cleanly!
        StorefrontSettings.objects.filter(pk=1).update(warranty_auto_replace_enabled=False)
        with self.assertRaises(ValidationError):
            issue_warranty_stock_replacement(order_id=order.pk, ticket_id=ticket.pk, actor_staff=self.admin_user)

        # 2. Re-enable and execute via Django Web Admin SupportTicket reply view (action="warranty_replace")!
        StorefrontSettings.objects.filter(pk=1).update(warranty_auto_replace_enabled=True)
        self.client.force_login(self.admin_user)
        ticket_change_url = reverse("admin:orders_supportticket_change", args=[ticket.pk])
        get_resp = self.client.get(ticket_change_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "گارانتی سفارش ORD-WAR-100")
        reply_token = get_resp.context["reply_token"]

        post_resp = self.client.post(
            reverse("admin:orders_supportticket_reply", args=[ticket.pk]),
            {
                "reply_token": reply_token,
                "action": "warranty_replace",
                "warranty_note": "اکانت جدید تست‌شده خدمت شما ارسال شد",
            },
        )
        self.assertEqual(post_resp.status_code, 302)

        # Verify atomic stock swap, audit record, unchanged financial settlement, and re-queued delivery payload!
        self.u1.refresh_from_db()
        self.u2.refresh_from_db()
        self.assertEqual((self.u1.status, self.u1.order_id), (StockUnit.Status.ARCHIVED, None))
        self.assertEqual((self.u2.status, self.u2.order_id), (StockUnit.Status.SOLD, order.pk))

        rep = WarrantyReplacement.objects.get(order=order)
        self.assertEqual((rep.replaced_stock_unit_id, rep.replacement_stock_unit_id, rep.ticket_id), (
            self.u1.pk,
            self.u2.pk,
            ticket.pk,
        ))
        self.assertEqual(OrderSettlement.objects.filter(order=order).count(), 1)
        self.assertEqual(OrderSettlement.objects.get(order=order).amount, Decimal("200000"))

        # Delivery worker now loads the NEW healthy credential (never the archived faulty one)!
        lease = claim_delivery()
        self.assertIsNotNone(lease)
        delivery_data = load_delivery(lease)
        self.assertEqual(delivery_data.payload, "SPOT-HEALTHY-REPLACEMENT-222")
        self.assertNotIn("SPOT-FAULTY-SECRET-111", delivery_data.payload)

    def test_accounting_csv_exports_sanitize_formulas_exclude_secrets_and_respect_toggle(self):
        self._create_confirmed_stock_order(
            number="ORD-CSV-777",
            placed_at=timezone.now(),
            unit=self.u1,
        )
        adjust_customer_credit(
            customer=self.customer,
            amount=Decimal("50000"),
            note="+SUM(1,2) شارژ دستی حسابداری",
            reference="csv-test-credit-1",
            actor=self.admin_user,
        )
        adjust_customer_credit(
            customer=self.customer,
            amount=Decimal("-15000"),
            note="-cmd|' /C notepad' کسر آزمایشی",
            reference="csv-test-credit-2",
            actor=self.admin_user,
        )
        WalletTopUp.objects.create(
            customer=self.customer,
            number="TOP-CSV-999",
            credit_amount=Decimal("75000"),
            channel=PaymentAttempt.Channel.WEB,
            provider="zibal",
            environment="sandbox",
            merchant_account="zibal-sandbox",
            expected_amount=Decimal("750000"),
            expected_unit="ریال",
            status=WalletTopUp.Status.CONFIRMED,
        )

        # Direct unit checks on sanitize_csv_cell
        self.assertEqual(sanitize_csv_cell("=1+1"), "'=1+1")
        self.assertEqual(sanitize_csv_cell("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(sanitize_csv_cell("-cmd|x"), "'-cmd|x")
        self.assertEqual(sanitize_csv_cell(-15000), "-15000")

        self.client.force_login(self.admin_user)
        orders_csv = self.client.get(reverse("admin:orders_order_export_csv"))
        ledger_csv = self.client.get(reverse("admin:orders_creditentry_export_csv"))
        topups_csv = self.client.get(reverse("admin:orders_wallettopup_export_csv"))

        for resp in (orders_csv, ledger_csv, topups_csv):
            self.assertEqual(resp.status_code, 200)
            body = resp.content.decode("utf-8")
            self.assertTrue(body.startswith("\ufeff"))
            # NEVER leaks plaintext or ciphertext stock credentials!
            self.assertNotIn("SPOT-FAULTY-SECRET-111", body)
            self.assertNotIn("SPOT-HEALTHY-REPLACEMENT-222", body)
            self.assertNotIn(self.u1.ciphertext, body)

        orders_body = orders_csv.content.decode("utf-8")
        self.assertIn("ORD-CSV-777", orders_body)
        self.assertIn("'=CMD|' /C calc'!A0 علی رضایی", orders_body)

        ledger_body = ledger_csv.content.decode("utf-8")
        self.assertIn("'+SUM(1,2) شارژ دستی حسابداری", ledger_body)
        self.assertIn("-15000", ledger_body)

        topups_body = topups_csv.content.decode("utf-8")
        self.assertIn("TOP-CSV-999", topups_body)

        # When admin turns web_csv_export_enabled OFF -> toolbar button hides & CSV URLs return 403!
        StorefrontSettings.objects.filter(pk=1).update(web_csv_export_enabled=False)
        changelist_resp = self.client.get(reverse("admin:orders_order_changelist"))
        self.assertNotContains(changelist_resp, "دانلود خروجی CSV حسابداری")
        self.assertEqual(self.client.get(reverse("admin:orders_order_export_csv")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:orders_creditentry_export_csv")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:orders_wallettopup_export_csv")).status_code, 403)

    def test_encrypted_backup_archive_and_cli_decrypt_roundtrip_without_leaking_master_key(self):
        tmp_dir = Path(tempfile.mkdtemp(prefix="shop_bak_test_"))
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

        enc_file = tmp_dir / "test-backup.json.gz.enc"
        dec_file = tmp_dir / "restored.json"

        call_command("send_telegram_backup", output=str(enc_file))
        self.assertTrue(enc_file.is_file())
        raw_enc = enc_file.read_bytes()
        self.assertTrue(raw_enc.startswith(b"AGYBAK1\n"))
        # Encrypted archive is opaque binary/Fernet token — plaintext product name is NOT readable in raw bytes!
        self.assertNotIn("اکانت اسپاتیفای پریمیوم".encode("utf-8"), raw_enc)
        self.assertNotIn(TEST_STOCK_KEY.encode("utf-8"), raw_enc)

        # Wrong STOCK_MASTER_KEY refuses decryption!
        with override_settings(STOCK_MASTER_KEY=OTHER_STOCK_KEY):
            with self.assertRaises(CommandError):
                call_command("decrypt_backup", str(enc_file), output=str(dec_file))

        # Correct STOCK_MASTER_KEY decrypts and verifies JSON archive cleanly!
        call_command("decrypt_backup", str(enc_file), output=str(dec_file))
        restored_data = json.loads(dec_file.read_text(encoding="utf-8"))
        self.assertEqual(restored_data["format"], "agy-digital-shop-backup-v1")
        self.assertGreater(restored_data["total_records"], 0)
        # Even inside decrypted JSON, StockUnit payloads remain Fernet-encrypted ciphertexts and STOCK_MASTER_KEY is absent!
        raw_restored_text = dec_file.read_text(encoding="utf-8")
        self.assertNotIn("SPOT-FAULTY-SECRET-111", raw_restored_text)
        self.assertNotIn(TEST_STOCK_KEY, raw_restored_text)

        # Direct bundle builder check
        bundle = build_backup_archive_bundle(encrypt=True, include_health=True)
        self.assertTrue(bundle.is_encrypted)
        self.assertIn("وضعیت سلامت فروشگاه", bundle.caption_text)
        plain_gz = decrypt_backup_bytes(bundle.payload_bytes)
        parsed = json.loads(gzip.decompress(plain_gz).decode("utf-8"))
        self.assertEqual(parsed["total_records"], bundle.records_count)
