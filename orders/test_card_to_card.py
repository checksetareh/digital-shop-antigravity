"""Domain & Django Admin tests for Card-to-Card (کارت‌به‌کارت) rotation, daily limits, stock freezing, and 1-click review."""

import base64
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings, TOMAN_UNIT
from catalog.stock import create_stock_unit
from orders.card_to_card import (
    approve_card_to_card_submission,
    archive_destination_bank_card,
    cancel_awaiting_c2c_submission,
    create_destination_bank_card,
    reject_card_to_card_submission,
    restore_destination_bank_card,
    select_destination_card_for_amount,
    start_order_card_to_card_checkout,
    start_topup_card_to_card_checkout,
    submit_card_to_card_receipt,
)
from orders.management.commands.setup_shop_roles import OPERATIONS, SUPPORT
from orders.models import (
    CardToCardSubmission,
    CreditEntry,
    Customer,
    CustomerNotification,
    DeliveryJob,
    DestinationBankCard,
    Order,
    PaymentAttempt,
    PaymentGatewaySettings,
    PaymentReceipt,
    WalletTopUp,
)
from orders.reporting import build_financial_dashboard_report, resolve_report_window
from orders.reservations import expire_due_reservations
from orders.selectors import financial_review_order_ids
from orders.wallet import confirmed_toman_balance
from orders.wallet_topups import can_topup_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"c" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class CardToCardDomainAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        StorefrontSettings.objects.create(
            store_name="فروشگاه تست کارت‌به‌کارت",
            store_credit_enabled=True,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3, 5, 10",
            bulk_max_quantity=50,
        )
        PaymentGatewaySettings.objects.create(
            zibal_enabled=False,
            zarinpal_enabled=False,
            stars_enabled=False,
            card_to_card_enabled=True,
            card_to_card_rotation_mode=PaymentGatewaySettings.CardRotationMode.ROUND_ROBIN,
            card_to_card_instructions="لطفاً فقط از کارت بانکی به نام خودتان واریز فرمایید.",
        )

        cat = Category.objects.create(name="اشتراک ویژه", slug="c2c-cat")
        cls.prod = Product.objects.create(category=cat, name="اکانت چت‌جی‌پی‌تی پلاس", slug="c2c-gpt")
        cls.plan = ProductPlan.objects.create(
            product=cls.prod,
            name="ماهانه",
            price=Decimal(200_000),
            duration_days=30,
        )
        for idx in range(1, 8):
            create_stock_unit(plan=cls.plan, kind=StockUnit.Kind.CODE, payload=f"C2C-STOCK-{idx:02d}")

        cls.buyer = Customer.objects.create(telegram_id=777111222, display_name="مشتری کارت‌به‌کارت", username="c2c_buyer")

        cls.ops_user = get_user_model().objects.create_user(username="c2c-ops", password="pw", is_staff=True)
        cls.ops_user.groups.add(Group.objects.get(name=OPERATIONS))

        cls.sup_user = get_user_model().objects.create_user(username="c2c-sup", password="pw", is_staff=True)
        cls.sup_user.groups.add(Group.objects.get(name=SUPPORT))

    def test_card_normalization_round_robin_daily_cap_overflow_and_archive_snapshot_immutability(self):
        c1 = create_destination_bank_card(
            card_number="۶۱۰۴-۳۳۷۸-۱۱۱۱-۲۲۲۲",
            bank_name="بانک ملت",
            holder_name="علی رضایی",
            daily_limit_toman="500,000",
            sheba_number="۱۲۰۱۲۰۰۰۰۰۰۰۰۰۱۲۳۴۵۶۷۸۹۰",
            sort_order=1,
        )
        c2 = create_destination_bank_card(
            card_number="6219 8610 3333 4444",
            bank_name="بانک سامان",
            holder_name="سارا محمدی",
            daily_limit_toman=600_000,
            sort_order=2,
        )
        self.assertEqual(c1.card_number, "6104337811112222")
        self.assertEqual(c1.formatted_card_number, "6104-3378-1111-2222")
        self.assertEqual(c1.sheba_number, "IR120120000000001234567890")

        # Round-Robin alternates deterministically between c1 and c2:
        picked_1 = select_destination_card_for_amount(200_000, rotation_mode="round_robin")
        picked_2 = select_destination_card_for_amount(200_000, rotation_mode="round_robin")
        picked_3 = select_destination_card_for_amount(200_000, rotation_mode="round_robin")
        self.assertEqual([picked_1.pk, picked_2.pk, picked_3.pk], [c1.pk, c2.pk, c1.pk])

        # Switch to PRIORITY mode and submit 400k on c1 (remaining capacity on c1 becomes 100k < 200k):
        PaymentGatewaySettings.objects.filter(pk=1).update(
            card_to_card_rotation_mode=PaymentGatewaySettings.CardRotationMode.PRIORITY
        )
        sub1 = start_topup_card_to_card_checkout(customer=self.buyer, amount=400_000)
        self.assertEqual(sub1.destination_card_id, c1.pk)
        submit_card_to_card_receipt(customer=self.buyer, submission_id=sub1.pk, tracking_code="TRK-400K-1")

        # Next 200k request automatically overflows from c1 (100k left) to c2 (600k left)!
        sub2 = start_order_card_to_card_checkout(customer=self.buyer, plan_id=self.plan.pk, quoted_price=200_000)
        self.assertEqual(sub2.destination_card_id, c2.pk)
        submit_card_to_card_receipt(customer=self.buyer, submission_id=sub2.pk, photo_file_id="AgACAgQAAxkB_PHOTO_1")

        # Requesting 500k now exceeds BOTH c1 (100k left) and c2 (400k left) -> rejected cleanly without leaking stock!
        avail_before = StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count()
        with self.assertRaises(ValidationError) as ctx:
            start_order_card_to_card_checkout(
                customer=self.buyer,
                plan_id=self.plan.pk,
                quoted_price=200_000,
                quantity=3,  # 600,000 Toman
            )
        self.assertIn("ظرفیت دریافت روزانه", " ".join(ctx.exception.messages))
        self.assertEqual(
            StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(),
            avail_before,
        )

        # Archive & mutate c1 -> historical snapshot on sub1 stays immutable, and restore brings c1 back!
        archive_destination_bank_card(c1.pk)
        self.assertFalse(DestinationBankCard.objects.active().filter(pk=c1.pk).exists())
        c1.holder_name = "نام جدید ویرایش‌شده"
        c1.save(update_fields=["holder_name"])
        sub1.refresh_from_db()
        self.assertEqual(sub1.holder_name_snapshot, "علی رضایی")
        self.assertEqual(sub1.card_number_snapshot, "6104337811112222")

        restored = restore_destination_bank_card(c1.pk)
        self.assertTrue(restored.is_active)
        self.assertIsNone(restored.archived_at)

    def test_order_c2c_freezes_stock_on_receipt_submit_and_settles_on_late_approve_plus_financial_report(self):
        create_destination_bank_card(
            card_number="6104337855556666",
            bank_name="بانک ملت",
            holder_name="فروشگاه مرکزی",
            daily_limit_toman=0,
        )

        # 1. Abandoned AWAITING_RECEIPT reservation expires normally when reserved_until passes:
        abandoned = start_order_card_to_card_checkout(customer=self.buyer, plan_id=self.plan.pk, quoted_price=200_000)
        Order.objects.filter(pk=abandoned.order_id).update(reserved_until=timezone.now() - timedelta(minutes=2))
        expired_cnt, _ = expire_due_reservations()
        self.assertEqual(expired_cnt, 1)
        abandoned.order.refresh_from_db()
        self.assertEqual(abandoned.order.status, Order.Status.EXPIRED)

        # 2. Bulk 3x order where buyer uploads receipt -> stock is frozen even after reserved_until passes!
        sub = start_order_card_to_card_checkout(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=200_000,
            quantity=3,
        )
        self.assertEqual(sub.amount_toman, Decimal(600_000))
        self.assertEqual(StockUnit.objects.filter(order=sub.order, status=StockUnit.Status.RESERVED).count(), 3)

        sub = submit_card_to_card_receipt(
            customer=self.buyer,
            submission_id=sub.pk,
            tracking_code="۹۹۸۸۷۷۶۶۵۵",
            photo_file_id="AgACAgQAAxkB_BULK_RECEIPT",
            customer_note="واریز از همراه بانک ملت",
        )
        self.assertEqual(sub.status, CardToCardSubmission.Status.PENDING_REVIEW)
        self.assertEqual(sub.tracking_code, "9988776655")
        sub.order.refresh_from_db()
        self.assertTrue(sub.order.payment_unknown)
        # Pending C2C receipt must NOT pollute gateway discrepancy financial_review_order_ids!
        self.assertNotIn(sub.order_id, list(financial_review_order_ids()))

        # Simulate 4 hours passing before operator wakes up and clicks Approve:
        Order.objects.filter(pk=sub.order_id).update(reserved_until=timezone.now() - timedelta(hours=4))
        expired_cnt_2, _ = expire_due_reservations()
        self.assertEqual(expired_cnt_2, 0)
        self.assertEqual(StockUnit.objects.filter(order=sub.order, status=StockUnit.Status.RESERVED).count(), 3)

        res1 = approve_card_to_card_submission(submission_id=sub.pk, actor_telegram_id=900100)
        self.assertTrue(res1.changed)
        # Second concurrent click is idempotent:
        res2 = approve_card_to_card_submission(submission_id=sub.pk, actor_telegram_id=900100)
        self.assertFalse(res2.changed)

        sub.order.refresh_from_db()
        self.assertEqual(sub.order.status, Order.Status.CONFIRMED)
        self.assertFalse(sub.order.payment_unknown)
        self.assertEqual(StockUnit.objects.filter(order=sub.order, status=StockUnit.Status.SOLD).count(), 3)
        self.assertTrue(DeliveryJob.objects.filter(order=sub.order).exists())
        self.assertTrue(
            PaymentReceipt.objects.filter(
                order=sub.order,
                provider="card_to_card",
                outcome=PaymentReceipt.Outcome.APPLIED,
                amount=Decimal(600_000),
            ).exists()
        )
        self.assertTrue(
            CustomerNotification.objects.filter(
                customer=self.buyer,
                kind=CustomerNotification.Kind.C2C_APPROVED,
                order=sub.order,
            ).exists()
        )

        # Verify Financial Reporting Dashboard includes C2C direct inflow & sales_by_method:
        rep = build_financial_dashboard_report(resolve_report_window(period="today"))
        self.assertEqual(rep.billed_order_sales_toman, Decimal(600_000))
        self.assertEqual(rep.total_external_toman_inflow, Decimal(600_000))
        gw_c2c = next(g for g in rep.gateway_inflows if g.provider == "card_to_card")
        self.assertEqual((gw_c2c.direct_orders_count, gw_c2c.total_toman), (1, Decimal(600_000)))
        sm_c2c = next(m for m in rep.sales_by_method if m.key == "card_to_card")
        self.assertEqual((sm_c2c.orders_count, sm_c2c.order_toman), (1, Decimal(600_000)))

    def test_order_rejection_and_buyer_cancel_immediately_release_reserved_stock(self):
        create_destination_bank_card(
            card_number="6037997100001111",
            bank_name="بانک ملی",
            holder_name="فروشگاه دیجیتال",
        )
        avail_start = StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count()

        # Buyer cancels before uploading receipt:
        sub_cancel = start_order_card_to_card_checkout(customer=self.buyer, plan_id=self.plan.pk, quoted_price=200_000)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), avail_start - 1)
        cancel_awaiting_c2c_submission(customer=self.buyer, submission_id=sub_cancel.pk)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), avail_start)

        # Buyer submits receipt, operator rejects with reason -> stock immediately freed & buyer notified:
        sub_rej = start_order_card_to_card_checkout(customer=self.buyer, plan_id=self.plan.pk, quoted_price=200_000)
        submit_card_to_card_receipt(customer=self.buyer, submission_id=sub_rej.pk, tracking_code="FAKE-REF-000")
        Order.objects.filter(pk=sub_rej.order_id).update(reserved_until=timezone.now() - timedelta(hours=2))

        rej_res = reject_card_to_card_submission(
            submission_id=sub_rej.pk,
            reason="واریزی با این شماره پیگیری در صورتحساب بانک مشاهده نشد.",
            actor_telegram_id=900200,
        )
        self.assertTrue(rej_res.changed)
        sub_rej.refresh_from_db()
        sub_rej.order.refresh_from_db()
        self.assertEqual(sub_rej.status, CardToCardSubmission.Status.REJECTED)
        self.assertEqual(sub_rej.order.status, Order.Status.CANCELLED)
        self.assertFalse(sub_rej.order.payment_unknown)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), avail_start)
        self.assertTrue(
            PaymentAttempt.objects.filter(
                order=sub_rej.order,
                provider="card_to_card",
                status=PaymentAttempt.Status.FAILED,
                reason="c2c_rejected",
            ).exists()
        )
        notif = CustomerNotification.objects.get(
            customer=self.buyer,
            kind=CustomerNotification.Kind.C2C_REJECTED,
            order=sub_rej.order,
        )
        self.assertIn("در صورتحساب بانک مشاهده نشد", notif.text)

    def test_shaparak_outage_wallet_topup_and_django_web_admin_1_click_approve_and_reject(self):
        # All online gateways (Zibal, Zarinpal, Stars) are OFF; without an active destination card, can_topup_wallet is False:
        self.assertFalse(can_topup_wallet())
        create_destination_bank_card(
            card_number="6221061200009999",
            bank_name="بانک پارسیان",
            holder_name="حساب کیف‌پول فروشگاه",
        )
        # As soon as 1 active C2C card exists while card_to_card_enabled=True, wallet top-up works during Shaparak outage!
        self.assertTrue(can_topup_wallet())

        sub_topup = start_topup_card_to_card_checkout(customer=self.buyer, amount=350_000)
        submit_card_to_card_receipt(
            customer=self.buyer,
            submission_id=sub_topup.pk,
            photo_file_id="AgACAgQAAxkB_TOPUP_PHOTO",
            tracking_code="77665544",
        )

        detail_url = reverse("admin:orders_cardtocardsubmission_change", args=[sub_topup.pk])
        review_url = reverse("admin:orders_cardtocardsubmission_review", args=[sub_topup.pk])

        # SUPPORT can view submission detail (200) without review buttons, and gets 403 on review POST:
        self.client.force_login(self.sup_user)
        sup_resp = self.client.get(detail_url)
        self.assertEqual(sup_resp.status_code, 200)
        self.assertNotContains(sup_resp, "c2c-approve-form")
        self.assertEqual(self.client.post(review_url, {"action": "approve"}).status_code, 403)

        # OPERATIONS sees 1-click Approve & Reject panel and approves with signed token:
        self.client.force_login(self.ops_user)
        ops_page = self.client.get(detail_url)
        self.assertEqual(ops_page.status_code, 200)
        self.assertContains(ops_page, "تأیید پرداخت و تکمیل آنی")
        token = ops_page.context["c2c_review_token"]
        self.assertTrue(token)

        post_resp = self.client.post(review_url, {"review_token": token, "action": "approve"})
        self.assertEqual(post_resp.status_code, 302)

        sub_topup.refresh_from_db()
        sub_topup.wallet_topup.refresh_from_db()
        self.assertEqual(sub_topup.status, CardToCardSubmission.Status.APPROVED)
        self.assertEqual(sub_topup.reviewed_by_staff_id, self.ops_user.pk)
        self.assertEqual(sub_topup.wallet_topup.status, WalletTopUp.Status.CONFIRMED)
        self.assertEqual(confirmed_toman_balance(self.buyer.pk), Decimal(350_000))
        self.assertEqual(CreditEntry.objects.filter(wallet_topup=sub_topup.wallet_topup, confirmed=True).count(), 1)

        # Test Django Web Admin rejection with reason on a second top-up:
        sub_topup_2 = start_topup_card_to_card_checkout(customer=self.buyer, amount=120_000)
        submit_card_to_card_receipt(customer=self.buyer, submission_id=sub_topup_2.pk, tracking_code="BAD-TOPUP-99")
        detail_url_2 = reverse("admin:orders_cardtocardsubmission_change", args=[sub_topup_2.pk])
        review_url_2 = reverse("admin:orders_cardtocardsubmission_review", args=[sub_topup_2.pk])
        token_2 = self.client.get(detail_url_2).context["c2c_review_token"]

        rej_post = self.client.post(
            review_url_2,
            {
                "review_token": token_2,
                "action": "reject",
                "rejection_reason": "تصویر رسید مربوط به تاریخ گذشته است.",
            },
        )
        self.assertEqual(rej_post.status_code, 302)
        sub_topup_2.refresh_from_db()
        sub_topup_2.wallet_topup.refresh_from_db()
        self.assertEqual(sub_topup_2.status, CardToCardSubmission.Status.REJECTED)
        self.assertEqual(sub_topup_2.rejection_reason, "تصویر رسید مربوط به تاریخ گذشته است.")
        self.assertEqual(sub_topup_2.wallet_topup.status, WalletTopUp.Status.FAILED)
        # Wallet balance stays 350,000 Toman!
        self.assertEqual(confirmed_toman_balance(self.buyer.pk), Decimal(350_000))
