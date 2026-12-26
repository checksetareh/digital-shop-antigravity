"""Domain, security, extensible adapter registry, 2-phase polling, smart fallback, and Django Admin tests for Supplier API Resell."""

import base64
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from catalog import selectors as catalog_selectors
from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings, SupplierProvider
from catalog.services import archive_supplier_providers, restore_supplier_providers
from orders.delivery import claim_delivery, finish_delivery, load_delivery, request_redelivery
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.manual_fulfillment import waiting_manual_orders
from orders.models import (
    AdminAlertEvent,
    AdminAlertSettings,
    Customer,
    CustomerNotification,
    DeliveryJob,
    Order,
    SupplierFulfillmentJob,
)
from orders.supplier_adapters import (
    BaseSupplierAdapter,
    SupplierBalanceResult,
    SupplierConnectionConfig,
    SupplierOrderRequest,
    SupplierOrderResult,
    SupplierRemoteService,
    _ADAPTER_REGISTRY,
    register_supplier_adapter,
    supplier_adapter_choices,
)
from orders.suppliers import (
    check_and_record_supplier_health,
    fetch_supplier_remote_services,
    retry_supplier_fulfillment,
    run_one_supplier_job_sync,
)
from orders.wallet import adjust_customer_credit, purchase_with_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"s" * 32).decode("ascii")
ADMIN_TG_ID = 960000001


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_TG_ID}),
)
class SupplierProviderModelAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", verbosity=0)
        StorefrontSettings.objects.create(store_name="فروشگاه تست فروش مجدد", store_credit_enabled=True)
        cls.category = Category.objects.create(name="اشتراک‌های همکاری", slug="resell-cat")
        cls.product = Product.objects.create(
            category=cls.category,
            name="لایسنس نورد وی‌پی‌ان",
            slug="resell-nord-license",
        )

        cls.sim_provider = SupplierProvider(
            name="ربات شبیه‌ساز عمده",
            slug="sim-upstream-bot",
            bot_username="SimUpstreamBot",
            adapter_key="sandbox_simulator",
        )
        cls.sim_provider.set_api_key("super_secret_supplier_token_ABCD")
        cls.sim_provider.full_clean()
        cls.sim_provider.save()

        cls.resell_plan = ProductPlan.objects.create(
            product=cls.product,
            name="یک‌ساله تحویل آنی",
            price=350000,
            duration_days=365,
            supplier_provider=cls.sim_provider,
            supplier_service_id="SIM-LICENSE-30D",
            supplier_cost_price=220000,
        )

        User = get_user_model()
        cls.ops_staff = User.objects.create_user(username="ops-sup", password="x", is_staff=True)
        cls.ops_staff.groups.add(Group.objects.get(name=OPERATIONS))

        cls.support_staff = User.objects.create_user(username="support-sup", password="x", is_staff=True)
        cls.support_staff.groups.add(Group.objects.get(name=SUPPORT))

        cls.catalog_staff = User.objects.create_user(username="cat-sup", password="x", is_staff=True)
        cls.catalog_staff.groups.add(Group.objects.get(name=CATALOG))

    def test_api_key_encrypted_at_rest_and_ssrf_private_hosts_blocked(self):
        self.assertNotIn("super_secret_supplier_token_ABCD", self.sim_provider.api_key_ciphertext)
        self.assertEqual(self.sim_provider.api_key_hint, "••••••ABCD")
        self.assertEqual(self.sim_provider.get_api_key(), "super_secret_supplier_token_ABCD")
        self.assertEqual(self.sim_provider.bot_username, "@SimUpstreamBot")

        for unsafe_url in (
            "http://api.partnerbot.example/v1",
            "https://localhost:8443/api",
            "https://127.0.0.1/api",
            "https://192.168.1.50/api",
            "https://169.254.169.254/latest/meta-data",
        ):
            bad = SupplierProvider(
                name="تأمین‌کننده نامعتبر",
                slug="bad-sup",
                adapter_key="generic_json_rest",
                base_url=unsafe_url,
            )
            with self.assertRaises(ValidationError):
                bad.full_clean()

    def test_single_query_home_snapshot_low_stock_exclusion_and_supplier_archive_cascade(self):
        with self.assertNumQueries(1):
            snap = catalog_selectors.get_home_snapshot()
        self.assertEqual(len(snap.products), 1)
        self.assertEqual(snap.products[0].available_count, 0)
        self.assertTrue(snap.products[0].has_supplier_plan)
        self.assertNotIn(
            self.resell_plan.pk,
            list(catalog_selectors.low_stock_plans(5).values_list("pk", flat=True)),
        )

        # Archiving the supplier pauses its plans in sellable() automatically; restoring resumes them!
        archive_supplier_providers(SupplierProvider.objects.filter(pk=self.sim_provider.pk))
        self.assertFalse(ProductPlan.objects.sellable().filter(pk=self.resell_plan.pk).exists())
        self.assertEqual(len(catalog_selectors.get_home_snapshot().products), 0)

        restore_supplier_providers(SupplierProvider.objects.filter(pk=self.sim_provider.pk))
        self.assertTrue(ProductPlan.objects.sellable().filter(pk=self.resell_plan.pk).exists())
        self.assertEqual(len(catalog_selectors.get_home_snapshot().products), 1)

    def test_custom_adapter_registration_extensibility(self):
        key = "test_custom_partner_bot_v1"
        try:
            @register_supplier_adapter
            class CustomPartnerBotAdapter(BaseSupplierAdapter):
                pass

            CustomPartnerBotAdapter.key = key
        except ValueError:
            pass

        class MyTelegramPartnerAdapter(BaseSupplierAdapter):
            key = "custom_tg_partner_v1"
            label = "ربات اختصاصی همکار تستی"
            description = "آداپتور سفارشی تست توسعه"
            requires_base_url = False

            def check_health_and_balance(self, cfg: SupplierConnectionConfig) -> SupplierBalanceResult:
                return SupplierBalanceResult(ok=True, balance=Decimal("990000"), currency="تومان", message="متصل")

            def fetch_services(self, cfg: SupplierConnectionConfig) -> list[SupplierRemoteService]:
                return [SupplierRemoteService(service_id="CUST-1", name="سرویس سفارشی")]

            def place_order(self, cfg: SupplierConnectionConfig, req: SupplierOrderRequest) -> SupplierOrderResult:
                return SupplierOrderResult(outcome="completed", remote_order_id="C-1", delivery_payload="CODE-CUSTOM")

        try:
            register_supplier_adapter(MyTelegramPartnerAdapter)
            choice_keys = [k for k, _ in supplier_adapter_choices()]
            self.assertIn("custom_tg_partner_v1", choice_keys)
        finally:
            _ADAPTER_REGISTRY.pop("custom_tg_partner_v1", None)

    def test_django_admin_supplier_management_never_exposes_secret_and_checks_live_health(self):
        self.client.force_login(self.ops_staff)
        add_url = reverse("admin:catalog_supplierprovider_add")
        resp = self.client.post(
            add_url,
            {
                "name": "ربات تأمین‌کننده جدید وب",
                "slug": "web-added-supplier",
                "bot_username": "@WebPartnerBot",
                "adapter_key": "sandbox_simulator",
                "base_url": "",
                "auth_scheme": "bearer",
                "new_api_key": "TOP_SECRET_WEB_KEY_7788",
                "timeout_seconds": 15,
                "max_auto_retries": 3,
                "fallback_to_manual_on_error": "on",
                "adapter_config": '{"simulated_balance": 8500000}',
                "is_active": "on",
                "sort_order": 2,
                "_save": "Save",
            },
        )
        self.assertEqual(resp.status_code, 302)
        created = SupplierProvider.objects.get(slug="web-added-supplier")
        self.assertEqual(created.get_api_key(), "TOP_SECRET_WEB_KEY_7788")
        self.assertEqual(created.api_key_hint, "••••••7788")

        change_url = reverse("admin:catalog_supplierprovider_change", args=[created.pk])
        detail_resp = self.client.get(change_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "••••••7788")
        self.assertNotContains(detail_resp, "TOP_SECRET_WEB_KEY_7788")

        action_token = detail_resp.context["supplier_action_token"]
        health_url = reverse("admin:catalog_supplierprovider_check_health", args=[created.pk])
        health_resp = self.client.post(health_url, {"supplier_token": action_token})
        self.assertRedirects(health_resp, change_url)
        created.refresh_from_db()
        self.assertEqual(created.last_health_status, SupplierProvider.HealthStatus.OK)
        self.assertEqual(created.last_known_balance, Decimal("8500000"))

        services_url = reverse("admin:catalog_supplierprovider_fetch_services", args=[created.pk])
        srv_resp = self.client.post(services_url, {"supplier_token": action_token}, follow=True)
        self.assertContains(srv_resp, "SIM-LICENSE-30D")


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({ADMIN_TG_ID}),
)
class SupplierFulfillmentWorkerAndFallbackTests(TransactionTestCase):
    def setUp(self):
        call_command("setup_shop_roles", verbosity=0)
        StorefrontSettings.objects.create(store_name="فروشگاه تست ورکر API", store_credit_enabled=True)
        AdminAlertSettings.objects.create(
            enabled=True,
            target_chat_id=-100444555666,
            notify_successful_purchase=True,
            notify_low_stock=True,
            low_stock_threshold=3,
        )
        self.buyer = Customer.objects.create(telegram_id=730000001, display_name="خریدار API")
        adjust_customer_credit(
            customer=self.buyer,
            amount=2000000,
            note="شارژ تست فروش مجدد",
            reference="sup-worker-seed-1",
        )
        cat = Category.objects.create(name="سرویس‌های API", slug="api-worker-cat")
        self.product = Product.objects.create(category=cat, name="اکانت پرمیوم API", slug="api-worker-prod")

        self.rest_supplier = SupplierProvider(
            name="ربات همکار REST",
            slug="rest-partner-bot",
            bot_username="@RestPartnerBot",
            adapter_key="generic_json_rest",
            base_url="https://api.restpartner.example/v1",
            auth_scheme=SupplierProvider.AuthScheme.BEARER,
            max_auto_retries=2,
            fallback_to_manual_on_error=True,
            adapter_config={"order_path": "/bot/orders", "delivery_fields": ["data.voucher"]},
        )
        self.rest_supplier.set_api_key("REST_TOKEN_9999")
        self.rest_supplier.full_clean()
        self.rest_supplier.save()

        self.rest_plan = ProductPlan.objects.create(
            product=self.product,
            name="یک‌ماهه با ایمیل مشتری",
            price=300000,
            duration_days=30,
            supplier_provider=self.rest_supplier,
            supplier_service_id="PARTNER-PLUS-30",
            supplier_cost_price=210000,
            requires_customer_input=True,
            customer_input_prompt="ایمیل اکانت خود را وارد کنید:",
            activation_guide="کد تحویلی را در بخش Redeem وارد نمایید.",
        )

        self.v2_supplier = SupplierProvider(
            name="پنل نمایندگی V2",
            slug="v2-partner-panel",
            adapter_key="reseller_api_v2",
            base_url="https://panel.v2partner.example/api/v2",
            auth_scheme=SupplierProvider.AuthScheme.BODY_KEY,
        )
        self.v2_supplier.set_api_key("V2_KEY_5555")
        self.v2_supplier.full_clean()
        self.v2_supplier.save()

        self.v2_plan = ProductPlan.objects.create(
            product=self.product,
            name="اشتراک دو مرحله‌ای V2",
            price=200000,
            duration_days=30,
            supplier_provider=self.v2_supplier,
            supplier_service_id="402",
        )

    def test_generic_rest_instant_fulfillment_encrypts_payload_delivers_and_records_profit_alert(self):
        res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.rest_plan.pk,
            quoted_price=300000,
            attempt_key="sup-rest-ok-1",
            customer_input="buyer.vip@example.com",
        )
        order = res.order
        self.assertFalse(StockUnit.objects.filter(order=order).exists())
        self.assertTrue(order.is_supplier_fulfillment)
        self.assertEqual(order.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.QUEUED)
        self.assertFalse(DeliveryJob.objects.filter(order=order).exists())

        # Group alert includes gross profit (300,000 - 210,000 = 90,000 Toman) and ZERO low-stock alerts
        alert = AdminAlertEvent.objects.get(order=order, kind=AdminAlertEvent.Kind.PURCHASE)
        self.assertIn("۹۰٬۰۰۰ تومان", alert.text)
        self.assertIn("buyer.vip@example.com", alert.text)
        self.assertFalse(AdminAlertEvent.objects.filter(kind=AdminAlertEvent.Kind.LOW_STOCK).exists())

        captured_calls = []

        def fake_http(*, url, method="GET", headers=None, json_body=None, form_body=None, timeout_seconds=15):
            captured_calls.append((url, method, headers, json_body))
            return 200, {"ok": True, "order_id": "REM-7701", "data": {"voucher": "VOUCHER-XYZ-9876"}}

        with patch("orders.supplier_adapters.perform_supplier_http_request", side_effect=fake_http):
            outcome, oid = run_one_supplier_job_sync()

        self.assertEqual(outcome, "completed")
        self.assertEqual(oid, order.pk)
        self.assertEqual(len(captured_calls), 1)
        called_url, called_method, called_headers, called_json = captured_calls[0]
        self.assertEqual(called_url, "https://api.restpartner.example/v1/bot/orders")
        self.assertEqual(called_method, "POST")
        self.assertEqual(called_headers["Authorization"], "Bearer REST_TOKEN_9999")
        self.assertIn("X-Idempotency-Key", called_headers)
        self.assertEqual(called_json["service_id"], "PARTNER-PLUS-30")
        self.assertEqual(called_json["customer_input"], "buyer.vip@example.com")

        order.refresh_from_db()
        self.assertEqual(order.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.DELIVERED)
        self.assertEqual(order.supplier_remote_order_id, "REM-7701")
        self.assertNotIn("VOUCHER-XYZ-9876", order.supplier_delivery_ciphertext)

        # Delivery worker loads decrypted payload + activation guide and supports redelivery
        lease = claim_delivery()
        self.assertIsNotNone(lease)
        delivery_data = load_delivery(lease)
        self.assertEqual(delivery_data.payload, "VOUCHER-XYZ-9876")
        self.assertIn("Redeem", delivery_data.guide)
        self.assertTrue(finish_delivery(lease, 888))
        self.assertTrue(request_redelivery(customer=self.buyer, order_id=order.pk, expected_attempts=1))

    def test_two_phase_polling_and_fallback_to_manual_with_web_admin_one_click_retry(self):
        # 1. 2-Phase Async Polling on Reseller API v2 (`action=add` -> `processing` -> `action=status` -> `completed`)
        order_poll = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.v2_plan.pk,
            quoted_price=200000,
            attempt_key="sup-v2-poll-1",
        ).order

        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(200, {"order": 99123}),
        ):
            outcome1, _ = run_one_supplier_job_sync()
        self.assertEqual(outcome1, "polling")
        order_poll.refresh_from_db()
        self.assertEqual(order_poll.supplier_remote_order_id, "99123")
        self.assertEqual(order_poll.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.REMOTE_PROCESSING)

        # Make polling job due immediately for second tick
        SupplierFulfillmentJob.objects.filter(order=order_poll).update(
            available_at=order_poll.placed_at
        )
        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(200, {"status": "Completed", "credentials": "user: v2vip | pass: P@ss2026"}),
        ):
            outcome2, _ = run_one_supplier_job_sync()
        self.assertEqual(outcome2, "completed")
        order_poll.refresh_from_db()
        self.assertEqual(order_poll.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.DELIVERED)

        # 2. Upstream Error -> Automatic Fallback to Operator `/manual` -> Admin 1-Click Retry -> Success!
        order_fb = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.rest_plan.pk,
            quoted_price=300000,
            attempt_key="sup-rest-fallback-1",
            customer_input="fallback.user@example.com",
        ).order

        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(400, {"ok": False, "error": "موجودی کیف‌پول نماینده نزد ربات مرجع کافی نیست"}),
        ):
            fb_outcome, _ = run_one_supplier_job_sync()

        self.assertEqual(fb_outcome, "fallback_manual")
        order_fb.refresh_from_db()
        self.assertTrue(order_fb.is_manual_fulfillment)
        self.assertEqual(order_fb.manual_fulfillment_status, Order.ManualFulfillmentStatus.WAITING_OPERATOR)
        self.assertEqual(order_fb.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.FALLBACK_MANUAL)
        self.assertIn(order_fb.pk, list(waiting_manual_orders().values_list("pk", flat=True)))
        self.assertTrue(
            CustomerNotification.objects.filter(
                order=order_fb,
                kind=CustomerNotification.Kind.SUPPLIER_FALLBACK_OP,
                chat_id=ADMIN_TG_ID,
            ).exists()
        )

        # Test signed Web Admin retry endpoint (/admin/orders/order/<id>/retry-supplier/)
        User = get_user_model()
        ops_user = User.objects.create_user(username="ops-retry-web", is_staff=True)
        ops_user.groups.add(Group.objects.get(name=OPERATIONS))
        cat_user = User.objects.create_user(username="cat-retry-web", is_staff=True)
        cat_user.groups.add(Group.objects.get(name=CATALOG))

        retry_url = reverse("admin:orders_order_retry_supplier", args=[order_fb.pk])
        detail_url = reverse("admin:orders_order_change", args=[order_fb.pk])

        self.client.force_login(cat_user)
        self.assertEqual(self.client.post(retry_url, {}).status_code, 403)

        self.client.force_login(ops_user)
        det_resp = self.client.get(detail_url)
        retry_token = det_resp.context["supplier_retry_token"]
        self.assertContains(det_resp, "تلاش مجدد ارسال خودکار سفارش به API تأمین‌کننده")

        post_resp = self.client.post(retry_url, {"retry_token": retry_token})
        self.assertRedirects(post_resp, detail_url)

        order_fb.refresh_from_db()
        self.assertFalse(order_fb.is_manual_fulfillment)
        self.assertEqual(order_fb.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.QUEUED)

        with patch(
            "orders.supplier_adapters.perform_supplier_http_request",
            return_value=(200, {"ok": True, "order_id": "REM-9902", "data": {"voucher": "RECOVERED-CODE-111"}}),
        ):
            rec_outcome, _ = run_one_supplier_job_sync()
        self.assertEqual(rec_outcome, "completed")
        order_fb.refresh_from_db()
        self.assertEqual(order_fb.supplier_fulfillment_status, Order.SupplierFulfillmentStatus.DELIVERED)
