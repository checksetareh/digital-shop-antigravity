"""Tests for pre-ticket FAQ domain/admin, support ticket image attachments/admin, and Linux deploy bundle."""

from io import BytesIO
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from catalog.models import Category, Product, ProductPlan, StorefrontSettings, SupportFaqItem
from catalog.selectors import get_active_support_faqs, get_storefront_config
from catalog.services import (
    archive_support_faqs,
    create_support_faq_from_input,
    cycle_support_faq_scope,
    delete_archived_support_faq,
    restore_support_faqs,
    toggle_single_support_faq,
    update_support_faq_answer,
    update_support_faq_question,
    update_support_faq_settings,
    update_support_faq_sort_order,
)
from orders.models import Customer, SupportMessage, SupportNotification, SupportTicket
from orders.support import (
    PHOTO_ONLY_PLACEHOLDER_BODY,
    add_customer_ticket_reply,
    claim_support_notification,
    create_support_ticket,
    load_support_notification,
    reply_to_support_ticket,
)


# Valid 1x1 transparent PNG bytes
MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class PreTicketFaqDomainAndAdminTests(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name="هوش مصنوعی", slug="faq-ai")
        self.prod = Product.objects.create(category=self.cat, name="ChatGPT Plus", slug="faq-gpt")
        self.plan = ProductPlan.objects.create(product=self.prod, name="یک‌ماهه", price=450000, duration_days=30)
        self.superuser = get_user_model().objects.create_superuser(
            username="faq-web-admin",
            email="faq@example.com",
            password="StrongAdminPassword!123",
        )

    def test_faq_crud_ordering_scopes_settings_and_archiving(self):
        item1 = create_support_faq_from_input(
            "🔑 رمز اکانت کار نمی‌کند؟\nابتدا کیبورد را انگلیسی کنید و بدون فاصله کپی نمایید.",
            scope=SupportFaqItem.Scope.ALL,
        )
        item2 = create_support_faq_from_input(
            "💳 واریز کردم اما شارژ نشد | لطفاً دکمهٔ بررسی وضعیت پرداخت را بزنید.",
            scope=SupportFaqItem.Scope.GENERAL,
        )
        item3 = create_support_faq_from_input(
            "🛡️ اکانت ChatGPT غیرفعال شده است\nاز بخش گارانتی اسکرین‌شات بفرستید.",
            scope=SupportFaqItem.Scope.WARRANTY,
            product_id=self.prod.pk,
        )

        self.assertEqual((item1.sort_order, item2.sort_order, item3.sort_order), (1, 2, 3))

        # General pre-ticket query returns ALL + GENERAL (without product restriction), excluding WARRANTY-only
        gen_faqs = get_active_support_faqs(for_warranty=False)
        self.assertEqual([f.pk for f in gen_faqs], [item1.pk, item2.pk])

        # Warranty query for self.prod prioritizes product-specific item3 before global ALL item1, excluding GENERAL item2
        war_faqs = get_active_support_faqs(for_warranty=True, product_id=self.prod.pk)
        self.assertEqual([f.pk for f in war_faqs], [item3.pk, item1.pk])

        # Update max_items and intro_text dynamically
        update_support_faq_settings(intro_text="راهنمای سفارشی مدیر پیش از تیکت", max_items=1)
        cfg = get_storefront_config()
        self.assertEqual(cfg.support_faq_intro_text, "راهنمای سفارشی مدیر پیش از تیکت")
        self.assertEqual(cfg.support_faq_max_items, 1)
        self.assertEqual(len(get_active_support_faqs(for_warranty=False)), 1)

        # Reset intro text to default with 'پیشفرض' and raise max_items back to 10
        update_support_faq_settings(intro_text="پیشفرض", max_items="۱۰")
        cfg2 = get_storefront_config()
        self.assertIn("پیش از ثبت تیکت", cfg2.support_faq_intro_text)
        self.assertEqual(cfg2.support_faq_max_items, 10)

        # Invalid max_items rejected
        with self.assertRaises(ValidationError):
            update_support_faq_settings(max_items=0)
        with self.assertRaises(ValidationError):
            update_support_faq_settings(max_items=99)

        # Update question, answer, sort_order, scope
        update_support_faq_question(item2.pk, "💳 پرداخت شاپرک ناموفق ماند؟")
        update_support_faq_answer(item2.pk, "وجه تا ۷۲ ساعت توسط شاپرک برگشت می‌خورد.")
        update_support_faq_sort_order(item2.pk, 0)
        cycled = cycle_support_faq_scope(item2.pk)
        self.assertEqual(cycled.scope, SupportFaqItem.Scope.WARRANTY)

        # Archive & prevent deletion while active
        with self.assertRaises(ValidationError):
            delete_archived_support_faq(item1.pk)

        archive_support_faqs(SupportFaqItem.objects.filter(pk=item1.pk))
        item1.refresh_from_db()
        self.assertFalse(item1.is_active)
        restore_support_faqs(SupportFaqItem.objects.filter(pk=item1.pk))
        item1.refresh_from_db()
        self.assertTrue(item1.is_active)

        # Toggle to archived, then permanently delete archived FAQ
        toggle_single_support_faq(item1.pk)
        deleted_label = delete_archived_support_faq(item1.pk)
        self.assertIn("رمز اکانت", deleted_label)
        self.assertFalse(SupportFaqItem.objects.filter(pk=item1.pk).exists())

    def test_django_web_admin_manages_faq_items_and_storefront_faq_settings(self):
        self.client.force_login(self.superuser)

        add_url = reverse("admin:catalog_supportfaqitem_add")
        resp = self.client.post(
            add_url,
            data={
                "question": "چگونه اکانت را فعال کنم؟",
                "answer": "طبق راهنمای ارسال‌شده پس از خرید اقدام نمایید.",
                "scope": "all",
                "product": "",
                "sort_order": "1",
                "is_active": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        faq = SupportFaqItem.objects.get()
        self.assertEqual(faq.question, "چگونه اکانت را فعال کنم؟")

        changelist_url = reverse("admin:catalog_supportfaqitem_changelist")
        list_resp = self.client.get(changelist_url)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "چگونه اکانت را فعال کنم؟")

        # Update StorefrontSettings FAQ fields through Web Admin
        sf = StorefrontSettings.objects.create(pk=1, store_name="فروشگاه تست FAQ")
        sf_change_url = reverse("admin:catalog_storefrontsettings_change", args=[sf.pk])
        sf_resp = self.client.post(
            sf_change_url,
            data={
                "store_name": "فروشگاه تست FAQ",
                "featured_products_limit": "3",
                "support_tickets_enabled": "on",
                "support_faq_enabled": "on",
                "support_faq_max_items": "6",
                "support_faq_intro_text": "لطفاً ابتدا راهنمای زیر را بخوانید:",
            },
        )
        self.assertEqual(sf_resp.status_code, 302)
        cfg = get_storefront_config()
        self.assertTrue(cfg.support_faq_enabled)
        self.assertEqual(cfg.support_faq_max_items, 6)
        self.assertEqual(cfg.support_faq_intro_text, "لطفاً ابتدا راهنمای زیر را بخوانید:")


class SupportTicketImageAttachmentAndWebAdminTests(TestCase):
    def setUp(self):
        self.temp_media = tempfile.mkdtemp(prefix="agy_ticket_media_")
        self.addCleanup(lambda: shutil.rmtree(self.temp_media, ignore_errors=True))
        self.media_override = self.enterContext(override_settings(MEDIA_ROOT=Path(self.temp_media)))
        StorefrontSettings.objects.create(pk=1, support_tickets_enabled=True)
        self.customer = Customer.objects.create(telegram_id=81818181, display_name="مشتری اسکرین‌شات")
        self.superuser = get_user_model().objects.create_superuser(
            username="ticket-media-admin",
            email="media@example.com",
            password="StrongAdminPassword!123",
        )
        self.unprivileged_staff = get_user_model().objects.create_user(
            username="no-perm-staff",
            password="StrongStaffPassword!123",
            is_staff=True,
        )

    def test_photo_only_and_captioned_ticket_messages_and_upload_validation(self):
        # Customer opens a ticket with a Telegram photo and NO caption
        ticket, msg1 = create_support_ticket(
            customer=self.customer,
            body="",
            category=SupportTicket.Category.ORDER,
            attachment_telegram_file_id="AgACAgQAAxkBAAIBZ2PhotoFileId001",
        )
        self.assertEqual(msg1.body, PHOTO_ONLY_PLACEHOLDER_BODY)
        self.assertTrue(msg1.has_attachment)
        self.assertEqual(msg1.attachment_telegram_file_id, "AgACAgQAAxkBAAIBZ2PhotoFileId001")

        # Customer replies with a short 3-char caption + photo (allowed when has_attachment=True)
        _, msg2 = add_customer_ticket_reply(
            customer=self.customer,
            ticket_id=ticket.pk,
            body="خطا",
            attachment_telegram_file_id="AgACAgQAAxkBAAIBZ2PhotoFileId002",
        )
        self.assertEqual(msg2.body, "خطا")

        # Spoofed non-image upload (.exe / HTML bytes pretending to be .png) is strictly rejected!
        spoofed = SimpleUploadedFile("evil.png", b"<script>alert(1)</script>", content_type="image/png")
        with self.assertRaises(ValidationError):
            reply_to_support_ticket(
                ticket_id=ticket.pk,
                body="تست فایل غیرمجاز",
                author_staff=self.superuser,
                attachment_image=spoofed,
            )

        # Valid PNG upload from staff succeeds even with empty body and populates outbox payload
        SupportNotification.objects.all().delete()
        valid_png = SimpleUploadedFile("guide.png", MINIMAL_PNG_BYTES, content_type="image/png")
        _, staff_msg = reply_to_support_ticket(
            ticket_id=ticket.pk,
            body="",
            author_staff=self.superuser,
            attachment_image=valid_png,
        )
        self.assertEqual(staff_msg.body, PHOTO_ONLY_PLACEHOLDER_BODY)
        self.assertTrue(bool(staff_msg.attachment_image))

        lease = claim_support_notification()
        self.assertIsNotNone(lease)
        payload = load_support_notification(lease)
        self.assertIsNotNone(payload)
        self.assertEqual(payload.message_id, staff_msg.pk)
        self.assertTrue(Path(payload.attachment_image_path).is_file())

    @override_settings(TELEGRAM_BOT_TOKEN="123456789:TEST_ONLY_FAKE_TOKEN")
    def test_web_admin_uploads_reply_image_and_serves_local_and_telegram_attachments_securely(self):
        ticket, cust_msg = create_support_ticket(
            customer=self.customer,
            body="اسکرین‌شات خطای لاگین پیوست شد.",
            attachment_telegram_file_id="AgACAgQAAxkBAAIBZ2CustTgPhoto99",
        )

        # Unprivileged staff without orders permissions gets 403 on attachment endpoint
        self.client.force_login(self.unprivileged_staff)
        cust_att_url = reverse("admin:orders_supportticket_attachment", args=[ticket.pk, cust_msg.pk])
        denied_resp = self.client.get(cust_att_url)
        self.assertEqual(denied_resp.status_code, 403)

        # Authorized superuser views ticket change page and sees inline preview
        self.client.force_login(self.superuser)
        change_url = reverse("admin:orders_supportticket_change", args=[ticket.pk])
        page_resp = self.client.get(change_url)
        self.assertEqual(page_resp.status_code, 200)
        self.assertContains(page_resp, cust_att_url)
        self.assertContains(page_resp, 'enctype="multipart/form-data"')

        # Authorized superuser submits a multipart reply with an uploaded PNG screenshot
        reply_token = page_resp.context["reply_token"]
        reply_url = reverse("admin:orders_supportticket_reply", args=[ticket.pk])
        upload = SimpleUploadedFile("solution.png", MINIMAL_PNG_BYTES, content_type="image/png")
        post_resp = self.client.post(
            reply_url,
            data={
                "reply_token": reply_token,
                "action": "reply",
                "body": "طبق تصویر پیوست وارد شوید.",
                "attachment_image": upload,
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        staff_msg = ticket.messages.filter(sender=SupportMessage.Sender.STAFF).get()
        self.assertTrue(bool(staff_msg.attachment_image))

        # Serving local staff image attachment returns PNG bytes with nosniff header
        staff_att_url = reverse("admin:orders_supportticket_attachment", args=[ticket.pk, staff_msg.pk])
        local_img_resp = self.client.get(staff_att_url)
        self.assertEqual(local_img_resp.status_code, 200)
        self.assertEqual(local_img_resp["Content-Type"], "image/png")
        self.assertEqual(local_img_resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(local_img_resp.content, MINIMAL_PNG_BYTES)

        # Serving customer Telegram file_id attachment proxies safely from api.telegram.org
        fake_meta_resp = MagicMock()
        fake_meta_resp.status = 200
        fake_meta_resp.read.return_value = json.dumps(
            {"ok": True, "result": {"file_path": "photos/file_42.png"}}
        ).encode("utf-8")
        fake_file_resp = MagicMock()
        fake_file_resp.status = 200
        fake_file_resp.read.return_value = MINIMAL_PNG_BYTES

        conn_meta = MagicMock()
        conn_meta.getresponse.return_value = fake_meta_resp
        conn_file = MagicMock()
        conn_file.getresponse.return_value = fake_file_resp

        with patch("orders.admin.HTTPSConnection", side_effect=[conn_meta, conn_file]):
            tg_img_resp = self.client.get(cust_att_url)
        self.assertEqual(tg_img_resp.status_code, 200)
        self.assertEqual(tg_img_resp["Content-Type"], "image/png")
        self.assertEqual(tg_img_resp.content, MINIMAL_PNG_BYTES)


class ProductionLinuxDeploymentBundleTests(TestCase):
    def test_systemd_nginx_scripts_and_persian_runbook_exist_and_are_hardened(self):
        base = Path(settings.BASE_DIR)
        expected_files = [
            base / "deploy/systemd/digital-shop-web.service",
            base / "deploy/systemd/digital-shop-worker.service",
            base / "deploy/systemd/digital-shop-bot.service",
            base / "deploy/nginx/digital-shop.conf",
            base / "deploy/scripts/install_ubuntu.sh",
            base / "deploy/scripts/deploy_update.sh",
            base / "deploy/scripts/healthcheck.sh",
            base / "docs/production-linux.md",
        ]
        for path in expected_files:
            self.assertTrue(path.is_file(), f"Missing deployment artifact: {path}")

        nginx_conf = (base / "deploy/nginx/digital-shop.conf").read_text(encoding="utf-8")
        self.assertIn("location /media/", nginx_conf)
        self.assertIn("deny all;", nginx_conf)
        self.assertIn("X-Forwarded-Proto https", nginx_conf)

        web_unit = (base / "deploy/systemd/digital-shop-web.service").read_text(encoding="utf-8")
        self.assertIn("config.asgi:application", web_unit)
        self.assertIn("NoNewPrivileges=true", web_unit)
        self.assertIn("SHOP_ENVIRONMENT=production", web_unit)

        for script_name in ("install_ubuntu.sh", "deploy_update.sh", "healthcheck.sh"):
            raw = (base / "deploy/scripts" / script_name).read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{script_name} must use LF line endings for Linux bash")
            text = raw.decode("utf-8")
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
            self.assertIn("set -euo pipefail", text)
