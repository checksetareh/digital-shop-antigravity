"""Create or reopen one sandbox checkout from the operator's test environment."""

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management.base import BaseCommand, CommandError

from catalog.models import ProductPlan
from orders.models import Customer
from orders.payment_attempts import start_attempt
from orders.reservations import start_purchase
from orders.zibal import ZibalSandboxAdapter


class Command(BaseCommand):
    help = "ساخت یا بازخوانی لینک وب زیبال برای یک تلاش خرید آزمایشی"

    def add_arguments(self, parser):
        parser.add_argument("--telegram-id", type=int, required=True)
        parser.add_argument("--plan-id", type=int, required=True)
        parser.add_argument("--attempt-key", required=True)

    def handle(self, *args, **options):
        key = options["attempt_key"]
        if not key or key != key.strip() or len(key) > 122:
            raise CommandError("کلید پایدار خرید باید بین ۱ تا ۱۲۲ نویسه باشد و در ابتدا یا انتها فاصله نداشته باشد.")
        key = f"zibal:{key}"
        adapter = ZibalSandboxAdapter()
        try:
            adapter.require_participant(options["telegram_id"], options["plan_id"])
            customer = Customer.objects.get(telegram_id=options["telegram_id"])
            plan = ProductPlan.objects.get(pk=options["plan_id"])
            order = start_purchase(customer=customer, plan=plan, attempt_key=key)
            attempt = start_attempt(order_id=order.pk, attempt_key=key, adapter=adapter)
            link = adapter.checkout_url(attempt)
        except (Customer.DoesNotExist, ProductPlan.DoesNotExist):
            raise CommandError("پلن یا پروفایل آزمایشی پیدا نشد. ابتدا در ربات آزمایشی /start را اجرا کنید.") from None
        except ImproperlyConfigured as exc:
            raise CommandError(str(exc)) from None
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None

        if not link:
            raise CommandError(
                f"سفارش {order.number} · {attempt.get_status_display()} · لینک قابل استفاده نیست. "
                "وضعیت تلاش و مهلت رزرو را در پنل بررسی کنید."
            )
        self.stdout.write(f"order={order.number}\n{link}")
