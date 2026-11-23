from decimal import Decimal

from django.contrib import admin
from django.contrib.admin.models import CHANGE, DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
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

    def create_deletable_records(self):
        category = Category.objects.create(
            name="دسته خالی بایگانی", slug="empty-archived-category", is_active=False
        )
        product = Product.objects.create(
            category=self.category, name="محصول بدون پلن", slug="empty-archived-product",
            is_active=False,
        )
        self.plan.is_active = False
        self.plan.save(update_fields=["is_active"])
        return category, product, self.plan

    def create_staff(self, username, permission_actions):
        user = get_user_model().objects.create_user(username=username, is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="catalog",
            codename__in=[
                f"{action}_{model}"
                for action in permission_actions
                for model in ("category", "product", "productplan")
            ],
        ))
        return user

    def delete_url(self, instance):
        return reverse(
            f"admin:catalog_{instance._meta.model_name}_delete", args=[instance.pk]
        )

    def deletion_logs(self, instance):
        return LogEntry.objects.filter(
            action_flag=DELETION,
            content_type=ContentType.objects.get_for_model(instance),
            object_id=str(instance.pk),
        )

    def assert_delete_denied(self, instance, reason, *, methods=None):
        for method in methods or (self.client.get, self.client.post):
            with self.subTest(model=instance._meta.model_name, method=method.__name__):
                response = method(self.delete_url(instance), {"post": "yes"})
                self.assertContains(response, reason, status_code=403)
                self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())
                self.assertFalse(self.deletion_logs(instance).exists())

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
        for instance in (self.category, self.product, self.plan):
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
        self.assertEqual(LogEntry.objects.filter(action_flag=CHANGE).count(), 6)

    def test_category_actions_preserve_each_child_status_and_plan_values(self):
        self.plan.is_active = False
        self.plan.save(update_fields=["is_active"])
        archived_product = Product.objects.create(
            category=self.category, name="محصول بایگانی", slug="archived-child",
            is_active=False,
        )
        active_plan = ProductPlan.objects.create(
            product=archived_product, name="پلن فعال", price=230000,
            duration_days=60,
        )
        children = (self.product, archived_product, self.plan, active_plan)
        expected_states = [child.is_active for child in children]
        url = reverse("admin:catalog_category_changelist")
        for action, active in (("archive_selected", False), ("restore_selected", True)):
            with self.subTest(action=action):
                response = self.client.post(
                    url, {"action": action, "_selected_action": [self.category.pk]}
                )
                self.assertEqual(response.status_code, 302)
                self.category.refresh_from_db()
                self.assertEqual(self.category.is_active, active)
                for child, expected in zip(children, expected_states):
                    child.refresh_from_db()
                    self.assertEqual(child.is_active, expected)
                self.assertEqual(self.plan.price, Decimal("100000"))
                self.assertEqual(self.plan.duration_days, 30)
                self.assertEqual(active_plan.price, Decimal("230000"))
                self.assertEqual(active_plan.duration_days, 60)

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

    def test_active_records_cannot_be_deleted_even_by_superuser(self):
        for instance in (self.category, self.product, self.plan):
            self.assert_delete_denied(instance, "فعال")

    def test_archived_parent_with_children_cannot_be_deleted(self):
        self.category.is_active = False
        self.category.save(update_fields=["is_active"])
        self.product.is_active = False
        self.product.save(update_fields=["is_active"])
        self.plan.is_active = False
        self.plan.save(update_fields=["is_active"])
        self.assert_delete_denied(self.category, "محصول")
        self.assert_delete_denied(self.product, "پلن")
        self.assertTrue(ProductPlan.objects.filter(pk=self.plan.pk).exists())

    def test_staff_without_delete_permission_cannot_delete_archived_records(self):
        instances = self.create_deletable_records()
        editor = self.create_staff("editor-without-delete", ("view", "change"))
        self.client.force_login(editor)
        for instance in instances:
            self.assert_delete_denied(instance, "مجوز")

    def test_eligible_archived_records_require_confirmation_then_can_be_deleted(self):
        instances = self.create_deletable_records()
        editor = self.create_staff("permitted-deleter", ("delete",))
        self.client.force_login(editor)
        for instance in instances:
            with self.subTest(model=instance._meta.model_name):
                url = self.delete_url(instance)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, str(instance))
                self.assertContains(response, '<input type="hidden" name="post" value="yes">', html=True)
                self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())
                self.assertFalse(self.deletion_logs(instance).exists())
                response = self.client.post(url, {"post": "yes"})
                self.assertEqual(response.status_code, 302)
                self.assertFalse(type(instance).objects.filter(pk=instance.pk).exists())
                logs = self.deletion_logs(instance)
                self.assertEqual(logs.count(), 1)
                self.assertEqual(logs.get().user_id, editor.pk)

    def test_delete_post_without_explicit_yes_keeps_confirmation_and_record(self):
        for instance in self.create_deletable_records():
            for payload in ({}, {"post": ""}, {"post": "no"}, {"post": "1"}):
                with self.subTest(model=instance._meta.model_name, payload=payload):
                    response = self.client.post(self.delete_url(instance), payload)
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, '<input type="hidden" name="post" value="yes">', html=True)
                    self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())
                    self.assertFalse(self.deletion_logs(instance).exists())

    def test_get_with_confirmation_parameter_never_deletes(self):
        for instance in self.create_deletable_records():
            with self.subTest(model=instance._meta.model_name):
                response = self.client.get(self.delete_url(instance), {"post": "yes"})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())
                self.assertFalse(self.deletion_logs(instance).exists())

    def test_reactivated_record_is_rechecked_when_confirmation_is_submitted(self):
        for instance in self.create_deletable_records():
            with self.subTest(model=instance._meta.model_name):
                response = self.client.get(self.delete_url(instance))
                self.assertEqual(response.status_code, 200)
                type(instance).objects.filter(pk=instance.pk).update(is_active=True)
                self.assert_delete_denied(instance, "فعال", methods=(self.client.post,))

    def test_new_children_are_rechecked_when_confirmation_is_submitted(self):
        category, product, _ = self.create_deletable_records()
        for instance in (category, product):
            self.assertEqual(self.client.get(self.delete_url(instance)).status_code, 200)
        new_product = Product.objects.create(
            category=category, name="وابستگی تازه", slug="new-child", is_active=False
        )
        new_plan = ProductPlan.objects.create(
            product=product, name="پلن تازه", price=100, duration_days=1,
            is_active=False,
        )
        self.assert_delete_denied(category, "محصول", methods=(self.client.post,))
        self.assert_delete_denied(product, "پلن", methods=(self.client.post,))
        self.assertTrue(Product.objects.filter(pk=new_product.pk).exists())
        self.assertTrue(ProductPlan.objects.filter(pk=new_plan.pk).exists())

    def test_revoked_delete_permission_is_rechecked_when_confirmation_is_submitted(self):
        instances = self.create_deletable_records()
        editor = self.create_staff("revoked-deleter", ("view", "change", "delete"))
        self.client.force_login(editor)
        for instance in instances:
            self.assertEqual(self.client.get(self.delete_url(instance)).status_code, 200)
        editor.user_permissions.remove(*Permission.objects.filter(
            content_type__app_label="catalog", codename__startswith="delete_"
        ))
        for instance in instances:
            self.assert_delete_denied(instance, "مجوز", methods=(self.client.post,))

    def test_delete_selected_action_is_unavailable_and_cannot_delete(self):
        request = RequestFactory().get("/admin/")
        request.user = self.admin_user
        for instance in self.create_deletable_records():
            with self.subTest(model=instance._meta.model_name):
                model_admin = admin.site._registry[type(instance)]
                self.assertNotIn("delete_selected", model_admin.get_actions(request))
                self.client.post(
                    reverse(f"admin:catalog_{instance._meta.model_name}_changelist"),
                    {"action": "delete_selected", "_selected_action": [instance.pk], "post": "yes"},
                )
                self.assertTrue(type(instance).objects.filter(pk=instance.pk).exists())
                self.assertFalse(self.deletion_logs(instance).exists())

    def test_inline_has_no_delete_field_and_ignores_forged_delete(self):
        self.plan.is_active = False
        self.plan.save(update_fields=["is_active"])
        request = RequestFactory().get("/admin/")
        request.user = self.admin_user
        inline = ProductPlanInline(Product, admin.site)
        formset = inline.get_formset(request, self.product)(instance=self.product)
        self.assertFalse(formset.can_delete)
        self.assertNotIn("DELETE", formset.forms[0].fields)
        payload = self.product_form_data(**{"plans-0-DELETE": "on"})
        payload.pop("plans-0-is_active")
        response = self.client.post(
            reverse("admin:catalog_product_change", args=[self.product.pk]),
            payload,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ProductPlan.objects.filter(pk=self.plan.pk).exists())
        self.plan.refresh_from_db()
        self.assertFalse(self.plan.is_active)
        self.assertFalse(self.deletion_logs(self.plan).exists())

    def test_view_only_staff_cannot_use_archive_or_restore_actions(self):
        viewer = get_user_model().objects.create_user(username="viewer", is_staff=True)
        viewer.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="catalog",
            codename__in=["view_category", "view_product", "view_productplan"],
        ))
        request = RequestFactory().get("/admin/")
        request.user = viewer
        self.client.force_login(viewer)
        for instance in (self.category, self.product, self.plan):
            with self.subTest(model=instance._meta.model_name):
                actions = admin.site._registry[type(instance)].get_actions(request)
                self.assertNotIn("archive_selected", actions)
                self.assertNotIn("restore_selected", actions)
                url = reverse(f"admin:catalog_{instance._meta.model_name}_changelist")
                self.assertEqual(self.client.get(url).status_code, 200)
                self.client.post(url, {"action": "archive_selected", "_selected_action": [instance.pk]})
                instance.refresh_from_db()
                self.assertTrue(instance.is_active)
                type(instance).objects.filter(pk=instance.pk).update(is_active=False)
                self.client.post(url, {"action": "restore_selected", "_selected_action": [instance.pk]})
                instance.refresh_from_db()
                self.assertFalse(instance.is_active)

    def test_all_catalog_status_filters_have_explicit_persian_choices(self):
        self.create_deletable_records()
        ProductPlan.objects.create(
            product=self.product, name="پلن فعال دوم", price=200000, duration_days=60
        )
        for model in (Category, Product, ProductPlan):
            for value, label in ((None, "همه"), ("1", "فعال"), ("0", "بایگانی‌شده")):
                with self.subTest(model=model._meta.model_name, filter=value):
                    params = {} if value is None else {"is_active__exact": value}
                    response = self.client.get(
                        reverse(f"admin:catalog_{model._meta.model_name}_changelist"),
                        params,
                    )
                    self.assertEqual(response.status_code, 200)
                    changelist = response.context["cl"]
                    choices = list(changelist.filter_specs[0].choices(changelist))
                    self.assertEqual(
                        {str(choice["display"]) for choice in choices},
                        {"همه", "فعال", "بایگانی‌شده"},
                    )
                    self.assertEqual(
                        [str(choice["display"]) for choice in choices if choice["selected"]],
                        [label],
                    )
                    expected = model.objects.all()
                    if value is not None:
                        expected = expected.filter(is_active=value == "1")
                    self.assertEqual(
                        set(changelist.queryset.values_list("pk", flat=True)),
                        set(expected.values_list("pk", flat=True)),
                    )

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
