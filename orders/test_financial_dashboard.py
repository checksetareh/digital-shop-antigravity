import base64
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, DiscountCode, Product, ProductPlan, StockUnit, StorefrontSettings, TOMAN_UNIT
from catalog.services import archive_products
from catalog.stock import create_stock_unit
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import (
    Customer,
    Order,
    OrderSettlement,
    PaymentAttempt,
    PaymentReceipt,
    WalletTopUp,
)
from orders.reporting import (
     _safe_csv_cell,
    build_financial_dashboard_report,
    resolve_report_window,
)
from orders.wallet import adjust_customer_credit, purchase_with_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"r" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class FinancialReportingDashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        StorefrontSettings.objects.create(store_name="فروشگاه گزارش مالی", store_credit_enabled=True)

        cls.cat = Category.objects.create(name="اشتراک هوش مصنوعی", slug="fin-ai")
        cls.prod = Product.objects.create(category=cls.cat, name="اکانت کلود پرو", slug="fin-claude")
        cls.plan = ProductPlan.objects.create(product=cls.prod, name="ماهانه", price=150000, duration_days=30)
        for i in range(4):
            create_stock_unit(plan=cls.plan, kind=StockUnit.Kind.CODE, payload=f"FIN-UNIT-{i}")

        cls.buyer = Customer.objects.create(telegram_id=401501601, display_name="خریدار مالی")
        now = timezone.now()

        # 1. Direct Zibal confirmed order: 200k gross - 20k discount (SPRING20) = 180k Toman (1,800,000 Rial)
        spring20 = DiscountCode.objects.create(code="SPRING20", kind=DiscountCode.Kind.FIXED, value=20000)
        cls.ord_zibal = Order.objects.create(
            customer=cls.buyer,
            number="FIN-ZIBAL-1",
            product_name="جمینای اولترا",
            plan_name="یک‌ماهه",
            duration_days=30,
            placed_at=now,
            unit=TOMAN_UNIT,
            amount=180000,
            discount_amount=20000,
            discount_code=spring20,
            discount_code_text="SPRING20",
            status=Order.Status.CONFIRMED,
        )
        att_zibal = PaymentAttempt.objects.create(
            order=cls.ord_zibal,
            attempt_key="att-zibal-1",
            channel=PaymentAttempt.Channel.WEB,
            provider="zibal",
            environment="sandbox",
            merchant_account="zibal-sandbox",
            expected_amount=1800000,
            expected_unit="ریال",
            provider_reference="1001",
            status=PaymentAttempt.Status.CONFIRMED,
        )
        PaymentReceipt.objects.create(
            order=cls.ord_zibal,
            attempt=att_zibal,
            provider="zibal",
            environment="sandbox",
            merchant_account="zibal-sandbox",
            transaction_reference="1001",
            reported_customer_id=cls.buyer.pk,
            reference="ref-fin-zibal-1",
            amount=180000,
            unit=TOMAN_UNIT,
            settled_amount=1800000,
            settled_unit="ریال",
            settled_at=now,
            outcome=PaymentReceipt.Outcome.APPLIED,
        )
        OrderSettlement.objects.create(
            order=cls.ord_zibal, reference="ref-fin-zibal-1", settled_at=now, amount=180000,
        )

        # 2. Direct Zarinpal confirmed order: 300k Toman (3,000,000 Rial) with 50k partial refund
        cls.ord_zp = Order.objects.create(
            customer=cls.buyer,
            number="FIN-ZP-1",
            product_name="چت‌جی‌پی‌تی تیم",
            plan_name="سه‌ماهه",
            duration_days=90,
            placed_at=now,
            unit=TOMAN_UNIT,
            amount=300000,
            status=Order.Status.CONFIRMED,
        )
        att_zp = PaymentAttempt.objects.create(
            order=cls.ord_zp,
            attempt_key="att-zp-1",
            channel=PaymentAttempt.Channel.WEB,
            provider="zarinpal",
            environment="sandbox",
            merchant_account="zarinpal-sandbox",
            expected_amount=3000000,
            expected_unit="ریال",
            provider_reference="A00000000001",
            status=PaymentAttempt.Status.CONFIRMED,
        )
        PaymentReceipt.objects.create(
            order=cls.ord_zp,
            attempt=att_zp,
            provider="zarinpal",
            environment="sandbox",
            merchant_account="zarinpal-sandbox",
            transaction_reference="A00000000001",
            reported_customer_id=cls.buyer.pk,
            reference="ref-fin-zp-1",
            amount=300000,
            unit=TOMAN_UNIT,
            settled_amount=3000000,
            settled_unit="ریال",
            settled_at=now,
            outcome=PaymentReceipt.Outcome.APPLIED,
        )
        OrderSettlement.objects.create(
            order=cls.ord_zp, reference="ref-fin-zp-1", settled_at=now, amount=300000, refunded_amount=50000,
        )

        # 3. Direct Telegram Stars confirmed order: 100k Toman = 50 XTR
        cls.ord_stars = Order.objects.create(
            customer=cls.buyer,
            number="FIN-STARS-1",
            product_name="پرپلکسیتی پرو",
            plan_name="یک‌ماهه",
            duration_days=30,
            placed_at=now,
            unit=TOMAN_UNIT,
            amount=100000,
            status=Order.Status.CONFIRMED,
        )
        att_stars = PaymentAttempt.objects.create(
            order=cls.ord_stars,
            attempt_key="att-stars-1",
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            environment="sandbox",
            merchant_account="bot:123",
            expected_amount=50,
            expected_unit="XTR",
            provider_reference="stars-inv-1",
            status=PaymentAttempt.Status.CONFIRMED,
        )
        PaymentReceipt.objects.create(
            order=cls.ord_stars,
            attempt=att_stars,
            provider="telegram_stars",
            environment="sandbox",
            merchant_account="bot:123",
            transaction_reference="tg_charge_fin_1",
            reported_customer_id=cls.buyer.pk,
            reference="ref-fin-stars-1",
            amount=100000,
            unit=TOMAN_UNIT,
            settled_amount=50,
            settled_unit="XTR",
            settled_at=now,
            outcome=PaymentReceipt.Outcome.APPLIED,
        )
        OrderSettlement.objects.create(
            order=cls.ord_stars, reference="ref-fin-stars-1", settled_at=now, amount=100000,
        )

        # 4. Gateway Wallet Top-Ups: 250k Toman via Zarinpal + 80k Toman (40 XTR) via Stars + 30k Manual
        topup_zp = WalletTopUp.objects.create(
            customer=cls.buyer,
            number="WT-FIN-ZP-1",
            credit_amount=250000,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.WEB,
            provider="zarinpal",
            environment="sandbox",
            merchant_account="zarinpal-sandbox",
            expected_amount=2500000,
            expected_unit="ریال",
            provider_reference="A00000000002",
            transaction_reference="A00000000002",
            status=WalletTopUp.Status.CONFIRMED,
            settled_at=now,
        )
        cls.buyer.credit_entries.create(
            wallet_topup=topup_zp,
            kind="topup",
            amount=250000,
            unit=TOMAN_UNIT,
            confirmed=True,
            reference="wallet-topup:WT-FIN-ZP-1",
            note="شارژ زرین‌پال",
        )

        topup_stars = WalletTopUp.objects.create(
            customer=cls.buyer,
            number="WT-FIN-STARS-1",
            credit_amount=80000,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            environment="sandbox",
            merchant_account="bot:123",
            expected_amount=40,
            expected_unit="XTR",
            provider_reference="stars-topup-1",
            transaction_reference="tg_wt_charge_1",
            status=WalletTopUp.Status.CONFIRMED,
            settled_at=now,
        )
        cls.buyer.credit_entries.create(
            wallet_topup=topup_stars,
            kind="topup",
            amount=80000,
            unit=TOMAN_UNIT,
            confirmed=True,
            reference="wallet-topup:WT-FIN-STARS-1",
            note="شارژ استارز",
        )

        adjust_customer_credit(customer=cls.buyer, amount=30000, note="هدیه مدیریت", reference="manual-gift-30k")

        # 5. Wallet purchase of 150k Toman plan (spends internal credit; MUST NOT inflate external cash inflow!)
        purchase_with_wallet(customer=cls.buyer, plan_id=cls.plan.pk, quoted_price=150000, attempt_key="fin-wallet-buy-1")

        # 6. 100% Free coupon order (0 Toman billed, 150k discount)
        DiscountCode.objects.create(code="GIFT100", kind=DiscountCode.Kind.PERCENT, value=100)
        purchase_with_wallet(
            customer=cls.buyer,
            plan_id=cls.plan.pk,
            quoted_price=150000,
            attempt_key="fin-free-buy-1",
            discount_code="GIFT100",
        )

        # Mutate & archive catalog product afterwards -> historical snapshots must remain unchanged!
        cls.plan.price = 999000
        cls.plan.save(update_fields=["price"])
        archive_products(Product.objects.filter(pk=cls.prod.pk))

        # 7. Historical order 45 days ago (outside 30d window, inside 90d & all)
        old_dt = now - timedelta(days=45)
        ord_old = Order.objects.create(
            customer=cls.buyer,
            number="FIN-OLD-45D",
            product_name="محصول قدیمی",
            plan_name="سالانه",
            duration_days=365,
            placed_at=old_dt,
            unit=TOMAN_UNIT,
            amount=500000,
            status=Order.Status.CONFIRMED,
        )
        OrderSettlement.objects.create(order=ord_old, reference="ref-fin-old", settled_at=old_dt, amount=500000)

        # 8. One flagged REVIEW wallet top-up for audit alert testing
        WalletTopUp.objects.create(
            customer=cls.buyer,
            number="WT-REVIEW-1",
            credit_amount=50000,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.WEB,
            provider="zibal",
            environment="sandbox",
            merchant_account="zibal-sandbox",
            expected_amount=500000,
            expected_unit="ریال",
            provider_reference="999888",
            status=WalletTopUp.Status.REVIEW,
            reason="callback_track_mismatch",
        )

        cls.staff = {}
        for idx, role in enumerate((SUPPORT, CATALOG, OPERATIONS)):
            u = get_user_model().objects.create_user(username=f"fin-staff-{idx}", is_staff=True)
            u.groups.add(Group.objects.get(name=role))
            cls.staff[role] = u

    def test_accounting_separates_gateway_cash_inflow_from_internal_wallet_spending_and_filters_periods(self):
        rep_30d = build_financial_dashboard_report(resolve_report_window(period="30d"))

        # 5 confirmed orders in last 30 days: 180k + 300k + 100k + 150k + 0 = 730,000 Toman
        self.assertEqual(rep_30d.confirmed_orders_count, 5)
        self.assertEqual(rep_30d.free_orders_count, 1)
        self.assertEqual(rep_30d.discounted_orders_count, 2)
        self.assertEqual(rep_30d.billed_order_sales_toman, Decimal(730000))
        self.assertEqual(rep_30d.total_discount_toman, Decimal(170000))  # 20k + 150k
        self.assertEqual(rep_30d.gross_catalog_sales_toman, Decimal(900000))
        self.assertEqual(rep_30d.settled_sales_toman, Decimal(730000))
        self.assertEqual(rep_30d.refunded_sales_toman, Decimal(50000))
        self.assertEqual(rep_30d.net_settled_sales_toman, Decimal(680000))

        # External Toman cash inflow = Zibal (180k) + Zarinpal (300k order + 250k wallet top-up = 550k) = 730k
        # Wallet purchase (150k) is internal credit redemption and is NOT double-counted as bank inflow!
        self.assertEqual(rep_30d.total_external_toman_inflow, Decimal(730000))
        # External Stars inflow = 50 XTR (order) + 40 XTR (wallet top-up) = 90 XTR
        self.assertEqual(rep_30d.total_external_stars_inflow, 90)

        gw_by_provider = {g.provider: g for g in rep_30d.gateway_inflows}
        self.assertEqual(gw_by_provider["zibal"].total_toman, Decimal(180000))
        self.assertEqual(gw_by_provider["zibal"].native_total, Decimal(1800000))
        self.assertEqual(gw_by_provider["zarinpal"].direct_toman, Decimal(300000))
        self.assertEqual(gw_by_provider["zarinpal"].topups_toman, Decimal(250000))
        self.assertEqual(gw_by_provider["zarinpal"].total_toman, Decimal(550000))
        self.assertEqual(gw_by_provider["telegram_stars"].native_total, Decimal(90))

        # Wallet liability = 250k + 80k + 30k - 150k = 210,000 Toman
        self.assertEqual(rep_30d.wallet_liability_toman, Decimal(210000))
        self.assertEqual(rep_30d.positive_wallet_customers_count, 1)
        self.assertEqual(rep_30d.period_gateway_topups_toman, Decimal(330000))
        self.assertEqual(rep_30d.period_manual_topups_toman, Decimal(30000))
        self.assertEqual(rep_30d.period_wallet_purchases_toman, Decimal(150000))
        self.assertEqual(rep_30d.review_topups_count, 1)

        # Historical snapshot of archived/repriced "اکانت کلود پرو" stays 150,000 Toman (not 999,000)!
        claude_row = next(p for p in rep_30d.top_plans if p.product_name == "اکانت کلود پرو")
        self.assertEqual((claude_row.orders_count, claude_row.net_sales_toman), (2, Decimal(150000)))

        # Expanding to 'all' includes the 45-day-old 500,000 Toman order.
        rep_all = build_financial_dashboard_report(resolve_report_window(period="all"))
        self.assertEqual(rep_all.confirmed_orders_count, 6)
        self.assertEqual(rep_all.billed_order_sales_toman, Decimal(1230000))

    def test_permissions_admin_index_strip_csv_export_and_fixed_query_count(self):
        report_url = reverse("admin:financial_report")
        index_url = reverse("admin:index")

        # Unauthenticated redirects to login.
        self.assertEqual(self.client.get(report_url).status_code, 302)

        # SUPPORT and CATALOG are denied 403 on financial report and do not see finance strip on /admin/.
        for role in (SUPPORT, CATALOG):
            self.client.force_login(self.staff[role])
            self.assertEqual(self.client.get(report_url).status_code, 403)
            idx_resp = self.client.get(index_url)
            self.assertNotContains(idx_resp, "خلاصهٔ وضعیت مالی و فروش")

        # OPERATIONS sees finance strip on /admin/, full dashboard, date validation, and CSV export!
        self.client.force_login(self.staff[OPERATIONS])
        idx_ops = self.client.get(index_url)
        self.assertContains(idx_ops, "خلاصهٔ وضعیت مالی و فروش")
        self.assertContains(idx_ops, report_url)

        dash = self.client.get(report_url, {"period": "30d"})
        self.assertEqual(dash.status_code, 200)
        for expected_text in (
            "۷۳۰٬۰۰۰ تومان",
            "۹۰ ⭐ (XTR)",
            "۲۱۰٬۰۰۰ تومان",
            "درگاه آنلاین زیبال",
            "درگاه آنلاین زرین‌پال",
            "SPRING20",
            "GIFT100",
        ):
            self.assertContains(dash, expected_text)

        bad_dates = self.client.get(report_url, {"date_from": "2026-10-10", "date_to": "2026-10-01"})
        self.assertEqual(bad_dates.status_code, 200)
        self.assertContains(bad_dates, "تاریخ پایان باید بعد از تاریخ شروع یا برابر آن باشد.")

        csv_resp = self.client.get(report_url, {"period": "30d", "export": "csv"})
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp["Content-Type"])
        csv_text = csv_resp.content.decode("utf-8")
        self.assertTrue(csv_text.startswith("\ufeff"))
        self.assertIn("۷ روز", dash.content.decode("utf-8"))
        self.assertIn("730000", csv_text)
        self.assertIn("90,XTR", csv_text)
        self.assertEqual(_safe_csv_cell("=CMD()"), "'=CMD()")

        # Query count on /admin/financial-report/ stays O(1) independent of order volume!
        with CaptureQueriesContext(connection) as q_before:
            self.client.get(report_url, {"period": "all"})
        Order.objects.bulk_create([
            Order(
                customer=self.buyer,
                number=f"FIN-BULK-{i}",
                product_name="محصول پرتعداد",
                plan_name="ماهانه",
                duration_days=30,
                unit=TOMAN_UNIT,
                amount=25000,
                status=Order.Status.CONFIRMED,
            )
            for i in range(45)
        ])
        with CaptureQueriesContext(connection) as q_after:
            self.client.get(report_url, {"period": "all"})
        self.assertEqual(len(q_before), len(q_after))
