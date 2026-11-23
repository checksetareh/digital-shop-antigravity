from decimal import Decimal

from django import forms
from django.contrib.admin.widgets import AdminIntegerFieldWidget
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan


class CatalogAdminDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser(
            username="display-admin", password=None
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

    def test_dashboard_links_follow_view_and_add_permissions(self):
        viewer = get_user_model().objects.create_user(username="dashboard-reader", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(
            content_type__app_label="catalog", codename="view_product",
        ))
        self.client.force_login(viewer)
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, reverse("admin:catalog_product_changelist"))
        self.assertNotContains(response, reverse("admin:catalog_product_add"))
        for model in ("category", "productplan"):
            self.assertNotContains(response, reverse(f"admin:catalog_{model}_changelist"))

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:index"))
        for model in ("category", "product", "productplan"):
            self.assertContains(response, reverse(f"admin:catalog_{model}_changelist"))
            self.assertContains(response, reverse(f"admin:catalog_{model}_add"))

    def assert_plan_units(self, response, form):
        self.assertContains(response, '<span class="shop-unit__suffix">تومان</span>', html=True)
        self.assertContains(response, '<span class="shop-unit__suffix">روز</span>', html=True)
        self.assertIsInstance(form.fields["price"].widget, forms.NumberInput)
        self.assertIsInstance(form.fields["duration_days"].widget, AdminIntegerFieldWidget)
        for field, unit in (("price", "تومان"), ("duration_days", "روز")):
            rendered = str(form[field])
            self.assertIn('<span class="shop-unit">', rendered)
            self.assertIn('type="number"', rendered)
            self.assertInHTML(f'<span class="shop-unit__suffix">{unit}</span>', rendered)

    def test_catalog_lists_show_persian_status_badges_for_both_states(self):
        for instance in (self.category, self.product, self.plan):
            for active, state, label in (
                (True, "active", "فعال"), (False, "archived", "بایگانی‌شده")
            ):
                with self.subTest(model=instance._meta.model_name, active=active):
                    type(instance).objects.filter(pk=instance.pk).update(is_active=active)
                    response = self.client.get(reverse(
                        f"admin:catalog_{instance._meta.model_name}_changelist"
                    ))
                    self.assertContains(
                        response,
                        f'<span class="shop-status shop-status--{state}">{label}</span>',
                        count=1,
                        html=True,
                    )
                    self.assertNotContains(response, 'class="field-is_active"')

    def test_plan_add_and_change_forms_show_units_with_numeric_widgets(self):
        for url in (
            reverse("admin:catalog_productplan_add"),
            reverse("admin:catalog_productplan_change", args=[self.plan.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assert_plan_units(response, response.context["adminform"].form)

    def test_inline_existing_and_empty_forms_show_units_with_numeric_widgets(self):
        response = self.client.get(reverse("admin:catalog_product_change", args=[self.product.pk]))
        formset = response.context["inline_admin_formsets"][0].formset
        for form in (formset.forms[0], formset.empty_form):
            with self.subTest(prefix=form.prefix):
                self.assert_plan_units(response, form)

    def test_inline_unit_widgets_keep_model_validation_and_submitted_values(self):
        response = self.client.post(
            reverse("admin:catalog_product_change", args=[self.product.pk]),
            {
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
                "plans-0-price": "-1",
                "plans-0-duration_days": "0",
                "plans-0-is_active": "on",
                "plans-0-sort_order": 0,
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context["inline_admin_formsets"][0].formset.forms[0]
        self.assertIn("price", form.errors)
        self.assertIn("duration_days", form.errors)
        self.assertEqual(form["price"].value(), "-1")
        self.assertEqual(form["duration_days"].value(), "0")
        self.assert_plan_units(response, form)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.price, Decimal("100000"))
        self.assertEqual(self.plan.duration_days, 30)
