"""Create and verify sandbox checkouts using Zibal's web gateway."""

import json
import re
from contextlib import closing
from datetime import datetime
from http.client import HTTPException, HTTPSConnection
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import ProductPlan
from config.zibal_sandbox import require_sandbox
from .models import Customer, Order, PaymentAttempt
from .payment_adapters import CreationRejected, CreationUncertain, GatewayResult, quote_amount
from .payment_attempts import _check_scope, start_attempt
from .reservations import start_purchase
from .zibal_return import callback_url


GATEWAY_HOST = "gateway.zibal.ir"
TIMEOUT_SECONDS = 8
MAX_RESPONSE_BYTES = 16 * 1024
# Documented request-time validation failures: merchant, amount or callback URL.
REQUEST_REJECTIONS = {102, 103, 104, 105, 106, 113}
TRACK_ID = re.compile(r"[1-9][0-9]{0,159}")


def _post(path, payload):
    with closing(HTTPSConnection(GATEWAY_HOST, timeout=TIMEOUT_SECONDS)) as conn:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"),
                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise HTTPException("Unexpected gateway HTTP status")
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Invalid gateway response")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or type(data.get("result")) is not int:
        raise ValueError("Invalid gateway result")
    return data


class ZibalSandboxAdapter:
    verify_stored_reference = True
    channel = PaymentAttempt.Channel.WEB
    provider = "zibal"
    environment = "sandbox"
    merchant_account = "zibal"
    unit = "ریال"

    def require_participant(self, telegram_id, plan_id):
        require_sandbox()
        if (type(telegram_id) is not int or telegram_id not in settings.ZIBAL_SANDBOX_TESTER_IDS
                or type(plan_id) is not int or plan_id != settings.ZIBAL_SANDBOX_PLAN_ID):
            raise ValidationError("این مشتری یا پلن برای آزمایش زیبال مجاز نیست.")

    def require_order(self, order):
        self.require_participant(order.customer.telegram_id, order.plan_id)

    def quote(self, order):
        return quote_amount(order.amount, order.unit, self.unit)

    def create(self, attempt):
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        if attempt.status != PaymentAttempt.Status.CREATED or attempt.provider_reference:
            raise ValidationError("ساخت لینک فقط برای تلاش تازه مجاز است.")
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Create the sandbox checkout outside database transactions.")
        # expected_amount already holds the immutable rial quote.
        payload = {
            "merchant": self.merchant_account,
            "amount": int(attempt.expected_amount),
            "callbackUrl": callback_url(attempt),
            "orderId": attempt.order.number,
        }
        try:
            data = _post("/v1/request", payload)
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None
        reference = data.get("trackId")
        if data["result"] in REQUEST_REJECTIONS and reference is None:
            raise CreationRejected
        if data["result"] != 100 or type(reference) is not int or not TRACK_ID.fullmatch(str(reference)):
            raise CreationUncertain("invalid_create_response")
        return str(reference)

    def checkout_url(self, attempt, *, telegram_id=None):
        attempts = PaymentAttempt.objects.select_related("order__customer").filter(pk=attempt.pk)
        if telegram_id is not None:
            attempts = attempts.filter(order__customer__telegram_id=telegram_id)
        current = attempts.first()
        if current is None:
            return None
        self.require_order(current.order)
        _check_scope(current, self)
        if (current.status != PaymentAttempt.Status.PENDING or current.order.status != Order.Status.PENDING
                or not current.order.reserved_until or current.order.reserved_until <= timezone.now()
                or not TRACK_ID.fullmatch(current.provider_reference or "")):
            return None
        return f"https://{GATEWAY_HOST}/start/{current.provider_reference}"

    def inquire(self, attempt):
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        reference = attempt.provider_reference or ""
        identity = dict(order_id=attempt.order_id, attempt_id=attempt.pk, provider_reference=reference)
        if not TRACK_ID.fullmatch(reference):
            return GatewayResult("verify_unknown", **identity)
        try:
            data = _post("/v1/verify", {"merchant": self.merchant_account, "trackId": int(reference)})
        except (OSError, HTTPException, ValueError, RecursionError):
            return GatewayResult("verify_unknown", **identity)
        if (("trackId" in data and str(data["trackId"]) != reference)
                or data.get("orderId") not in (None, attempt.order.number)):
            return GatewayResult("verify_identity_mismatch", **identity)
        if data["result"] == 201:
            return GatewayResult("already_verified", **identity)
        if data["result"] == 202:
            return GatewayResult("pending", **identity)
        if data["result"] != 100:
            return GatewayResult("verify_unknown", **identity)
        amount = data.get("amount")
        status = data.get("status", 1)
        paid_at = data.get("paidAt")
        if (type(status) is not int or status != 1 or type(amount) is not int or not 0 <= amount < 10**24
                or not isinstance(paid_at, str) or not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", paid_at)
                or any(data.get(k) not in (None, "IRR", self.unit) for k in ("currency", "unit"))):
            return GatewayResult("invalid_verify_response", **identity)
        try:
            settled = datetime.fromisoformat(paid_at)
            if timezone.is_naive(settled):
                settled = settled.replace(tzinfo=ZoneInfo("Asia/Tehran"))
        except ValueError:
            return GatewayResult("invalid_verify_response", **identity)
        bank = data.get("refNumber")
        if bank is not None and (type(bank) not in (int, str) or not re.fullmatch(r"[0-9]{1,160}", str(bank))):
            return GatewayResult("invalid_verify_response", **identity)
        return GatewayResult("paid", **identity, transaction_reference=reference, amount=amount,
                             unit=self.unit, settled_at=settled, bank_reference="" if bank is None else str(bank))


def _bot_key_prefix(plan_id):
    return f"bot-zibal:{settings.ZIBAL_SANDBOX_BOT_ID}:{plan_id}:"


def bot_checkout_status(*, telegram_id, plan_id, order_id):
    """Fetch only this test buyer's local record. Looking up status never calls Zibal."""
    adapter = ZibalSandboxAdapter()
    adapter.require_participant(telegram_id, plan_id)
    return PaymentAttempt.objects.select_related("order__customer").filter(
        order_id=order_id, order__customer__telegram_id=telegram_id, order__plan_id=plan_id,
        order__attempt_key__startswith=_bot_key_prefix(plan_id),
        channel=adapter.channel, environment=adapter.environment, provider=adapter.provider,
        merchant_account=adapter.merchant_account, expected_unit=adapter.unit,
    ).order_by("-pk").first()


def bot_checkout_state(*, telegram_id, plan_id, menu_date=None):
    """Recover the current attempt, or the predecessor ID for the next checkout."""
    ZibalSandboxAdapter().require_participant(telegram_id, plan_id)
    if menu_date is not None and (not isinstance(menu_date, datetime) or timezone.is_naive(menu_date)):
        raise ValidationError("این پیام معتبر نیست. ویترین را با /start دوباره باز کنید.")
    previous = Order.objects.filter(
        customer__telegram_id=telegram_id, plan_id=plan_id, attempt_key__startswith=_bot_key_prefix(plan_id),
    ).order_by("-pk").only("pk", "attempt_key", "status", "payment_unknown", "placed_at", "reserved_until").first()
    if previous is None:
        return 0, None
    attempt = bot_checkout_status(telegram_id=telegram_id, plan_id=plan_id, order_id=previous.pk)
    generation = int(previous.attempt_key.rsplit(":", 1)[1])
    if (previous.status == Order.Status.PENDING or previous.payment_unknown
            or (attempt is not None and attempt.status == PaymentAttempt.Status.REVIEW)):
        return generation, attempt
    if menu_date is not None:
        # Telegram preserves the original message date across edits and reports whole seconds.
        # After a restart a tap on a pre-sale menu must not consume the next unit.
        closed_at = attempt.updated_at if attempt else previous.placed_at
        if previous.status == Order.Status.EXPIRED:
            closed_at = max(closed_at, previous.reserved_until)
        if menu_date.replace(microsecond=0) <= closed_at.replace(microsecond=0):
            if attempt is None:
                raise ValidationError("مهلت این رزرو پایان یافته است. برای خرید تازه /start را بفرستید.")
            return generation, attempt
    return previous.pk, None


def start_bot_checkout(*, telegram_id, plan_id, generation, quoted_price, menu_date=None):
    """Use one durable reservation per buyer/plan/generation across Telegram messages."""
    current_generation, attempt = bot_checkout_state(telegram_id=telegram_id, plan_id=plan_id, menu_date=menu_date)
    if type(generation) is not int or generation != current_generation:
        raise ValidationError("این انتخاب منقضی شده است. خلاصهٔ پلن را دوباره باز کنید.")
    try:
        plan = ProductPlan.objects.sellable().only("id", "price").get(pk=plan_id)
    except ProductPlan.DoesNotExist:
        raise ValidationError("این پلن دیگر قابل خرید نیست.") from None
    if attempt is not None:
        return attempt
    if type(quoted_price) is not int or plan.price != quoted_price:
        raise ValidationError("قیمت پلن تغییر کرده است. خلاصهٔ پلن را دوباره باز کنید.")
    try:
        customer = Customer.objects.get(telegram_id=telegram_id)
    except Customer.DoesNotExist:
        raise ValidationError("ابتدا در گفت‌وگوی خصوصی ربات /start را بفرستید.") from None

    key = f"{_bot_key_prefix(plan_id)}{generation}"
    with transaction.atomic(durable=True):
        order = start_purchase(customer=customer, plan=plan, attempt_key=key)
        # start_purchase obtains the authoritative price while the catalog rows
        # are locked. A concurrent price edit must roll back a new reservation.
        if order.amount != quoted_price:
            raise ValidationError("قیمت پلن تغییر کرده است. خلاصهٔ پلن را دوباره باز کنید.")
    if order.status != Order.Status.PENDING or not order.reserved_until or order.reserved_until <= timezone.now():
        raise ValidationError("مهلت این رزرو پایان یافته است. خلاصهٔ پلن را دوباره باز کنید.")
    start_attempt(order_id=order.pk, attempt_key=key, adapter=ZibalSandboxAdapter())
    return bot_checkout_status(telegram_id=telegram_id, plan_id=plan_id, order_id=order.pk)
