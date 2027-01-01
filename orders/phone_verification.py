"""Anti-fraud Telegram Share-Contact phone verification service & shared payment guard."""

from decimal import Decimal
import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import ProductPlan, TOMAN_UNIT
from .discounts import evaluate_discount_code
from .exchange_rates import resolve_plan_toman_price
from .models import Customer, PaymentGatewaySettings
from .vip import evaluate_automatic_vip_discount


E164_PHONE_RE = re.compile(r"^\+[1-9][0-9]{7,15}$")
IRAN_MOBILE_E164_RE = re.compile(r"^\+989[0-9]{9}$")

_DIGIT_TABLE = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PERSIAN_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")
_STRIP_CHARS = (
    " ",
    "\t",
    "\n",
    "\r",
    "-",
    "_",
    "(",
    ")",
    ".",
    "\u200c",
    "\u200e",
    "\u200f",
    "\u202a",
    "\u202b",
    "\u202c",
    "\u202d",
    "\u202e",
    "\u2066",
    "\u2067",
    "\u2068",
    "\u2069",
)

SCOPE_SHORT_LABELS: dict[str, str] = {
    PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR: "درگاه تومانی + کارت‌به‌کارت (پیشنهادی ضدتقلب)",
    PaymentGatewaySettings.PhoneVerificationScope.ALL_PAYMENTS: "همهٔ پرداخت‌ها (تومانی، کارت‌به‌کارت، کریپتو، کیف‌پول و استارز)",
    PaymentGatewaySettings.PhoneVerificationScope.GATEWAY_ONLY: "فقط درگاه آنلاین شاپرک (زیبال / زرین‌پال)",
    PaymentGatewaySettings.PhoneVerificationScope.C2C_ONLY: "فقط پرداخت کارت‌به‌کارت",
}

VALID_PAYMENT_CHANNELS = frozenset({"toman_gateway", "card_to_card", "stars", "wallet", "crypto"})


def _fmt_toman(amount: int | Decimal) -> str:
    return format(int(amount), ",d").translate(_PERSIAN_DIGITS)


class PhoneVerificationRequired(ValidationError):
    """Raised when anti-fraud phone verification is required before starting a payment."""

    def __init__(
        self,
        message: str | None = None,
        *,
        channel_kind: str = "",
        amount_toman: Decimal | int = Decimal(0),
        iran_only: bool = True,
    ):
        self.channel_kind = channel_kind
        self.amount_toman = Decimal(amount_toman)
        self.iran_only = iran_only
        if not message:
            if iran_only:
                message = (
                    "🔐 برای امنیت تراکنش و جلوگیری از پرداخت با کارت‌های غیرمجاز، "
                    "لطفاً ابتدا شماره موبایل ایرانی (+989...) اکانت تلگرام خود را یک‌بار از طریق دکمهٔ رسمی تلگرام تأیید کنید."
                )
            else:
                message = (
                    "🔐 برای امنیت تراکنش، لطفاً ابتدا شماره موبایل اکانت تلگرام خود را "
                    "یک‌بار از طریق دکمهٔ رسمی تلگرام تأیید کنید."
                )
        super().__init__(message)


def normalize_e164_phone(raw_phone: str | None) -> str:
    """Normalize a phone string (from Telegram Contact or admin lookup) into strict E.164 (`+989123456789`)."""
    cleaned = str(raw_phone or "").translate(_DIGIT_TABLE)
    for ch in _STRIP_CHARS:
        cleaned = cleaned.replace(ch, "")
    if not cleaned:
        raise ValidationError("شماره موبایل ارسال نشده است.")

    if cleaned.startswith("00") and len(cleaned) > 2:
        cleaned = "+" + cleaned[2:]
    elif re.fullmatch(r"09[0-9]{9}", cleaned):
        cleaned = "+98" + cleaned[1:]
    elif not cleaned.startswith("+") and re.fullmatch(r"[1-9][0-9]{7,15}", cleaned):
        cleaned = "+" + cleaned

    if not E164_PHONE_RE.fullmatch(cleaned):
        raise ValidationError("فرمت شماره موبایل معتبر نیست.")
    return cleaned


def is_valid_iranian_mobile(e164_phone: str | None) -> bool:
    """Return True iff `e164_phone` is a normalized Iranian mobile number (`+989` + 9 digits)."""
    return bool(IRAN_MOBILE_E164_RE.fullmatch(e164_phone or ""))


def phone_scope_label(scope: str) -> str:
    return SCOPE_SHORT_LABELS.get(scope, SCOPE_SHORT_LABELS[PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR])


def _load_cfg(cfg=None):
    if cfg is not None:
        return cfg
    from .gateways import get_gateway_runtime_config

    return get_gateway_runtime_config()


def customer_satisfies_phone_policy(customer: Customer, *, cfg=None) -> bool:
    """Check whether `customer` currently satisfies the active phone verification policy."""
    if customer.phone_verification_exempt:
        return True
    phone = (customer.verified_phone_number or "").strip()
    if not phone:
        return False
    cfg = _load_cfg(cfg)
    if cfg.phone_verification_iran_only:
        return is_valid_iranian_mobile(phone)
    return bool(E164_PHONE_RE.fullmatch(phone))


def _channel_in_scope(channel_kind: str, scope: str) -> bool:
    if channel_kind not in VALID_PAYMENT_CHANNELS:
        raise ValueError(f"Unknown payment channel_kind: {channel_kind!r}")
    if scope == PaymentGatewaySettings.PhoneVerificationScope.ALL_PAYMENTS:
        return True
    if scope == PaymentGatewaySettings.PhoneVerificationScope.GATEWAY_ONLY:
        return channel_kind == "toman_gateway"
    if scope == PaymentGatewaySettings.PhoneVerificationScope.C2C_ONLY:
        return channel_kind == "card_to_card"
    # Default: FIAT_IRR (both online Shaparak gateways and Card-to-Card bank transfers)
    return channel_kind in {"toman_gateway", "card_to_card"}


def does_payment_require_phone_verification(
    *,
    customer: Customer,
    channel_kind: str,
    amount_toman: int | Decimal,
    cfg=None,
) -> bool:
    """Return True iff `customer` must verify their phone number before this payment can proceed."""
    cfg = _load_cfg(cfg)
    if not cfg.phone_verification_enabled:
        return False
    payable = Decimal(amount_toman)
    if payable <= 0:
        return False
    min_threshold = Decimal(cfg.phone_verification_min_toman or 0)
    if min_threshold > 0 and payable < min_threshold:
        return False
    if not _channel_in_scope(channel_kind, cfg.phone_verification_scope):
        return False
    return not customer_satisfies_phone_policy(customer, cfg=cfg)


def assert_customer_phone_verified_for_payment(
    *,
    customer: Customer,
    channel_kind: str,
    amount_toman: int | Decimal,
    cfg=None,
) -> None:
    """Raise `PhoneVerificationRequired` when active anti-fraud policy blocks unverified payment."""
    cfg = _load_cfg(cfg)
    if does_payment_require_phone_verification(
        customer=customer,
        channel_kind=channel_kind,
        amount_toman=amount_toman,
        cfg=cfg,
    ):
        raise PhoneVerificationRequired(
            channel_kind=channel_kind,
            amount_toman=amount_toman,
            iran_only=bool(cfg.phone_verification_iran_only),
        )


def estimate_plan_payable_toman(
    *,
    customer: Customer,
    plan: ProductPlan,
    quantity: int = 1,
    discount_code: str | None = None,
) -> Decimal:
    """Compute payable Toman amount for pre-checkout policy guard before reserving inventory."""
    qty = max(1, int(quantity))
    gross = resolve_plan_toman_price(plan) * qty
    vip_quote = evaluate_automatic_vip_discount(customer=customer, base_price=gross)
    final_price = vip_quote.price_after_vip
    if discount_code:
        category_id = plan.product.category_id if hasattr(plan, "product") else (
            ProductPlan.objects.filter(pk=plan.pk).values_list("product__category_id", flat=True).first() or 0
        )
        quote = evaluate_discount_code(
            raw_code=discount_code,
            customer=customer,
            plan_id=plan.pk,
            product_id=plan.product_id,
            category_id=category_id,
            base_price=gross,
            vip_quote=vip_quote,
        )
        final_price = quote.final_price
    return final_price


@transaction.atomic
def verify_customer_telegram_contact(
    *,
    customer: Customer,
    sender_telegram_id: int,
    contact_user_id: int | None,
    raw_phone_number: str | None,
    is_forwarded: bool = False,
) -> Customer:
    """Cryptographically safe Telegram Contact verification (self-owned, non-forwarded, Iran +989... check, unique)."""
    locked = Customer.objects.select_for_update().get(pk=customer.pk)
    if not sender_telegram_id or locked.telegram_id != int(sender_telegram_id):
        raise ValidationError("هویت فرستنده با حساب کاربری مطابقت ندارد.")

    if is_forwarded:
        raise ValidationError(
            "ارسال مخاطب فورواردشده مجاز نیست. لطفاً فقط روی دکمهٔ رسمی «📱 ارسال و تأیید شماره موبایل من» در پایین صفحه بزنید."
        )

    if contact_user_id is None or int(contact_user_id) != int(sender_telegram_id):
        raise ValidationError(
            "فقط اشتراک‌گذاری شماره موبایل خودِ اکانت تلگرام شما از طریق دکمهٔ رسمی تلگرام پذیرفته می‌شود "
            "(ارسال کارت مخاطب ذخیره‌شده یا شمارهٔ دیگران مجاز نیست)."
        )

    norm_phone = normalize_e164_phone(raw_phone_number)
    cfg = _load_cfg()
    if cfg.phone_verification_iran_only and not locked.phone_verification_exempt:
        if not is_valid_iranian_mobile(norm_phone):
            raise ValidationError(
                "⛔ طبق سیاست امنیتی فروشگاه، پرداخت فقط با شماره موبایل اپراتورهای ایران (+989...) امکان‌پذیر است "
                "و شماره‌های مجازی یا غیرایرانی پذیرفته نمی‌شوند.\n"
                "در صورت نیاز به راهنمایی یا بررسی حساب، با پشتیبانی در ارتباط باشید."
            )

    if Customer.objects.exclude(pk=locked.pk).filter(verified_phone_number=norm_phone).exists():
        raise ValidationError("این شماره موبایل قبلاً روی حساب کاربری دیگری ثبت و تأیید شده است.")

    locked.verified_phone_number = norm_phone
    locked.phone_verified_at = timezone.now()
    locked.full_clean()
    locked.save(update_fields=["verified_phone_number", "phone_verified_at"])
    return locked


# ---------------------------------------------------------------------------
# Admin Runtime Policy & Per-Customer Moderation Helpers (Shared Web + Bot)
# ---------------------------------------------------------------------------


@transaction.atomic
def toggle_phone_verification_enabled() -> PaymentGatewaySettings:
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    obj.phone_verification_enabled = not obj.phone_verification_enabled
    obj.save(update_fields=["phone_verification_enabled", "updated_at"])
    return obj


@transaction.atomic
def toggle_phone_verification_iran_only() -> PaymentGatewaySettings:
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    obj.phone_verification_iran_only = not obj.phone_verification_iran_only
    obj.save(update_fields=["phone_verification_iran_only", "updated_at"])
    return obj


@transaction.atomic
def cycle_phone_verification_scope() -> PaymentGatewaySettings:
    scopes = [
        PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR,
        PaymentGatewaySettings.PhoneVerificationScope.ALL_PAYMENTS,
        PaymentGatewaySettings.PhoneVerificationScope.GATEWAY_ONLY,
        PaymentGatewaySettings.PhoneVerificationScope.C2C_ONLY,
    ]
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    try:
        idx = scopes.index(obj.phone_verification_scope)
    except ValueError:
        idx = -1
    obj.phone_verification_scope = scopes[(idx + 1) % len(scopes)]
    obj.save(update_fields=["phone_verification_scope", "updated_at"])
    return obj


@transaction.atomic
def set_phone_verification_min_toman(raw_amount) -> PaymentGatewaySettings:
    if isinstance(raw_amount, str):
        cleaned = raw_amount.translate(_DIGIT_TABLE)
        for sep in (",", "٬", "،", "_", " ", "\u200c"):
            cleaned = cleaned.replace(sep, "")
        if cleaned in ("0", "همه", "صفر", "-", "clear", "all"):
            cleaned = "0"
        if not cleaned or not re.fullmatch(r"[0-9]{1,15}", cleaned):
            raise ValidationError(
                f"حداقل مبلغ باید عدد صحیح غیرمنفی به {TOMAN_UNIT} باشد (۰ یعنی الزام برای همهٔ مبالغ)."
            )
        raw_amount = cleaned
    val = PaymentGatewaySettings._meta.get_field("phone_verification_min_toman").clean(raw_amount, None)
    if val is None or val < 0:
        raise ValidationError("حداقل مبلغ نمی‌تواند منفی باشد.")
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    obj.phone_verification_min_toman = val
    obj.full_clean()
    obj.save(update_fields=["phone_verification_min_toman", "updated_at"])
    return obj


@transaction.atomic
def toggle_customer_phone_exempt(customer_id: int) -> Customer:
    locked = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if locked is None:
        raise ValidationError("مشتری مورد نظر یافت نشد.")
    locked.phone_verification_exempt = not locked.phone_verification_exempt
    locked.save(update_fields=["phone_verification_exempt"])
    return locked


@transaction.atomic
def clear_customer_verified_phone(customer_id: int) -> Customer:
    locked = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if locked is None:
        raise ValidationError("مشتری مورد نظر یافت نشد.")
    locked.verified_phone_number = None
    locked.phone_verified_at = None
    locked.save(update_fields=["verified_phone_number", "phone_verified_at"])
    return locked


def phone_verification_summary_stats() -> dict[str, int]:
    return {
        "verified_count": Customer.objects.filter(verified_phone_number__isnull=False).count(),
        "exempt_count": Customer.objects.filter(phone_verification_exempt=True).count(),
        "total_customers": Customer.objects.count(),
    }
