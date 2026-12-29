"""Domain & Django Web Admin tests for optional Product Banner Media and Pre-Purchase Account Terms Checkbox."""

import base64
from decimal import Decimal
from io import BytesIO
import shutil
import tempfile

from PIL import Image
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StockUnit, StorefrontSettings
from catalog.stock import create_stock_unit
from orders.card_to_card import create_destination_bank_card, start_order_card_to_card_checkout
from orders.gateways import start_stars_checkout, start_toman_gateway_checkout
from orders.models import Customer, Order, PaymentGatewaySettings
from orders.reservations import start_purchase
from orders.wallet import adjust_customer_credit, purchase_with_wallet


TEST_STOCK_KEY = base64.urlsafe_b64encode(b"m" * 32).decode("ascii")


def _make_png_bytes() -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", (64, 32), color=(24, 119, 242))
    img.save(buf, format="PNG")
    return buf.getvalue()


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class ProductMediaAndTermsDomainTests(TestCase):
    def setUp(self):
        self._tmp_media = tempfile.mkdtemp(prefix="shop_media_test_")
        self.addCleanup(lambda: shutil.rmtree(self._tmp_media, ignore_errors=True))
        self._media_override = override_settings(MEDIA_ROOT=self._tmp_media)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        StorefrontSettings.objects.create(
            pk=1,
            store_name="فروشگاه تست بنر و قوانین",
            store_credit_enabled=True,
        )
        PaymentGatewaySettings.objects.create(
            pk=1,
            zibal_enabled=True,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            stars_enabled=True,
            toman_per_star=1_000,
            card_to_card_enabled=True,
            public_base_url="https://127.0.0.1:8010",
        )
        create_destination_bank_card(
            card_number="6037997555554444",
            bank_name="بانک ملی",
            holder_name="فروشگاه تست",
            daily_limit_toman=0,
        )

        self.cat = Category.objects.create(name="اکانت اشتراکی", slug="shared-accounts")
        self.normal_prod = Product.objects.create(
            category=self.cat,
            name="گیفت‌کارت اختصاصی (بدون قوانین)",
            slug="normal-giftcard",
            require_terms_acceptance=False,
        )
        self.normal_plan = ProductPlan.objects.create(
            product=self.normal_prod,
            name="۱۰ دلاری",
            duration_days=30,
            price=Decimal(100_000),
            stars_price=100,
        )
        create_stock_unit(plan=self.normal_plan, kind=StockUnit.Kind.CODE, payload="NORM-001")

        self.terms_text = "تغییر رمز، ایمیل یا پروفایل اکانت اشتراکی باعث ابطال فوری گارانتی می‌شود."
        self.sensitive_prod = Product.objects.create(
            category=self.cat,
            name="اکانت اشتراکی Netflix UHD",
            slug="sensitive-netflix",
            require_terms_acceptance=True,
            account_terms_text=self.terms_text,
        )
        self.sensitive_plan = ProductPlan.objects.create(
            product=self.sensitive_prod,
            name="یک‌ماهه اشتراکی",
            duration_days=30,
            price=Decimal(180_000),
            stars_price=180,
        )
        for idx in range(1, 5):
            create_stock_unit(plan=self.sensitive_plan, kind=StockUnit.Kind.CODE, payload=f"NFLX-SENS-{idx:02d}")

        self.buyer = Customer.objects.create(telegram_id=701001, display_name="خریدار تست", username="buyer_terms")
        self.superuser = get_user_model().objects.create_superuser("adm_trm", "t@example.com", "pass123456")
        adjust_customer_credit(
            customer=self.buyer,
            amount=Decimal(500_000),
            actor=self.superuser,
            note="شارژ اولیه",
            reference="seed-terms-wallet",
        )

    def test_product_clean_validates_https_banner_url_and_non_empty_terms_when_enabled(self):
        bad_url_prod = Product(
            category=self.cat,
            name="بنر نامعتبر",
            slug="bad-url-prod",
            banner_url="http://insecure.example.com/banner.jpg",
        )
        with self.assertRaises(ValidationError) as ctx_url:
            bad_url_prod.full_clean()
        self.assertIn("banner_url", ctx_url.exception.message_dict)

        empty_terms_prod = Product(
            category=self.cat,
            name="قوانین خالی",
            slug="empty-terms-prod",
            require_terms_acceptance=True,
            account_terms_text="   ",
        )
        with self.assertRaises(ValidationError) as ctx_terms:
            empty_terms_prod.full_clean()
        self.assertIn("account_terms_text", ctx_terms.exception.message_dict)

    def test_normal_product_without_terms_requires_no_confirmation(self):
        self.assertFalse(self.normal_prod.has_banner)
        self.assertFalse(self.normal_prod.requires_pre_purchase_terms)

        res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.normal_plan.pk,
            quoted_price=self.normal_plan.price,
            attempt_key="normal-prod-no-terms",
            terms_accepted=False,
        )
        self.assertEqual(res.order.status, Order.Status.CONFIRMED)
        self.assertIsNone(res.order.terms_accepted_at)
        self.assertEqual(res.order.accepted_terms_snapshot, "")

    def test_sensitive_product_enforces_terms_across_all_checkouts_and_preserves_immutable_order_snapshot(self):
        # 1. Rejected across all 4 checkout methods when terms_accepted=False, with zero leaked orders/reservations
        with self.assertRaises(ValidationError):
            start_purchase(
                customer=self.buyer,
                plan=self.sensitive_plan,
                attempt_key="sens-direct-no",
                terms_accepted=False,
            )
        with self.assertRaises(ValidationError):
            purchase_with_wallet(
                customer=self.buyer,
                plan_id=self.sensitive_plan.pk,
                quoted_price=self.sensitive_plan.price,
                attempt_key="sens-wallet-no",
                terms_accepted=False,
            )
        with self.assertRaises(ValidationError):
            start_toman_gateway_checkout(
                customer=self.buyer,
                plan_id=self.sensitive_plan.pk,
                quoted_price=self.sensitive_plan.price,
                terms_accepted=False,
            )
        with self.assertRaises(ValidationError):
            start_stars_checkout(
                bot_id=777,
                customer=self.buyer,
                plan_id=self.sensitive_plan.pk,
                quoted_price=self.sensitive_plan.price,
                terms_accepted=False,
            )
        with self.assertRaises(ValidationError):
            start_order_card_to_card_checkout(
                customer=self.buyer,
                plan_id=self.sensitive_plan.pk,
                quoted_price=self.sensitive_plan.price,
                terms_accepted=False,
            )

        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(
            StockUnit.objects.filter(plan=self.sensitive_plan, status=StockUnit.Status.RESERVED).count(),
            0,
        )

        # 2. Succeeds when terms_accepted=True and snapshots exact historical rules text + timestamp
        wallet_res = purchase_with_wallet(
            customer=self.buyer,
            plan_id=self.sensitive_plan.pk,
            quoted_price=self.sensitive_plan.price,
            attempt_key="sens-wallet-accepted",
            terms_accepted=True,
        )
        order = wallet_res.order
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertIsNotNone(order.terms_accepted_at)
        self.assertEqual(order.accepted_terms_snapshot, self.terms_text)

        # 3. Changing or disabling product terms later must NOT alter historical order snapshot
        self.sensitive_prod.account_terms_text = "متن جدید قوانین در ماه بعد"
        self.sensitive_prod.require_terms_acceptance = False
        self.sensitive_prod.save()

        order.refresh_from_db()
        self.assertEqual(order.accepted_terms_snapshot, self.terms_text)


@override_settings(STOCK_MASTER_KEY=TEST_STOCK_KEY)
class ProductMediaAndTermsWebAdminTests(TestCase):
    def setUp(self):
        self._tmp_media = tempfile.mkdtemp(prefix="shop_webadmin_media_")
        self.addCleanup(lambda: shutil.rmtree(self._tmp_media, ignore_errors=True))
        self._media_override = override_settings(MEDIA_ROOT=self._tmp_media)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        User = get_user_model()
        self.admin_user = User.objects.create_superuser("web_prod_adm", "p@example.com", "StrongPass123!")
        self.unprivileged_staff = User.objects.create_user("no_perm_staff", "n@example.com", "StrongPass123!", is_staff=True)
        self.client.force_login(self.admin_user)

        self.cat = Category.objects.create(name="سرویس موسیقی", slug="music-cat")
        self.product = Product.objects.create(category=self.cat, name="اکانت Spotify", slug="spotify-prod")
        self.plan = ProductPlan.objects.create(
            product=self.product,
            name="یک‌ماهه",
            duration_days=30,
            price=Decimal(120_000),
        )
        create_stock_unit(plan=self.plan, kind=StockUnit.Kind.CODE, payload="SPOT-001")

    def test_web_admin_uploads_product_banner_sets_terms_serves_protected_preview_and_shows_order_snapshot(self):
        change_url = reverse("admin:catalog_product_change", args=[self.product.pk])
        png_file = SimpleUploadedFile("spotify_banner.png", _make_png_bytes(), content_type="image/png")
        rules = "تغییر ایمیل یا ریجن اکانت خانواده باعث ابطال گارانتی است."

        resp = self.client.post(
            change_url,
            {
                "category": self.cat.pk,
                "name": "اکانت Spotify Family",
                "slug": "spotify-prod",
                "description": "کیفیت بالا بدون تبلیغ",
                "is_active": "on",
                "sort_order": 0,
                "banner_image": png_file,
                "banner_url": "",
                "require_terms_acceptance": "on",
                "account_terms_text": rules,
                "plans-TOTAL_FORMS": 1,
                "plans-INITIAL_FORMS": 1,
                "plans-MIN_NUM_FORMS": 0,
                "plans-MAX_NUM_FORMS": 1000,
                "plans-0-id": self.plan.pk,
                "plans-0-product": self.product.pk,
                "plans-0-name": self.plan.name,
                "plans-0-price": "120000",
                "plans-0-duration_days": 30,
                "plans-0-is_active": "on",
                "plans-0-sort_order": 0,
                "_save": "Save",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.has_banner)
        self.assertTrue(self.product.requires_pre_purchase_terms)
        self.assertEqual(self.product.effective_account_terms, rules)

        # Staff preview endpoint serves PNG bytes; unprivileged staff gets 403
        preview_url = reverse("admin:catalog_product_banner_preview", args=[self.product.pk])
        prev_resp = self.client.get(preview_url)
        self.assertEqual(prev_resp.status_code, 200)
        self.assertEqual(prev_resp["Content-Type"], "image/png")
        self.assertTrue(prev_resp.content.startswith(b"\x89PNG"))

        self.client.force_login(self.unprivileged_staff)
        self.assertEqual(self.client.get(preview_url).status_code, 403)
        self.client.force_login(self.admin_user)

        # Filter products in changelist by has_banner & requires_terms
        changelist_url = reverse("admin:catalog_product_changelist")
        self.assertContains(self.client.get(changelist_url, {"media_terms": "has_banner"}), "Spotify Family")
        self.assertContains(self.client.get(changelist_url, {"media_terms": "requires_terms"}), "Spotify Family")

        # Create order with accepted terms and verify OrderAdmin renders historical accepted terms snapshot
        buyer = Customer.objects.create(telegram_id=888111, display_name="مشتری اسپاتیفای")
        StorefrontSettings.objects.create(pk=1, store_credit_enabled=True)
        adjust_customer_credit(
            customer=buyer,
            amount=Decimal(200_000),
            actor=self.admin_user,
            note="شارژ",
            reference="seed-spotify-web-test",
        )
        w_res = purchase_with_wallet(
            customer=buyer,
            plan_id=self.plan.pk,
            quoted_price=self.plan.price,
            attempt_key="spotify-order-snap",
            terms_accepted=True,
        )
        order_url = reverse("admin:orders_order_change", args=[w_res.order.pk])
        order_resp = self.client.get(order_url)
        self.assertEqual(order_resp.status_code, 200)
        self.assertContains(order_resp, rules)
        self.assertContains(order_resp, "تأییدشده توسط مشتری پیش از پرداخت")
