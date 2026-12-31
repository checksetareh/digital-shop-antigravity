"""Transactional wallet top-ups via the unified Toman router (Zibal/Zarinpal) and Telegram Stars."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from http.client import HTTPException
import re
from secrets import choice as secret_choice
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.signing import BadSignature
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from catalog.models import StorefrontSettings, TOMAN_UNIT
from catalog.selectors import get_storefront_config
from config.operations import observe
from .gateways import (
    GatewayRuntimeConfig,
    ZARINPAL_AUTHORITY_RE,
    ZARINPAL_FAILED_VERIFY,
    ZARINPAL_REJECTIONS,
    ZIBAL_HOST,
    ZIBAL_REJECTIONS,
    ZIBAL_TRACK_RE,
    ZarinpalWebAdapter,
    ZibalWebAdapter,
    _https_json_post,
    _resolve_callback_base_url,
    _return_signer,
    _stars_signer,
    choose_toman_adapter_order,
    get_gateway_runtime_config,
    has_active_toman_gateway,
)
from .alerts import enqueue_wallet_topup_alert
from .models import CreditEntry, Customer, DestinationBankCard, PaymentAttempt, PaymentGatewaySettings, WalletTopUp
from .payment_adapters import CreationRejected, CreationUncertain, quote_amount
from .security_guards import assert_new_sales_allowed
from .wallet import WalletDisabled, confirmed_toman_balance


MIN_TOPUP_TOMAN = 10_000
MAX_TOPUP_TOMAN = 50_000_000
PRESET_TOPUP_AMOUNTS = (50_000, 100_000, 200_000, 500_000, 1_000_000)
TOPUP_REUSE_TTL = timedelta(minutes=15)
TOPUP_STARS_MAX_AGE = timedelta(hours=24)
RETRYABLE_TOPUP_REASONS = {
    "callback_track_mismatch",
    "verify_unknown",
    "already_verified",
    "invalid_verify_response",
}

_DIGIT_TABLE = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PROVIDER_FA = {
    "zibal": "درگاه زیبال",
    "zarinpal": "درگاه زرین‌پال",
    "telegram_stars": "Telegram Stars",
    "card_to_card": "کارت‌به‌کارت بانکی",
}


def clean_topup_toman_amount(raw_value) -> Decimal:
    """Parse Persian/English numeric input and enforce valid integer Toman top-up bounds."""
    if isinstance(raw_value, str):
        normalized = raw_value.translate(_DIGIT_TABLE)
        for sep in (",", "٬", "،", "_", " ", "\u200c"):
            normalized = normalized.replace(sep, "")
        if not normalized or not re.fullmatch(r"[0-9]{1,15}", normalized):
            raise ValidationError("مبلغ شارژ باید فقط به‌صورت عدد صحیح به تومان وارد شود (مثلاً ۱۰۰۰۰۰).")
        raw_value = normalized
    amount = WalletTopUp._meta.get_field("credit_amount").clean(raw_value, None)
    if amount is None or amount < MIN_TOPUP_TOMAN or amount > MAX_TOPUP_TOMAN:
        raise ValidationError("مبلغ شارژ کیف‌پول باید بین ۱۰٬۰۰۰ تا ۵۰٬۰۰۰٬۰۰۰ تومان باشد.")
    return amount


def can_topup_with_stars(cfg: GatewayRuntimeConfig | None = None) -> bool:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    return bool(cfg.stars_enabled and cfg.toman_per_star and cfg.toman_per_star >= 1)


def can_topup_with_card_to_card(
    credit_toman: int | Decimal = MIN_TOPUP_TOMAN,
    cfg: GatewayRuntimeConfig | None = None,
) -> bool:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if not cfg.card_to_card_enabled:
        return False
    from .card_to_card import has_eligible_card_to_card_card

    return has_eligible_card_to_card_card(credit_toman, cfg=cfg)


def can_topup_wallet(cfg: GatewayRuntimeConfig | None = None) -> bool:
    if not get_storefront_config().store_credit_enabled:
        return False
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    return (
        has_active_toman_gateway(cfg)
        or can_topup_with_stars(cfg)
        or (cfg.card_to_card_enabled and DestinationBankCard.objects.active().exists())
    )


def compute_topup_stars_amount(credit_toman: int | Decimal, cfg: GatewayRuntimeConfig | None = None) -> int | None:
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    if not can_topup_with_stars(cfg):
        return None
    toman = int(credit_toman)
    if toman <= 0:
        return None
    return max(1, (toman + int(cfg.toman_per_star) - 1) // int(cfg.toman_per_star))


@transaction.atomic
def toggle_store_credit_flag() -> StorefrontSettings:
    existing = StorefrontSettings.objects.select_for_update().filter(pk=1).first()
    if existing is None:
        return StorefrontSettings.objects.create(
            pk=1,
            store_name=settings.BOT_STORE_NAME,
            website_url=settings.BOT_WEBSITE_URL,
            support_url=settings.BOT_SUPPORT_URL,
            store_credit_enabled=not settings.STORE_CREDIT_ENABLED,
        )
    existing.store_credit_enabled = not existing.store_credit_enabled
    existing.save(update_fields=["store_credit_enabled", "updated_at"])
    return existing


def wallet_topup_callback_url(provider: str, topup: WalletTopUp, base_url: str) -> str:
    token = _return_signer(provider).sign(f"w.{topup.pk}.{topup.customer_id}")
    return f"{base_url}/payments/return/{provider}/{token}/"


def resolve_wallet_topup_return(provider: str, token: str) -> WalletTopUp | None:
    if provider not in {"zibal", "zarinpal"} or not token or len(token) > 130:
        return None
    try:
        signed_value = _return_signer(provider).unsign(token)
    except BadSignature:
        return None
    if not re.fullmatch(r"w\.[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}", signed_value):
        return None
    _, topup_id_raw, customer_id_raw = signed_value.split(".")
    return (
        WalletTopUp.objects.select_related("customer")
        .filter(
            pk=int(topup_id_raw),
            customer_id=int(customer_id_raw),
            channel=PaymentAttempt.Channel.WEB,
            provider=provider,
            expected_unit="ریال",
        )
        .first()
    )


def _web_adapter_for_topup(topup: WalletTopUp, cfg: GatewayRuntimeConfig | None = None):
    cfg = get_gateway_runtime_config() if cfg is None else cfg
    mode = (
        PaymentGatewaySettings.GatewayMode.LIVE
        if topup.environment == "live"
        else PaymentGatewaySettings.GatewayMode.SANDBOX
    )
    base_url = _resolve_callback_base_url(cfg, mode=mode)
    if topup.provider == "zibal":
        return ZibalWebAdapter(mode=mode, base_url=base_url)
    if topup.provider == "zarinpal":
        return ZarinpalWebAdapter(mode=mode, base_url=base_url)
    raise ValidationError("ارائه‌دهندهٔ درگاه شارژ شناخته نشد.")


def wallet_topup_checkout_url(topup: WalletTopUp, cfg: GatewayRuntimeConfig | None = None) -> str:
    if topup.status != WalletTopUp.Status.PENDING or not topup.provider_reference:
        return ""
    if topup.created_at <= timezone.now() - TOPUP_REUSE_TTL:
        return ""
    if topup.provider == "zibal" and ZIBAL_TRACK_RE.fullmatch(topup.provider_reference):
        return f"https://{ZIBAL_HOST}/start/{topup.provider_reference}"
    if topup.provider == "zarinpal" and ZARINPAL_AUTHORITY_RE.fullmatch(topup.provider_reference):
        adapter = _web_adapter_for_topup(topup, cfg)
        return f"https://{adapter.host}/pg/StartPay/{topup.provider_reference}"
    return ""


def _create_web_topup_authority(topup: WalletTopUp, adapter) -> str:
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("Create gateway wallet top-up outside database transactions.")
    if not adapter.base_url:
        raise CreationRejected

    callback_url = wallet_topup_callback_url(adapter.provider, topup, adapter.base_url)
    gateway_order_id = f"W-{topup.number}"

    if adapter.provider == "zibal":
        payload = {
            "merchant": adapter._merchant_key(),
            "amount": int(topup.expected_amount),
            "callbackUrl": callback_url,
            "orderId": gateway_order_id,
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

    if adapter.provider == "zarinpal":
        payload = {
            "merchant_id": adapter._merchant_key(),
            "amount": int(topup.expected_amount),
            "currency": "IRR",
            "description": f"شارژ کیف‌پول {topup.number}",
            "callback_url": callback_url,
            "metadata": {"order_id": gateway_order_id},
        }
        try:
            resp = _https_json_post(adapter.host, "/pg/v4/payment/request.json", payload)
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
        err_code = adapter._extract_error_code(resp)
        if err_code in ZARINPAL_REJECTIONS:
            raise CreationRejected
        raise CreationUncertain("invalid_create_response")

    raise CreationRejected


def _bind_topup_authority(topup: WalletTopUp, reference: str) -> bool:
    if not isinstance(reference, str) or not 0 < len(reference) <= 160 or reference.strip() != reference:
        return False
    if topup.provider_reference:
        return topup.provider_reference == reference
    try:
        with transaction.atomic():
            topup.provider_reference = reference
            topup.save(update_fields=["provider_reference", "updated_at"])
    except IntegrityError as exc:
        if getattr(getattr(exc, "__cause__", None), "diag", None) and (
            exc.__cause__.diag.constraint_name == "orders_topup_scoped_authority"
        ):
            topup.provider_reference = None
            return False
        raise
    return True


@observe("wallet.topup.start", expected=(ValidationError,))
def start_toman_wallet_topup(
    *,
    customer: Customer,
    amount,
    selector=secret_choice,
) -> tuple[WalletTopUp, str]:
    """Create or reuse an online Toman wallet top-up with random Zibal/Zarinpal routing + failover."""
    from .vip import assert_customer_not_banned

    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    storefront_cfg = get_storefront_config()
    assert_new_sales_allowed(storefront_cfg=storefront_cfg)

    if not storefront_cfg.store_credit_enabled:
        raise WalletDisabled()
    credit_amount = clean_topup_toman_amount(amount)
    cfg = get_gateway_runtime_config()
    ordered_adapters = choose_toman_adapter_order(cfg, selector=selector)
    if not ordered_adapters:
        raise ValidationError("درگاه پرداخت آنلاین تومانی در حال حاضر فعال نیست.")

    from .phone_verification import assert_customer_phone_verified_for_payment

    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="toman_gateway",
        amount_toman=credit_amount,
        cfg=cfg,
    )

    active_providers = {adapter.provider for adapter in ordered_adapters}
    recent_cutoff = timezone.now() - TOPUP_REUSE_TTL
    reusable = (
        WalletTopUp.objects.select_related("customer")
        .filter(
            customer=customer,
            credit_amount=credit_amount,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.WEB,
            provider__in=active_providers,
            status=WalletTopUp.Status.PENDING,
            created_at__gt=recent_cutoff,
        )
        .order_by("-pk")
        .first()
    )
    if reusable is not None:
        url = wallet_topup_checkout_url(reusable, cfg)
        if url:
            return reusable, url

    expected_rial = quote_amount(credit_amount, TOMAN_UNIT, "ریال")
    for adapter in ordered_adapters:
        with transaction.atomic(durable=True):
            topup = WalletTopUp(
                customer=customer,
                number=uuid4().hex,
                credit_amount=credit_amount,
                credit_unit=TOMAN_UNIT,
                channel=PaymentAttempt.Channel.WEB,
                provider=adapter.provider,
                environment=adapter.environment,
                merchant_account=adapter.merchant_account,
                expected_amount=expected_rial,
                expected_unit="ریال",
                status=WalletTopUp.Status.CREATED,
            )
            topup.full_clean(validate_constraints=False, validate_unique=False)
            topup.save(force_insert=True)

        try:
            reference = _create_web_topup_authority(topup, adapter)
        except CreationRejected:
            with transaction.atomic():
                locked = WalletTopUp.objects.select_for_update().get(pk=topup.pk)
                if locked.status == WalletTopUp.Status.CREATED and not locked.provider_reference:
                    locked.status = WalletTopUp.Status.FAILED
                    locked.reason = "creation_rejected"
                    locked.save(update_fields=["status", "reason", "updated_at"])
            continue
        except CreationUncertain as exc:
            with transaction.atomic():
                locked = WalletTopUp.objects.select_for_update().get(pk=topup.pk)
                if locked.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING) and not locked.provider_reference:
                    locked.status = WalletTopUp.Status.REVIEW
                    locked.reason = exc.reason
                    locked.save(update_fields=["status", "reason", "updated_at"])
            raise ValidationError("پاسخ درگاه پرداخت نامشخص بود. لطفاً چند لحظه بعد دوباره تلاش کنید.") from None

        with transaction.atomic():
            locked = WalletTopUp.objects.select_for_update().select_related("customer").get(pk=topup.pk)
            if locked.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
                if not _bind_topup_authority(locked, reference):
                    locked.status = WalletTopUp.Status.REVIEW
                    locked.reason = "authority_mismatch"
                    locked.save(update_fields=["status", "reason", "updated_at"])
                    raise ValidationError("شناسهٔ درگاه تکراری بود. دوباره تلاش کنید.")
                locked.status = WalletTopUp.Status.PENDING
                locked.reason = ""
                locked.save(update_fields=["status", "reason", "updated_at"])
        return locked, wallet_topup_checkout_url(locked, cfg)

    raise ValidationError("درگاه پرداخت موقتاً پاسخ نداد. لطفاً چند لحظه بعد دوباره تلاش کنید.")


def flag_topup_return_mismatch(topup: WalletTopUp) -> None:
    with transaction.atomic():
        locked = WalletTopUp.objects.select_for_update().get(pk=topup.pk)
        if locked.provider_reference and locked.status in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING):
            locked.status = WalletTopUp.Status.REVIEW
            locked.reason = "callback_track_mismatch"
            locked.save(update_fields=["status", "reason", "updated_at"])


@contextmanager
def _topup_verify_lock(topup_id: int):
    # Distinct negative bigint namespace from PaymentAttempt (-attempt_id).
    key = -(1 << 50) - int(topup_id)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s::bigint)", [key])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s::bigint)", [key])


def has_applied_topup_credit(topup: WalletTopUp) -> bool:
    return (
        topup.status == WalletTopUp.Status.CONFIRMED
        and bool(topup.transaction_reference)
        and CreditEntry.objects.filter(
            wallet_topup=topup,
            customer_id=topup.customer_id,
            kind=CreditEntry.Kind.TOPUP,
            amount=topup.credit_amount,
            unit=TOMAN_UNIT,
            confirmed=True,
        ).exists()
    )


def _inquire_web_topup(topup: WalletTopUp) -> dict:
    adapter = _web_adapter_for_topup(topup)
    reference = topup.provider_reference or ""
    gateway_order_id = f"W-{topup.number}"

    if topup.provider == "zibal":
        if not ZIBAL_TRACK_RE.fullmatch(reference):
            return {"outcome": "verify_unknown"}
        try:
            data = _https_json_post(
                ZIBAL_HOST,
                "/v1/verify",
                {"merchant": adapter._merchant_key(), "trackId": int(reference)},
            )
        except (OSError, HTTPException, ValueError, RecursionError):
            return {"outcome": "verify_unknown"}

        result_code = data.get("result")
        if ("trackId" in data and str(data["trackId"]) != reference) or data.get("orderId") not in (
            None, gateway_order_id,
        ):
            return {"outcome": "verify_identity_mismatch"}
        if result_code == 201:
            return {"outcome": "already_verified"}
        if result_code == 202:
            return {"outcome": "pending"}
        if result_code != 100:
            return {"outcome": "verify_unknown"}

        amount = data.get("amount")
        status = data.get("status", 1)
        paid_at = data.get("paidAt")
        if type(status) is not int or status != 1 or type(amount) is not int or not 0 < amount < 10**24:
            return {"outcome": "invalid_verify_response"}
        if isinstance(paid_at, str) and re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", paid_at):
            try:
                settled = datetime.fromisoformat(paid_at)
                if timezone.is_naive(settled):
                    settled = settled.replace(tzinfo=ZoneInfo("Asia/Tehran"))
            except ValueError:
                return {"outcome": "invalid_verify_response"}
        else:
            settled = timezone.now()

        bank = data.get("refNumber")
        if bank is not None and (type(bank) not in (int, str) or not re.fullmatch(r"[0-9]{1,160}", str(bank))):
            return {"outcome": "invalid_verify_response"}
        return {
            "outcome": "paid",
            "amount": amount,
            "unit": "ریال",
            "transaction_reference": reference,
            "bank_reference": "" if bank is None else str(bank),
            "settled_at": settled,
        }

    if topup.provider == "zarinpal":
        if not ZARINPAL_AUTHORITY_RE.fullmatch(reference):
            return {"outcome": "verify_unknown"}
        payload = {
            "merchant_id": adapter._merchant_key(),
            "amount": int(topup.expected_amount),
            "authority": reference,
        }
        try:
            resp = _https_json_post(adapter.host, "/pg/v4/payment/verify.json", payload)
        except (OSError, HTTPException, ValueError, RecursionError):
            return {"outcome": "verify_unknown"}

        body = resp.get("data")
        if isinstance(body, dict):
            code = body.get("code")
            if code == 101:
                return {"outcome": "already_verified"}
            if code == 100:
                ref_id = body.get("ref_id")
                bank_ref = ""
                if ref_id is not None:
                    if type(ref_id) not in (int, str) or not re.fullmatch(r"[0-9]{1,160}", str(ref_id)):
                        return {"outcome": "invalid_verify_response"}
                    bank_ref = str(ref_id)
                return {
                    "outcome": "paid",
                    "amount": int(topup.expected_amount),
                    "unit": "ریال",
                    "transaction_reference": reference,
                    "bank_reference": bank_ref,
                    "settled_at": timezone.now(),
                }
        err_code = adapter._extract_error_code(resp)
        if err_code in ZARINPAL_FAILED_VERIFY:
            return {"outcome": "failed"}
        return {"outcome": "verify_unknown"}

    return {"outcome": "verify_unknown"}


def _apply_paid_wallet_topup(
    *,
    topup_id: int,
    customer_id: int,
    paid_amount: int,
    paid_unit: str,
    transaction_reference: str,
    bank_reference: str,
    settled_at: datetime,
    allow_retry_review: bool,
) -> tuple[WalletTopUp, Decimal]:
    """Atomically lock Customer -> WalletTopUp and mint exactly one confirmed CreditEntry."""
    with transaction.atomic():
        # Match global wallet lock order: Customer first, then child record.
        Customer.objects.select_for_update(no_key=True).only("pk").get(pk=customer_id)
        current = WalletTopUp.objects.select_for_update().select_related("customer").get(pk=topup_id)

        if has_applied_topup_credit(current):
            return current, confirmed_toman_balance(customer_id)

        tx_ref = (transaction_reference or "").strip()
        if (
            not tx_ref
            or len(tx_ref) > 160
            or type(paid_amount) is not int
            or paid_amount != int(current.expected_amount)
            or paid_unit != current.expected_unit
        ):
            current.status = WalletTopUp.Status.REVIEW
            current.reason = "settlement_amount_mismatch"
            current.bank_reference = (bank_reference or "").strip()[:160]
            current.save(update_fields=["status", "reason", "bank_reference", "updated_at"])
            return current, confirmed_toman_balance(customer_id)

        retryable_review = (
            allow_retry_review
            and current.status == WalletTopUp.Status.REVIEW
            and current.reason in RETRYABLE_TOPUP_REASONS
        )
        if current.status not in (WalletTopUp.Status.CREATED, WalletTopUp.Status.PENDING) and not retryable_review:
            current.status = WalletTopUp.Status.REVIEW
            current.reason = "previously_closed_topup"
            current.save(update_fields=["status", "reason", "updated_at"])
            return current, confirmed_toman_balance(customer_id)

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
        except IntegrityError as exc:
            if getattr(getattr(exc, "__cause__", None), "diag", None) and (
                exc.__cause__.diag.constraint_name == "orders_topup_scoped_charge"
            ):
                current.transaction_reference = None
                current.status = WalletTopUp.Status.REVIEW
                current.reason = "transaction_conflict"
                current.save(update_fields=["status", "reason", "updated_at"])
                return current, confirmed_toman_balance(customer_id)
            raise

        provider_label = _PROVIDER_FA.get(current.provider, current.provider)
        CreditEntry.objects.get_or_create(
            wallet_topup=current,
            defaults={
                "customer": current.customer,
                "kind": CreditEntry.Kind.TOPUP,
                "amount": current.credit_amount,
                "unit": TOMAN_UNIT,
                "confirmed": True,
                "reference": f"wallet-topup:{current.number}",
                "note": f"شارژ کیف‌پول از {provider_label} · شماره {current.number}",
            },
        )
        new_balance = confirmed_toman_balance(customer_id)
        enqueue_wallet_topup_alert(topup=current, new_balance=new_balance)
        return current, new_balance


@observe("wallet.topup.inquiry", expected=(ValidationError,))
def reconcile_toman_wallet_topup(
    *,
    topup_id: int,
    non_destructive_unpaid: bool = False,
) -> tuple[WalletTopUp, Decimal]:
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("Run provider wallet top-up inquiries outside a database transaction.")
    topup = WalletTopUp.objects.select_related("customer").get(pk=topup_id)
    with _topup_verify_lock(topup_id) as acquired:
        topup.refresh_from_db()
        if not acquired or not topup.provider_reference or has_applied_topup_credit(topup):
            return topup, confirmed_toman_balance(topup.customer_id)

        inquiry = _inquire_web_topup(topup)
        outcome = inquiry["outcome"]
        if non_destructive_unpaid and outcome in ("failed", "verify_unknown"):
            outcome = "pending"

        if outcome == "paid":
            return _apply_paid_wallet_topup(
                topup_id=topup.pk,
                customer_id=topup.customer_id,
                paid_amount=inquiry["amount"],
                paid_unit=inquiry["unit"],
                transaction_reference=inquiry["transaction_reference"],
                bank_reference=inquiry["bank_reference"],
                settled_at=inquiry["settled_at"],
                allow_retry_review=True,
            )

        with transaction.atomic():
            current = WalletTopUp.objects.select_for_update().select_related("customer").get(pk=topup.pk)
            if has_applied_topup_credit(current):
                return current, confirmed_toman_balance(current.customer_id)
            if outcome in ("verify_unknown", "already_verified", "invalid_verify_response", "verify_identity_mismatch"):
                if current.status == WalletTopUp.Status.REVIEW and current.reason not in RETRYABLE_TOPUP_REASONS:
                    return current, confirmed_toman_balance(current.customer_id)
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
            return current, confirmed_toman_balance(current.customer_id)


# ---------------------------------------------------------------------------
# Telegram Stars (XTR) Wallet Top-Up Flow
# ---------------------------------------------------------------------------


def wallet_topup_stars_payload(bot_id: int, topup: WalletTopUp) -> str:
    return _stars_signer(bot_id).sign(f"w.{topup.pk}.{topup.customer_id}")


def resolve_wallet_topup_stars(bot_id: int, payload: str) -> WalletTopUp | None:
    if not payload or len(payload) > 128:
        return None
    try:
        signed_value = _stars_signer(bot_id).unsign(payload)
    except BadSignature:
        return None
    if not re.fullmatch(r"w\.[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}", signed_value):
        return None
    _, topup_id_raw, customer_id_raw = signed_value.split(".")
    return (
        WalletTopUp.objects.select_related("customer")
        .filter(
            pk=int(topup_id_raw),
            customer_id=int(customer_id_raw),
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            merchant_account=f"bot:{bot_id}",
            expected_unit="XTR",
        )
        .first()
    )


@observe("wallet.topup.stars_start", expected=(ValidationError,))
def start_stars_wallet_topup(
    *,
    bot_id: int,
    customer: Customer,
    amount,
) -> tuple[WalletTopUp, str]:
    from .vip import assert_customer_not_banned

    fresh_customer = Customer.objects.get(pk=customer.pk)
    assert_customer_not_banned(fresh_customer)
    storefront_cfg = get_storefront_config()
    assert_new_sales_allowed(storefront_cfg=storefront_cfg)

    if not storefront_cfg.store_credit_enabled:
        raise WalletDisabled()
    credit_amount = clean_topup_toman_amount(amount)
    cfg = get_gateway_runtime_config()
    stars_amount = compute_topup_stars_amount(credit_amount, cfg)
    if not stars_amount:
        raise ValidationError("شارژ کیف‌پول با Telegram Stars در حال حاضر فعال نیست یا نرخ تبدیل تنظیم نشده است.")

    from .phone_verification import assert_customer_phone_verified_for_payment

    assert_customer_phone_verified_for_payment(
        customer=fresh_customer,
        channel_kind="stars",
        amount_toman=credit_amount,
        cfg=cfg,
    )

    environment = "live" if settings.SHOP_ENVIRONMENT == "production" else "sandbox"
    merchant_account = f"bot:{bot_id}"
    recent_cutoff = timezone.now() - TOPUP_REUSE_TTL
    reusable = (
        WalletTopUp.objects.select_related("customer")
        .filter(
            customer=customer,
            credit_amount=credit_amount,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            merchant_account=merchant_account,
            expected_amount=stars_amount,
            expected_unit="XTR",
            status=WalletTopUp.Status.PENDING,
            created_at__gt=recent_cutoff,
        )
        .order_by("-pk")
        .first()
    )
    if reusable is not None:
        return reusable, wallet_topup_stars_payload(bot_id, reusable)

    with transaction.atomic():
        topup = WalletTopUp.objects.create(
            customer=customer,
            number=uuid4().hex,
            credit_amount=credit_amount,
            credit_unit=TOMAN_UNIT,
            channel=PaymentAttempt.Channel.TELEGRAM,
            provider="telegram_stars",
            environment=environment,
            merchant_account=merchant_account,
            expected_amount=stars_amount,
            expected_unit="XTR",
            status=WalletTopUp.Status.PENDING,
        )
        topup.provider_reference = f"stars-topup-{topup.pk}"
        topup.save(update_fields=["provider_reference", "updated_at"])
    return topup, wallet_topup_stars_payload(bot_id, topup)


def validate_stars_topup_pre_checkout(
    *,
    bot_id: int,
    telegram_user_id: int,
    invoice_payload: str,
    currency: str,
    total_amount: int,
) -> tuple[bool, str]:
    topup = resolve_wallet_topup_stars(bot_id, invoice_payload)
    if topup is None:
        return False, "صورتحساب شارژ کیف‌پول معتبر نیست."
    if topup.customer.telegram_id != telegram_user_id:
        return False, "این صورتحساب به حساب تلگرام دیگری تعلق دارد."
    if topup.customer.is_currently_banned():
        from .vip import format_customer_ban_message

        return False, format_customer_ban_message(topup.customer)
    from .phone_verification import does_payment_require_phone_verification

    if does_payment_require_phone_verification(
        customer=topup.customer,
        channel_kind="stars",
        amount_toman=topup.credit_amount,
    ):
        return False, "پیش از پرداخت، ابتدا شماره موبایل خود را در ربات تأیید کنید."
    if not get_storefront_config().store_credit_enabled:
        return False, "کیف‌پول فروشگاه در حال حاضر غیرفعال است."
    if currency != "XTR" or total_amount != int(topup.expected_amount):
        return False, "مبلغ صورتحساب شارژ تغییر کرده است. دوباره تلاش کنید."
    if topup.status == WalletTopUp.Status.CONFIRMED:
        return False, "این شارژ قبلاً انجام و به کیف‌پول شما افزوده شده است."
    if topup.status != WalletTopUp.Status.PENDING or topup.created_at <= timezone.now() - TOPUP_STARS_MAX_AGE:
        return False, "مهلت این صورتحساب شارژ به پایان رسیده است. دوباره اقدام کنید."
    return True, ""


def confirm_stars_wallet_topup(
    *,
    bot_id: int,
    telegram_user_id: int,
    invoice_payload: str,
    currency: str,
    total_amount: int,
    telegram_payment_charge_id: str,
    provider_payment_charge_id: str = "",
) -> tuple[WalletTopUp | None, Decimal | None]:
    topup = resolve_wallet_topup_stars(bot_id, invoice_payload)
    if topup is None or topup.customer.telegram_id != telegram_user_id:
        return None, None
    return _apply_paid_wallet_topup(
        topup_id=topup.pk,
        customer_id=topup.customer_id,
        paid_amount=int(total_amount),
        paid_unit=currency,
        transaction_reference=telegram_payment_charge_id,
        bank_reference=provider_payment_charge_id,
        settled_at=timezone.now(),
        allow_retry_review=False,
    )
