from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from catalog.models import DEFAULT_FORCED_JOIN_MESSAGE, RequiredJoinTarget, StorefrontSettings
from catalog.selectors import get_active_forced_join_rules, get_home_snapshot
from catalog.services import (
    archive_join_targets,
    create_join_target_from_input,
    delete_archived_join_target,
    deletion_block_reason,
    restore_join_targets,
    set_forced_join_message,
    toggle_forced_join_flag,
)
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT


class ForcedJoinModelSelectorAndAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("setup_shop_roles", stdout=StringIO())
        cls.staff = {}
        for idx, role in enumerate((CATALOG, OPERATIONS, SUPPORT)):
            user = get_user_model().objects.create_user(username=f"fj-role-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            cls.staff[role] = user

    def test_public_and_private_target_normalization_validation_and_db_constraints(self):
        # 1. Public channel from @username auto-fills join_url
        pub_ch = RequiredJoinTarget(
            title="  کانال   اخبار  ",
            kind=RequiredJoinTarget.Kind.CHANNEL,
            chat_reference="@ShopNewsChannel",
        )
        pub_ch.full_clean()
        pub_ch.save()
        self.assertEqual(pub_ch.title, "کانال اخبار")
        self.assertEqual(pub_ch.chat_reference, "@ShopNewsChannel")
        self.assertEqual(pub_ch.join_url, "https://t.me/ShopNewsChannel")
        self.assertEqual(pub_ch.telegram_chat_id, "@ShopNewsChannel")

        # 2. Public group from join_url auto-fills @username chat_reference
        pub_gr = RequiredJoinTarget(
            title="گروه عمومی",
            kind=RequiredJoinTarget.Kind.GROUP,
            join_url="t.me/ShopCommunityGroup/",
        )
        pub_gr.full_clean()
        pub_gr.save()
        self.assertEqual(pub_gr.chat_reference, "@ShopCommunityGroup")
        self.assertEqual(pub_gr.join_url, "https://t.me/ShopCommunityGroup")

        # 3. Private group with Persian digits in negative chat_id + invite link
        priv_gr = RequiredJoinTarget(
            title="گروه ویژه مشتریان",
            kind=RequiredJoinTarget.Kind.GROUP,
            chat_reference="−۱۰۰۹۸۷۶۵۴۳۲۱۰",
            join_url="telegram.me/+SecretInviteCode_99",
        )
        priv_gr.full_clean()
        priv_gr.save()
        self.assertEqual(priv_gr.chat_reference, "-1009876543210")
        self.assertEqual(priv_gr.telegram_chat_id, -1009876543210)
        self.assertEqual(priv_gr.join_url, "https://t.me/+SecretInviteCode_99")

        # 4. Private invite link WITHOUT numeric chat_id is rejected clearly
        missing_id = RequiredJoinTarget(
            title="کانال خصوصی ناقص",
            kind=RequiredJoinTarget.Kind.CHANNEL,
            join_url="https://t.me/+OnlyInviteNoChatId",
        )
        with self.assertRaises(ValidationError) as err:
            missing_id.full_clean()
        self.assertIn("chat_reference", err.exception.message_dict)

        # 5. Internal message links t.me/c/... and non-Telegram URLs are rejected
        for bad_url in ("https://t.me/c/1234567/10", "https://example.com/channel", "http://t.me/ShopNewsChannel"):
            bad_target = RequiredJoinTarget(
                title="لینک نامعتبر",
                kind=RequiredJoinTarget.Kind.CHANNEL,
                chat_reference="-1001112223334",
                join_url=bad_url,
            )
            with self.assertRaises(ValidationError) as url_err:
                bad_target.full_clean()
            self.assertIn("join_url", url_err.exception.message_dict)

        # 6. PostgreSQL check constraints block invalid direct updates
        with self.assertRaises(IntegrityError), transaction.atomic():
            RequiredJoinTarget.objects.filter(pk=pub_ch.pk).update(chat_reference="12345")
        with self.assertRaises(IntegrityError), transaction.atomic():
            RequiredJoinTarget.objects.filter(pk=pub_ch.pk).update(join_url="https://evil.example.com/phish")

    def test_single_query_selector_master_toggle_and_archive_delete_lifecycle(self):
        with self.assertNumQueries(1):
            empty_rules = get_active_forced_join_rules()
        self.assertEqual(empty_rules.targets, ())
        self.assertEqual(empty_rules.prompt_message, DEFAULT_FORCED_JOIN_MESSAGE)

        t1 = create_join_target_from_input("کانال اول\n@FirstShopChannel", kind=RequiredJoinTarget.Kind.CHANNEL)
        t2 = create_join_target_from_input(
            "گروه خصوصی دوم\n-1004445556667\nhttps://t.me/+GroupInviteAbc",
            kind=RequiredJoinTarget.Kind.GROUP,
        )
        set_forced_join_message("لطفاً ابتدا عضو کانال و گروه ما شوید.")

        with self.assertNumQueries(1):
            active_rules = get_active_forced_join_rules()
        self.assertEqual([item.pk for item in active_rules.targets], [t1.pk, t2.pk])
        self.assertEqual(active_rules.prompt_message, "لطفاً ابتدا عضو کانال و گروه ما شوید.")

        # Home snapshot still executes in 1 single SQL CTE query!
        with self.assertNumQueries(1):
            snap = get_home_snapshot()
        self.assertTrue(snap.config.forced_join_enabled)

        # Master toggle turns off forced join in 1 step without losing configured targets
        toggle_forced_join_flag()
        with self.assertNumQueries(1):
            disabled_rules = get_active_forced_join_rules()
        self.assertEqual(disabled_rules.targets, ())

        toggle_forced_join_flag()
        self.assertEqual(len(get_active_forced_join_rules().targets), 2)

        # Active target cannot be permanently deleted until archived
        self.assertIsNotNone(deletion_block_reason(t1))
        with self.assertRaises(ValidationError):
            delete_archived_join_target(t1.pk)

        self.assertEqual(archive_join_targets(RequiredJoinTarget.objects.filter(pk=t1.pk)), 1)
        self.assertEqual([item.pk for item in get_active_forced_join_rules().targets], [t2.pk])
        self.assertEqual(restore_join_targets(RequiredJoinTarget.objects.filter(pk=t1.pk)), 1)
        self.assertEqual(len(get_active_forced_join_rules().targets), 2)

        archive_join_targets(RequiredJoinTarget.objects.filter(pk=t1.pk))
        deleted_label = delete_archived_join_target(t1.pk)
        self.assertEqual(deleted_label, "کانال اول")
        self.assertFalse(RequiredJoinTarget.objects.filter(pk=t1.pk).exists())

    def test_django_admin_permissions_and_crud_for_join_targets(self):
        changelist = reverse("admin:catalog_requiredjointarget_changelist")
        add_url = reverse("admin:catalog_requiredjointarget_add")

        # Support role cannot view or edit join targets
        self.client.force_login(self.staff[SUPPORT])
        self.assertEqual(self.client.get(changelist).status_code, 403)

        # Both Catalog and Operations roles can manage required join channels & groups
        for idx, role in enumerate((CATALOG, OPERATIONS), start=1):
            self.client.force_login(self.staff[role])
            self.assertEqual(self.client.get(changelist).status_code, 200)
            resp = self.client.post(
                add_url,
                {
                    "title": f"کانال نقش {idx}",
                    "kind": RequiredJoinTarget.Kind.CHANNEL,
                    "chat_reference": f"@RoleTestChan{idx}",
                    "join_url": "",
                    "sort_order": idx,
                    "is_active": "on",
                    "_save": "Save",
                },
            )
            self.assertEqual(resp.status_code, 302)

        self.assertEqual(RequiredJoinTarget.objects.count(), 2)
