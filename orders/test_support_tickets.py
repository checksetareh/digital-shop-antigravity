from io import StringIO

from aiogram import Bot
from aiogram.methods import SendMessage
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from catalog.models import StorefrontSettings, TOMAN_UNIT
from orders.management.commands.setup_shop_roles import CATALOG, OPERATIONS, SUPPORT
from orders.models import Customer, Order, SupportMessage, SupportNotification, SupportTicket
from orders.support import (
    MAX_OPEN_TICKETS_PER_CUSTOMER,
    add_customer_ticket_reply,
    close_support_ticket,
    create_support_ticket,
    reply_to_support_ticket,
)
from orders.test_delivery import DeliverySession
from telegram_bot.support_worker import process_one_support_notification


ADMIN_TG_ID = 955000111


@override_settings(BOT_ADMIN_IDS=frozenset({ADMIN_TG_ID}))
class SupportTicketServiceWorkerAndWebAdminTests(TransactionTestCase):
    def setUp(self):
        call_command("setup_shop_roles", stdout=StringIO())
        StorefrontSettings.objects.create(
            store_name="فروشگاه تیکت",
            support_tickets_enabled=True,
        )
        self.customer = Customer.objects.create(telegram_id=755000111, display_name="مشتری تیکت")
        self.other_customer = Customer.objects.create(telegram_id=755000222, display_name="مشتری دیگر")
        self.order = Order.objects.create(
            customer=self.customer,
            number="ORD-SUP-1",
            product_name="اشتراک چت‌جی‌پی‌تی",
            plan_name="ماهانه",
            duration_days=30,
            unit=TOMAN_UNIT,
            amount=200000,
            status=Order.Status.CONFIRMED,
        )
        self.staff = {}
        for idx, role in enumerate((SUPPORT, CATALOG, OPERATIONS)):
            user = get_user_model().objects.create_user(username=f"sup-staff-{idx}", is_staff=True)
            user.groups.add(Group.objects.get(name=role))
            self.staff[role] = user

        self.session = DeliverySession()
        self.bot = Bot("12345:synthetic", session=self.session)

    def test_lifecycle_quota_ownership_and_fenced_outbox_delivery(self):
        # Cross-customer order linking is rejected.
        with self.assertRaises(ValidationError):
            create_support_ticket(
                customer=self.other_customer,
                body="تلاش دسترسی به سفارش کاربر دیگر",
                order=self.order,
            )

        # Valid order ticket creates ticket + customer message + admin notification outbox row.
        ticket, msg1 = create_support_ticket(
            customer=self.customer,
            body="سلام، کد فعال‌سازی سفارش من نیاز به راهنمایی دارد.",
            order=self.order,
        )
        self.assertEqual((ticket.status, ticket.category), (SupportTicket.Status.OPEN, SupportTicket.Category.ORDER))
        self.assertEqual(SupportNotification.objects.filter(message=msg1, chat_id=ADMIN_TG_ID).count(), 1)

        # Worker delivers admin notification outside DB transaction.
        self.assertTrue(async_to_sync(process_one_support_notification)(self.bot))
        self.assertEqual(len(self.session.sent), 1)
        admin_push = self.session.sent[-1]
        self.assertIsInstance(admin_push, SendMessage)
        self.assertEqual(admin_push.chat_id, ADMIN_TG_ID)
        self.assertIn(ticket.number, admin_push.text)
        self.assertIn("ORD-SUP-1", admin_push.text)

        # Anti-spam open ticket cap (max 5 open tickets per customer).
        for idx in range(MAX_OPEN_TICKETS_PER_CUSTOMER - 1):
            create_support_ticket(customer=self.customer, body=f"تیکت باز شماره {idx + 2}")
        with self.assertRaises(ValidationError):
            create_support_ticket(customer=self.customer, body="تیکت ششم بیش از سقف مجاز")

        # Replying as staff changes ticket status to ANSWERED, freeing an OPEN slot and queuing customer push!
        reply_to_support_ticket(
            ticket_id=ticket.pk,
            body="سلام، کد شما بررسی و فعال شد. لطفاً دوباره امتحان کنید.",
            author_staff=self.staff[SUPPORT],
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, SupportTicket.Status.ANSWERED)

        # Drain remaining queued notifications and confirm customer received staff reply!
        while async_to_sync(process_one_support_notification)(self.bot):
            pass
        customer_pushes = [m for m in self.session.sent if m.chat_id == self.customer.telegram_id]
        self.assertEqual(len(customer_pushes), 1)
        self.assertIn("💬 پاسخ جدید از پشتیبانی فروشگاه", customer_pushes[0].text)
        self.assertIn("کد شما بررسی و فعال شد", customer_pushes[0].text)

        # Customer follow-up reopens ticket back to OPEN; closing prevents further customer replies.
        add_customer_ticket_reply(
            customer=self.customer,
            ticket_id=ticket.pk,
            body="ممنون، مشکل کاملاً برطرف شد!",
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, SupportTicket.Status.OPEN)

        close_support_ticket(ticket_id=ticket.pk, customer=self.customer)
        with self.assertRaises(ValidationError):
            add_customer_ticket_reply(customer=self.customer, ticket_id=ticket.pk, body="پیام روی تیکت بسته")

    def test_web_admin_permissions_reply_close_and_reopen_flow(self):
        ticket, _ = create_support_ticket(
            customer=self.customer,
            body="شارژ کیف‌پول انجام دادم و سوال داشتم.",
            category=SupportTicket.Category.PAYMENT,
        )
        SupportNotification.objects.all().delete()

        changelist = reverse("admin:orders_supportticket_changelist")
        detail_url = reverse("admin:orders_supportticket_change", args=[ticket.pk])
        reply_url = reverse("admin:orders_supportticket_reply", args=[ticket.pk])

        # CATALOG manager has no access to support tickets.
        self.client.force_login(self.staff[CATALOG])
        self.assertEqual(self.client.get(changelist).status_code, 403)
        self.assertEqual(self.client.get(detail_url).status_code, 403)

        # SUPPORT role sees open ticket strip on /admin/, views conversation thread, and sends web reply + close!
        self.client.force_login(self.staff[SUPPORT])
        idx_resp = self.client.get(reverse("admin:index"))
        self.assertContains(idx_resp, "مرکز تیکت‌های پشتیبانی مشتریان")

        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "شارژ کیف‌پول انجام دادم")
        token = detail_resp.context["reply_token"]

        # Direct raw POST to standard admin change_view is blocked to protect ticket metadata.
        self.assertEqual(self.client.post(detail_url, {"subject": "تغییر غیرمجاز"}).status_code, 403)

        # Valid POST to dedicated reply endpoint records staff message and queues Telegram customer push!
        post_reply = self.client.post(
            reply_url,
            {
                "reply_token": token,
                "action": "reply_and_close",
                "body": "شارژ شما تأیید شده و در بخش حساب من قابل مشاهده است.",
            },
        )
        self.assertRedirects(post_reply, detail_url)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, SupportTicket.Status.CLOSED)
        self.assertEqual(
            SupportMessage.objects.filter(ticket=ticket, sender=SupportMessage.Sender.STAFF).count(),
            1,
        )
        notif = SupportNotification.objects.get(recipient_kind=SupportNotification.Recipient.CUSTOMER)
        self.assertEqual((notif.chat_id, notif.status), (self.customer.telegram_id, SupportNotification.Status.PENDING))

        # OPERATIONS role can reopen the closed ticket and inspect SupportNotification outbox in admin.
        self.client.force_login(self.staff[OPERATIONS])
        detail_ops = self.client.get(detail_url)
        reopen_resp = self.client.post(
            reply_url,
            {"reply_token": detail_ops.context["reply_token"], "action": "reopen"},
        )
        self.assertRedirects(reopen_resp, detail_url)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, SupportTicket.Status.OPEN)
        self.assertEqual(self.client.get(reverse("admin:orders_supportnotification_changelist")).status_code, 200)
