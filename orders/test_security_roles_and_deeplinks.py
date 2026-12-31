"""Domain tests for Milestone 20: anti-hoarding reservation cap, sales pause/maintenance, granular RBAC, and deep-links."""

import base64
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings, TOMAN_UNIT
from catalog.selectors import toggle_storefront_flag, update_storefront_security_settings
from catalog.stock import create_stock_unit
from orders.bot_permissions import (
    ROLE_C2C_OP,
    ROLE_FULL_ADMIN,
    ROLE_OPS_ALL,
    ROLE_OWNER,
    ROLE_STOCK_MGR,
    ROLE_SUPPORT_OP,
    SCOPE_ANY_STAFF,
    SCOPE_C2C_MANAGE_CARDS,
    SCOPE_C2C_REVIEW,
    SCOPE_COUPONS,
    SCOPE_MANUAL_FULFILL,
    SCOPE_STOCK,
    SCOPE_SUPER,
    SCOPE_TICKETS,
    authorized_chat_ids_for_scope,
    has_bot_permission,
    resolve_bot_staff_role,
    set_customer_bot_admin_role,
)
from orders.card_to_card import (
    approve_card_to_card_submission,
    authorized_c2c_operator_chat_ids,
    create_destination_bank_card,
    start_order_card_to_card_checkout,
    start_topup_card_to_card_checkout,
    submit_card_to_card_receipt,
)
from orders.gateways import start_toman_gateway_checkout
from orders.loyalty import ensure_customer_referral_code
from orders.manual_fulfillment import enqueue_manual_order_operator_notifications
from orders.models import (
    CardToCardSubmission,
    Customer,
    CustomerNotification,
    LoyaltyRewardSettings,
    Order,
    PaymentGatewaySettings,
    SupportNotification,
)
from orders.reservations import start_purchase
from orders.security_guards import (
    ActiveReservationsCapReached,
    MaintenanceModeActive,
    SalesPausedError,
    cancel_customer_unpaid_open_reservations,
    check_bot_user_rate_limit,
)
from orders.support import authorized_admin_chat_ids, create_support_ticket
from orders.wallet import adjust_customer_credit, confirmed_toman_balance, purchase_with_wallet
from orders.wallet_topups import start_toman_wallet_topup
from telegram_bot.deep_links import (
    build_bot_deep_link_url,
    build_channel_promotional_post_sync,
    build_inline_query_results_sync,
    parse_start_deep_link,
    resolve_deep_link_catalog_callback_sync,
)


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"r" * 32).decode("ascii")
OWNER_ID = 977700001


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({OWNER_ID}),
    ALLOWED_HOSTS=["pay.example.test", "testserver", "127.0.0.1", "localhost"],
    TELEGRAM_BOT_USERNAME="TestAccountShopBot",
)
class AntiHoardingAndMaintenanceDomainTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه تست امنیت",
            store_credit_enabled=True,
            max_active_reservations_enabled=True,
            max_active_reservations_per_customer=2,
            bot_rate_limit_enabled=True,
            bot_rate_limit_per_window=5,
        )
        PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            card_to_card_enabled=True,
            public_base_url="https://pay.example.test",
        )
        self.card = create_destination_bank_card(
            card_number="6104337812345678",
            bank_name="بانک ملت",
            holder_name="علی رضایی",
            daily_limit_toman=0,
        )
        cat = Category.objects.create(name="اشتراک ویژه", slug="sec-cat")
        prod = Product.objects.create(category=cat, name="اکانت اسپاتیفای", slug="sec-prod")
        self.plan = ProductPlan.objects.create(
            product=prod,
            name="یک‌ماهه",
            duration_days=30,
            price=Decimal("180000"),
        )
        for idx in range(5):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"SPOT-CODE-{idx}")
        self.buyer = Customer.objects.create(telegram_id=877700001, display_name="خریدار اول", username="buyer_sec")
        adjust_customer_credit(customer=self.buyer, amount=Decimal("500000"), note="اعتبار اولیه", reference="sec-seed-1")

    def test_anti_hoarding_cap_blocks_excess_reservations_and_self_service_cancel_frees_stock_safely(self):
        # 1. Buyer opens 2 unpaid reservations (reaching max_active_reservations_per_customer = 2)
        o1 = start_purchase(customer=self.buyer, plan=self.plan, attempt_key="hoard-1")
        sub2 = start_order_card_to_card_checkout(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
        )
        self.assertEqual(StockUnit.objects.filter(plan=self.plan, status=StockUnit.Status.RESERVED).count(), 2)

        # 2. A 3rd concurrent reservation attempt is blocked by ActiveReservationsCapReached!
        with self.assertRaises(ActiveReservationsCapReached) as ctx:
            start_purchase(customer=self.buyer, plan=self.plan, attempt_key="hoard-3")
        self.assertEqual(ctx.exception.limit, 2)
        self.assertEqual(ctx.exception.active_count, 2)

        # 3. Expired historical PENDING orders do NOT count against the cap
        Order.objects.filter(pk=o1.pk).update(reserved_until=timezone.now() - timedelta(minutes=1))
        o3 = start_purchase(customer=self.buyer, plan=self.plan, attempt_key="hoard-3-after-exp")
        self.assertEqual(o3.status, Order.Status.PENDING)

        # 4. Buyer submits receipt on sub2 (putting sub2 into PENDING_REVIEW).
        # Self-service cancel must cancel o3 (unpaid abandoned) and release its stock unit,
        # while keeping sub2's order untouched for operator review!
        submit_card_to_card_receipt(
            customer=self.buyer,
            submission_id=sub2.pk,
            tracking_code="TRK-99887766",
        )
        cancelled_cnt = cancel_customer_unpaid_open_reservations(self.buyer)
        self.assertEqual(cancelled_cnt, 1)
        o3.refresh_from_db()
        self.assertEqual(o3.status, Order.Status.CANCELLED)
        sub2.refresh_from_db()
        self.assertEqual(sub2.status, CardToCardSubmission.Status.PENDING_REVIEW)
        self.assertEqual(sub2.order.status, Order.Status.PENDING)

        # 5. Disabling max_active_reservations_enabled allows unlimited reservations when admin wants
        toggle_storefront_flag("max_active_reservations_enabled")
        o4 = start_purchase(customer=self.buyer, plan=self.plan, attempt_key="hoard-4")
        o5 = start_purchase(customer=self.buyer, plan=self.plan, attempt_key="hoard-5")
        self.assertEqual(o4.status, Order.Status.PENDING)
        self.assertEqual(o5.status, Order.Status.PENDING)

    def test_sales_pause_and_maintenance_block_new_checkouts_without_blocking_in_flight_settlement(self):
        # 1. Buyer starts & submits a C2C order BEFORE sales are paused
        in_flight_sub = start_order_card_to_card_checkout(
            customer=self.buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
        )
        submit_card_to_card_receipt(
            customer=self.buyer,
            submission_id=in_flight_sub.pk,
            tracking_code="INFLIGHT-1234",
        )

        # 2. Admin activates emergency sales pause with custom message
        update_storefront_security_settings(sales_pause_message="فروش به دلیل بروزرسانی انبار ۱۵ دقیقه متوقف است.")
        toggle_storefront_flag("sales_paused_enabled")

        # 3. All NEW purchases (gateway, wallet, C2C) and NEW wallet top-ups are blocked with custom message
        with self.assertRaises(SalesPausedError) as p_err:
            start_purchase(customer=self.buyer, plan=self.plan, attempt_key="paused-ord-1")
        self.assertIn("۱۵ دقیقه", " ".join(p_err.exception.messages))

        with self.assertRaises(SalesPausedError):
            purchase_with_wallet(
                customer=self.buyer,
                plan_id=self.plan.pk,
                quoted_price=self.plan.price,
                attempt_key="paused-wal-1",
            )
        with self.assertRaises(SalesPausedError):
            start_toman_wallet_topup(customer=self.buyer, amount=Decimal("100000"))
        with self.assertRaises(SalesPausedError):
            start_topup_card_to_card_checkout(customer=self.buyer, amount=Decimal("100000"))

        # 4. In-flight already-submitted order STILL settles cleanly!
        res = approve_card_to_card_submission(submission_id=in_flight_sub.pk, actor_telegram_id=OWNER_ID)
        self.assertTrue(res.changed)
        in_flight_sub.order.refresh_from_db()
        self.assertEqual(in_flight_sub.order.status, Order.Status.CONFIRMED)

        # 5. Full maintenance mode raises MaintenanceModeActive
        toggle_storefront_flag("maintenance_mode_enabled")
        with self.assertRaises(MaintenanceModeActive):
            start_purchase(customer=self.buyer, plan=self.plan, attempt_key="maint-ord-1")

    def test_sliding_window_rate_limiter_throttles_regular_user_and_exempts_bot_staff(self):
        op = Customer.objects.create(
            telegram_id=877700999,
            display_name="اپراتور شیفت",
            is_bot_admin=True,
            bot_admin_role=ROLE_SUPPORT_OP,
        )
        # Regular user allowed 5 requests in 10s window, 6th is throttled
        for _ in range(5):
            ok, retry = check_bot_user_rate_limit(bot_id=1, telegram_id=self.buyer.telegram_id)
            self.assertTrue(ok)
            self.assertEqual(retry, 0)
        ok_6th, retry_6th = check_bot_user_rate_limit(bot_id=1, telegram_id=self.buyer.telegram_id)
        self.assertFalse(ok_6th)
        self.assertGreaterEqual(retry_6th, 1)

        # Owner and DB shift operator are completely exempt even after 20 rapid calls
        for _ in range(15):
            self.assertTrue(check_bot_user_rate_limit(bot_id=1, telegram_id=OWNER_ID)[0])
            self.assertTrue(check_bot_user_rate_limit(bot_id=1, telegram_id=op.telegram_id)[0])


@override_settings(
    STOCK_MASTER_KEY=TEST_STOCK_KEY,
    BOT_ADMIN_IDS=frozenset({OWNER_ID}),
    TELEGRAM_BOT_USERNAME="TestAccountShopBot",
)
class GranularBotRolesAndDeepLinksTests(TestCase):
    def setUp(self):
        cache.clear()
        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه نقش‌ها و لینک مستقیم",
            store_credit_enabled=True,
            support_tickets_enabled=True,
            deep_linking_enabled=True,
            inline_mode_enabled=True,
        )
        LoyaltyRewardSettings.objects.create(pk=1, referral_enabled=True)
        cat = Category.objects.create(name="ابزار هوش مصنوعی", slug="rbac-cat")
        self.prod = Product.objects.create(
            category=cat,
            name="اکانت Claude Pro",
            slug="claude-pro",
            description="دسترسی کامل به مدل‌های جدید کلود",
        )
        self.plan = ProductPlan.objects.create(
            product=self.prod,
            name="یک‌ماهه اختصاصی",
            duration_days=30,
            price=Decimal("950000"),
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.TEXT, payload="CLAUDE-USER:PASS")

        self.full_adm = Customer.objects.create(
            telegram_id=888100001,
            display_name="مدیر کامل دیتابیس",
            is_bot_admin=True,
            bot_admin_role=ROLE_FULL_ADMIN,
        )
        self.ops_all = Customer.objects.create(
            telegram_id=888100002,
            display_name="اپراتور روزانه",
            is_bot_admin=True,
            bot_admin_role=ROLE_OPS_ALL,
        )
        self.support_op = Customer.objects.create(
            telegram_id=888100003,
            display_name="پشتیبان تیکت",
            is_bot_admin=True,
            bot_admin_role=ROLE_SUPPORT_OP,
        )
        self.c2c_op = Customer.objects.create(
            telegram_id=888100004,
            display_name="اپراتور کارت‌به‌کارت",
            is_bot_admin=True,
            bot_admin_role=ROLE_C2C_OP,
        )
        self.stock_mgr = Customer.objects.create(
            telegram_id=888100005,
            display_name="مسئول انبار",
            is_bot_admin=True,
            bot_admin_role=ROLE_STOCK_MGR,
        )
        self.regular_buyer = Customer.objects.create(
            telegram_id=888100099,
            display_name="مشتری عادی",
            username="regular_b",
        )

    def test_role_matrix_privilege_escalation_guards_and_scoped_operator_notifications(self):
        # 1. Verify exact scope matrix
        self.assertEqual(resolve_bot_staff_role(OWNER_ID), ROLE_OWNER)
        self.assertTrue(has_bot_permission(self.full_adm.telegram_id, SCOPE_SUPER))

        self.assertTrue(has_bot_permission(self.ops_all.telegram_id, SCOPE_ANY_STAFF))
        self.assertTrue(has_bot_permission(self.ops_all.telegram_id, SCOPE_TICKETS))
        self.assertTrue(has_bot_permission(self.ops_all.telegram_id, SCOPE_MANUAL_FULFILL))
        self.assertTrue(has_bot_permission(self.ops_all.telegram_id, SCOPE_C2C_REVIEW))
        self.assertFalse(has_bot_permission(self.ops_all.telegram_id, SCOPE_C2C_MANAGE_CARDS))
        self.assertFalse(has_bot_permission(self.ops_all.telegram_id, SCOPE_STOCK))
        self.assertFalse(has_bot_permission(self.ops_all.telegram_id, SCOPE_COUPONS))
        self.assertFalse(has_bot_permission(self.ops_all.telegram_id, SCOPE_SUPER))

        self.assertTrue(has_bot_permission(self.c2c_op.telegram_id, SCOPE_C2C_REVIEW))
        self.assertFalse(has_bot_permission(self.c2c_op.telegram_id, SCOPE_TICKETS))
        self.assertFalse(has_bot_permission(self.c2c_op.telegram_id, SCOPE_MANUAL_FULFILL))

        self.assertTrue(has_bot_permission(self.stock_mgr.telegram_id, SCOPE_STOCK))
        self.assertFalse(has_bot_permission(self.stock_mgr.telegram_id, SCOPE_COUPONS))
        self.assertFalse(has_bot_permission(self.stock_mgr.telegram_id, SCOPE_C2C_REVIEW))

        # 2. Privilege escalation guards:
        # - Shift operator cannot change roles
        with self.assertRaises(ValidationError):
            set_customer_bot_admin_role(
                customer_id=self.regular_buyer.pk,
                is_admin=True,
                role=ROLE_SUPPORT_OP,
                actor_telegram_id=self.ops_all.telegram_id,
            )
        # - DB full_admin can assign shift operator roles, but CANNOT mint another full_admin (only OWNER_ID can)
        with self.assertRaises(ValidationError):
            set_customer_bot_admin_role(
                customer_id=self.regular_buyer.pk,
                is_admin=True,
                role=ROLE_FULL_ADMIN,
                actor_telegram_id=self.full_adm.telegram_id,
            )
        promoted = set_customer_bot_admin_role(
            customer_id=self.regular_buyer.pk,
            is_admin=True,
            role=ROLE_C2C_OP,
            actor_telegram_id=self.full_adm.telegram_id,
        )
        self.assertTrue(promoted.is_bot_admin)
        self.assertEqual(promoted.bot_admin_role, ROLE_C2C_OP)
        set_customer_bot_admin_role(
            customer_id=self.regular_buyer.pk,
            is_admin=False,
            actor_telegram_id=OWNER_ID,
        )

        # 3. Scoped notifications:
        # - Ticket notifications go ONLY to owner, full_adm, ops_all, support_op (NOT c2c_op or stock_mgr)
        expected_ticket_admins = sorted([OWNER_ID, self.full_adm.telegram_id, self.ops_all.telegram_id, self.support_op.telegram_id])
        self.assertEqual(authorized_admin_chat_ids(), expected_ticket_admins)
        create_support_ticket(customer=self.regular_buyer, category="other", body="سلام مشکل ورود به اکانت دارم")
        notified_ticket_chats = sorted(SupportNotification.objects.values_list("chat_id", flat=True))
        self.assertEqual(notified_ticket_chats, expected_ticket_admins)

        # - C2C review alerts go ONLY to owner, full_adm, ops_all, c2c_op (NOT support_op or stock_mgr)
        expected_c2c_ops = sorted([OWNER_ID, self.full_adm.telegram_id, self.ops_all.telegram_id, self.c2c_op.telegram_id])
        self.assertEqual(authorized_c2c_operator_chat_ids(), expected_c2c_ops)

        # - Manual order alerts go ONLY to SCOPE_MANUAL_FULFILL (owner, full_adm, ops_all, support_op)
        now = timezone.now()
        manual_order = Order.objects.create(
            customer=self.regular_buyer,
            plan=self.plan,
            number="ORD-MAN-ROLE-1",
            product_name=self.prod.name,
            plan_name=self.plan.name,
            duration_days=30,
            quantity=1,
            unit_price_snapshot=Decimal("950000"),
            amount=Decimal("950000"),
            unit=TOMAN_UNIT,
            status=Order.Status.CONFIRMED,
            is_manual_fulfillment=True,
            attempt_key="man-role-1",
            reserved_until=now,
        )
        enqueue_manual_order_operator_notifications(order=manual_order)
        manual_notif_chats = sorted(
            CustomerNotification.objects.filter(
                order=manual_order,
                kind=CustomerNotification.Kind.MANUAL_ORDER_OP,
            ).values_list("chat_id", flat=True)
        )
        self.assertEqual(manual_notif_chats, expected_ticket_admins)

    def test_web_admin_moderation_page_assigns_bot_operator_role(self):
        User = get_user_model()
        su = User.objects.create_superuser(username="root_op_mgr", email="r@example.test", password="pw")
        self.client.force_login(su)
        mod_url = reverse("admin:orders_customer_moderate", args=[self.regular_buyer.pk])
        get_resp = self.client.get(mod_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "سطح دسترسی اپراتوری / مدیریتی در داخل ربات تلگرام")

        token = signing.dumps([su.pk, self.regular_buyer.pk], salt="orders.admin.customer-moderate")
        post_resp = self.client.post(
            mod_url,
            data={"token": token, "action": "set_bot_role", "bot_role_choice": ROLE_STOCK_MGR},
        )
        self.assertEqual(post_resp.status_code, 302)
        self.regular_buyer.refresh_from_db()
        self.assertTrue(self.regular_buyer.is_bot_admin)
        self.assertEqual(self.regular_buyer.bot_admin_role, ROLE_STOCK_MGR)

    def test_deep_links_parser_resolution_channel_post_and_inline_referral_cards(self):
        # 1. Parse combined deep-link + referral code
        dl = parse_start_deep_link(f"/start plan_{self.plan.pk}_ref_ab12cd")
        self.assertEqual(dl.target_kind, "plan")
        self.assertEqual(dl.object_id, self.plan.pk)
        self.assertEqual(dl.referral_code, "AB12CD")
        self.assertEqual(dl.forced_join_resume_key, f"plan:{self.plan.pk}")

        cb, notice = resolve_deep_link_catalog_callback_sync(dl)
        self.assertEqual(cb, f"catalog:plan:{self.plan.pk}")
        self.assertEqual(notice, "")

        # Single-plan product deep-link jumps directly to that plan summary!
        dl_prod = parse_start_deep_link(f"/start prod_{self.prod.pk}")
        cb_prod, _ = resolve_deep_link_catalog_callback_sync(dl_prod)
        self.assertEqual(cb_prod, f"catalog:plan:{self.plan.pk}")

        # 2. Promotional channel post builder
        post = build_channel_promotional_post_sync(self.plan.pk, bot_username="TestAccountShopBot")
        self.assertIsNotNone(post)
        self.assertIn("Claude Pro", post.text)
        btn = post.markup.inline_keyboard[0][0]
        self.assertEqual(
            btn.url,
            build_bot_deep_link_url("TestAccountShopBot", kind="plan", object_id=self.plan.pk),
        )

        # 3. Inline query embeds sharer's referral code automatically
        ref_code = ensure_customer_referral_code(self.regular_buyer)
        results = build_inline_query_results_sync(
            raw_query="Claude",
            sender_telegram_id=self.regular_buyer.telegram_id,
            bot_username="TestAccountShopBot",
        )
        self.assertEqual(len(results), 1)
        inline_btn = results[0].reply_markup.inline_keyboard[0][0]
        self.assertIn(f"?start=plan_{self.plan.pk}_ref_{ref_code}", inline_btn.url)

        # 4. Toggling inline_mode_enabled or deep_linking_enabled OFF disables them cleanly
        toggle_storefront_flag("inline_mode_enabled")
        self.assertEqual(
            build_inline_query_results_sync(
                raw_query="Claude",
                sender_telegram_id=self.regular_buyer.telegram_id,
                bot_username="TestAccountShopBot",
            ),
            [],
        )
        toggle_storefront_flag("deep_linking_enabled")
        cb_disabled, _ = resolve_deep_link_catalog_callback_sync(dl)
        self.assertEqual(cb_disabled, "catalog:home")
