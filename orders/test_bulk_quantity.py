"""Unit and integration tests for single-order Bulk Quantity checkout, multi-unit stock locking, VIP/coupon math, Stars/Supplier scaling, and .txt file delivery."""

import base64
from decimal import Decimal

from aiogram import Bot
from aiogram.methods import SendDocument, SendMessage
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    Category,
    DiscountCode,
    Product,
    ProductPlan,
    StockUnit,
    StorefrontSettings,
    SupplierProvider,
    parse_bulk_preset_quantities,
)
from catalog.stock import create_stock_unit
from orders.delivery import request_redelivery
from orders.gateways import confirm_stars_successful_payment, start_stars_checkout
from orders.models import Customer, DeliveryJob, Order, PaymentGatewaySettings, VipProgramSettings
from orders.payments import VerifiedPayment, finalize_payment
from orders.reporting import build_financial_dashboard_report, resolve_report_window
from orders.reservations import OutOfStock, cancel_purchase, start_purchase
from orders.test_delivery import DeliverySession
from orders.wallet import adjust_customer_credit, purchase_with_wallet
from telegram_bot import supplier_worker
from telegram_bot.delivery_worker import process_one


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"b" * 32).decode("ascii")


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class BulkQuantityCheckoutAndTxtDeliveryTests(TransactionTestCase):
    def setUp(self):
        self.storefront = StorefrontSettings.objects.create(
            store_name="فروشگاه تست خرید تعدادی",
            store_credit_enabled=True,
            bulk_purchase_enabled=True,
            bulk_preset_quantities="1, 3, 5, 10",
            bulk_custom_quantity_enabled=True,
            bulk_max_quantity=50,
        )
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=1000)
        self.cat = Category.objects.create(name="لایسنس نرم‌افزار", slug="bulk-licenses")
        self.prod = Product.objects.create(category=self.cat, name="لایسنس آنتی‌ویروس", slug="av-license")
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="یک‌ساله تک‌کاربره",
            duration_days=365,
            price=Decimal(100_000),
            stars_price=100,
            activation_guide="کد را در بخش Activate وارد نمایید.",
        )
        self.buyer = Customer.objects.create(
            telegram_id=730001,
            display_name="نیما خریدار عمده",
            username="nima_bulk",
        )
        adjust_customer_credit(
            customer=self.buyer,
            amount=Decimal(10_000_000),
            note="شارژ تست خرید تعدادی",
            reference="bulk-seed-1",
        )
        self.delivery_session = DeliverySession()
        self.bot = Bot("123456:synthetic", session=self.delivery_session)

    def test_multi_unit_reservation_cancel_insufficient_rollback_and_txt_delivery(self):
        for i in range(1, 8):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"BULK-LIC-{i:03d}")

        # 1. Reserve 5 units in one single order
        order5 = start_purchase(
            customer=self.buyer,
            plan=self.plan,
            attempt_key="bulk-res-5",
            quantity=5,
        )
        self.assertEqual(order5.quantity, 5)
        self.assertEqual(order5.unit_price_snapshot, Decimal(100_000))
        self.assertEqual(order5.amount, Decimal(500_000))
        self.assertEqual(StockUnit.objects.filter(order=order5, status=StockUnit.Status.RESERVED).count(), 5)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 2)

        # 2. Requesting 3 units when only 2 are free fails atomically without leaking locks on the 2 free units
        with self.assertRaises(OutOfStock) as ctx:
            start_purchase(
                customer=self.buyer,
                plan=self.plan,
                attempt_key="bulk-res-too-many",
                quantity=3,
            )
        self.assertEqual(ctx.exception.requested, 3)
        self.assertEqual(ctx.exception.available, 2)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 2)

        # 3. Reserving and cancelling a 2-unit order releases BOTH units back to AVAILABLE
        order2 = start_purchase(
            customer=self.buyer,
            plan=self.plan,
            attempt_key="bulk-res-2",
            quantity=2,
        )
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 0)
        cancel_purchase(customer=self.buyer, order_id=order2.pk)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 2)

        # 4. Finalizing payment on the 5-unit order marks all 5 units SOLD and delivers a .txt document!
        finalize_payment(
            VerifiedPayment(
                order_id=order5.pk,
                customer_id=self.buyer.pk,
                reference="pay-bulk-5",
                amount=Decimal(500_000),
                unit="تومان",
                settled_amount=Decimal(500_000),
                settled_unit="تومان",
                settled_at=timezone.now(),
            )
        )
        self.assertEqual(StockUnit.objects.filter(order=order5, status=StockUnit.Status.SOLD).count(), 5)
        self.assertTrue(async_to_sync(process_one)(self.bot))
        self.assertEqual(len(self.delivery_session.sent), 1)
        doc_msg = self.delivery_session.sent[0]
        self.assertIsInstance(doc_msg, SendDocument)
        self.assertTrue(doc_msg.document.filename.endswith("-5x.txt"))
        self.assertIn("تعداد تحویلی · ۵ عدد", doc_msg.caption)
        txt_content = doc_msg.document.data.decode("utf-8")
        for idx in range(1, 6):
            self.assertIn(f"BULK-LIC-{idx:03d}", txt_content)
        self.assertNotIn("BULK-LIC-006", txt_content)
        self.assertIn(self.plan.activation_guide, txt_content)

        # 5. Redelivery re-sends the exact same 5 units in .txt without consuming free units
        job5 = DeliveryJob.objects.get(order=order5)
        self.assertTrue(request_redelivery(customer=self.buyer, order_id=order5.pk, expected_attempts=job5.attempts))
        self.assertTrue(async_to_sync(process_one)(self.bot))
        self.assertEqual(len(self.delivery_session.sent), 2)
        self.assertIsInstance(self.delivery_session.sent[1], SendDocument)
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.AVAILABLE).count(), 2)

        # 6. Single-unit purchase (quantity=1) still delivers a normal text message (SendMessage)!
        res1 = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            attempt_key="single-after-bulk",
            quantity=1,
        )
        self.assertEqual(res1.order.quantity, 1)
        self.assertTrue(async_to_sync(process_one)(self.bot))
        self.assertIsInstance(self.delivery_session.sent[2], SendMessage)
        self.assertIn("BULK-LIC-006", self.delivery_session.sent[2].text)

    def test_bulk_wallet_vip_coupon_stars_and_supplier_resell_txt_delivery(self):
        for i in range(1, 10):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"COMBO-LIC-{i:02d}")

        # Enable 20% Partner VIP + 10% coupon
        VipProgramSettings.objects.create(pk=1, vip_tiers_enabled=True, partner_discount_percent=20, allow_stacking_with_coupon=True)
        self.buyer.manual_vip_tier = Customer.ManualVipTier.PARTNER
        self.buyer.save(update_fields=["manual_vip_tier"])
        coupon = DiscountCode.objects.create(code="BULK10", kind=DiscountCode.Kind.PERCENT, value=10, is_active=True)

        # Buy quantity=4 (gross = 400,000 -> 20% VIP = 320,000 -> 10% coupon = 288,000)
        res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            attempt_key="bulk-vip-coupon-4",
            quantity=4,
            discount_code=coupon.code,
        )
        self.assertEqual(res.order.quantity, 4)
        self.assertEqual(res.order.amount, Decimal(288_000))
        self.assertEqual(res.order.vip_discount_amount, Decimal(80_000))
        self.assertEqual(res.order.discount_amount, Decimal(112_000))

        # Buy quantity=3 with Telegram Stars (base = 3 * 100 = 300 Stars -> 20% Partner VIP = 240 Stars)
        stars_order, stars_attempt, payload = start_stars_checkout(
            bot_id=777001,
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            quantity=3,
        )
        self.assertEqual(stars_order.quantity, 3)
        self.assertEqual(stars_order.amount, Decimal(240_000))
        self.assertEqual(int(stars_attempt.expected_amount), 240)
        confirmed = confirm_stars_successful_payment(
            bot_id=777001,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=240,
            telegram_payment_charge_id="stars-bulk-3",
        )
        self.assertIsNotNone(confirmed)
        self.assertEqual(StockUnit.objects.filter(order=stars_order, status=StockUnit.Status.SOLD).count(), 3)

        # Financial dashboard report keeps gross == billed + discount exact
        rep = build_financial_dashboard_report(resolve_report_window(period="30d"))
        self.assertEqual(rep.gross_catalog_sales_toman, Decimal(700_000))
        self.assertEqual(rep.total_discount_toman, Decimal(172_000))
        self.assertEqual(rep.billed_order_sales_toman, Decimal(528_000))

        # Supplier Resell bulk order (quantity=3) passes quantity=3 to adapter, multiplies cost, and sends .txt
        provider = SupplierProvider.objects.create(
            name="تأمین‌کننده آزمایشی عمده",
            slug="sim-bulk-sup",
            adapter_key="sandbox_simulator",
        )
        sup_plan = ProductPlan.objects.create(
            product=self.prod,
            name="لایسنس فروش مجدد",
            duration_days=30,
            price=Decimal(150_000),
            supplier_provider=provider,
            supplier_service_id="SIM-BULK",
            supplier_cost_price=Decimal(90_000),
        )
        sup_res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=sup_plan.pk,
            quoted_price=sup_plan.price,
            attempt_key="sup-bulk-3",
            quantity=3,
        )
        self.assertEqual(sup_res.order.quantity, 3)
        self.assertEqual(sup_res.order.supplier_cost_amount_snapshot, Decimal(270_000))
        # Drain previous 2 delivery jobs, then run supplier worker + delivery worker for sup_res.order
        async_to_sync(process_one)(self.bot)
        async_to_sync(process_one)(self.bot)
        async_to_sync(supplier_worker.flush_supplier_jobs)(self.bot)
        sup_doc = self.delivery_session.sent[-1]
        self.assertIsInstance(sup_doc, SendDocument)
        sup_txt = sup_doc.document.data.decode("utf-8")
        self.assertIn("-01", sup_txt)
        self.assertIn("-02", sup_txt)
        self.assertIn("-03", sup_txt)

    def test_preset_validation_and_django_admin_bulk_settings(self):
        self.assertEqual(parse_bulk_preset_quantities("۱، ۳، ۵، ۱۰", max_quantity=50, strict=True), (1, 3, 5, 10))
        with self.assertRaises(ValidationError):
            parse_bulk_preset_quantities("1, 3, 99", max_quantity=20, strict=True)
        with self.assertRaises(ValidationError):
            parse_bulk_preset_quantities("1, abc", max_quantity=20, strict=True)

        User = get_user_model()
        admin_user = User.objects.create_superuser(username="bulk_adm", email="b@example.com", password="pw")
        self.client.force_login(admin_user)
        resp = self.client.get(reverse("admin:catalog_storefrontsettings_change", args=[1]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "خرید تعدادی در یک سفارش واحد")
