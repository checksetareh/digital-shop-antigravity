"""Dual-currency USD <-> Toman live exchange rate engine, markup calculator, and USD cent formatters."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.client import HTTPException, HTTPSConnection
import json
import re
import sys

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import ProductPlan, TOMAN_UNIT, USD_CENTS_UNIT, USD_DISPLAY_UNIT
from config.operations import logger
from .models import PaymentGatewaySettings


LIVE_RATE_CACHE_KEY = "shop:usd_toman:live_rate"
LIVE_RATE_COOLDOWN_KEY = "shop:usd_toman:network_cooldown"
LIVE_RATE_CACHE_TTL_SECONDS = 180
LIVE_RATE_DB_FRESH_SECONDS = 300
LIVE_RATE_FAILURE_COOLDOWN_SECONDS = 60
MIN_SANE_USD_TOMAN_RATE = 10_000
MAX_SANE_USD_TOMAN_RATE = 10_000_000
DEFAULT_MANUAL_USD_TOMAN_RATE = Decimal(90_000)
DEFAULT_TOMAN_RATE_PERCENT = 110

_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫/", "01234567890123456789..")
_PERSIAN_DIGITS = str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫")


@dataclass(frozen=True, slots=True)
class UsdExchangeRateSnapshot:
    base_rate_toman: Decimal  # 1 USD in Toman (before markup)
    toman_price_rate_percent: int  # e.g. 105 or 110
    effective_rate_toman: Decimal  # 1 USD in Toman after markup (base_rate_toman * percent / 100)
    source_mode: str  # "live_auto" or "manual"
    is_live_value: bool
    updated_at: datetime | None = None


def usd_decimal_to_cents(raw_usd: Decimal | int | str, *, allow_zero: bool = False, field_label: str = "مبلغ دلاری") -> int:
    """Parse a human USD amount (e.g. '4.99', Decimal('10'), '۱۲٫۵') into exact integer cents (e.g. 499, 1000, 1250)."""
    if isinstance(raw_usd, bool):
        raise ValidationError(f"{field_label} معتبر نیست.")
    if isinstance(raw_usd, int):
        dec = Decimal(raw_usd)
    elif isinstance(raw_usd, Decimal):
        if not raw_usd.is_finite():
            raise ValidationError(f"{field_label} معتبر نیست.")
        dec = raw_usd
    elif isinstance(raw_usd, str):
        cleaned = raw_usd.translate(_DIGIT_MAP)
        for ch in ("$", "USD", "usd", "دلار", ",", "٬", "،", "_", " ", "\u200c"):
            cleaned = cleaned.replace(ch, "")
        cleaned = cleaned.strip()
        if not cleaned or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", cleaned):
            raise ValidationError(f"{field_label} باید به دلار و حداکثر با دو رقم اعشار (مثلاً 4.99 یا 10) وارد شود.")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation:
            raise ValidationError(f"{field_label} معتبر نیست.") from None
    else:
        raise ValidationError(f"{field_label} معتبر نیست.")

    quantized = dec.quantize(Decimal("0.01"))
    if quantized != dec:
        raise ValidationError(f"{field_label} حداکثر می‌تواند دو رقم اعشار (سنت) داشته باشد.")
    cents = int((quantized * Decimal(100)).to_integral_value())
    if cents < 0 or (cents == 0 and not allow_zero):
        raise ValidationError(f"{field_label} باید بزرگ‌تر از صفر باشد.")
    if cents > 100_000_000:  # $1,000,000.00 max single item/tx safety bound
        raise ValidationError(f"{field_label} خارج از سقف مجاز است.")
    return cents


def cents_to_usd_decimal(cents: int | Decimal) -> Decimal:
    return (Decimal(int(cents)) / Decimal(100)).quantize(Decimal("0.01"))


def cents_to_api_usd_str(cents: int | Decimal) -> str:
    return format(cents_to_usd_decimal(cents), ".2f")


def format_usd_decimal(usd_value: Decimal | int | str, *, include_persian_unit: bool = True) -> str:
    dec = Decimal(usd_value).quantize(Decimal("0.01"))
    whole, _, frac = format(dec, ",.2f").partition(".")
    clean_en = whole if frac == "00" else f"{whole}.{frac}"
    if not include_persian_unit:
        return f"${clean_en}"
    fa_num = clean_en.translate(_PERSIAN_DIGITS)
    return f"{fa_num} {USD_DISPLAY_UNIT} (${clean_en})"


def format_usd_cents(cents: int | Decimal, *, include_persian_unit: bool = True) -> str:
    return format_usd_decimal(cents_to_usd_decimal(cents), include_persian_unit=include_persian_unit)


def format_money_amount(amount: int | Decimal, unit: str) -> str:
    if unit == USD_CENTS_UNIT:
        return format_usd_cents(amount, include_persian_unit=True)
    formatted = format(int(amount), ",d").translate(_PERSIAN_DIGITS)
    return f"{formatted} {unit}"


def _fetch_nobitex_usdt_toman(*, timeout: float = 3.5) -> Decimal | None:
    """
    Fetch live USDT/IRT price from Nobitex public orderbook API.
    Per Nobitex docs, `lastTradePrice` in `USDTIRT` is denominated in Rials (divide by 10 -> Toman).
    """
    with closing(HTTPSConnection("apiv2.nobitex.ir", timeout=timeout)) as conn:
        conn.request(
            "GET",
            "/v3/orderbook/USDTIRT",
            headers={"Accept": "application/json", "User-Agent": "DigitalShopBot/1.0"},
        )
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        raw = resp.read(32 * 1024)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return None
    raw_price = payload.get("lastTradePrice")
    if raw_price is None:
        return None
    rial_val = Decimal(str(raw_price).strip())
    toman_val = (rial_val / Decimal(10)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if MIN_SANE_USD_TOMAN_RATE <= toman_val <= MAX_SANE_USD_TOMAN_RATE:
        return toman_val
    return None


def _fetch_wallex_usdt_toman(*, timeout: float = 3.5) -> Decimal | None:
    """Fallback live USDT/TMN rate fetcher from Wallex public markets endpoint (already in Toman)."""
    with closing(HTTPSConnection("api.wallex.ir", timeout=timeout)) as conn:
        conn.request(
            "GET",
            "/v1/markets",
            headers={"Accept": "application/json", "User-Agent": "DigitalShopBot/1.0"},
        )
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        raw = resp.read(256 * 1024)
    payload = json.loads(raw.decode("utf-8"))
    symbols = ((payload.get("result") or {}).get("symbols") or {}) if isinstance(payload, dict) else {}
    usdt_tmn = symbols.get("USDTTMN") or {}
    last_price = ((usdt_tmn.get("stats") or {}).get("lastPrice"))
    if last_price is None:
        return None
    toman_val = Decimal(str(last_price).strip()).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if MIN_SANE_USD_TOMAN_RATE <= toman_val <= MAX_SANE_USD_TOMAN_RATE:
        return toman_val
    return None


def fetch_live_usd_toman_rate_from_providers(*, timeout: float = 3.5) -> Decimal | None:
    """Query primary & fallback public USDT->Toman feeds; return whole-Toman Decimal or None."""
    for fetcher, provider_name in (
        (_fetch_nobitex_usdt_toman, "nobitex"),
        (_fetch_wallex_usdt_toman, "wallex"),
    ):
        try:
            rate = fetcher(timeout=timeout)
            if rate is not None:
                return rate
        except (OSError, HTTPException, TimeoutError, ValueError, InvalidOperation, KeyError) as exc:
            logger.warning("event=fx.usd_toman.fetch_failed provider=%s error_type=%s", provider_name, type(exc).__name__)
    return None


def _is_running_test_suite() -> bool:
    return "test" in sys.argv


def refresh_live_usd_toman_rate(*, force_network: bool = True) -> Decimal | None:
    """Explicitly fetch a fresh live USD->Toman rate and persist it in cache + PaymentGatewaySettings."""
    fetched = fetch_live_usd_toman_rate_from_providers() if force_network else None
    if fetched is None:
        cache.set(LIVE_RATE_COOLDOWN_KEY, True, LIVE_RATE_FAILURE_COOLDOWN_SECONDS)
        return None
    now = timezone.now()
    cache.delete(LIVE_RATE_COOLDOWN_KEY)
    cache.set(LIVE_RATE_CACHE_KEY, (int(fetched), now), LIVE_RATE_CACHE_TTL_SECONDS)
    with transaction.atomic():
        obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
        obj.usd_toman_last_live_rate = fetched
        obj.usd_toman_rate_updated_at = now
        obj.save(update_fields=["usd_toman_last_live_rate", "usd_toman_rate_updated_at", "updated_at"])
    return fetched


def get_usd_exchange_rate_snapshot(*, allow_network: bool | None = None) -> UsdExchangeRateSnapshot:
    """
    Resolve the active base USD->Toman rate and effective Toman markup rate (`base * percent / 100`).
    Never blocks catalog reads during offline/test runs.
    """
    row = (
        PaymentGatewaySettings.objects.filter(pk=1)
        .only(
            "usd_rate_source",
            "usd_toman_manual_rate",
            "usd_toman_last_live_rate",
            "usd_toman_rate_updated_at",
            "toman_price_rate_percent",
        )
        .first()
    )
    source_mode = row.usd_rate_source if row is not None else PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
    manual_rate = Decimal(row.usd_toman_manual_rate) if row is not None else DEFAULT_MANUAL_USD_TOMAN_RATE
    percent = int(row.toman_price_rate_percent) if row is not None else DEFAULT_TOMAN_RATE_PERCENT
    db_live_rate = Decimal(row.usd_toman_last_live_rate) if (row is not None and row.usd_toman_last_live_rate) else None
    db_updated_at = row.usd_toman_rate_updated_at if row is not None else None

    base_rate = manual_rate
    is_live = False
    updated_at = db_updated_at

    if source_mode == PaymentGatewaySettings.UsdRateSource.LIVE_AUTO:
        cached = cache.get(LIVE_RATE_CACHE_KEY)
        if isinstance(cached, tuple) and len(cached) == 2:
            base_rate = Decimal(int(cached[0]))
            updated_at = cached[1]
            is_live = True
        elif (
            db_live_rate is not None
            and db_updated_at is not None
            and db_updated_at >= timezone.now() - timedelta(seconds=LIVE_RATE_DB_FRESH_SECONDS)
        ):
            base_rate = db_live_rate
            cache.set(LIVE_RATE_CACHE_KEY, (int(db_live_rate), db_updated_at), LIVE_RATE_CACHE_TTL_SECONDS)
            is_live = True
        else:
            can_probe = (not _is_running_test_suite()) if allow_network is None else bool(allow_network)
            if can_probe and not cache.get(LIVE_RATE_COOLDOWN_KEY):
                live_fetched = refresh_live_usd_toman_rate(force_network=True)
                if live_fetched is not None:
                    base_rate = live_fetched
                    updated_at = timezone.now()
                    is_live = True
                elif db_live_rate is not None:
                    base_rate = db_live_rate
                    is_live = True
            elif db_live_rate is not None:
                base_rate = db_live_rate
                is_live = True

    effective_rate = (
        (base_rate * Decimal(percent)) / Decimal(100)
    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    return UsdExchangeRateSnapshot(
        base_rate_toman=base_rate,
        toman_price_rate_percent=percent,
        effective_rate_toman=max(Decimal(1), effective_rate),
        source_mode=source_mode,
        is_live_value=is_live,
        updated_at=updated_at,
    )


def compute_toman_price_from_usd(
    usd_price: Decimal | int | str,
    *,
    snapshot: UsdExchangeRateSnapshot | None = None,
) -> Decimal:
    """
    Calculate whole-Toman catalog price from a stored USD price:
    `Toman = round(usd_price * base_usd_rate * (toman_price_rate_percent / 100))`.
    """
    dec_usd = Decimal(usd_price)
    if dec_usd <= 0:
        return Decimal(0)
    snap = get_usd_exchange_rate_snapshot() if snapshot is None else snapshot
    raw_toman = (dec_usd * snap.base_rate_toman * Decimal(snap.toman_price_rate_percent)) / Decimal(100)
    rounded = raw_toman.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return max(Decimal(1), rounded)


def resolve_plan_toman_price(
    plan: ProductPlan,
    *,
    snapshot: UsdExchangeRateSnapshot | None = None,
) -> Decimal:
    """Return dynamic Toman price when `plan.usd_price` is stored, else static `plan.price`."""
    usd_val = getattr(plan, "usd_price", None)
    if usd_val is not None:
        return compute_toman_price_from_usd(usd_val, snapshot=snapshot)
    return Decimal(plan.price)


def resolve_plan_usd_cents(plan: ProductPlan) -> int | None:
    """Return integer USD cents if `plan.usd_price` is stored on the plan, else None."""
    usd_val = getattr(plan, "usd_price", None)
    if usd_val is None:
        return None
    return int((Decimal(usd_val).quantize(Decimal("0.01")) * Decimal(100)).to_integral_value())


def convert_usd_cents_to_toman_equivalent(
    usd_cents: int | Decimal,
    *,
    base_rate_toman: Decimal | int | None = None,
) -> Decimal:
    """Convert an order/top-up USD cents amount into whole-Toman equivalent for VIP spend & unified reporting."""
    cents = int(usd_cents)
    if cents <= 0:
        return Decimal(0)
    rate = Decimal(base_rate_toman) if base_rate_toman else get_usd_exchange_rate_snapshot().base_rate_toman
    return ((Decimal(cents) * rate) / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
