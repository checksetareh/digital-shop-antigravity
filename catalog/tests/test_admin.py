from decimal import Decimal

from django.contrib import admin
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase
from django.urls import reverse

from catalog.admin import ProductPlanInline
from catalog.models import Category, Product, ProductPlan


class CatalogAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser(
            username="catalog-admin", password=None
        )
        cls.category = Category.objects.create(name="اشتراک", slug="subscriptions")
        cls.product = Product.objects.create(
            category=cls.category, name="محصول آزمایشی", slug="sample-product"
        )
        cls.plan = ProductPlan.objects.create(
            product=cls.product, name="ماهانه", price=100000, duration_days=30
        )

    def setUp(self):
        self.client.force_login(self.admin_user)

    def plan_form_data(self, **changes):
        data = {
            "product": self.product.pk,
            "name": self.plan.name,
            "price": str(self.plan.price),
            "duration_days": self.plan.duration_days,
            "is_active": "on",
            "sort_order": 0,
            "_save": "Save",
        }
        data.update(changes)
        return data

    def product_form_data(self, **changes):
        data = {
            "category": self.category.pk,
            "name": self.product.name,
            "slug": self.product.slug,
            "description": "",
            "is_active": "on",
            "sort_order": 0,
            "plans-TOTAL_FORMS": 1,
            "plans-INITIAL_FORMS": 1,
            "plans-MIN_NUM_FORMS": 0,
            "plans-MAX_NUM_FORMS": 1000,
            "plans-0-id": self.plan.pk,
            "plans-0-product": self.product.pk,
            "plans-0-name": self.plan.name,
            "plans-0-price": str(self.plan.price),
            "plans-0-duration_days": self.plan.duration_days,
            "plans-0-is_active": "on",
            "plans-0-sort_order": 0,
            "_save": "Save",
        }
        data.update(changes)
        return data

    def test_plan_price_and_duration_can_be_edited(self):
        response = self.client.post(
            reverse("admin:catalog_productplan_change", args=[self.plan.pk]),
            self.plan_form_data(price="250000", duration_days=90, name="سه‌ماهه"),
        )
        self.assertEqual(response.status_code, 302)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.price, Decimal("250000"))
        self.assertEqual(self.plan.duration_days, 90)
        self.assertEqual(self.plan.name, "سه‌ماهه")

    def test_product_and_inline_plan_can_be_edited(self):
        response = self.client.post(
            reverse("admin:catalog_product_change", args=[self.product.pk]),
            self.product_form_data(
                name="عنوان جدید", description="توضیح جدید",
                **{"plans-0-price": "150000", "plans-0-duration_days": 60},
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertEqual(self.product.name, "عنوان جدید")
        self.assertEqual(self.product.description, "توضیح جدید")
        self.assertEqual(self.plan.price, Decimal("150000"))
        self.assertEqual(self.plan.duration_days, 60)

    def test_invalid_plan_price_or_duration_does_not_save(self):
        for invalid_data in ({"price": "-1"}, {"duration_days": 0}):
            with self.subTest(invalid_data=invalid_data):
                response = self.client.post(
                    reverse("admin:catalog_productplan_change", args=[self.plan.pk]),
                    self.plan_form_data(**invalid_data),
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["adminform"].form.errors)
                self.plan.refresh_from_db()
                self.assertEqual(self.plan.price, Decimal("100000"))
                self.assertEqual(self.plan.duration_days, 30)

    def test_archive_and_restore_actions_preserve_catalog_records_and_log_changes(self):
        for instance in (self.product, self.plan):
            model_name = instance._meta.model_name
            for action, expected_active in (
                ("archive_selected", False), ("restore_selected", True)
            ):
                with self.subTest(model=model_name, action=action):
                    response = self.client.post(
                        reverse(f"admin:catalog_{model_name}_changelist"),
                        {"action": action, "_selected_action": [instance.pk]},
                    )
                    self.assertEqual(response.status_code, 302)
                    instance.refresh_from_db()
                    self.assertEqual(instance.is_active, expected_active)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.price, Decimal("100000"))
        self.assertEqual(self.plan.duration_days, 30)
        self.assertEqual(LogEntry.objects.filter(action_flag=CHANGE).count(), 4)

    def test_product_actions_preserve_independently_archived_plan(self):
        self.plan.is_active = False
        self.plan.save(update_fields=["is_active"])
        url = reverse("admin:catalog_product_changelist")
        for action in ("archive_selected", "restore_selected"):
            self.client.post(url, {"action": action, "_selected_action": [self.product.pk]})
        self.product.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertTrue(self.product.is_active)
        self.assertFalse(self.plan.is_active)

    def test_permanent_delete_views_are_forbidden_even_for_superuser(self):
        for instance in (self.category, self.product, self.plan):
            url = reverse(f"admin:catalog_{instance._meta.model_name}_delete", args=[instance.pk])
            for method in (self.client.get, self.client.post):
                with self.subTest(model=instance._meta.model_name, method=method.__name__):
                    response = method(url, {"post": "yes"})
                    self.assertEqual(response.status_code, 403)
                    self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())

    def test_delete_selected_action_is_unavailable_and_cannot_delete(self):
        request = RequestFactory().get("/admin/")
        request.user = self.admin_user
        for instance in (self.category, self.product, self.plan):
            with self.subTest(model=instance._meta.model_name):
                model_admin = admin.site._registry[type(instance)]
                self.assertNotIn("delete_selected", model_admin.get_actions(request))
                self.client.post(
                    reverse(f"admin:catalog_{instance._meta.model_name}_changelist"),
                    {"action": "delete_selected", "_selected_action": [instance.pk], "post": "yes"},
                )
                self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())

    def test_inline_has_no_delete_field_and_ignores_forged_delete(self):
        request = RequestFactory().get("/admin/")
        request.user = self.admin_user
        inline = ProductPlanInline(Product, admin.site)
        formset = inline.get_formset(request, self.product)(instance=self.product)
        self.assertFalse(formset.can_delete)
        self.assertNotIn("DELETE", formset.forms[0].fields)
        response = self.client.post(
            reverse("admin:catalog_product_change", args=[self.product.pk]),
            self.product_form_data(**{"plans-0-DELETE": "on"}),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ProductPlan.objects.filter(pk=self.plan.pk).exists())

    def test_view_only_staff_cannot_use_archive_or_restore_actions(self):
        viewer = get_user_model().objects.create_user(username="viewer", is_staff=True)
        viewer.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="catalog",
            codename__in=["view_product", "view_productplan"],
        ))
        request = RequestFactory().get("/admin/")
        request.user = viewer
        self.client.force_login(viewer)
        for instance in (self.product, self.plan):
            with self.subTest(model=instance._meta.model_name):
                actions = admin.site._registry[type(instance)].get_actions(request)
                self.assertNotIn("archive_selected", actions)
                self.assertNotIn("restore_selected", actions)
                url = reverse(f"admin:catalog_{instance._meta.model_name}_changelist")
                self.assertEqual(self.client.get(url).status_code, 200)
                self.client.post(url, {"action": "archive_selected", "_selected_action": [instance.pk]})
                instance.refresh_from_db()
                self.assertTrue(instance.is_active)

    def test_search_and_status_filters_select_matching_products(self):
        archived = Product.objects.create(
            category=self.category, name="محصول بایگانی", slug="archived", is_active=False
        )
        url = reverse("admin:catalog_product_changelist")
        response = self.client.get(url, {"q": "بایگانی"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].queryset), [archived])
        response = self.client.get(url, {"is_active__exact": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].queryset), [archived])
