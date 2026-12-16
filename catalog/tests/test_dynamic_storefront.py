from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StorefrontButton, StorefrontSettings
from catalog.selectors import get_active_storefront_buttons, get_storefront_config
from catalog.services import archive_buttons, deletion_block_reason, restore_buttons
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT


class DynamicStorefrontModelAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        cls.superuser = get_user_model().objects.create_superuser(username="dynamic-super", password=None)
        cls.category = Category.objects.create(name="ابزارهای هوش مصنوعی", slug="ai-tools")
        cls.product = Product.objects.create(category=cls.category, name="چت‌بات حرفه‌ای", slug="pro-chat")
        cls.plan = ProductPlan.objects.create(product=cls.product, name="ماهانه", price=290000, duration_days=30)
        cls.staff = {}
        for idx, role in enumerate((CATALOG, OPERATIONS, SUPPORT)):
            user = get_user_model().objects.create_user(username=f"role-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            cls.staff[role] = user

    def test_storefront_settings_singleton_validation_and_database_constraints(self):
        cfg = StorefrontSettings(
            store_name="  فروشگاه اختصاصی من  ",
            tagline="  تحویل آنی اشتراک‌ها  ",
            welcome_note="  خوش آمدید!  ",
            website_url="https://shop.example.com/home",
            support_url="https://t.me/MyShopSupport",
            featured_products_limit=5,
            store_credit_enabled=True,
        )
        cfg.full_clean()
        cfg.save()
        self.assertEqual(cfg.pk, 1)
        loaded = get_storefront_config()
        self.assertTrue(loaded.from_database)
        self.assertEqual(loaded.store_name, "فروشگاه اختصاصی من")
        self.assertEqual(loaded.tagline, "تحویل آنی اشتراک‌ها")
        self.assertEqual(loaded.welcome_note, "خوش آمدید!")
        self.assertEqual(loaded.featured_limit, 5)
        self.assertTrue(loaded.store_credit_enabled)

        for bad_site in ("http://shop.example.com", "https://user@shop.example.com", "https://shop.example.com:99999"):
            cfg.website_url = bad_site
            with self.assertRaises(ValidationError) as err:
                cfg.full_clean()
            self.assertIn("website_url", err.exception.message_dict)
        cfg.website_url = "https://shop.example.com"

        for bad_support in ("https://t.me/joinchat", "https://t.me/+invite", "https://example.com/help"):
            cfg.support_url = bad_support
            with self.assertRaises(ValidationError) as err:
                cfg.full_clean()
            self.assertIn("support_url", err.exception.message_dict)

        with self.assertRaises(IntegrityError), transaction.atomic():
            StorefrontSettings.objects.bulk_create([StorefrontSettings(pk=2)])
        with self.assertRaises(IntegrityError), transaction.atomic():
            StorefrontSettings.objects.filter(pk=1).update(featured_products_limit=9)

    def test_storefront_button_validation_constraints_and_lifecycle(self):
        page_btn = StorefrontButton(
            label="📖 قوانین خرید",
            kind=StorefrontButton.Kind.PAGE,
            body="قوانین و شرایط استفاده از خدمات",
            url="https://ignored.example.com",
            category=self.category,
        )
        page_btn.full_clean()
        page_btn.save()
        self.assertEqual(page_btn.url, "")
        self.assertIsNone(page_btn.category_id)

        cat_btn = StorefrontButton(
            label="🤖 هوش مصنوعی",
            kind=StorefrontButton.Kind.CATEGORY,
            category=self.category,
            row=1,
            sort_order=2,
        )
        cat_btn.full_clean()
        cat_btn.save()

        url_btn = StorefrontButton(
            label="📢 کانال تلگرام",
            kind=StorefrontButton.Kind.URL,
            url="https://t.me/example_channel",
            row=2,
        )
        url_btn.full_clean()
        url_btn.save()

        self.assertEqual(list(get_active_storefront_buttons()), [page_btn, cat_btn, url_btn])

        # Database constraint must block direct invalid target/kind combinations.
        with self.assertRaises(IntegrityError), transaction.atomic():
            StorefrontButton.objects.filter(pk=page_btn.pk).update(url="https://bad.example.com")

        # Archiving and restoring buttons preserves lifecycle rules and protects referenced categories.
        self.assertIsNotNone(deletion_block_reason(cat_btn))
        self.assertEqual(archive_buttons(StorefrontButton.objects.filter(pk=cat_btn.pk)), 1)
        cat_btn.refresh_from_db()
        self.assertFalse(cat_btn.is_active)
        self.assertIsNone(deletion_block_reason(cat_btn))

        button_only_category = Category.objects.create(
            name="دسته صرفاً دارای دکمه", slug="button-only-cat", is_active=False,
        )
        protected_btn = StorefrontButton(
            label="🗂️ میانبر دسته", kind=StorefrontButton.Kind.CATEGORY, category=button_only_category,
        )
        protected_btn.full_clean()
        protected_btn.save()
        self.assertIn("دکمهٔ سفارشی ویترین", deletion_block_reason(button_only_category) or "")

        self.assertEqual(restore_buttons(StorefrontButton.objects.filter(pk=cat_btn.pk)), 1)
        cat_btn.refresh_from_db()
        self.assertTrue(cat_btn.is_active)

    def test_admin_singleton_redirect_branding_and_role_permissions(self):
        changelist = reverse("admin:catalog_storefrontsettings_changelist")
        add_url = reverse("admin:catalog_storefrontsettings_add")
        change_url = reverse("admin:catalog_storefrontsettings_change", args=[1])

        # Operations role has view-only access: before pk=1 exists, no redirect to add; after pk=1 exists, read-only change view.
        self.client.force_login(self.staff[OPERATIONS])
        self.assertEqual(self.client.get(changelist).status_code, 200)
        self.assertEqual(self.client.post(add_url, {"featured_products_limit": 3}).status_code, 403)

        # Support role cannot access storefront settings or buttons.
        self.client.force_login(self.staff[SUPPORT])
        self.assertEqual(self.client.get(changelist).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:catalog_storefrontbutton_changelist")).status_code, 403)

        # Catalog manager redirects from changelist to add when empty, saves singleton, and then redirects to change(1).
        self.client.force_login(self.staff[CATALOG])
        self.assertRedirects(self.client.get(changelist), add_url)
        post_resp = self.client.post(
            add_url,
            {
                "store_name": "پنل و ربات پویا",
                "tagline": "زیرعنوان جدید",
                "welcome_note": "متن خوش‌آمد از دیتابیس",
                "empty_catalog_message": "کاتالوگ موقتاً خالی است",
                "website_url": "https://dynamic.example.com",
                "support_url": "https://t.me/DynamicHelp",
                "featured_products_limit": "4",
                "store_credit_enabled": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        self.assertRedirects(self.client.get(changelist), change_url)
        # Authenticated admin header reflects the database store_name immediately.
        dashboard = self.client.get(reverse("admin:index"))
        self.assertContains(dashboard, "پنل و ربات پویا")
        # Cannot add a second StorefrontSettings row or delete the singleton.
        self.assertEqual(self.client.get(add_url).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("admin:catalog_storefrontsettings_delete", args=[1]), {"post": "yes"}).status_code,
            403,
        )

        # Operations role now redirects to read-only change(1) and cannot POST modifications.
        self.client.force_login(self.staff[OPERATIONS])
        self.assertRedirects(self.client.get(changelist), change_url)
        self.assertEqual(self.client.post(change_url, {"store_name": "غیرمجاز", "featured_products_limit": "3"}).status_code, 403)
        self.assertEqual(StorefrontSettings.objects.get(pk=1).store_name, "پنل و ربات پویا")
