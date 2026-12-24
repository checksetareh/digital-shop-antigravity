"""Domain, database, delivery, refund, and Django Admin tests for manual-fulfillment products & account input."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog import selectors as catalog_selectors
from catalog.models import Category, DEFAULT_CUSTOMER_INPUT_PROMPT, Product, ProductPlan, StockUnit, StorefrontSettings
from orders.delivery import claim_delivery, finish_delivery, load_delivery, request_redelivery
from orders.gateways import (
    confirm_stars_successful_payment,
    start_stars_checkout,
    validate_stars_pre_checkout,
)
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.manual_fulfillment import (
    complete_manual_order_delivery,
    refund_manual_order_to_wallet,
    waiting_manual_orders,
)
from orders.models import (
    AdminAlertEvent,
    AdminAlertSettings,
    CreditEntry,
    Customer,
    CustomerNotification,
    DeliveryJob,
    Order,
    PaymentAttempt,
    PaymentGatewaySettings,
)
from orders.reservations import start_purchase
from orders.wallet import adjust_customer_credit, confirmed_toman_balance, purchase_with_wallet


ADMIN_TG_ID = 950000001


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_TG_ID}))
class ManualFulfillmentDomainAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", verbosity=0)
        StorefrontSettings.objects.create(store_name="فروشگاه تست تحویل دستی", store_credit_enabled=True)
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)
        AdminAlertSettings.objects.create(
            enabled=True,
            target_chat_id=-100777888999,
            notify_successful_purchase=True,
            notify_low_stock=True,
            low_stock_threshold=3,
        )

        cls.category = Category.objects.create(name="فعال‌سازی شخصی", slug="manual-personal-cat")
        cls.product = Product.objects.create(
            category=cls.category,
            name="اکانت ChatGPT Plus روی ایمیل شخصی",
            slug="chatgpt-plus-personal-email",
            description="فعال‌سازی قانونی روی ایمیل شخصی شما",
        )
        cls.manual_input_plan = ProductPlan.objects.create(
            product=cls.product,
            name="یک‌ماهه با دریافت ایمیل",
            price=240000,
            stars_price=120,
            duration_days=30,
            manual_fulfillment=True,
            requires_customer_input=True,
            customer_input_prompt="ایمیل و رمز اکانت ChatGPT خود را وارد کنید:",
            activation_guide="پس از دریافت پیام تکمیل، یک‌بار از اکانت خارج و دوباره وارد شوید.",
        )
        cls.manual_no_input_plan = ProductPlan.objects.create(
            product=cls.product,
            name="سه‌ماهه تحویل اپراتور بدون ورودی",
            price=600000,
            duration_days=90,
            manual_fulfillment=True,
            requires_customer_input=False,
        )
        cls.buyer = Customer.objects.create(
            telegram_id=710000001,
            display_name="خریدار تحویل دستی",
            username="manualbuyer",
        )

        User = get_user_model()
        cls.ops_staff = User.objects.create_user(username="ops-manual", password="x", is_staff=True)
        cls.ops_staff.groups.add(Group.objects.get(name=OPERATIONS))

        cls.support_staff = User.objects.create_user(username="support-manual", password="x", is_staff=True)
        cls.support_staff.groups.add(Group.objects.get(name=SUPPORT))

        cls.catalog_staff = User.objects.create_user(username="cat-manual", password="x", is_staff=True)
        cls.catalog_staff.groups.add(Group.objects.get(name=CATALOG))

    def test_plan_validation_auto_enables_manual_and_db_constraint_blocks_invalid_row(self):
        auto_promoted = ProductPlan(
            product=self.product,
            name="پلن با ورودی خودکار",
            price=100000,
            duration_days=30,
            manual_fulfillment=False,
            requires_customer_input=True,
        )
        auto_promoted.full_clean()
        self.assertTrue(auto_promoted.manual_fulfillment)
        self.assertEqual(auto_promoted.effective_customer_input_prompt, DEFAULT_CUSTOMER_INPUT_PROMPT)

        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductPlan.objects.filter(pk=self.manual_input_plan.pk).update(
                manual_fulfillment=False,
                requires_customer_input=True,
            )

    def test_storefront_home_snapshot_single_query_and_low_stock_excludes_manual_plans(self):
        with self.assertNumQueries(1):
            snap = catalog_selectors.get_home_snapshot()
        self.assertEqual(len(snap.products), 1)
        self.assertEqual(snap.products[0].available_count, 0)
        self.assertTrue(snap.products[0].has_manual_plan)

        low_ids = list(catalog_selectors.low_stock_plans(3).values_list("pk", flat=True))
        self.assertNotIn(self.manual_input_plan.pk, low_ids)
        self.assertNotIn(self.manual_no_input_plan.pk, low_ids)

    def test_wallet_checkout_enforces_input_notifies_operators_delivers_and_preserves_historical_snapshots(self):
        adjust_customer_credit(
            customer=self.buyer,
            amount=500000,
            note="شارژ اولیه تست تحویل دستی",
            reference="test-manual-seed-1",
        )

        # Missing customer_input when requires_customer_input=True -> ValidationError
        with self.assertRaisesMessage(ValidationError, "مشخصات اکانت الزامی است"):
            purchase_with_wallet(
                customer=self.buyer,
                plan_id=self.manual_input_plan.pk,
                quoted_price=240000,
                attempt_key="manual-missing-in-1",
                customer_input="   ",
            )

        res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.manual_input_plan.pk,
            quoted_price=240000,
            attempt_key="manual-ok-wallet-1",
            customer_input="user.personal@example.com | pass: Test#2026",
        )
        order = res.order
        order.refresh_from_db()
        self.assertEqual(int(res.remaining_balance), 260000)
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertFalse(StockUnit.objects.filter(order=order).exists())
        self.assertTrue(order.is_manual_fulfillment)
        self.assertEqual(order.manual_fulfillment_status, Order.ManualFulfillmentStatus.WAITING_OPERATOR)
        self.assertEqual(order.customer_input, "user.personal@example.com | pass: Test#2026")
        self.assertEqual(order.customer_input_prompt_snapshot, "ایمیل و رمز اکانت ChatGPT خود را وارد کنید:")
        self.assertFalse(DeliveryJob.objects.filter(order=order).exists())
        self.assertEqual(list(waiting_manual_orders().values_list("pk", flat=True)), [order.pk])

        # Operator notification + group purchase alert enqueued (and ZERO low-stock alerts!)
        op_notif = CustomerNotification.objects.get(
            order=order,
            kind=CustomerNotification.Kind.MANUAL_ORDER_OP,
            chat_id=ADMIN_TG_ID,
        )
        self.assertIn("user.personal@example.com", op_notif.text)

        group_alerts = list(AdminAlertEvent.objects.filter(order=order))
        self.assertEqual(len(group_alerts), 1)
        self.assertEqual(group_alerts[0].kind, AdminAlertEvent.Kind.PURCHASE)
        self.assertIn("user.personal@example.com", group_alerts[0].text)
        self.assertFalse(AdminAlertEvent.objects.filter(kind=AdminAlertEvent.Kind.LOW_STOCK).exists())

        # Mutate & archive/restore the plan afterward -> historical order snapshots stay untouched!
        self.manual_input_plan.price = Decimal(390000)
        self.manual_input_plan.customer_input_prompt = "متن جدید سؤال پس از تغییر"
        self.manual_input_plan.is_active = False
        self.manual_input_plan.save(update_fields=["price", "customer_input_prompt", "is_active"])
        self.manual_input_plan.is_active = True
        self.manual_input_plan.save(update_fields=["is_active"])

        # Complete manual delivery -> creates DeliveryJob, loads plaintext note + activation_guide, supports redelivery
        delivered_order = complete_manual_order_delivery(
            order_id=order.pk,
            delivery_note="اکانت شما با موفقیت به ChatGPT Plus ارتقا یافت ✅",
            actor=self.ops_staff,
        )
        self.assertEqual(delivered_order.manual_fulfillment_status, Order.ManualFulfillmentStatus.DELIVERED)
        self.assertEqual(delivered_order.manual_fulfilled_by_id, self.ops_staff.pk)
        self.assertEqual(int(delivered_order.amount), 240000)
        self.assertEqual(
            delivered_order.customer_input_prompt_snapshot,
            "ایمیل و رمز اکانت ChatGPT خود را وارد کنید:",
        )

        lease = claim_delivery()
        self.assertIsNotNone(lease)
        self.assertEqual(lease.order_id, order.pk)
        data = load_delivery(lease)
        self.assertEqual(data.chat_id, self.buyer.telegram_id)
        self.assertEqual(data.payload, "اکانت شما با موفقیت به ChatGPT Plus ارتقا یافت ✅")
        self.assertIn("دوباره وارد شوید", data.guide)
        self.assertTrue(finish_delivery(lease, 777))

        job = DeliveryJob.objects.get(order=order)
        self.assertEqual(job.status, DeliveryJob.Status.DELIVERED)
        self.assertTrue(
            request_redelivery(customer=self.buyer, order_id=order.pk, expected_attempts=job.attempts)
        )
        job.refresh_from_db()
        self.assertEqual(job.status, DeliveryJob.Status.PENDING)

    def test_django_admin_signed_fulfill_endpoint_respects_roles_and_keeps_order_readonly(self):
        adjust_customer_credit(
            customer=self.buyer,
            amount=1200000,
            note="شارژ تست ادمین وب",
            reference="test-web-admin-seed",
        )
        order_deliver = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.manual_no_input_plan.pk,
            quoted_price=600000,
            attempt_key="web-adm-deliver-1",
        ).order
        order_refund = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.manual_no_input_plan.pk,
            quoted_price=600000,
            attempt_key="web-adm-refund-1",
        ).order

        fulfill_deliver_url = reverse("admin:orders_order_fulfill", args=[order_deliver.pk])
        detail_deliver_url = reverse("admin:orders_order_change", args=[order_deliver.pk])

        # 1. CATALOG staff cannot access manual fulfill endpoint (403)
        self.client.force_login(self.catalog_staff)
        self.assertEqual(self.client.post(fulfill_deliver_url, {"action": "deliver"}).status_code, 403)

        # 2. OPERATIONS staff loads detail page, sees signed fulfill panel, rejects bad token (400), delivers with valid token!
        self.client.force_login(self.ops_staff)
        detail_resp = self.client.get(detail_deliver_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertTrue(detail_resp.context["can_fulfill_manual_order"])
        valid_token = detail_resp.context["manual_fulfill_token"]
        self.assertContains(detail_resp, "پنل اقدام اپراتور برای سفارش تحویل دستی")

        bad_resp = self.client.post(
            fulfill_deliver_url,
            {"fulfill_token": "tampered", "action": "deliver", "delivery_note": "تست"},
        )
        self.assertEqual(bad_resp.status_code, 400)

        ok_resp = self.client.post(
            fulfill_deliver_url,
            {
                "fulfill_token": valid_token,
                "action": "deliver",
                "delivery_note": "یوزرنیم: vip_user_1 | پسورد: Secret#99",
            },
        )
        self.assertRedirects(ok_resp, detail_deliver_url)
        order_deliver.refresh_from_db()
        self.assertEqual(order_deliver.manual_fulfillment_status, Order.ManualFulfillmentStatus.DELIVERED)
        self.assertTrue(DeliveryJob.objects.filter(order=order_deliver, status=DeliveryJob.Status.PENDING).exists())

        # Direct POST to standard OrderAdmin change endpoint remains 403!
        self.assertEqual(
            self.client.post(detail_deliver_url, {"status": Order.Status.CANCELLED}).status_code,
            403,
        )

        # 3. SUPPORT staff can refund waiting manual order via signed fulfill endpoint + filter changelist by ?manual=refunded
        self.client.force_login(self.support_staff)
        detail_refund_url = reverse("admin:orders_order_change", args=[order_refund.pk])
        fulfill_refund_url = reverse("admin:orders_order_fulfill", args=[order_refund.pk])
        sup_detail = self.client.get(detail_refund_url)
        sup_token = sup_detail.context["manual_fulfill_token"]

        ref_resp = self.client.post(
            fulfill_refund_url,
            {
                "fulfill_token": sup_token,
                "action": "refund",
                "refund_reason": "عدم امکان تأمین ریجن درخواستی مشتری",
            },
        )
        self.assertRedirects(ref_resp, detail_refund_url)
        order_refund.refresh_from_db()
        self.assertEqual(order_refund.manual_fulfillment_status, Order.ManualFulfillmentStatus.REFUNDED)
        self.assertEqual(int(confirmed_toman_balance(self.buyer.pk)), 600000)

        changelist_url = reverse("admin:orders_order_changelist")
        filtered = self.client.get(changelist_url, {"manual": "refunded"})
        self.assertEqual(filtered.context["cl"].result_count, 1)


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_TG_ID}))
class ManualFulfillmentStarsAndRefundTests(TransactionTestCase):
    def test_stars_precheckout_without_stock_and_refund_to_wallet_restores_balance_once(self):
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)
        category = Category.objects.create(name="استارز دستی", slug="stars-manual-cat")
        product = Product.objects.create(category=category, name="اکانت جمنای", slug="gemini-manual-prod")
        manual_plan = ProductPlan.objects.create(
            product=product,
            name="یک‌ماهه ایمیل شخصی",
            price=240000,
            stars_price=120,
            duration_days=30,
            manual_fulfillment=True,
            requires_customer_input=True,
            customer_input_prompt="ایمیل گوگل خود را بنویسید:",
        )
        buyer = Customer.objects.create(telegram_id=720000002, display_name="خریدار استارز")
        support_staff = get_user_model().objects.create_user(username="sup-stars-manual", is_staff=True)

        with self.assertRaisesMessage(ValidationError, "مشخصات اکانت الزامی است"):
            start_purchase(
                customer=buyer,
                plan=manual_plan,
                attempt_key="stars-manual-missing",
                customer_input="",
            )

        order, _attempt, invoice_payload = start_stars_checkout(
            bot_id=123456789,
            customer=buyer,
            plan_id=manual_plan.pk,
            quoted_price=240000,
            customer_input="stars.account@example.com",
        )
        self.assertFalse(StockUnit.objects.filter(order=order).exists())
        self.assertTrue(order.is_manual_fulfillment)
        ok, err = validate_stars_pre_checkout(
            bot_id=123456789,
            telegram_user_id=buyer.telegram_id,
            invoice_payload=invoice_payload,
            currency="XTR",
            total_amount=120,
        )
        self.assertTrue(ok, err)

        confirmed_attempt = confirm_stars_successful_payment(
            bot_id=123456789,
            telegram_user_id=buyer.telegram_id,
            invoice_payload=invoice_payload,
            currency="XTR",
            total_amount=120,
            telegram_payment_charge_id="stars-chg-manual-1",
            provider_payment_charge_id="stars-prov-manual-1",
        )
        self.assertIsNotNone(confirmed_attempt)
        self.assertEqual(confirmed_attempt.status, PaymentAttempt.Status.CONFIRMED)
        order.refresh_from_db()
        self.assertEqual(order.manual_fulfillment_status, Order.ManualFulfillmentStatus.WAITING_OPERATOR)
        self.assertEqual(int(confirmed_toman_balance(buyer.pk)), 0)

        refunded = refund_manual_order_to_wallet(
            order_id=order.pk,
            reason="ایمیل ارسال‌شده قبلاً دارای اشتراک فعال سالانه است",
            actor=support_staff,
        )
        self.assertEqual(refunded.manual_fulfillment_status, Order.ManualFulfillmentStatus.REFUNDED)
        self.assertEqual(refunded.manual_fulfilled_by_id, support_staff.pk)
        self.assertEqual(int(confirmed_toman_balance(buyer.pk)), 240000)
        self.assertEqual(int(refunded.settlement.refunded_amount), 240000)
        self.assertTrue(
            CreditEntry.objects.filter(
                customer=buyer,
                order=order,
                kind=CreditEntry.Kind.REFUND,
                amount=240000,
                confirmed=True,
            ).exists()
        )
        buyer_notif = CustomerNotification.objects.get(
            order=order,
            kind=CustomerNotification.Kind.MANUAL_REFUND,
            chat_id=buyer.telegram_id,
        )
        self.assertIn("۲۴۰٬۰۰۰ تومان", buyer_notif.text)

        with self.assertRaises(ValidationError):
            refund_manual_order_to_wallet(order_id=order.pk, reason="تلاش تکراری")
        with self.assertRaises(ValidationError):
            complete_manual_order_delivery(order_id=order.pk, delivery_note="تحویل پس از لغو")
