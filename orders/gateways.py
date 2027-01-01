"""Multi-gateway payment adapters: random Zibal/Zarinpal Toman router and Telegram Stars (XTR)."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from http.client import HTTPException, HTTPSConnection
import json
import re
from secrets import choice as secret_choice
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.signing import BadSignature, Signer
from django.db import connections, transaction
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit, TOMAN_UNIT, normalize_discount_code
from catalog.validators import is_valid_https_url
from .exchange_rates import resolve_plan_toman_price
from .models import Customer, Order, PaymentAttempt, PaymentGatewaySettings
from .payment_adapters import CreationRejected, CreationUncertain, GatewayResult, quote_amount
from .payment_attempts import _check_scope, has_applied_verification, reconcile_attempt, start_attempt
from .reservations import cancel_purchase, start_purchase


TIMEOUT_SECONDS = 8
MAX_RESPONSE_BYTES = 16 * 1024
ZIBAL_HOST = "gateway.zibal.ir"
ZIBAL_REJECTIONS = {102, 103, 104, 105, 106, 113}
ZIBAL_TRACK_RE = re.compile(r"[1-9][0-9]{0,159}")

ZARINPAL_SANDBOX_HOST = "sandbox.zarinpal.com"
ZARINPAL_LIVE_HOST = "payment.zarinpal.com"
ZARINPAL_SANDBOX_DEFAULT_MERCHANT = "00000000-0000-4000-8000-000000000000"
ZARINPAL_REJECTIONS = {-9, -10, -11, -12, -14, -15, -16, -17, -50}
ZARINPAL_FAILED_VERIFY = {-51, -54}
ZARINPAL_AUTHORITY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
UUID36_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


@dataclass(frozen=True, slots=True)
class GatewayRuntimeConfig:
    zibal_enabled: bool
    zibal_mode: str
    zarinpal_enabled: bool
    zarinpal_mode: str
    stars_enabled: bool
    toman_per_star: int
    public_base_url: str
    card_to_card_enabled: bool = False
    card_to_card_rotation_mode: str = PaymentGatewaySettings.CardRotationMode.ROUND_ROBIN
    card_to_card_instructions: str = ""
    phone_verification_enabled: bool = False
    phone_verification_iran_only: bool = True
    phone_verification_scope: str = PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR
    phone_verification_min_toman: Decimal = Decimal(0)
    auto_reconcile_enabled: bool = True
    ccpayment_enabled: bool = False
    ccpayment_mode: str = PaymentGatewaySettings.GatewayMode.LIVE
    cryptobot_enabled: bool = False
    cryptobot_mode: str = PaymentGatewaySettings.GatewayMode.LIVE
    cryptobot_accepted_assets: str = "USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB"
    usd_rate_source: str = PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
    usd_toman_manual_rate: Decimal = Decimal(90_000)
    toman_price_rate_percent: int = 110


def get_gateway_runtime_config() -> GatewayRuntimeConfig:
    row = PaymentGatewaySettings.objects.filter(pk=1).first()
    if row is None:
        return GatewayRuntimeConfig(
            zibal_enabled=False,
            zibal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            zarinpal_enabled=False,
            zarinpal_mode=PaymentGatewaySettings.GatewayMode.SANDBOX,
            stars_enabled=False,
            toman_per_star=0,
            public_base_url=settings.PAYMENT_PUBLIC_BASE_URL,
            card_to_card_enabled=False,
            card_to_card_rotation_mode=PaymentGatewaySettings.CardRotationMode.ROUND_ROBIN,
            card_to_card_instructions="",
            phone_verification_enabled=False,
            phone_verification_iran_only=True,
            phone_verification_scope=PaymentGatewaySettings.PhoneVerificationScope.FIAT_IRR,
            phone_verification_min_toman=Decimal(0),
            auto_reconcile_enabled=True,
        )
    return GatewayRuntimeConfig(
        zibal_enabled=row.zibal_enabled,
        zibal_mode=row.zibal_mode,
        zarinpal_enabled=row.zarinpal_enabled,
        zarinpal_mode=row.zarinpal_mode,
        stars_enabled=row.stars_enabled,
        toman_per_star=row.toman_per_star,
        public_base_url=(row.public_base_url or "").strip().rstrip("/") or settings.PAYMENT_PUBLIC_BASE_URL,
        card_to_card_enabled=row.card_to_card_enabled,
        card_to_card_rotation_mode=row.card_to_card_rotation_mode,
        card_to_card_instructions=(row.card_to_card_instructions or "").strip(),
        phone_verification_enabled=row.phone_verification_enabled,
        phone_verification_iran_only=row.phone_verification_iran_only,
        phone_verification_scope=row.phone_verification_scope,
        phone_verification_min_toman=row.phone_verification_min_toman,
        auto_reconcile_enabled=row.auto_reconcile_enabled,
        ccpayment_enabled=row.ccpayment_enabled,
        ccpayment_mode=row.ccpayment_mode,
        cryptobot_enabled=row.cryptobot_enabled,
        cryptobot_mode=row.cryptobot_mode,
        cryptobot_accepted_assets=(row.cryptobot_accepted_assets or "USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB").strip(),
        usd_rate_source=row.usd_rate_source,
        usd_toman_manual_rate=row.usd_toman_manual_rate,
        toman_price_rate_percent=int(row.toman_price_rate_percent),
    )


@transaction.atomic
def toggle_gateway_flag(flag_name: str) -> PaymentGatewaySettings:
    allowed = {
        "zibal_enabled",
        "zarinpal_enabled",
        "stars_enabled",
        "card_to_card_enabled",
        "phone_verification_enabled",
        "phone_verification_iran_only",
        "auto_reconcile_enabled",
        "ccpayment_enabled",
        "cryptobot_enabled",
    }
    if flag_name not in allowed:
        raise ValidationError("گزینهٔ درگاه معتبر نیست.")
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    setattr(obj, flag_name, not getattr(obj, flag_name))
    obj.save(update_fields=[flag_name, "updated_at"])
    return obj


def toman_routing_status_label(cfg: GatewayRuntimeConfig | None = None) -> str:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    zibal_ok = cfg.zibal_enabled and is_zibal_ready(cfg)
    zarinpal_ok = cfg.zarinpal_enabled and is_zarinpal_ready(cfg)
    if zibal_ok and zarinpal_ok:
        return "🔀 چرخش تصادفی بین زیبال و زرین‌پال"
    if zibal_ok:
        return "➡️ فقط درگاه زیبال"
    if zarinpal_ok:
        return "➡️ فقط درگاه زرین‌پال"
    return "⛔ درگاه آنلاین تومانی غیرفعال"


def _resolve_callback_base_url(cfg: GatewayRuntimeConfig, *, mode: str) -> str:
    base = (cfg.public_base_url or "").strip().rstrip("/")
    if not base:
        if settings.SHOP_ENVIRONMENT == "development" and mode == PaymentGatewaySettings.GatewayMode.SANDBOX:
            return "https://127.0.0.1:8010"
        return ""
    if not is_valid_https_url(base + "/"):
        return ""
    if mode == PaymentGatewaySettings.GatewayMode.LIVE or settings.SHOP_ENVIRONMENT != "development":
        hostname = (urlsplit(base).hostname or "").lower()
        allowed = {h.lower() for h in settings.ALLOWED_HOSTS if h != "*"}
        if hostname not in allowed:
            return ""
    return base


def is_zibal_ready(cfg: GatewayRuntimeConfig | None = None) -> bool:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if not _resolve_callback_base_url(cfg, mode=cfg.zibal_mode):
        return False
    if cfg.zibal_mode == PaymentGatewaySettings.GatewayMode.SANDBOX:
        return True
    return bool(settings.ZIBAL_MERCHANT_ID and len(settings.ZIBAL_MERCHANT_ID) >= 6)


def is_zarinpal_ready(cfg: GatewayRuntimeConfig | None = None) -> bool:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if not _resolve_callback_base_url(cfg, mode=cfg.zarinpal_mode):
        return False
    if cfg.zarinpal_mode == PaymentGatewaySettings.GatewayMode.SANDBOX:
        merchant = settings.ZARINPAL_MERCHANT_ID or ZARINPAL_SANDBOX_DEFAULT_MERCHANT
        return bool(UUID36_RE.fullmatch(merchant))
    return bool(UUID36_RE.fullmatch(settings.ZARINPAL_MERCHANT_ID))


def _return_signer(provider: str) -> Signer:
    db_name = connections["default"].settings_dict["NAME"]
    return Signer(salt=f"shop.gateway.return.v1:{settings.SHOP_ENVIRONMENT}:{db_name}:{provider}", sep="~")


def gateway_callback_url(provider: str, attempt: PaymentAttempt, base_url: str) -> str:
    token = _return_signer(provider).sign(f"{attempt.pk}.{attempt.order_id}")
    return f"{base_url}/payments/return/{provider}/{token}/"


def resolve_gateway_return_attempt(provider: str, token: str) -> PaymentAttempt | None:
    if provider not in {"zibal", "zarinpal"} or not token or len(token) > 120:
        return None
    try:
        pair = _return_signer(provider).unsign(token)
    except BadSignature:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}", pair):
        return None
    attempt_id, order_id = map(int, pair.split("."))
    return (
        PaymentAttempt.objects.select_related("order__customer")
        .filter(
            pk=attempt_id,
            order_id=order_id,
            channel=PaymentAttempt.Channel.WEB,
            provider=provider,
            expected_unit="ریال",
        )
        .first()
    )


def _https_json_post(host: str, path: str, payload: dict) -> dict:
    with closing(HTTPSConnection(host, timeout=TIMEOUT_SECONDS)) as conn:
        conn.request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        response = conn.getresponse()
        if response.status not in (200, 400, 422):
            raise HTTPException("Unexpected gateway HTTP status")
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Gateway response exceeded limit")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid gateway JSON object")
    return data


class ZibalWebAdapter:
    verify_stored_reference = True
    channel = PaymentAttempt.Channel.WEB
    provider = "zibal"
    unit = "ریال"

    def __init__(self, *, mode: str = "sandbox", base_url: str = ""):
        self.environment = "live" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "sandbox"
        self.merchant_account = f"zibal-{self.environment}"
        self.base_url = base_url

    def _merchant_key(self) -> str:
        if self.environment == "sandbox":
            return "zibal"
        if not settings.ZIBAL_MERCHANT_ID:
            raise ImproperlyConfigured("ZIBAL_MERCHANT_ID is required for live Zibal payments.")
        return settings.ZIBAL_MERCHANT_ID

    def require_order(self, order: Order) -> None:
        if order.unit != TOMAN_UNIT or order.amount <= 0:
            raise ValidationError("سفارش برای پرداخت درگاه تومانی معتبر نیست.")

    def quote(self, order: Order) -> int:
        return quote_amount(order.amount, order.unit, self.unit)

    def create(self, attempt: PaymentAttempt) -> str:
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        if attempt.status != PaymentAttempt.Status.CREATED or attempt.provider_reference:
            raise ValidationError("ساخت لینک فقط برای تلاش تازه مجاز است.")
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Create gateway checkout outside database transactions.")
        if not self.base_url:
            raise CreationRejected
        payload = {
            "merchant": self._merchant_key(),
            "amount": int(attempt.expected_amount),
            "callbackUrl": gateway_callback_url(self.provider, attempt, self.base_url),
            "orderId": attempt.order.number,
        }
        try:
            data = _https_json_post(ZIBAL_HOST, "/v1/request", payload)
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None

        result_code = data.get("result")
        reference = data.get("trackId")
        if type(result_code) is int and result_code in ZIBAL_REJECTIONS and reference is None:
            raise CreationRejected
        if result_code != 100 or type(reference) is not int or not ZIBAL_TRACK_RE.fullmatch(str(reference)):
            raise CreationUncertain("invalid_create_response")
        return str(reference)

    def checkout_url(self, attempt: PaymentAttempt) -> str | None:
        if (
            attempt.status != PaymentAttempt.Status.PENDING
            or attempt.order.status != Order.Status.PENDING
            or not attempt.order.reserved_until
            or attempt.order.reserved_until <= timezone.now()
            or not ZIBAL_TRACK_RE.fullmatch(attempt.provider_reference or "")
        ):
            return None
        return f"https://{ZIBAL_HOST}/start/{attempt.provider_reference}"

    def inquire(self, attempt: PaymentAttempt) -> GatewayResult:
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        reference = attempt.provider_reference or ""
        identity = dict(order_id=attempt.order_id, attempt_id=attempt.pk, provider_reference=reference)
        if not ZIBAL_TRACK_RE.fullmatch(reference):
            return GatewayResult("verify_unknown", **identity)
        try:
            data = _https_json_post(
                ZIBAL_HOST,
                "/v1/verify",
                {"merchant": self._merchant_key(), "trackId": int(reference)},
            )
        except (OSError, HTTPException, ValueError, RecursionError):
            return GatewayResult("verify_unknown", **identity)

        result_code = data.get("result")
        if ("trackId" in data and str(data["trackId"]) != reference) or data.get("orderId") not in (
            None, attempt.order.number,
        ):
            return GatewayResult("verify_identity_mismatch", **identity)
        if result_code == 201:
            return GatewayResult("already_verified", **identity)
        if result_code == 202:
            return GatewayResult("pending", **identity)
        if result_code != 100:
            return GatewayResult("verify_unknown", **identity)

        amount = data.get("amount")
        status = data.get("status", 1)
        paid_at = data.get("paidAt")
        if type(status) is not int or status != 1 or type(amount) is not int or not 0 < amount < 10**24:
            return GatewayResult("invalid_verify_response", **identity)
        if isinstance(paid_at, str) and re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", paid_at):
            try:
                settled = datetime.fromisoformat(paid_at)
                if timezone.is_naive(settled):
                    settled = settled.replace(tzinfo=ZoneInfo("Asia/Tehran"))
            except ValueError:
                return GatewayResult("invalid_verify_response", **identity)
        else:
            settled = timezone.now()

        bank = data.get("refNumber")
        if bank is not None and (type(bank) not in (int, str) or not re.fullmatch(r"[0-9]{1,160}", str(bank))):
            return GatewayResult("invalid_verify_response", **identity)
        return GatewayResult(
            "paid",
            **identity,
            transaction_reference=reference,
            amount=amount,
            unit=self.unit,
            settled_at=settled,
            bank_reference="" if bank is None else str(bank),
        )


class ZarinpalWebAdapter:
    verify_stored_reference = True
    channel = PaymentAttempt.Channel.WEB
    provider = "zarinpal"
    unit = "ریال"

    def __init__(self, *, mode: str = "sandbox", base_url: str = ""):
        self.environment = "live" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "sandbox"
        self.host = ZARINPAL_LIVE_HOST if self.environment == "live" else ZARINPAL_SANDBOX_HOST
        self.merchant_account = f"zarinpal-{self.environment}"
        self.base_url = base_url

    def _merchant_key(self) -> str:
        if self.environment == "sandbox":
            return settings.ZARINPAL_MERCHANT_ID or ZARINPAL_SANDBOX_DEFAULT_MERCHANT
        if not UUID36_RE.fullmatch(settings.ZARINPAL_MERCHANT_ID):
            raise ImproperlyConfigured("ZARINPAL_MERCHANT_ID (36-char UUID) is required for live Zarinpal.")
        return settings.ZARINPAL_MERCHANT_ID

    def require_order(self, order: Order) -> None:
        if order.unit != TOMAN_UNIT or order.amount <= 0:
            raise ValidationError("سفارش برای پرداخت درگاه تومانی معتبر نیست.")

    def quote(self, order: Order) -> int:
        return quote_amount(order.amount, order.unit, self.unit)

    @staticmethod
    def _extract_error_code(data: dict) -> int | None:
        errors = data.get("errors")
        if isinstance(errors, dict) and type(errors.get("code")) is int:
            return errors["code"]
        if isinstance(errors, list) and errors and isinstance(errors[0], dict) and type(errors[0].get("code")) is int:
            return errors[0]["code"]
        return None

    def create(self, attempt: PaymentAttempt) -> str:
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        if attempt.status != PaymentAttempt.Status.CREATED or attempt.provider_reference:
            raise ValidationError("ساخت لینک فقط برای تلاش تازه مجاز است.")
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Create gateway checkout outside database transactions.")
        if not self.base_url:
            raise CreationRejected
        payload = {
            "merchant_id": self._merchant_key(),
            "amount": int(attempt.expected_amount),
            "currency": "IRR",
            "description": f"سفارش {attempt.order.number}",
            "callback_url": gateway_callback_url(self.provider, attempt, self.base_url),
            "metadata": {"order_id": attempt.order.number},
        }
        try:
            resp = _https_json_post(self.host, "/pg/v4/payment/request.json", payload)
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None

        body = resp.get("data")
        if isinstance(body, dict) and body.get("code") == 100:
            authority = body.get("authority")
            if isinstance(authority, str) and ZARINPAL_AUTHORITY_RE.fullmatch(authority):
                return authority
            raise CreationUncertain("invalid_create_response")

        err_code = self._extract_error_code(resp)
        if err_code in ZARINPAL_REJECTIONS:
            raise CreationRejected
        raise CreationUncertain("invalid_create_response")

    def checkout_url(self, attempt: PaymentAttempt) -> str | None:
        if (
            attempt.status != PaymentAttempt.Status.PENDING
            or attempt.order.status != Order.Status.PENDING
            or not attempt.order.reserved_until
            or attempt.order.reserved_until <= timezone.now()
            or not ZARINPAL_AUTHORITY_RE.fullmatch(attempt.provider_reference or "")
        ):
            return None
        return f"https://{self.host}/pg/StartPay/{attempt.provider_reference}"

    def inquire(self, attempt: PaymentAttempt) -> GatewayResult:
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        reference = attempt.provider_reference or ""
        identity = dict(order_id=attempt.order_id, attempt_id=attempt.pk, provider_reference=reference)
        if not ZARINPAL_AUTHORITY_RE.fullmatch(reference):
            return GatewayResult("verify_unknown", **identity)
        payload = {
            "merchant_id": self._merchant_key(),
            "amount": int(attempt.expected_amount),
            "authority": reference,
        }
        try:
            resp = _https_json_post(self.host, "/pg/v4/payment/verify.json", payload)
        except (OSError, HTTPException, ValueError, RecursionError):
            return GatewayResult("verify_unknown", **identity)

        body = resp.get("data")
        if isinstance(body, dict):
            code = body.get("code")
            if code == 101:
                return GatewayResult("already_verified", **identity)
            if code == 100:
                ref_id = body.get("ref_id")
                bank_ref = ""
                if ref_id is not None:
                    if type(ref_id) not in (int, str) or not re.fullmatch(r"[0-9]{1,160}", str(ref_id)):
                        return GatewayResult("invalid_verify_response", **identity)
                    bank_ref = str(ref_id)
                return GatewayResult(
                    "paid",
                    **identity,
                    transaction_reference=reference,
                    amount=int(attempt.expected_amount),
                    unit=self.unit,
                    settled_at=timezone.now(),
                    bank_reference=bank_ref,
                )

        err_code = self._extract_error_code(resp)
        if err_code in ZARINPAL_FAILED_VERIFY:
            return GatewayResult("failed", **identity)
        return GatewayResult("verify_unknown", **identity)


def adapter_for_web_attempt(attempt: PaymentAttempt, cfg: GatewayRuntimeConfig | None = None):
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if attempt.provider == "zibal":
        mode = PaymentGatewaySettings.GatewayMode.LIVE if attempt.environment == "live" else PaymentGatewaySettings.GatewayMode.SANDBOX
        return ZibalWebAdapter(mode=mode, base_url=_resolve_callback_base_url(cfg, mode=mode))
    if attempt.provider == "zarinpal":
        mode = PaymentGatewaySettings.GatewayMode.LIVE if attempt.environment == "live" else PaymentGatewaySettings.GatewayMode.SANDBOX
        return ZarinpalWebAdapter(mode=mode, base_url=_resolve_callback_base_url(cfg, mode=mode))
    raise ValidationError("ارائه‌دهندهٔ درگاه وب شناخته نشد.")


def available_toman_adapters(cfg: GatewayRuntimeConfig | None = None) -> list:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    adapters = []
    if cfg.zibal_enabled and is_zibal_ready(cfg):
        adapters.append(
            ZibalWebAdapter(
                mode=cfg.zibal_mode,
                base_url=_resolve_callback_base_url(cfg, mode=cfg.zibal_mode),
            )
        )
    if cfg.zarinpal_enabled and is_zarinpal_ready(cfg):
        adapters.append(
            ZarinpalWebAdapter(
                mode=cfg.zarinpal_mode,
                base_url=_resolve_callback_base_url(cfg, mode=cfg.zarinpal_mode),
            )
        )
    return adapters


def choose_toman_adapter_order(cfg: GatewayRuntimeConfig | None = None, *, selector=secret_choice) -> list:
    """Randomly pick primary Toman gateway when both are active; otherwise pick the active one."""
    adapters = available_toman_adapters(cfg)
    if len(adapters) == 2:
        first = selector(adapters)
        second = adapters[1] if first is adapters[0] else adapters[0]
        return [first, second]
    return adapters


def has_active_toman_gateway(cfg: GatewayRuntimeConfig | None = None) -> bool:
    return bool(available_toman_adapters(cfg))


def _reuse_active_web_checkout(
    customer: Customer,
    plan_id: int,
    expected_discount_code: str,
    expected_customer_input: str = "",
    expected_vip_discount_amount: Decimal | None = None,
    expected_quantity: int = 1,
    expected_unit_price: Decimal | None = None,
):
    now = timezone.now()
    active_order = (
        Order.objects.filter(
            customer=customer,
            plan_id=plan_id,
            status=Order.Status.PENDING,
            reserved_until__gt=now,
            attempt_key__startswith="web-toman:",
        )
        .order_by("-pk")
        .first()
    )
    if active_order is None:
        return None
    if active_order.customer_input != expected_customer_input:
        if not active_order.payment_unknown:
            cancel_purchase(customer=customer, order_id=active_order.pk)
        return None
    vip_matches = (
        expected_vip_discount_amount is None
        or active_order.vip_discount_amount == expected_vip_discount_amount
    )
    price_matches = (
        expected_unit_price is None
        or active_order.unit_price_snapshot == expected_unit_price
    )
    code_matches = active_order.discount_code_text == expected_discount_code
    qty_matches = active_order.quantity == expected_quantity
    open_attempt = (
        active_order.payment_attempts.select_related("order")
        .filter(channel=PaymentAttempt.Channel.WEB, provider__in=("zibal", "zarinpal"))
        .exclude(status=PaymentAttempt.Status.FAILED)
        .order_by("-pk")
        .first()
    )
    if open_attempt is not None:
        if not vip_matches or not code_matches or not qty_matches or not price_matches:
            return None
        adapter = adapter_for_web_attempt(open_attempt)
        url = adapter.checkout_url(open_attempt)
        return active_order, open_attempt, url or ""
    if code_matches and vip_matches and qty_matches and price_matches and not active_order.payment_unknown:
        return active_order, None, ""
    if not active_order.payment_unknown:
        cancel_purchase(customer=customer, order_id=active_order.pk)
    return None


def start_toman_gateway_checkout(
    *,
    customer: Customer,
    plan_id: int,
    quoted_price=None,
    quantity: int = 1,
    discount_code: str | None = None,
    customer_input: str = "",
    terms_accepted: bool = False,
    selector=secret_choice,
) -> tuple[Order, PaymentAttempt, str]:
    """Reserve 1..N units and issue a Toman web payment link using random Zibal/Zarinpal switching + failover."""
    from .phone_verification import assert_customer_phone_verified_for_payment, estimate_plan_payable_toman
    from .reservations import clean_order_quantity, validate_pre_purchase_terms_acceptance
    from .security_guards import assert_new_sales_allowed
    from .vip import assert_customer_not_banned, evaluate_automatic_vip_discount

    qty = clean_order_quantity(quantity)
    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    assert_new_sales_allowed()

    cfg = get_gateway_runtime_config()
    ordered_adapters = choose_toman_adapter_order(cfg, selector=selector)
    if not ordered_adapters:
        raise ValidationError("درگاه پرداخت آنلاین تومانی در حال حاضر فعال نیست.")

    plan = ProductPlan.objects.sellable().select_related("product").filter(pk=plan_id).first()
    live_toman_price = resolve_plan_toman_price(plan) if plan is not None else None
    if plan is not None:
        validate_pre_purchase_terms_acceptance(
            required=plan.product.require_terms_acceptance,
            terms_text=plan.product.account_terms_text,
            terms_accepted=bool(terms_accepted),
        )
    expected_vip_disc = (
        evaluate_automatic_vip_discount(customer=fresh_customer, base_price=live_toman_price * qty).discount_amount
        if live_toman_price is not None
        else None
    )

    normalized_disc = normalize_discount_code(discount_code) if discount_code else ""
    cleaned_input = (customer_input or "").strip()
    reused = _reuse_active_web_checkout(
        fresh_customer,
        plan_id,
        normalized_disc,
        cleaned_input,
        expected_vip_discount_amount=expected_vip_disc,
        expected_quantity=qty,
        expected_unit_price=live_toman_price,
    )
    if reused is not None and reused[1] is not None:
        assert_customer_phone_verified_for_payment(
            customer=fresh_customer,
            channel_kind="toman_gateway",
            amount_toman=reused[0].amount,
            cfg=cfg,
        )
        return reused

    if reused is not None and reused[1] is None:
        order = reused[0]
        assert_customer_phone_verified_for_payment(
            customer=fresh_customer,
            channel_kind="toman_gateway",
            amount_toman=order.amount,
            cfg=cfg,
        )
    else:
        if plan is None or live_toman_price is None:
            raise ValidationError("این پلن در حال حاضر قابل خرید نیست.")
        if quoted_price is not None and live_toman_price != Decimal(quoted_price):
            raise ValidationError("قیمت پلن تغییر کرده است. خلاصهٔ پلن را دوباره باز کنید.")
        payable_toman = estimate_plan_payable_toman(
            customer=fresh_customer,
            plan=plan,
            quantity=qty,
            discount_code=discount_code,
        )
        assert_customer_phone_verified_for_payment(
            customer=fresh_customer,
            channel_kind="toman_gateway",
            amount_toman=payable_toman,
            cfg=cfg,
        )
        order = start_purchase(
            customer=fresh_customer,
            plan=plan,
            attempt_key=f"web-toman:{uuid4().hex}",
            quantity=qty,
            discount_code=discount_code,
            customer_input=cleaned_input,
            terms_accepted=terms_accepted,
        )

    if order.amount <= 0:
        raise ValidationError("سفارش رایگان نیازی به درگاه بانکی ندارد.")

    last_attempt = None
    for adapter in ordered_adapters:
        attempt = start_attempt(
            order_id=order.pk,
            attempt_key=f"toman-{adapter.provider}-{order.pk}",
            adapter=adapter,
        )
        last_attempt = attempt
        if attempt.status == PaymentAttempt.Status.FAILED:
            # Definitive pre-transaction rejection: fail over automatically to the sibling gateway!
            continue
        attempt = PaymentAttempt.objects.select_related("order__customer").get(pk=attempt.pk)
        return order, attempt, adapter.checkout_url(attempt) or ""

    if last_attempt is not None and not order.payment_unknown:
        cancel_purchase(customer=customer, order_id=order.pk)
    raise ValidationError("درگاه پرداخت موقتاً پاسخ نداد. لطفاً چند لحظه بعد دوباره تلاش کنید.")


# ---------------------------------------------------------------------------
# Telegram Stars (XTR) Adapter & Push Verification
# ---------------------------------------------------------------------------


def compute_plan_stars_price(
    *,
    plan_stars_price: int | None,
    base_toman_price: Decimal,
    final_toman_price: Decimal,
    quantity: int = 1,
    cfg: GatewayRuntimeConfig | None = None,
) -> int | None:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if not cfg.stars_enabled or final_toman_price <= 0:
        return None
    qty = max(1, int(quantity))
    if plan_stars_price is not None and plan_stars_price >= 1:
        total_plan_stars = int(plan_stars_price) * qty
        if base_toman_price > 0 and final_toman_price < base_toman_price:
            numerator = total_plan_stars * int(final_toman_price) + int(base_toman_price) - 1
            return max(1, numerator // int(base_toman_price))
        return total_plan_stars
    if cfg.toman_per_star and cfg.toman_per_star >= 1:
        return max(1, (int(final_toman_price) + int(cfg.toman_per_star) - 1) // int(cfg.toman_per_star))
    return None


def _stars_signer(bot_id: int) -> Signer:
    db_name = connections["default"].settings_dict["NAME"]
    return Signer(salt=f"shop.stars.invoice.v1:{settings.SHOP_ENVIRONMENT}:{db_name}:{bot_id}", sep="~")


def stars_invoice_payload(bot_id: int, attempt: PaymentAttempt) -> str:
    return _stars_signer(bot_id).sign(f"{attempt.pk}.{attempt.order_id}")


def resolve_stars_invoice_attempt(bot_id: int, payload: str) -> PaymentAttempt | None:
    if not payload or len(payload) > 128:
        return None
    try:
        pair = _stars_signer(bot_id).unsign(payload)
    except BadSignature:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}", pair):
        return None
    attempt_id, order_id = map(int, pair.split("."))
    return (
        PaymentAttempt.objects.select_related("order__customer")
        .filter(
            pk=attempt_id,
            order_id=order_id,
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            merchant_account=f"bot:{bot_id}",
            expected_unit="XTR",
        )
        .first()
    )


class TelegramStarsAdapter:
    verify_stored_reference = False
    channel = PaymentAttempt.Channel.TELEGRAM
    provider = "telegram_stars"
    unit = "XTR"

    def __init__(self, *, bot_id: int, stars_amount: int, paid_result: GatewayResult | None = None):
        self.environment = "live" if settings.SHOP_ENVIRONMENT == "production" else "sandbox"
        self.merchant_account = f"bot:{bot_id}"
        self.bot_id = bot_id
        self.stars_amount = stars_amount
        self._paid_result = paid_result

    def quote(self, order: Order) -> int:
        return quote_amount(order.amount, order.unit, self.unit, stars_price=self.stars_amount)

    def create(self, attempt: PaymentAttempt) -> str:
        return f"stars-inv-{attempt.pk}"

    def inquire(self, attempt: PaymentAttempt) -> GatewayResult:
        if self._paid_result is not None:
            return self._paid_result
        return GatewayResult(
            "pending",
            order_id=attempt.order_id,
            attempt_id=attempt.pk,
            provider_reference=attempt.provider_reference or f"stars-inv-{attempt.pk}",
        )


def start_stars_checkout(
    *,
    bot_id: int,
    customer: Customer,
    plan_id: int,
    quoted_price=None,
    quantity: int = 1,
    discount_code: str | None = None,
    customer_input: str = "",
    terms_accepted: bool = False,
) -> tuple[Order, PaymentAttempt, str]:
    """Reserve 1..N units and create a pending Telegram Stars (XTR) invoice attempt."""
    from .phone_verification import assert_customer_phone_verified_for_payment, estimate_plan_payable_toman
    from .reservations import clean_order_quantity, validate_pre_purchase_terms_acceptance
    from .security_guards import assert_new_sales_allowed
    from .vip import assert_customer_not_banned, evaluate_automatic_vip_discount

    qty = clean_order_quantity(quantity)
    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    assert_new_sales_allowed()

    cfg = get_gateway_runtime_config()
    if not cfg.stars_enabled:
        raise ValidationError("پرداخت با Telegram Stars در حال حاضر فعال نیست.")

    plan = ProductPlan.objects.sellable().select_related("product").filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("این پلن در حال حاضر قابل خرید نیست.")
    live_toman_price = resolve_plan_toman_price(plan)
    if quoted_price is not None and live_toman_price != Decimal(quoted_price):
        raise ValidationError("قیمت پلن تغییر کرده است. خلاصهٔ پلن را دوباره باز کنید.")
    validate_pre_purchase_terms_acceptance(
        required=plan.product.require_terms_acceptance,
        terms_text=plan.product.account_terms_text,
        terms_accepted=bool(terms_accepted),
    )

    gross_toman = live_toman_price * qty
    expected_vip = evaluate_automatic_vip_discount(customer=fresh_customer, base_price=gross_toman)

    # Reuse an active pending Stars order for the same buyer, plan, quantity, VIP quote, discount code, and account input if still valid.
    normalized_disc = normalize_discount_code(discount_code) if discount_code else ""
    cleaned_input = (customer_input or "").strip()
    existing_order = (
        Order.objects.filter(
            customer=fresh_customer,
            plan_id=plan_id,
            quantity=qty,
            status=Order.Status.PENDING,
            reserved_until__gt=timezone.now(),
            discount_code_text=normalized_disc,
            vip_discount_amount=expected_vip.discount_amount,
            customer_input=cleaned_input,
            attempt_key__startswith="tg-stars:",
        )
        .order_by("-pk")
        .first()
    )
    if existing_order is not None:
        existing_attempt = (
            existing_order.payment_attempts.filter(
                channel=PaymentAttempt.Channel.TELEGRAM,
                provider="telegram_stars",
                merchant_account=f"bot:{bot_id}",
                status=PaymentAttempt.Status.PENDING,
            )
            .order_by("-pk")
            .first()
        )
        if existing_attempt is not None:
            assert_customer_phone_verified_for_payment(
                customer=fresh_customer,
                channel_kind="stars",
                amount_toman=existing_order.amount,
                cfg=cfg,
            )
            return existing_order, existing_attempt, stars_invoice_payload(bot_id, existing_attempt)

    payable_toman = estimate_plan_payable_toman(
        customer=fresh_customer,
        plan=plan,
        quantity=qty,
        discount_code=discount_code,
    )
    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="stars",
        amount_toman=payable_toman,
        cfg=cfg,
    )

    order = start_purchase(
        customer=fresh_customer,
        plan=plan,
        attempt_key=f"tg-stars:{uuid4().hex}",
        quantity=qty,
        discount_code=discount_code,
        customer_input=cleaned_input,
        terms_accepted=terms_accepted,
    )
    stars_amount = compute_plan_stars_price(
        plan_stars_price=plan.stars_price,
        base_toman_price=gross_toman,
        final_toman_price=order.amount,
        quantity=qty,
        cfg=cfg,
    )
    if not stars_amount:
        cancel_purchase(customer=customer, order_id=order.pk)
        raise ValidationError("قیمت استارز برای این پلن تعریف نشده است.")

    adapter = TelegramStarsAdapter(bot_id=bot_id, stars_amount=stars_amount)
    attempt = start_attempt(
        order_id=order.pk,
        attempt_key=f"stars-{bot_id}-{order.pk}",
        adapter=adapter,
    )
    return order, attempt, stars_invoice_payload(bot_id, attempt)


def validate_stars_pre_checkout(
    *,
    bot_id: int,
    telegram_user_id: int,
    invoice_payload: str,
    currency: str,
    total_amount: int,
) -> tuple[bool, str]:
    attempt = resolve_stars_invoice_attempt(bot_id, invoice_payload)
    if attempt is None:
        return False, "صورتحساب معتبر نیست. لطفاً دوباره از ویترین انتخاب کنید."
    order = attempt.order
    if order.customer.telegram_id != telegram_user_id:
        return False, "این صورتحساب به حساب تلگرام دیگری تعلق دارد."
    if order.customer.is_currently_banned():
        from .vip import format_customer_ban_message

        return False, format_customer_ban_message(order.customer)
    from .phone_verification import does_payment_require_phone_verification

    if does_payment_require_phone_verification(
        customer=order.customer,
        channel_kind="stars",
        amount_toman=order.amount,
    ):
        return False, "پیش از پرداخت، ابتدا شماره موبایل خود را در ربات تأیید کنید."
    if currency != "XTR" or total_amount != int(attempt.expected_amount):
        return False, "مبلغ صورتحساب تغییر کرده است. دوباره تلاش کنید."
    if order.status == Order.Status.CONFIRMED:
        return False, "این سفارش قبلاً پرداخت و ثبت شده است."
    if (
        order.status != Order.Status.PENDING
        or not order.reserved_until
        or order.reserved_until <= timezone.now()
    ):
        return False, "مهلت رزرو این سفارش به پایان رسیده است. لطفاً دوباره از ویترین انتخاب کنید."
    if not order.is_manual_fulfillment and not order.is_supplier_fulfillment:
        has_stock = StockUnit.objects.filter(order=order, status=StockUnit.Status.RESERVED).count() == order.quantity
        if not has_stock:
            return False, "واحد رزروشده دیگر فعال نیست. لطفاً دوباره انتخاب کنید."
    return True, ""


def confirm_stars_successful_payment(
    *,
    bot_id: int,
    telegram_user_id: int,
    invoice_payload: str,
    currency: str,
    total_amount: int,
    telegram_payment_charge_id: str,
    provider_payment_charge_id: str = "",
) -> PaymentAttempt | None:
    attempt = resolve_stars_invoice_attempt(bot_id, invoice_payload)
    if attempt is None:
        return None
    if attempt.order.customer.telegram_id != telegram_user_id:
        return None
    if attempt.status == PaymentAttempt.Status.CONFIRMED:
        return attempt

    result = GatewayResult(
        status="paid",
        order_id=attempt.order_id,
        attempt_id=attempt.pk,
        provider_reference=attempt.provider_reference or f"stars-inv-{attempt.pk}",
        transaction_reference=telegram_payment_charge_id.strip(),
        amount=int(total_amount),
        unit=currency,
        settled_at=timezone.now(),
        bank_reference=(provider_payment_charge_id or "").strip()[:160],
    )
    adapter = TelegramStarsAdapter(
        bot_id=bot_id,
        stars_amount=int(attempt.expected_amount),
        paid_result=result,
    )
    return reconcile_attempt(attempt_id=attempt.pk, adapter=adapter)
