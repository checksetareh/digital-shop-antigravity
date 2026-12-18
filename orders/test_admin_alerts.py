import base64
from io import StringIO

from aiogram import Bot
from aiogram.methods import SendMessage
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.selectors import low_stock_plans
from catalog.stock import create_stock_unit
from orders.alerts import get_alert_runtime_config
from orders.gateways import PaymentGatewaySettings
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import AdminAlertEvent, AdminAlertSettings, Customer
from orders.test_delivery import DeliverySession
from orders.wallet import adjust_customer_credit, purchase_with_wallet
from orders.wallet_topups import confirm_stars_wallet_topup, start_stars_wallet_topup
from telegram_bot.alert_worker import process_one_admin_alert


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"a" * 32).decode("ascii")
GROUP_CHAT_ID = -1009988776655


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class AutomatedGroupAlertsEngineAndWebAdminTests(TransactionTestCase):
    def setUp(self):
        call_command("setup_shop_roles", stdout=StringIO())
        StorefrontSettings.objects.create(store_name="فروشگاه اعلان", store_credit_enabled=True)
        PaymentGatewaySettings.objects.create(stars_enabled=True, toman_per_star=2000)

        self.cat = Category.objects.create(name="هوش مصنوعی", slug="alert-ai")
        self.prod = Product.objects.create(category=self.cat, name="جمینای پرو", slug="alert-gemini")
        self.plan = ProductPlan.objects.create(product=self.prod, name="ماهانه", price=100000, duration_days=30)
        self.other_plan = ProductPlan.objects.create(product=self.prod, name="سالانه", price=900000, duration_days=365)

        for i in range(5):
            create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload=f"ALERT-P1-{i}")
        for i in range(6):
            create_stock_unit(plan=self.other_plan, kind=StockUnit.Kind.CODE, payload=f"ALERT-P2-{i}")

        self.buyer = Customer.objects.create(telegram_id=611222333, display_name="خریدار اعلان", username="alert_buyer")
        self.alert_settings = AdminAlertSettings.objects.create(
            enabled=True,
            target_chat_id=GROUP_CHAT_ID,
            target_chat_title="گروه اعلان فروش",
            notify_successful_purchase=True,
            notify_wallet_topup=True,
            notify_low_stock=True,
            low_stock_threshold=4,
        )

        self.staff = {}
        for idx, role in enumerate((SUPPORT, CATALOG, OPERATIONS)):
            u = get_user_model().objects.create_user(username=f"alert-staff-{idx}", is_staff=True)
            u.groups.add(Group.objects.get(name=role))
            self.staff[role] = u

        self.session = DeliverySession()
        self.bot = Bot("12345:synthetic", session=self.session)

    def _drain_alerts(self):
        count = 0
        while async_to_sync(process_one_admin_alert)(self.bot):
            count += 1
        return count

    def test_topup_purchase_custom_low_stock_threshold_dedup_and_toggles(self):
        # Initially plan has 5 available units and threshold is 4 -> neither plan is low-stock yet.
        self.assertEqual(list(low_stock_plans()), [])

        # 1. Gateway wallet top-up (Stars: 150,000 Toman = 75 XTR) -> enqueues 1 WALLET_TOPUP alert; replay is deduped!
        topup, payload = start_stars_wallet_topup(bot_id=777, customer=self.buyer, amount=150000)
        confirm_stars_wallet_topup(
            bot_id=777,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=75,
            telegram_payment_charge_id="alert_wt_charge_1",
        )
        confirm_stars_wallet_topup(
            bot_id=777,
            telegram_user_id=self.buyer.telegram_id,
            invoice_payload=payload,
            currency="XTR",
            total_amount=75,
            telegram_payment_charge_id="alert_wt_charge_1",
        )
        self.assertEqual(AdminAlertEvent.objects.filter(kind=AdminAlertEvent.Kind.WALLET_TOPUP).count(), 1)
        self.assertEqual(self._drain_alerts(), 1)
        topup_msg = self.session.sent[-1]
        self.assertIsInstance(topup_msg, SendMessage)
        self.assertEqual(topup_msg.chat_id, GROUP_CHAT_ID)
        self.assertIn("💳 شارژ موفق کیف‌پول مشتری", topup_msg.text)
        self.assertIn("۱۵۰٬۰۰۰ تومان", topup_msg.text)
        self.assertIn("@alert_buyer", topup_msg.text)

        # 2. Purchase 1 unit of self.plan -> remaining available drops from 5 to 4 (== threshold 4)!
        # Enqueues BOTH PURCHASE and LOW_STOCK alerts in the same transaction, and low_stock_plans() now includes self.plan!
        purchase_with_wallet(customer=self.buyer, plan_id=self.plan.pk, quoted_price=100000, attempt_key="al-buy-1")
        self.assertEqual(list(low_stock_plans()), [self.plan])
        self.assertEqual(self._drain_alerts(), 2)

        purchase_msg, low_stock_msg = self.session.sent[-2], self.session.sent[-1]
        self.assertIn("🟢 خرید موفق جدید در فروشگاه", purchase_msg.text)
        self.assertIn("جمینای پرو", purchase_msg.text)
        self.assertIn("۴ عدد", purchase_msg.text)

        self.assertIn("⚠️ هشدار موجودی اندک محصول", low_stock_msg.text)
        self.assertIn("موجودی آزاد باقی‌مانده · ۴ عدد", low_stock_msg.text)
        self.assertIn("حد آستانهٔ تنظیم‌شده در پنل · ۴ عدد", low_stock_msg.text)

        # 3. Turn OFF master switch -> subsequent top-ups and purchases enqueue ZERO group alerts!
        self.alert_settings.enabled = False
        self.alert_settings.save(update_fields=["enabled"])
        adjust_customer_credit(
            customer=self.buyer, amount=200000, note="شارژ دستی", reference="al-man-1", actor=self.staff[OPERATIONS],
        )
        purchase_with_wallet(customer=self.buyer, plan_id=self.plan.pk, quoted_price=100000, attempt_key="al-buy-2")
        self.assertEqual(self._drain_alerts(), 0)

    def test_web_admin_settings_permissions_threshold_edit_and_test_button(self):
        changelist = reverse("admin:orders_adminalertsettings_changelist")
        change_url = reverse("admin:orders_adminalertsettings_change", args=[1])
        test_url = reverse("admin:orders_adminalertsettings_send_test")
        events_url = reverse("admin:orders_adminalertevent_changelist")

        # SUPPORT denied 403.
        self.client.force_login(self.staff[SUPPORT])
        self.assertEqual(self.client.get(changelist).status_code, 403)
        self.assertEqual(self.client.post(test_url).status_code, 403)

        # CATALOG has read-only view of alert settings (to see low-stock threshold) and cannot POST modifications.
        self.client.force_login(self.staff[CATALOG])
        self.assertRedirects(self.client.get(changelist), change_url)
        self.assertEqual(self.client.post(change_url, {"low_stock_threshold": "9"}).status_code, 403)
        self.assertEqual(self.client.post(test_url).status_code, 403)

        # OPERATIONS edits group Chat ID, toggles flags, updates exact low_stock_threshold to 6, and triggers test alert!
        self.client.force_login(self.staff[OPERATIONS])
        self.assertRedirects(self.client.get(changelist), change_url)
        save_resp = self.client.post(
            change_url,
            {
                "enabled": "on",
                "target_chat_id": "-1001122334455",
                "target_chat_title": "گروه جدید مدیریت",
                "notify_successful_purchase": "on",
                "notify_low_stock": "on",
                "low_stock_threshold": "6",
                "_save": "Save",
            },
        )
        self.assertEqual(save_resp.status_code, 302)
        cfg = get_alert_runtime_config()
        self.assertEqual((cfg.enabled, cfg.target_chat_id, cfg.low_stock_threshold, cfg.notify_wallet_topup),
                         (True, -1001122334455, 6, False))
        # With threshold=6, both self.plan (5) and self.other_plan (6) now match low_stock_plans()!
        self.assertCountEqual(list(low_stock_plans()), [self.plan, self.other_plan])

        test_resp = self.client.post(test_url)
        self.assertRedirects(test_resp, change_url)
        self.assertEqual(self._drain_alerts(), 1)
        self.assertEqual(self.session.sent[-1].chat_id, -1001122334455)
        self.assertIn("🧪 پیام آزمایشی اتصال سیستم اعلان خودکار", self.session.sent[-1].text)
        self.assertEqual(self.client.get(events_url).status_code, 200)
