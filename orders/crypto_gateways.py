"""Direct Crypto order checkout & USD wallet top-up engine: CCPayment API v2 and Telegram CryptoBot (@CryptoBot)."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import hmac
from http.client import HTTPException, HTTPSConnection
import json
import re
import time
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from catalog.models import ProductPlan, TOMAN_UNIT, USD_CENTS_UNIT, normalize_discount_code
from catalog.selectors import get_storefront_config
from config.operations import logger, observe
from .alerts import enqueue_wallet_topup_alert
from .exchange_rates import (
    cents_to_api_usd_str,
    format_usd_cents,
    get_usd_exchange_rate_snapshot,
    usd_decimal_to_cents,
)
from .gateways import GatewayRuntimeConfig, _resolve_callback_base_url, get_gateway_runtime_config
from .models import (
    CreditEntry,
    Customer,
    Order,
    PaymentAttempt,
    PaymentGatewaySettings,
    WalletTopUp,
)
from .payment_adapters import CreationRejected, CreationUncertain, GatewayResult, quote_amount
from .payment_attempts import _check_scope, has_applied_verification, reconcile_attempt, start_attempt
from .reservations import cancel_purchase, clean_order_quantity, start_purchase, validate_pre_purchase_terms_acceptance
from .security_guards import assert_new_sales_allowed
from .vip import assert_customer_not_banned, evaluate_automatic_vip_discount
from .wallet import WalletDisabled, confirmed_usd_cents_balance


CRYPTO_PROVIDERS = ("cryptobot", "ccpayment")
CRYPTO_TIMEOUT_SECONDS = 10
CRYPTO_MAX_RESPONSE_BYTES = 32 * 1024
CRYPTO_TOPUP_REUSE_TTL = timedelta(minutes=15)

MIN_TOPUP_USD_CENTS = 100  # $1.00
MAX_TOPUP_USD_CENTS = 10_000_000  # $100,000.00
PRESET_TOPUP_USD_CENTS = (500, 1000, 2500, 5000)  # $5, $10, $25, $50

CRYPTOBOT_LIVE_HOST = "pay.crypt.bot"
CRYPTOBOT_TESTNET_HOST = "testnet-pay.crypt.bot"
CRYPTOBOT_SANDBOX_DEFAULT_TOKEN = "00000:TESTNET_SANDBOX_PLACEHOLDER_TOKEN"

CCPAYMENT_HOST = "ccpayment.com"
CCPAYMENT_CREATE_HOSTED_PATH = "/ccpayment/v2/createHostedPaymentOrder"
CCPAYMENT_GET_HOSTED_INFO_PATH = "/ccpayment/v2/getHostedPaymentOrderInfo"
CCPAYMENT_SANDBOX_DEFAULT_APP_ID = "sandbox_ccpayment_app_id"
CCPAYMENT_SANDBOX_DEFAULT_SECRET = "sandbox_ccpayment_app_secret_key_0000"
CCPAYMENT_WEBHOOK_MAX_SKEW_SECONDS = 300


def clean_topup_usd_cents(raw_amount) -> int:
    """Validate and convert a USD top-up input (e.g. '10', '12.50', Decimal('5')) into exact integer cents."""
    cents = usd_decimal_to_cents(raw_amount, allow_zero=False, field_label="مبلغ شارژ دلاری")
    if cents < MIN_TOPUP_USD_CENTS or cents > MAX_TOPUP_USD_CENTS:
        raise ValidationError(
            f"مبلغ شارژ کیف‌پول دلاری باید بین {format_usd_cents(MIN_TOPUP_USD_CENTS)} "
            f"تا {format_usd_cents(MAX_TOPUP_USD_CENTS)} باشد."
        )
    return cents


def resolve_ccpayment_credentials(row: PaymentGatewaySettings | None = None) -> tuple[str, str]:
    if row is None:
        row = PaymentGatewaySettings.objects.filter(pk=1).first()
    app_id = ((row.ccpayment_app_id if row else "") or "").strip() or settings.CCPAYMENT_APP_ID
    secret = row.get_ccpayment_app_secret() if row is not None else settings.CCPAYMENT_APP_SECRET
    mode = row.ccpayment_mode if row is not None else PaymentGatewaySettings.GatewayMode.LIVE
    if mode == PaymentGatewaySettings.GatewayMode.SANDBOX and settings.SHOP_ENVIRONMENT == "development":
        app_id = app_id or CCPAYMENT_SANDBOX_DEFAULT_APP_ID
        secret = secret or CCPAYMENT_SANDBOX_DEFAULT_SECRET
    return app_id, secret


def resolve_cryptobot_token(row: PaymentGatewaySettings | None = None) -> str:
    if row is None:
        row = PaymentGatewaySettings.objects.filter(pk=1).first()
    token = row.get_cryptobot_api_token() if row is not None else settings.CRYPTOBOT_API_TOKEN
    mode = row.cryptobot_mode if row is not None else PaymentGatewaySettings.GatewayMode.LIVE
    if mode == PaymentGatewaySettings.GatewayMode.SANDBOX and settings.SHOP_ENVIRONMENT == "development":
        token = token or CRYPTOBOT_SANDBOX_DEFAULT_TOKEN
    return token


def is_ccpayment_ready(cfg: GatewayRuntimeConfig | None = None) -> bool:
    row = PaymentGatewaySettings.objects.filter(pk=1).first()
    mode = cfg.ccpayment_mode if cfg is not None else (row.ccpayment_mode if row else "live")
    app_id, secret = resolve_ccpayment_credentials(row)
    if mode == PaymentGatewaySettings.GatewayMode.SANDBOX and settings.SHOP_ENVIRONMENT == "development":
        return bool(app_id and secret)
    return bool(app_id and len(app_id) >= 4 and secret and len(secret) >= 8)


def is_cryptobot_ready(cfg: GatewayRuntimeConfig | None = None) -> bool:
    row = PaymentGatewaySettings.objects.filter(pk=1).first()
    mode = cfg.cryptobot_mode if cfg is not None else (row.cryptobot_mode if row else "live")
    token = resolve_cryptobot_token(row)
    if mode == PaymentGatewaySettings.GatewayMode.SANDBOX and settings.SHOP_ENVIRONMENT == "development":
        return bool(token)
    return bool(token and ":" in token and len(token) >= 12)


def active_crypto_providers(cfg: GatewayRuntimeConfig | None = None) -> list[str]:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    providers: list[str] = []
    if cfg.cryptobot_enabled and is_cryptobot_ready(cfg):
        providers.append("cryptobot")
    if cfg.ccpayment_enabled and is_ccpayment_ready(cfg):
        providers.append("ccpayment")
    return providers


def can_topup_usd_wallet(cfg: GatewayRuntimeConfig | None = None) -> bool:
    if not get_storefront_config().store_credit_enabled:
        return False
    return bool(active_crypto_providers(cfg))


# ---------------------------------------------------------------------------
# Low-level HTTPS JSON Helpers & Cryptographic Signatures
# ---------------------------------------------------------------------------


def build_ccpayment_v2_signature(*, app_id: str, app_secret: str, timestamp: str, body_str: str) -> str:
    sign_text = f"{app_id}{timestamp}{body_str}"
    return hmac.new(app_secret.encode("utf-8"), sign_text.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_ccpayment_webhook_signature(
    *,
    raw_body: bytes,
    app_id_header: str,
    timestamp_header: str,
    sign_header: str,
    now_ts: int | None = None,
) -> bool:
    expected_app_id, app_secret = resolve_ccpayment_credentials()
    if not expected_app_id or not app_secret:
        return False
    if not app_id_header or not timestamp_header or not sign_header:
        return False
    if not hmac.compare_digest(app_id_header.strip(), expected_app_id):
        return False
    ts_str = timestamp_header.strip()
    if not re.fullmatch(r"[0-9]{10}", ts_str):
        return False
    ref_now = int(time.time()) if now_ts is None else int(now_ts)
    if abs(ref_now - int(ts_str)) > CCPAYMENT_WEBHOOK_MAX_SKEW_SECONDS:
        return False
    try:
        body_text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return False
    computed = build_ccpayment_v2_signature(
        app_id=expected_app_id,
        app_secret=app_secret,
        timestamp=ts_str,
        body_str=body_text,
    )
    return hmac.compare_digest(computed, sign_header.strip().lower())


def verify_cryptobot_webhook_signature(*, raw_body: bytes, signature_header: str) -> bool:
    token = resolve_cryptobot_token()
    if not token or not signature_header:
        return False
    secret = hashlib.sha256(token.encode("utf-8")).digest()
    computed = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, signature_header.strip().lower())


def _https_crypto_request(
    *,
    host: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body_bytes: bytes | None = None,
) -> dict:
    with closing(HTTPSConnection(host, timeout=CRYPTO_TIMEOUT_SECONDS)) as conn:
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        if resp.status not in (200, 201, 400, 401, 403, 422):
            raise HTTPException(f"Unexpected crypto gateway HTTP status {resp.status}")
        raw = resp.read(CRYPTO_MAX_RESPONSE_BYTES + 1)
    if len(raw) > CRYPTO_MAX_RESPONSE_BYTES:
        raise ValueError("Crypto gateway response exceeded size limit")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Invalid crypto gateway JSON object")
    return parsed


def _parse_iso_datetime(value) -> datetime:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(int(value), tz=timezone.get_current_timezone())
    if isinstance(value, str) and value.strip():
        cleaned = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(cleaned)
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt, timezone.get_current_timezone())
            return dt
        except ValueError:
            pass
    return timezone.now()


def _bot_return_url() -> str:
    uname = (settings.TELEGRAM_BOT_USERNAME or settings.ZIBAL_SANDBOX_BOT_USERNAME or "").strip().lstrip("@")
    if uname:
        return f"https://t.me/{uname}"
    return ""


# ---------------------------------------------------------------------------
# 1. CryptoBot (@CryptoBot — Crypto Pay API) Adapter
# ---------------------------------------------------------------------------


class CryptoBotWebAdapter:
    verify_stored_reference = True
    channel = PaymentAttempt.Channel.TELEGRAM
    provider = "cryptobot"
    unit = USD_CENTS_UNIT

    def __init__(self, *, mode: str = "live", accepted_assets: str = "USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB"):
        self.environment = "live" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "sandbox"
        self.host = CRYPTOBOT_LIVE_HOST if self.environment == "live" else CRYPTOBOT_TESTNET_HOST
        self.merchant_account = f"cryptobot-{self.environment}"
        self.accepted_assets = accepted_assets or "USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB"
        self._last_created_url: str = ""

    def _api_token(self) -> str:
        tok = resolve_cryptobot_token()
        if not tok:
            raise ImproperlyConfigured("CryptoBot API token is not configured.")
        return tok

    def require_order(self, order: Order) -> None:
        if order.unit != USD_CENTS_UNIT or order.amount <= 0:
            raise ValidationError("سفارش برای پرداخت دلاری کریپتوبات معتبر نیست.")

    def quote(self, order: Order) -> int:
        return quote_amount(order.amount, order.unit, self.unit)

    def create(self, attempt: PaymentAttempt) -> str:
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        if attempt.status != PaymentAttempt.Status.CREATED or attempt.provider_reference:
            raise ValidationError("ساخت فاکتور کریپتوبات فقط برای تلاش تازه مجاز است.")
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Create CryptoBot invoice outside database transactions.")

        payload: dict[str, object] = {
            "currency_type": "fiat",
            "fiat": "USD",
            "amount": cents_to_api_usd_str(attempt.expected_amount),
            "accepted_assets": self.accepted_assets,
            "description": f"سفارش {attempt.order.number[:16]} — {attempt.order.product_name[:60]}",
            "payload": f"ord:{attempt.pk}:{attempt.order_id}",
            "expires_in": max(180, int(settings.RESERVATION_TTL_MINUTES) * 60),
        }
        ret_url = _bot_return_url()
        if ret_url:
            payload["paid_btn_name"] = "openBot"
            payload["paid_btn_url"] = ret_url

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            resp = _https_crypto_request(
                host=self.host,
                method="POST",
                path="/api/createInvoice",
                headers={
                    "Crypto-Pay-API-Token": self._api_token(),
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body_bytes=body_bytes,
            )
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None

        if resp.get("ok") is False:
            err = resp.get("error") or {}
            code = err.get("code") if isinstance(err, dict) else None
            if code in (400, 401, 403):
                raise CreationRejected
            raise CreationUncertain("invalid_create_response")

        res = resp.get("result")
        if not isinstance(res, dict):
            raise CreationUncertain("invalid_create_response")
        inv_id = res.get("invoice_id")
        if type(inv_id) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(inv_id)):
            raise CreationUncertain("invalid_create_response")
        inv_url = str(res.get("bot_invoice_url") or res.get("pay_url") or "").strip()
        if inv_url.startswith("https://"):
            self._last_created_url = inv_url[:600]
        return str(inv_id)

    def checkout_url(self, attempt: PaymentAttempt) -> str | None:
        if attempt.status != PaymentAttempt.Status.PENDING or not attempt.provider_reference:
            return None
        if attempt.checkout_url:
            return attempt.checkout_url
        if self._last_created_url:
            return self._last_created_url
        bot_handle = "CryptoBot" if self.environment == "live" else "CryptoTestnetBot"
        return f"https://t.me/{bot_handle}"

    def inquire(self, attempt: PaymentAttempt) -> GatewayResult:
        _check_scope(attempt, self)
        ref = (attempt.provider_reference or "").strip()
        identity = {
            "order_id": attempt.order_id,
            "attempt_id": attempt.pk,
            "provider_reference": ref,
        }
        if not re.fullmatch(r"[1-9][0-9]{0,18}", ref):
            return GatewayResult("verify_unknown", **identity)
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Inquire CryptoBot outside database transactions.")

        body_bytes = json.dumps({"invoice_ids": ref}).encode("utf-8")
        try:
            resp = _https_crypto_request(
                host=self.host,
                method="POST",
                path="/api/getInvoices",
                headers={
                    "Crypto-Pay-API-Token": self._api_token(),
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body_bytes=body_bytes,
            )
        except (OSError, HTTPException, ValueError, RecursionError):
            return GatewayResult("verify_unknown", **identity)

        if resp.get("ok") is not True:
            return GatewayResult("verify_unknown", **identity)
        result_obj = resp.get("result")
        items = result_obj.get("items") if isinstance(result_obj, dict) else result_obj
        if not isinstance(items, list) or not items:
            return GatewayResult("verify_unknown", **identity)
        inv = next((it for it in items if isinstance(it, dict) and str(it.get("invoice_id")) == ref), None)
        if inv is None:
            return GatewayResult("verify_unknown", **identity)

        st = str(inv.get("status") or "").lower()
        if st == "paid":
            try:
                inv_cents = usd_decimal_to_cents(str(inv.get("amount", "0")), allow_zero=False)
            except ValidationError:
                return GatewayResult("invalid_verify_response", **identity)
            if str(inv.get("fiat") or "USD").upper() != "USD" and str(inv.get("asset") or "").upper() not in ("USDT", "USDC"):
                return GatewayResult("verify_identity_mismatch", **identity)
            paid_asset = str(inv.get("paid_asset") or inv.get("asset") or "").strip()[:32]
            paid_amt = str(inv.get("paid_amount") or inv.get("amount") or "").strip()[:64]
            bank_ref = f"{paid_asset}:{paid_amt}" if paid_asset else paid_amt
            settled_dt = _parse_iso_datetime(inv.get("paid_at"))
            return GatewayResult(
                "paid",
                **identity,
                transaction_reference=f"cb-{ref}",
                amount=inv_cents,
                unit=USD_CENTS_UNIT,
                settled_at=settled_dt,
                bank_reference=bank_ref[:160],
            )
        if st == "expired":
            return GatewayResult("failed", **identity)
        if st == "active":
            return GatewayResult("pending", **identity)
        return GatewayResult("verify_unknown", **identity)


# ---------------------------------------------------------------------------
# 2. CCPayment API v2 Hosted Checkout Adapter
# ---------------------------------------------------------------------------


class CCPaymentWebAdapter:
    verify_stored_reference = True
    channel = PaymentAttempt.Channel.WEB
    provider = "ccpayment"
    unit = USD_CENTS_UNIT

    def __init__(self, *, mode: str = "live", base_url: str = ""):
        self.environment = "live" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "sandbox"
        self.host = CCPAYMENT_HOST
        self.merchant_account = f"ccpayment-{self.environment}"
        self.base_url = base_url
        self._last_created_url: str = ""

    def _credentials(self) -> tuple[str, str]:
        app_id, secret = resolve_ccpayment_credentials()
        if not app_id or not secret:
            raise ImproperlyConfigured("CCPayment App-Id and App-Secret are required.")
        return app_id, secret

    def require_order(self, order: Order) -> None:
        if order.unit != USD_CENTS_UNIT or order.amount <= 0:
            raise ValidationError("سفارش برای پرداخت دلاری CCPayment معتبر نیست.")

    def quote(self, order: Order) -> int:
        return quote_amount(order.amount, order.unit, self.unit)

    def _signed_post(self, path: str, payload: dict) -> dict:
        app_id, secret = self._credentials()
        ts = str(int(time.time()))
        body_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        sig = build_ccpayment_v2_signature(
            app_id=app_id,
            app_secret=secret,
            timestamp=ts,
            body_str=body_str,
        )
        return _https_crypto_request(
            host=self.host,
            method="POST",
            path=path,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "App-Id": app_id,
                "App-Timestamp": ts,
                "Sign": sig,
            },
            body_bytes=body_str.encode("utf-8"),
        )

    def create(self, attempt: PaymentAttempt) -> str:
        self.require_order(attempt.order)
        _check_scope(attempt, self)
        if attempt.status != PaymentAttempt.Status.CREATED or attempt.provider_reference:
            raise ValidationError("ساخت لینک CCPayment فقط برای تلاش تازه مجاز است.")
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Create CCPayment hosted order outside database transactions.")

        merchant_ord_id = f"ORD-{attempt.pk}-{attempt.order.number[:24]}"
        payload: dict[str, object] = {
            "productPrice": cents_to_api_usd_str(attempt.expected_amount),
            "merchantOrderId": merchant_ord_id,
            "productName": f"{attempt.order.product_name[:48]} - {attempt.order.plan_name[:32]}",
            "orderValidPeriod": max(300, int(settings.RESERVATION_TTL_MINUTES) * 60),
        }
        ret_url = _bot_return_url()
        if ret_url:
            payload["returnUrl"] = ret_url
        if self.base_url:
            payload["notifyUrl"] = f"{self.base_url}/payments/webhook/ccpayment/"

        try:
            resp = self._signed_post(CCPAYMENT_CREATE_HOSTED_PATH, payload)
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None

        code = resp.get("code")
        data = resp.get("data")
        if code != 10000:
            if type(code) is int and code in (11001, 11002, 11003, 11004, 11005, 400, 401, 403):
                raise CreationRejected
            raise CreationUncertain("invalid_create_response")
        if not isinstance(data, dict):
            raise CreationUncertain("invalid_create_response")

        ref = str(data.get("recordId") or data.get("orderId") or "").strip()
        url = str(data.get("paymentUrl") or data.get("checkoutUrl") or data.get("hostedUrl") or "").strip()
        if not ref or len(ref) > 150 or not url.startswith("https://"):
            raise CreationUncertain("invalid_create_response")
        self._last_created_url = url[:600]
        return ref

    def checkout_url(self, attempt: PaymentAttempt) -> str | None:
        if attempt.status != PaymentAttempt.Status.PENDING or not attempt.provider_reference:
            return None
        if attempt.checkout_url:
            return attempt.checkout_url
        if self._last_created_url:
            return self._last_created_url
        return None

    def inquire(self, attempt: PaymentAttempt) -> GatewayResult:
        _check_scope(attempt, self)
        ref = (attempt.provider_reference or "").strip()
        identity = {
            "order_id": attempt.order_id,
            "attempt_id": attempt.pk,
            "provider_reference": ref,
        }
        if not ref or len(ref) > 150:
            return GatewayResult("verify_unknown", **identity)
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError("Inquire CCPayment outside database transactions.")

        merchant_ord_id = f"ORD-{attempt.pk}-{attempt.order.number[:24]}"
        try:
            resp = self._signed_post(
                CCPAYMENT_GET_HOSTED_INFO_PATH,
                {"recordId": ref, "merchantOrderId": merchant_ord_id},
            )
        except (OSError, HTTPException, ValueError, RecursionError):
            return GatewayResult("verify_unknown", **identity)

        if resp.get("code") != 10000 or not isinstance(resp.get("data"), dict):
            return GatewayResult("verify_unknown", **identity)
        data = resp["data"]
        returned_merchant_id = str(data.get("merchantOrderId") or "").strip()
        if returned_merchant_id and returned_merchant_id != merchant_ord_id:
            return GatewayResult("verify_identity_mismatch", **identity)

        st = str(data.get("status") or data.get("orderStatus") or "").strip().lower()
        if st in ("paid", "success", "successful", "completed"):
            raw_usd = str(data.get("productPrice") or data.get("amount") or data.get("paidUsd") or "").strip()
            try:
                paid_cents = usd_decimal_to_cents(raw_usd, allow_zero=False) if raw_usd else int(attempt.expected_amount)
            except ValidationError:
                return GatewayResult("invalid_verify_response", **identity)
            tx_id = str(data.get("txId") or data.get("txid") or f"ccp-{ref}").strip()[:160]
            coin = str(data.get("symbol") or data.get("coinSymbol") or "").strip()[:24]
            chain = str(data.get("chain") or "").strip()[:24]
            bank_ref = f"{coin}({chain})" if (coin and chain) else (coin or ref)
            settled_dt = _parse_iso_datetime(data.get("paidAt") or data.get("finishTimestamp"))
            return GatewayResult(
                "paid",
                **identity,
                transaction_reference=tx_id,
                amount=paid_cents,
                unit=USD_CENTS_UNIT,
                settled_at=settled_dt,
                bank_reference=bank_ref[:160],
            )
        if st in ("expired", "failed", "cancelled", "canceled", "closed"):
            return GatewayResult("failed", **identity)
        if st in ("pending", "unpaid", "processing", "created", "waiting"):
            return GatewayResult("pending", **identity)
        return GatewayResult("verify_unknown", **identity)


def adapter_for_crypto_attempt(attempt: PaymentAttempt, cfg: GatewayRuntimeConfig | None = None):
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    mode = (
        PaymentGatewaySettings.GatewayMode.LIVE
        if attempt.environment == "live"
        else PaymentGatewaySettings.GatewayMode.SANDBOX
    )
    if attempt.provider == "cryptobot":
        return CryptoBotWebAdapter(mode=mode, accepted_assets=cfg.cryptobot_accepted_assets)
    if attempt.provider == "ccpayment":
        base_url = _resolve_callback_base_url(cfg, mode=mode)
        return CCPaymentWebAdapter(mode=mode, base_url=base_url)
    raise ValidationError("درگاه کریپتوی تلاش پرداخت شناخته نشد.")


# ---------------------------------------------------------------------------
# 3. Direct Crypto Order Checkout Orchestration
# ---------------------------------------------------------------------------


def _reuse_active_crypto_order_checkout(
    customer: Customer,
    plan_id: int,
    provider: str,
    expected_discount_code: str,
    expected_customer_input: str,
    expected_vip_discount_cents: Decimal,
    expected_quantity: int,
):
    now = timezone.now()
    active_order = (
        Order.objects.filter(
            customer=customer,
            plan_id=plan_id,
            unit=USD_CENTS_UNIT,
            status=Order.Status.PENDING,
            reserved_until__gt=now,
            attempt_key__startswith=f"crypto-{provider}:",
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
    matches = (
        active_order.vip_discount_amount == expected_vip_discount_cents
        and active_order.discount_code_text == expected_discount_code
        and active_order.quantity == expected_quantity
    )
    open_attempt = (
        active_order.payment_attempts.select_related("order")
        .filter(provider=provider)
        .exclude(status=PaymentAttempt.Status.FAILED)
        .order_by("-pk")
        .first()
    )
    if open_attempt is not None:
        if not matches:
            return None
        url = open_attempt.checkout_url or (adapter_for_crypto_attempt(open_attempt).checkout_url(open_attempt) or "")
        return active_order, open_attempt, url
    if matches and not active_order.payment_unknown:
        return active_order, None, ""
    if not active_order.payment_unknown:
        cancel_purchase(customer=customer, order_id=active_order.pk)
    return None


@observe("checkout.crypto.order_start", expected=(ValidationError,))
def start_crypto_order_checkout(
    *,
    customer: Customer,
    plan_id: int,
    provider: str,
    quoted_usd_cents: int | None = None,
    quantity: int = 1,
    discount_code: str | None = None,
    customer_input: str = "",
    terms_accepted: bool = False,
) -> tuple[Order, PaymentAttempt, str]:
    """Reserve 1..N units in USD cents and issue a direct CCPayment or CryptoBot payment link."""
    from .phone_verification import assert_customer_phone_verified_for_payment

    if provider not in CRYPTO_PROVIDERS:
        raise ValidationError("درگاه کریپتوی انتخاب‌شده معتبر نیست.")
    qty = clean_order_quantity(quantity)
    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    assert_new_sales_allowed()

    cfg = get_gateway_runtime_config()
    if provider == "cryptobot" and not (cfg.cryptobot_enabled and is_cryptobot_ready(cfg)):
        raise ValidationError("درگاه پرداخت کریپتوبات (@CryptoBot) در حال حاضر غیرفعال است.")
    if provider == "ccpayment" and not (cfg.ccpayment_enabled and is_ccpayment_ready(cfg)):
        raise ValidationError("درگاه پرداخت کریپتوی CCPayment در حال حاضر غیرفعال است.")

    plan = ProductPlan.objects.sellable().select_related("product").filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError("این پلن در حال حاضر قابل فروش نیست.")
    if plan.usd_price is None:
        raise ValidationError("برای این پلن قیمت دلاری تعریف نشده است.")

    unit_usd_cents = int((Decimal(plan.usd_price).quantize(Decimal("0.01")) * Decimal(100)).to_integral_value())
    if quoted_usd_cents is not None and int(quoted_usd_cents) != unit_usd_cents:
        raise ValidationError("قیمت دلاری این پلن تغییر کرده است. لطفاً خلاصهٔ پلن را دوباره باز کنید.")

    validate_pre_purchase_terms_acceptance(
        required=plan.product.require_terms_acceptance,
        terms_text=plan.product.account_terms_text,
        terms_accepted=bool(terms_accepted),
    )

    # Pre-warm FX snapshot outside any DB lock
    fx_snap = get_usd_exchange_rate_snapshot()
    gross_usd_cents = Decimal(unit_usd_cents * qty)
    expected_vip = evaluate_automatic_vip_discount(customer=fresh_customer, base_price=gross_usd_cents)
    normalized_disc = normalize_discount_code(discount_code) if discount_code else ""
    cleaned_input = (customer_input or "").strip()

    toman_equiv = ((gross_usd_cents * fx_snap.base_rate_toman) / Decimal(100)).quantize(Decimal("1"))
    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="crypto",
        amount_toman=toman_equiv,
        cfg=cfg,
    )

    reused = _reuse_active_crypto_order_checkout(
        fresh_customer,
        plan_id,
        provider,
        normalized_disc,
        cleaned_input,
        expected_vip.discount_amount,
        qty,
    )
    if reused is not None and reused[1] is not None:
        return reused

    if reused is not None and reused[1] is None:
        order = reused[0]
    else:
        order = start_purchase(
            customer=fresh_customer,
            plan=plan,
            attempt_key=f"crypto-{provider}:{uuid4().hex}",
            quantity=qty,
            discount_code=normalized_disc or None,
            customer_input=cleaned_input,
            terms_accepted=terms_accepted,
            currency_unit=USD_CENTS_UNIT,
        )

    if order.amount <= 0:
        cancel_purchase(customer=fresh_customer, order_id=order.pk)
        raise ValidationError("مبلغ این سفارش پس از تخفیف رایگان است؛ از گزینهٔ دریافت رایگان استفاده کنید.")

    if provider == "cryptobot":
        adapter = CryptoBotWebAdapter(mode=cfg.cryptobot_mode, accepted_assets=cfg.cryptobot_accepted_assets)
    else:
        base_url = _resolve_callback_base_url(cfg, mode=cfg.ccpayment_mode)
        adapter = CCPaymentWebAdapter(mode=cfg.ccpayment_mode, base_url=base_url)

    attempt = start_attempt(
        order_id=order.pk,
        attempt_key=f"crypto-{provider}:{order.pk}:{uuid4().hex[:10]}",
        adapter=adapter,
    )
    created_url = getattr(adapter, "_last_created_url", "") or ""
    if created_url and not attempt.checkout_url:
        PaymentAttempt.objects.filter(pk=attempt.pk).update(checkout_url=created_url)
        attempt.checkout_url = created_url

    if attempt.status == PaymentAttempt.Status.PENDING:
        return order, attempt, (adapter.checkout_url(attempt) or "")
    if attempt.status == PaymentAttempt.Status.REVIEW:
        raise ValidationError("پاسخ درگاه کریپتو نامشخص بود. سفارش شما در حال بررسی است.")
    raise ValidationError("اتصال به درگاه کریپتو موقتاً برقرار نشد. لطفاً دقایقی دیگر تلاش کنید.")


# ---------------------------------------------------------------------------
# 4. Crypto USD Wallet Top-Up Orchestration & Reconciliation
# ---------------------------------------------------------------------------


@contextmanager
def _crypto_topup_verify_lock(topup_id: int):
    key = -(1 << 51) - int(topup_id)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s::bigint)", [key])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s::bigint)", [key])


def has_applied_usd_topup_credit(topup: WalletTopUp) -> bool:
    return (
        topup.status == WalletTopUp.Status.CONFIRMED
        and bool(topup.transaction_reference)
        and CreditEntry.objects.filter(
            wallet_topup=topup,
            customer_id=topup.customer_id,
            unit=USD_CENTS_UNIT,
            confirmed=True,
        ).exists()
    )


def crypto_topup_checkout_url(topup: WalletTopUp) -> str:
    if topup.status != WalletTopUp.Status.PENDING or not topup.provider_reference:
        return ""
    if topup.created_at <= timezone.now() - CRYPTO_TOPUP_REUSE_TTL:
        return ""
    if topup.checkout_url:
        return topup.checkout_url
    if topup.provider == "cryptobot":
        bot_handle = "CryptoBot" if topup.environment == "live" else "CryptoTestnetBot"
        return f"https://t.me/{bot_handle}"
    return ""


def _create_crypto_topup_remote_invoice(topup: WalletTopUp, cfg: GatewayRuntimeConfig) -> tuple[str, str]:
    """Create remote invoice on CryptoBot or CCPayment outside DB transactions; return (provider_ref, checkout_url)."""
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("Create remote crypto wallet top-up outside database transactions.")

    usd_str = cents_to_api_usd_str(topup.expected_amount)
    ret_url = _bot_return_url()

    if topup.provider == "cryptobot":
        adapter = CryptoBotWebAdapter(
            mode=PaymentGatewaySettings.GatewayMode.LIVE if topup.environment == "live" else PaymentGatewaySettings.GatewayMode.SANDBOX,
            accepted_assets=cfg.cryptobot_accepted_assets,
        )
        payload: dict[str, object] = {
            "currency_type": "fiat",
            "fiat": "USD",
            "amount": usd_str,
            "accepted_assets": adapter.accepted_assets,
            "description": f"شارژ کیف‌پول دلاری (${usd_str}) · {topup.number[:16]}",
            "payload": f"topup:{topup.pk}:{topup.customer_id}",
            "expires_in": 1800,
        }
        if ret_url:
            payload["paid_btn_name"] = "openBot"
            payload["paid_btn_url"] = ret_url
        try:
            resp = _https_crypto_request(
                host=adapter.host,
                method="POST",
                path="/api/createInvoice",
                headers={
                    "Crypto-Pay-API-Token": adapter._api_token(),
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body_bytes=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None

        if resp.get("ok") is False:
            err = resp.get("error") or {}
            code = err.get("code") if isinstance(err, dict) else None
            if code in (400, 401, 403):
                raise CreationRejected
            raise CreationUncertain("invalid_create_response")
        res = resp.get("result")
        if not isinstance(res, dict):
            raise CreationUncertain("invalid_create_response")
        inv_id = res.get("invoice_id")
        if type(inv_id) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(inv_id)):
            raise CreationUncertain("invalid_create_response")
        url = str(res.get("bot_invoice_url") or res.get("pay_url") or "").strip()
        if not url.startswith("https://"):
            bot_handle = "CryptoBot" if topup.environment == "live" else "CryptoTestnetBot"
            url = f"https://t.me/{bot_handle}"
        return str(inv_id), url[:600]

    if topup.provider == "ccpayment":
        mode = (
            PaymentGatewaySettings.GatewayMode.LIVE
            if topup.environment == "live"
            else PaymentGatewaySettings.GatewayMode.SANDBOX
        )
        base_url = _resolve_callback_base_url(cfg, mode=mode)
        adapter = CCPaymentWebAdapter(mode=mode, base_url=base_url)
        merchant_ord_id = f"TOP-{topup.pk}-{topup.number[:24]}"
        payload = {
            "productPrice": usd_str,
            "merchantOrderId": merchant_ord_id,
            "productName": f"Wallet Top-Up ${usd_str}",
            "orderValidPeriod": 1800,
        }
        if ret_url:
            payload["returnUrl"] = ret_url
        if base_url:
            payload["notifyUrl"] = f"{base_url}/payments/webhook/ccpayment/"
        try:
            resp = adapter._signed_post(CCPAYMENT_CREATE_HOSTED_PATH, payload)
        except TimeoutError:
            raise CreationUncertain("create_timeout") from None
        except (OSError, HTTPException):
            raise CreationUncertain("create_transport_error") from None
        except (ValueError, RecursionError):
            raise CreationUncertain("invalid_create_response") from None

        code = resp.get("code")
        data = resp.get("data")
        if code != 10000:
            if type(code) is int and code in (11001, 11002, 11003, 11004, 11005, 400, 401, 403):
                raise CreationRejected
            raise CreationUncertain("invalid_create_response")
        if not isinstance(data, dict):
            raise CreationUncertain("invalid_create_response")
        ref = str(data.get("recordId") or data.get("orderId") or "").strip()
        url = str(data.get("paymentUrl") or data.get("checkoutUrl") or data.get("hostedUrl") or "").strip()
        if not ref or len(ref) > 150 or not url.startswith("https://"):
            raise CreationUncertain("invalid_create_response")
        return ref, url[:600]

    raise CreationRejected


@observe("wallet.topup.crypto_start", expected=(ValidationError,))
def start_crypto_usd_wallet_topup(
    *,
    customer: Customer,
    amount_usd,
    provider: str,
) -> tuple[WalletTopUp, str]:
    """Create or reuse a USD wallet top-up via CCPayment or CryptoBot (credits USD wallet exclusively!)."""
    from .phone_verification import assert_customer_phone_verified_for_payment

    if provider not in CRYPTO_PROVIDERS:
        raise ValidationError("درگاه کریپتوی انتخاب‌شده معتبر نیست.")

    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    sf_cfg = get_storefront_config()
    assert_new_sales_allowed(storefront_cfg=sf_cfg)
    if not sf_cfg.store_credit_enabled:
        raise WalletDisabled()

    cents = clean_topup_usd_cents(amount_usd)
    cfg = get_gateway_runtime_config()
    if provider == "cryptobot":
        if not (cfg.cryptobot_enabled and is_cryptobot_ready(cfg)):
            raise ValidationError("شارژ کیف‌پول با CryptoBot در حال حاضر غیرفعال است.")
        mode = cfg.cryptobot_mode
        channel = PaymentAttempt.Channel.TELEGRAM
    else:
        if not (cfg.ccpayment_enabled and is_ccpayment_ready(cfg)):
            raise ValidationError("شارژ کیف‌پول با CCPayment در حال حاضر غیرفعال است.")
        mode = cfg.ccpayment_mode
        channel = PaymentAttempt.Channel.WEB

    fx_snap = get_usd_exchange_rate_snapshot()
    toman_equiv = ((Decimal(cents) * fx_snap.base_rate_toman) / Decimal(100)).quantize(Decimal("1"))
    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="crypto",
        amount_toman=toman_equiv,
        cfg=cfg,
    )

    env = "live" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "sandbox"
    merchant_acc = f"{provider}-{env}"
    recent_cutoff = timezone.now() - CRYPTO_TOPUP_REUSE_TTL
    reusable = (
        WalletTopUp.objects.select_related("customer")
        .filter(
            customer=fresh_customer,
            credit_amount=cents,
            credit_unit=USD_CENTS_UNIT,
            provider=provider,
            environment=env,
            status=WalletTopUp.Status.PENDING,
            created_at__gt=recent_cutoff,
        )
        .order_by("-pk")
        .first()
    )
    if reusable is not None:
        existing_url = crypto_topup_checkout_url(reusable)
        if existing_url:
            return reusable, existing_url

    with transaction.atomic(durable=True):
        topup = WalletTopUp(
            customer=fresh_customer,
            number=uuid4().hex,
            credit_amount=Decimal(cents),
            credit_unit=USD_CENTS_UNIT,
            channel=channel,
            provider=provider,
            environment=env,
            merchant_account=merchant_acc,
            expected_amount=Decimal(cents),
            expected_unit=USD_CENTS_UNIT,
            status=WalletTopUp.Status.CREATED,
        )
        topup.full_clean(validate_constraints=False, validate_unique=False)
        topup.save(force_insert=True)

    try:
        ref, url = _create_crypto_topup_remote_invoice(topup, cfg)
    except CreationRejected:
        with transaction.atomic():
            locked = WalletTopUp.objects.select_for_update().get(pk=topup.pk)
            if locked.status == WalletTopUp.Status.CREATED and not locked.provider_reference:
                locked.status = WalletTopUp.Status.FAILED
                locked.reason = "creation_rejected"
                locked.save(update_fields=["status", "reason", "updated_at"])
        raise ValidationError("درگاه کریپتو درخواست ساخت فاکتور را رد کرد. تنظیمات درگاه را بررسی کنید.") from None
    except CreationUncertain as exc:
        with transaction.atomic():
            locked = WalletTopUp.objects.select_for_update().get(pk=topup.pk)
            if locked.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING) and not locked.provider_reference:
                locked.status = WalletTopUp.Status.REVIEW
                locked.reason = exc.reason
                locked.save(update_fields=["status", "reason", "updated_at"])
        raise ValidationError("پاسخ درگاه کریپتو نامشخص بود. لطفاً چند لحظه بعد دوباره تلاش کنید.") from None

    with transaction.atomic():
        locked = WalletTopUp.objects.select_for_update().select_related("customer").get(pk=topup.pk)
        if locked.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
            try:
                with transaction.atomic():
                    locked.provider_reference = ref
                    locked.checkout_url = url
                    locked.status = WalletTopUp.Status.PENDING
                    locked.reason = ""
                    locked.save(
                        update_fields=["provider_reference", "checkout_url", "status", "reason", "updated_at"]
                    )
            except IntegrityError:
                locked.provider_reference = None
                locked.status = WalletTopUp.Status.REVIEW
                locked.reason = "authority_mismatch"
                locked.save(update_fields=["status", "reason", "updated_at"])
                raise ValidationError("شناسهٔ فاکتور درگاه تکراری بود. دوباره تلاش کنید.") from None
    return locked, url


def _inquire_crypto_topup(topup: WalletTopUp) -> dict:
    ref = (topup.provider_reference or "").strip()
    if not ref:
        return {"outcome": "verify_unknown"}
    mode = (
        PaymentGatewaySettings.GatewayMode.LIVE
        if topup.environment == "live"
        else PaymentGatewaySettings.GatewayMode.SANDBOX
    )

    if topup.provider == "cryptobot":
        adapter = CryptoBotWebAdapter(mode=mode)
        try:
            resp = _https_crypto_request(
                host=adapter.host,
                method="POST",
                path="/api/getInvoices",
                headers={
                    "Crypto-Pay-API-Token": adapter._api_token(),
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body_bytes=json.dumps({"invoice_ids": ref}).encode("utf-8"),
            )
        except (OSError, HTTPException, ValueError, RecursionError):
            return {"outcome": "verify_unknown"}

        if resp.get("ok") is not True:
            return {"outcome": "verify_unknown"}
        result_obj = resp.get("result")
        items = result_obj.get("items") if isinstance(result_obj, dict) else result_obj
        if not isinstance(items, list) or not items:
            return {"outcome": "verify_unknown"}
        inv = next((it for it in items if isinstance(it, dict) and str(it.get("invoice_id")) == ref), None)
        if inv is None:
            return {"outcome": "verify_unknown"}
        st = str(inv.get("status") or "").lower()
        if st == "paid":
            try:
                paid_cents = usd_decimal_to_cents(str(inv.get("amount", "0")), allow_zero=False)
            except ValidationError:
                return {"outcome": "invalid_verify_response"}
            paid_asset = str(inv.get("paid_asset") or inv.get("asset") or "").strip()[:32]
            paid_amt = str(inv.get("paid_amount") or inv.get("amount") or "").strip()[:64]
            return {
                "outcome": "paid",
                "amount": paid_cents,
                "unit": USD_CENTS_UNIT,
                "transaction_reference": f"cb-topup-{ref}",
                "bank_reference": f"{paid_asset}:{paid_amt}" if paid_asset else paid_amt,
                "settled_at": _parse_iso_datetime(inv.get("paid_at")),
            }
        if st == "expired":
            return {"outcome": "failed"}
        if st == "active":
            return {"outcome": "pending"}
        return {"outcome": "verify_unknown"}

    if topup.provider == "ccpayment":
        adapter = CCPaymentWebAdapter(mode=mode)
        merchant_ord_id = f"TOP-{topup.pk}-{topup.number[:24]}"
        try:
            resp = adapter._signed_post(
                CCPAYMENT_GET_HOSTED_INFO_PATH,
                {"recordId": ref, "merchantOrderId": merchant_ord_id},
            )
        except (OSError, HTTPException, ValueError, RecursionError):
            return {"outcome": "verify_unknown"}
        if resp.get("code") != 10000 or not isinstance(resp.get("data"), dict):
            return {"outcome": "verify_unknown"}
        data = resp["data"]
        returned_merchant_id = str(data.get("merchantOrderId") or "").strip()
        if returned_merchant_id and returned_merchant_id != merchant_ord_id:
            return {"outcome": "verify_identity_mismatch"}
        st = str(data.get("status") or data.get("orderStatus") or "").strip().lower()
        if st in ("paid", "success", "successful", "completed"):
            raw_usd = str(data.get("productPrice") or data.get("amount") or data.get("paidUsd") or "").strip()
            try:
                paid_cents = usd_decimal_to_cents(raw_usd, allow_zero=False) if raw_usd else int(topup.expected_amount)
            except ValidationError:
                return {"outcome": "invalid_verify_response"}
            tx_id = str(data.get("txId") or data.get("txid") or f"ccp-topup-{ref}").strip()[:160]
            coin = str(data.get("symbol") or data.get("coinSymbol") or "").strip()[:24]
            chain = str(data.get("chain") or "").strip()[:24]
            return {
                "outcome": "paid",
                "amount": paid_cents,
                "unit": USD_CENTS_UNIT,
                "transaction_reference": tx_id,
                "bank_reference": (f"{coin}({chain})" if (coin and chain) else (coin or ref))[:160],
                "settled_at": _parse_iso_datetime(data.get("paidAt") or data.get("finishTimestamp")),
            }
        if st in ("expired", "failed", "cancelled", "canceled", "closed"):
            return {"outcome": "failed"}
        if st in ("pending", "unpaid", "processing", "created", "waiting"):
            return {"outcome": "pending"}
        return {"outcome": "verify_unknown"}

    return {"outcome": "verify_unknown"}


def _apply_paid_usd_wallet_topup(
    *,
    topup_id: int,
    customer_id: int,
    paid_cents: int,
    paid_unit: str,
    transaction_reference: str,
    bank_reference: str,
    settled_at: datetime,
) -> tuple[WalletTopUp, int]:
    """Atomically lock Customer -> WalletTopUp and mint exactly one confirmed USD CreditEntry."""
    provider_fa = {
        "cryptobot": "کریپتوبات تلگرام (@CryptoBot)",
        "ccpayment": "درگاه کریپتوی CCPayment",
    }
    with transaction.atomic():
        Customer.objects.select_for_update(no_key=True).only("pk").get(pk=customer_id)
        current = WalletTopUp.objects.select_for_update().select_related("customer").get(pk=topup_id)

        if has_applied_usd_topup_credit(current):
            return current, confirmed_usd_cents_balance(customer_id)

        tx_ref = (transaction_reference or "").strip()
        if (
            not tx_ref
            or len(tx_ref) > 160
            or type(paid_cents) is not int
            or paid_cents != int(current.expected_amount)
            or paid_unit != current.expected_unit
            or current.credit_unit != USD_CENTS_UNIT
        ):
            current.status = WalletTopUp.Status.REVIEW
            current.reason = "settlement_amount_mismatch"
            current.bank_reference = (bank_reference or "").strip()[:160]
            current.save(update_fields=["status", "reason", "bank_reference", "updated_at"])
            return current, confirmed_usd_cents_balance(customer_id)

        if current.status not in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING, WalletTopUp.Status.REVIEW):
            current.status = WalletTopUp.Status.REVIEW
            current.reason = "previously_closed_topup"
            current.save(update_fields=["status", "reason", "updated_at"])
            return current, confirmed_usd_cents_balance(customer_id)

        try:
            with transaction.atomic():
                current.transaction_reference = tx_ref
                current.bank_reference = (bank_reference or "").strip()[:160]
                current.settled_at = settled_at
                current.status = WalletTopUp.Status.CONFIRMED
                current.reason = ""
                current.save(
                    update_fields=[
                        "transaction_reference",
                        "bank_reference",
                        "settled_at",
                        "status",
                        "reason",
                        "updated_at",
                    ]
                )
        except IntegrityError:
            current.transaction_reference = None
            current.status = WalletTopUp.Status.REVIEW
            current.reason = "transaction_conflict"
            current.save(update_fields=["status", "reason", "updated_at"])
            return current, confirmed_usd_cents_balance(customer_id)

        p_lbl = provider_fa.get(current.provider, current.provider)
        CreditEntry.objects.get_or_create(
            wallet_topup=current,
            defaults={
                "customer": current.customer,
                "kind": CreditEntry.Kind.TOPUP,
                "amount": current.credit_amount,
                "unit": USD_CENTS_UNIT,
                "confirmed": True,
                "reference": f"wallet-usd-topup:{current.number}",
                "note": f"شارژ کیف‌پول دلاری از {p_lbl} ({format_usd_cents(current.credit_amount, include_persian_unit=False)}) · شماره {current.number[:12]}",
            },
        )
        new_usd_cents = confirmed_usd_cents_balance(customer_id)
        enqueue_wallet_topup_alert(topup=current, new_balance=Decimal(new_usd_cents))
        return current, new_usd_cents


@observe("wallet.topup.crypto_inquiry", expected=(ValidationError,))
def reconcile_crypto_wallet_topup(
    *,
    topup_id: int,
    non_destructive_unpaid: bool = False,
) -> tuple[WalletTopUp, int]:
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("Run crypto wallet top-up inquiry outside a database transaction.")
    topup = WalletTopUp.objects.select_related("customer").get(pk=topup_id)
    with _crypto_topup_verify_lock(topup_id) as acquired:
        topup.refresh_from_db()
        if not acquired or not topup.provider_reference or has_applied_usd_topup_credit(topup):
            return topup, confirmed_usd_cents_balance(topup.customer_id)

        inquiry = _inquire_crypto_topup(topup)
        outcome = inquiry["outcome"]
        if non_destructive_unpaid and outcome in ("failed", "verify_unknown"):
            outcome = "pending"

        if outcome == "paid":
            return _apply_paid_usd_wallet_topup(
                topup_id=topup.pk,
                customer_id=topup.customer_id,
                paid_cents=inquiry["amount"],
                paid_unit=inquiry["unit"],
                transaction_reference=inquiry["transaction_reference"],
                bank_reference=inquiry["bank_reference"],
                settled_at=inquiry["settled_at"],
            )

        with transaction.atomic():
            current = WalletTopUp.objects.select_for_update().select_related("customer").get(pk=topup.pk)
            if has_applied_usd_topup_credit(current):
                return current, confirmed_usd_cents_balance(current.customer_id)
            if outcome in ("verify_unknown", "invalid_verify_response", "verify_identity_mismatch"):
                if not non_destructive_unpaid:
                    current.status = WalletTopUp.Status.REVIEW
                    current.reason = outcome
                    current.save(update_fields=["status", "reason", "updated_at"])
            elif outcome == "failed":
                if current.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
                    current.status = WalletTopUp.Status.FAILED
                    current.reason = "gateway_failed"
                    current.save(update_fields=["status", "reason", "updated_at"])
            elif outcome == "pending":
                if current.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
                    current.status = WalletTopUp.Status.PENDING
                    current.reason = "awaiting_result"
                    current.save(update_fields=["status", "reason", "updated_at"])
            return current, confirmed_usd_cents_balance(current.customer_id)
