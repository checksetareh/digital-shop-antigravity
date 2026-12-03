"""Exercise the checkout and delivery outbox in an operator's development database."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from catalog.models import ProductPlan
from orders.models import Customer, Order, PaymentAttempt, PaymentReceipt
from orders.payment_adapters import FakeAdapter
from orders.payment_attempts import reconcile_attempt, start_attempt
from orders.reservations import start_purchase


class Command(BaseCommand):
    help = "Create or replay a simulated purchase in the development environment."

    def add_arguments(self, parser):
        parser.add_argument("--telegram-id", type=int, required=True)
        parser.add_argument("--plan-id", type=int, required=True)
        parser.add_argument("--attempt-key", required=True)

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("پرداخت آزمایشی فقط در محیط توسعه با DJANGO_DEBUG=True فعال است.")
        telegram_id = options["telegram_id"]
        if not 0 < telegram_id < 2**63 or not 0 < options["plan_id"] < 2**63:
            raise CommandError("شناسهٔ عددی مشتری آزمایشی و پلن را بررسی کنید.")
        key = options["attempt_key"].strip()
        if not key or len(key) > 124:
            raise CommandError("کلید تلاش باید بین ۱ تا ۱۲۴ نویسه باشد.")
        try:
            customer = Customer.objects.get(telegram_id=telegram_id)
            plan = ProductPlan.objects.get(pk=options["plan_id"])
        except (Customer.DoesNotExist, ProductPlan.DoesNotExist):
            raise CommandError("پلن آزمایشی و پروفایل ایجادشده با /start را بررسی کنید.") from None
        try:
            order = start_purchase(customer=customer, plan=plan, attempt_key=f"dev:{key}")
            legacy_sale = order.status == Order.Status.CONFIRMED and order.payment_receipts.filter(
                attempt__isnull=True, reference=f"dev:{order.number}", outcome=PaymentReceipt.Outcome.APPLIED,
            ).exists()
            if not legacy_sale:
                adapter = FakeAdapter()
                attempt = start_attempt(order_id=order.pk, attempt_key="simulation", adapter=adapter)
                if attempt.status != PaymentAttempt.Status.CONFIRMED:
                    if attempt.status not in (PaymentAttempt.Status.CREATED, PaymentAttempt.Status.PENDING):
                        raise CommandError("این تلاش خرید آزمایشی قابل تأیید نیست.")
                    adapter.record_payment(attempt)
                    attempt = reconcile_attempt(attempt_id=attempt.pk, adapter=adapter)
                    if attempt.status != PaymentAttempt.Status.CONFIRMED:
                        raise CommandError("رسید آزمایشی نیازمند بررسی است.")
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None
        self.stdout.write(f"order={order.number} payment=simulated")
