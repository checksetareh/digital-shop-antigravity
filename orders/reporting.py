"""Shared financial reporting & reconciliation queries for Django Admin and Telegram Bot."""

import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO

from django.db.models import Count, DecimalField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import formats, timezone

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from catalog.selectors import low_stock_plans
from .delivery import delayed_deliveries
from .exchange_rates import cents_to_api_usd_str, get_usd_exchange_rate_snapshot
from .models import (
    CreditEntry,
    Customer,
    Order,
    OrderSettlement,
    PaymentAttempt,
    PaymentReceipt,
    WalletTopUp,
)
from .selectors import financial_review_order_ids


FINANCIAL_REPORT_PERMS = (
    "orders.view_order",
    "orders.view_ordersettlement",
    "orders.view_paymentreceipt",
    "orders.view_creditentry",
    "orders.view_wallettopup",
)

PERIOD_CHOICES = (
    ("today", "امروز"),
    ("7d", "۷ روز اخیر"),
    ("30d", "۳۰ روز اخیر"),
    ("90d", "۹۰ روز اخیر"),
    ("all", "کل دوره"),
)
_PERIOD_DAYS = {
    "today": 1,
    "7d": 7,
    "30d": 30,
    "90d": 90,
}

_ZERO = Decimal(0)
_DEC_FIELD = DecimalField(max_digits=24, decimal_places=0)


def format_persian_amount(value) -> str:
    integer, _, fraction = format(value, ",f").partition(".")
    fraction = fraction.rstrip("0")
    text = integer + ("." + fraction if fraction else "")
    return text.translate(str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫"))


def has_financial_report_permission(user) -> bool:
    return bool(user and user.is_active and user.is_staff and user.has_perms(FINANCIAL_REPORT_PERMS))


@dataclass(frozen=True, slots=True)
class ReportWindow:
    period_key: str
    label: str
    date_from: date | None
    date_to: date | None
    start_dt: datetime | None
    end_dt: datetime | None


@dataclass(frozen=True, slots=True)
class SalesMethodRow:
    key: str
    label: str
    orders_count: int
    order_toman: Decimal
    settled_native: Decimal
    native_unit: str
    share_percent: int


@dataclass(frozen=True, slots=True)
class GatewayInflowRow:
    provider: str
    label: str
    direct_orders_count: int
    direct_toman: Decimal
    topups_count: int
    topups_toman: Decimal
    total_count: int
    total_toman: Decimal
    native_total: Decimal
    native_unit: str
    toman_share_percent: int


@dataclass(frozen=True, slots=True)
class DailyFinanceRow:
    day: date
    day_label: str
    orders_count: int
    sales_toman: Decimal
    discount_toman: Decimal
    wallet_topups_toman: Decimal
    bar_percent: int


@dataclass(frozen=True, slots=True)
class TopPlanRow:
    product_name: str
    plan_name: str
    orders_count: int
    discount_toman: Decimal
    net_sales_toman: Decimal


@dataclass(frozen=True, slots=True)
class TopCouponRow:
    code: str
    orders_count: int
    discount_toman: Decimal
    net_sales_toman: Decimal


@dataclass(frozen=True, slots=True)
class OverviewFinanceStrip:
    today_sales_toman: Decimal
    today_orders_count: int
    month_sales_toman: Decimal
    month_gateway_topups_toman: Decimal
    wallet_liability_toman: Decimal
    review_items_count: int
    today_usd_sales_cents: Decimal = _ZERO
    month_usd_sales_cents: Decimal = _ZERO
    wallet_liability_usd_cents: Decimal = _ZERO


@dataclass(frozen=True, slots=True)
class FinancialDashboardReport:
    window: ReportWindow
    # Product order sales KPIs
    confirmed_orders_count: int
    pending_orders_count: int
    expired_orders_count: int
    cancelled_orders_count: int
    free_orders_count: int
    discounted_orders_count: int
    gross_catalog_sales_toman: Decimal
    total_discount_toman: Decimal
    billed_order_sales_toman: Decimal
    settled_sales_toman: Decimal
    refunded_sales_toman: Decimal
    net_settled_sales_toman: Decimal
    # External gateway cash & Stars inflow
    total_external_toman_inflow: Decimal
    total_external_stars_inflow: int
    gateway_inflows: list[GatewayInflowRow]
    # How orders were settled
    sales_by_method: list[SalesMethodRow]
    # Wallet ledger & store liability
    wallet_liability_toman: Decimal
    positive_wallet_customers_count: int
    period_gateway_topups_toman: Decimal
    period_gateway_topups_count: int
    period_manual_topups_toman: Decimal
    period_manual_topups_count: int
    period_manual_deductions_toman: Decimal
    period_manual_deductions_count: int
    period_wallet_purchases_toman: Decimal
    period_wallet_purchases_count: int
    period_wallet_refunds_toman: Decimal
    # Trends & rankings
    daily_rows: list[DailyFinanceRow]
    top_plans: list[TopPlanRow]
    top_coupons: list[TopCouponRow]
    # Operational & financial review alerts
    review_orders_count: int
    review_attempts_count: int
    review_topups_count: int
    delayed_deliveries_count: int
    low_stock_plans_count: int
    review_receipt_totals: list[tuple[str, Decimal]]
    # Dual-Currency USD & Crypto Metrics
    confirmed_usd_orders_count: int = 0
    billed_order_sales_usd_cents: Decimal = _ZERO
    total_external_usd_inflow_cents: Decimal = _ZERO
    wallet_liability_usd_cents: Decimal = _ZERO
    positive_usd_wallet_customers_count: int = 0


def resolve_report_window(
    *,
    period: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> ReportWindow:
    tz = timezone.get_current_timezone()
    today = timezone.localdate()

    if date_from is not None or date_to is not None:
        start_dt = timezone.make_aware(datetime.combine(date_from, time.min), tz) if date_from else None
        end_dt = (
            timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min), tz)
            if date_to
            else None
        )
        if date_from and date_to:
            label = f"از {formats.date_format(date_from, 'DATE_FORMAT')} تا {formats.date_format(date_to, 'DATE_FORMAT')}"
        elif date_from:
            label = f"از {formats.date_format(date_from, 'DATE_FORMAT')} به بعد"
        else:
            label = f"تا {formats.date_format(date_to, 'DATE_FORMAT')}"
        return ReportWindow(
            period_key="custom",
            label=label,
            date_from=date_from,
            date_to=date_to,
            start_dt=start_dt,
            end_dt=end_dt,
        )

    key = period if period in dict(PERIOD_CHOICES) else "30d"
    label = dict(PERIOD_CHOICES)[key]
    if key == "all":
        return ReportWindow(
            period_key="all",
            label=label,
            date_from=None,
            date_to=None,
            start_dt=None,
            end_dt=None,
        )

    days = _PERIOD_DAYS[key]
    start_day = today - timedelta(days=days - 1)
    start_dt = timezone.make_aware(datetime.combine(start_day, time.min), tz)
    end_dt = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min), tz)
    return ReportWindow(
        period_key=key,
        label=label,
        date_from=start_day,
        date_to=today,
        start_dt=start_dt,
        end_dt=end_dt,
    )


def _range_q(field_name: str, window: ReportWindow) -> Q:
    q = Q()
    if window.start_dt is not None:
        q &= Q(**{f"{field_name}__gte": window.start_dt})
    if window.end_dt is not None:
        q &= Q(**{f"{field_name}__lt": window.end_dt})
    return q


def build_overview_finance_strip() -> OverviewFinanceStrip:
    """Constant-query financial strip for the main /admin/ index page (O(1) SQL queries)."""
    tz = timezone.get_current_timezone()
    today = timezone.localdate()
    today_start = timezone.make_aware(datetime.combine(today, time.min), tz)
    month_start = timezone.make_aware(datetime.combine(today - timedelta(days=29), time.min), tz)

    order_agg = Order.objects.filter(status=Order.Status.CONFIRMED).aggregate(
        today_sales=Coalesce(
            Sum("amount", filter=Q(placed_at__gte=today_start, unit=TOMAN_UNIT)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        today_count=Count("pk", filter=Q(placed_at__gte=today_start)),
        month_sales=Coalesce(
            Sum("amount", filter=Q(placed_at__gte=month_start, unit=TOMAN_UNIT)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        today_usd_cents=Coalesce(
            Sum("amount", filter=Q(placed_at__gte=today_start, unit=USD_CENTS_UNIT)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        month_usd_cents=Coalesce(
            Sum("amount", filter=Q(placed_at__gte=month_start, unit=USD_CENTS_UNIT)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
    )
    topup_agg = WalletTopUp.objects.filter(
        status=WalletTopUp.Status.CONFIRMED,
        credit_unit=TOMAN_UNIT,
        settled_at__gte=month_start,
    ).aggregate(
        month_topups=Coalesce(Sum("credit_amount"), _ZERO, output_field=_DEC_FIELD),
    )
    credit_agg = CreditEntry.objects.filter(confirmed=True).aggregate(
        liability=Coalesce(Sum("amount", filter=Q(unit=TOMAN_UNIT)), _ZERO, output_field=_DEC_FIELD),
        usd_liability=Coalesce(Sum("amount", filter=Q(unit=USD_CENTS_UNIT)), _ZERO, output_field=_DEC_FIELD),
    )
    review_count = (
        financial_review_order_ids().count()
        + WalletTopUp.objects.filter(status=WalletTopUp.Status.REVIEW).count()
    )
    return OverviewFinanceStrip(
        today_sales_toman=order_agg["today_sales"],
        today_orders_count=order_agg["today_count"],
        month_sales_toman=order_agg["month_sales"],
        month_gateway_topups_toman=topup_agg["month_topups"],
        wallet_liability_toman=credit_agg["liability"],
        review_items_count=review_count,
        today_usd_sales_cents=order_agg["today_usd_cents"],
        month_usd_sales_cents=order_agg["month_usd_cents"],
        wallet_liability_usd_cents=credit_agg["usd_liability"],
    )


def build_financial_dashboard_report(window: ReportWindow) -> FinancialDashboardReport:
    """Aggregate complete sales, gateway inflow, wallet ledger, trends, and alerts without Cartesian joins."""
    tz = timezone.get_current_timezone()

    # 1. Orders in window (by placed_at)
    orders_in_window = Order.objects.filter(_range_q("placed_at", window))
    status_counts = dict(
        orders_in_window.values_list("status").annotate(c=Count("pk")).order_by()
    )
    confirmed_toman_orders = orders_in_window.filter(status=Order.Status.CONFIRMED, unit=TOMAN_UNIT)
    sales_agg = confirmed_toman_orders.aggregate(
        gross=Coalesce(Sum(F("amount") + F("discount_amount")), _ZERO, output_field=_DEC_FIELD),
        discount=Coalesce(Sum("discount_amount"), _ZERO, output_field=_DEC_FIELD),
        billed=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
        free_count=Count("pk", filter=Q(amount=0)),
        discounted_count=Count("pk", filter=Q(discount_amount__gt=0)),
        confirmed_toman_count=Count("pk"),
    )

    # OrderSettlement is 1-to-1 with Order -> safe direct aggregation on confirmed Toman orders in window.
    settlement_agg = OrderSettlement.objects.filter(
        order__in=confirmed_toman_orders.values("pk"),
    ).aggregate(
        paid=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
        refunded=Coalesce(Sum("refunded_amount"), _ZERO, output_field=_DEC_FIELD),
    )
    settled_sales = settlement_agg["paid"]
    refunded_sales = settlement_agg["refunded"]
    net_settled_sales = settled_sales - refunded_sales

    # 2. How confirmed orders in the window were paid (Sales by Method)
    applied_order_receipts = PaymentReceipt.objects.filter(
        outcome=PaymentReceipt.Outcome.APPLIED,
        order__in=confirmed_toman_orders.values("pk"),
    )
    receipt_by_provider = {
        row["provider"]: row
        for row in applied_order_receipts.values("provider", "settled_unit")
        .annotate(
            orders_count=Count("order_id", distinct=True),
            order_toman=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
            settled_native=Coalesce(Sum("settled_amount"), Decimal(0)),
        )
        .order_by()
    }

    wallet_order_agg = CreditEntry.objects.filter(
        kind=CreditEntry.Kind.PURCHASE,
        confirmed=True,
        unit=TOMAN_UNIT,
        order__in=confirmed_toman_orders.values("pk"),
    ).aggregate(
        orders_count=Count("order_id", distinct=True),
        order_toman=Coalesce(Sum(-F("amount")), _ZERO, output_field=_DEC_FIELD),
    )

    billed_total = sales_agg["billed"]

    def _pct(part: Decimal, whole: Decimal) -> int:
        if whole <= 0 or part <= 0:
            return 0
        return min(100, int((part * 100 + (whole // 2)) // whole))

    zibal_ord = receipt_by_provider.get("zibal")
    zarinpal_ord = receipt_by_provider.get("zarinpal")
    c2c_ord = receipt_by_provider.get("card_to_card")
    stars_ord = receipt_by_provider.get("telegram_stars")
    unscoped_ord = receipt_by_provider.get("")

    zibal_ord_cnt = zibal_ord["orders_count"] if zibal_ord else 0
    zibal_ord_toman = zibal_ord["order_toman"] if zibal_ord else _ZERO
    zarinpal_ord_cnt = zarinpal_ord["orders_count"] if zarinpal_ord else 0
    zarinpal_ord_toman = zarinpal_ord["order_toman"] if zarinpal_ord else _ZERO
    c2c_ord_cnt = c2c_ord["orders_count"] if c2c_ord else 0
    c2c_ord_toman = c2c_ord["order_toman"] if c2c_ord else _ZERO
    stars_ord_cnt = stars_ord["orders_count"] if stars_ord else 0
    stars_ord_toman = stars_ord["order_toman"] if stars_ord else _ZERO
    stars_ord_xtr = Decimal(int(stars_ord["settled_native"])) if stars_ord else _ZERO

    wallet_ord_cnt = wallet_order_agg["orders_count"]
    wallet_ord_toman = wallet_order_agg["order_toman"]

    # Legacy/simulated orders have provider="" without a wallet CreditEntry; avoid double-counting wallet orders!
    other_paid_toman = max(
        _ZERO,
        billed_total - (zibal_ord_toman + zarinpal_ord_toman + c2c_ord_toman + stars_ord_toman + wallet_ord_toman),
    )
    free_cnt = sales_agg["free_count"]
    other_cnt = max(
        0,
        sales_agg["confirmed_toman_count"]
        - (zibal_ord_cnt + zarinpal_ord_cnt + c2c_ord_cnt + stars_ord_cnt + wallet_ord_cnt + free_cnt),
    )

    sales_by_method = [
        SalesMethodRow(
            key="zibal",
            label="درگاه آنلاین زیبال (خرید مستقیم)",
            orders_count=zibal_ord_cnt,
            order_toman=zibal_ord_toman,
            settled_native=Decimal(int(zibal_ord["settled_native"])) if zibal_ord else _ZERO,
            native_unit="ریال",
            share_percent=_pct(zibal_ord_toman, billed_total),
        ),
        SalesMethodRow(
            key="zarinpal",
            label="درگاه آنلاین زرین‌پال (خرید مستقیم)",
            orders_count=zarinpal_ord_cnt,
            order_toman=zarinpal_ord_toman,
            settled_native=Decimal(int(zarinpal_ord["settled_native"])) if zarinpal_ord else _ZERO,
            native_unit="ریال",
            share_percent=_pct(zarinpal_ord_toman, billed_total),
        ),
        SalesMethodRow(
            key="card_to_card",
            label="کارت‌به‌کارت بانکی (تأیید اپراتور)",
            orders_count=c2c_ord_cnt,
            order_toman=c2c_ord_toman,
            settled_native=Decimal(int(c2c_ord["settled_native"])) if c2c_ord else _ZERO,
            native_unit=TOMAN_UNIT,
            share_percent=_pct(c2c_ord_toman, billed_total),
        ),
        SalesMethodRow(
            key="telegram_stars",
            label="تلگرام استارز (Stars - XTR)",
            orders_count=stars_ord_cnt,
            order_toman=stars_ord_toman,
            settled_native=stars_ord_xtr,
            native_unit="XTR",
            share_percent=_pct(stars_ord_toman, billed_total),
        ),
        SalesMethodRow(
            key="wallet",
            label="کیف‌پول فروشگاه (اعتبار داخلی)",
            orders_count=wallet_ord_cnt,
            order_toman=wallet_ord_toman,
            settled_native=wallet_ord_toman,
            native_unit=TOMAN_UNIT,
            share_percent=_pct(wallet_ord_toman, billed_total),
        ),
        SalesMethodRow(
            key="free_or_other",
            label="رایگان (کد تخفیف ۱۰۰٪) / سایر تسویه‌ها",
            orders_count=free_cnt + other_cnt,
            order_toman=other_paid_toman,
            settled_native=Decimal(int(unscoped_ord["settled_native"])) if unscoped_ord and other_cnt else other_paid_toman,
            native_unit=TOMAN_UNIT,
            share_percent=_pct(other_paid_toman, billed_total),
        ),
    ]

    # 3. External Gateway Cash & Stars Inflow (settled_at in window: Direct Orders + Wallet Top-Ups!)
    direct_inflow_rows = {
        row["provider"]: row
        for row in PaymentReceipt.objects.filter(
            _range_q("settled_at", window),
            outcome=PaymentReceipt.Outcome.APPLIED,
            provider__in=("zibal", "zarinpal", "card_to_card", "telegram_stars"),
            unit=TOMAN_UNIT,
        )
        .values("provider")
        .annotate(
            cnt=Count("pk"),
            toman=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
            native=Coalesce(Sum("settled_amount"), Decimal(0)),
        )
        .order_by()
    }

    topup_inflow_rows = {
        row["provider"]: row
        for row in WalletTopUp.objects.filter(
            _range_q("settled_at", window),
            status=WalletTopUp.Status.CONFIRMED,
            credit_unit=TOMAN_UNIT,
            provider__in=("zibal", "zarinpal", "card_to_card", "telegram_stars"),
        )
        .values("provider")
        .annotate(
            cnt=Count("pk"),
            toman=Coalesce(Sum("credit_amount"), _ZERO, output_field=_DEC_FIELD),
            native=Coalesce(Sum("expected_amount"), _ZERO, output_field=_DEC_FIELD),
        )
        .order_by()
    }

    def _build_inflow(provider: str, label: str, native_unit: str) -> dict:
        d = direct_inflow_rows.get(provider)
        w = topup_inflow_rows.get(provider)
        d_cnt = d["cnt"] if d else 0
        d_toman = d["toman"] if d else _ZERO
        d_native = Decimal(int(d["native"])) if d else _ZERO
        w_cnt = w["cnt"] if w else 0
        w_toman = w["toman"] if w else _ZERO
        w_native = Decimal(int(w["native"])) if w else _ZERO
        return {
            "provider": provider,
            "label": label,
            "direct_orders_count": d_cnt,
            "direct_toman": d_toman,
            "topups_count": w_cnt,
            "topups_toman": w_toman,
            "total_count": d_cnt + w_cnt,
            "total_toman": d_toman + w_toman,
            "native_total": d_native + w_native,
            "native_unit": native_unit,
        }

    raw_zibal = _build_inflow("zibal", "درگاه آنلاین زیبال", "ریال")
    raw_zarinpal = _build_inflow("zarinpal", "درگاه آنلاین زرین‌پال", "ریال")
    raw_c2c = _build_inflow("card_to_card", "کارت‌به‌کارت بانکی (تأیید اپراتور)", TOMAN_UNIT)
    raw_stars = _build_inflow("telegram_stars", "تلگرام استارز (Telegram Stars)", "XTR")

    # Crypto USD direct orders & USD wallet top-ups
    fx_base = get_usd_exchange_rate_snapshot(allow_network=False).base_rate_toman
    crypto_direct_rows = {
        row["provider"]: row
        for row in PaymentReceipt.objects.filter(
            _range_q("settled_at", window),
            outcome=PaymentReceipt.Outcome.APPLIED,
            provider__in=("cryptobot", "ccpayment"),
            unit=USD_CENTS_UNIT,
        )
        .values("provider")
        .annotate(
            cnt=Count("pk"),
            cents=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
        )
        .order_by()
    }
    crypto_topup_rows = {
        row["provider"]: row
        for row in WalletTopUp.objects.filter(
            _range_q("settled_at", window),
            status=WalletTopUp.Status.CONFIRMED,
            credit_unit=USD_CENTS_UNIT,
            provider__in=("cryptobot", "ccpayment"),
        )
        .values("provider")
        .annotate(
            cnt=Count("pk"),
            cents=Coalesce(Sum("credit_amount"), _ZERO, output_field=_DEC_FIELD),
        )
        .order_by()
    }

    def _build_crypto_inflow(provider: str, label: str) -> tuple[dict, Decimal]:
        d = crypto_direct_rows.get(provider)
        w = crypto_topup_rows.get(provider)
        d_cnt = d["cnt"] if d else 0
        d_cents = d["cents"] if d else _ZERO
        w_cnt = w["cnt"] if w else 0
        w_cents = w["cents"] if w else _ZERO
        d_tmn = ((d_cents * fx_base) / Decimal(100)).quantize(Decimal("1"))
        w_tmn = ((w_cents * fx_base) / Decimal(100)).quantize(Decimal("1"))
        tot_cents = d_cents + w_cents
        return (
            {
                "provider": provider,
                "label": label,
                "direct_orders_count": d_cnt,
                "direct_toman": d_tmn,
                "topups_count": w_cnt,
                "topups_toman": w_tmn,
                "total_count": d_cnt + w_cnt,
                "total_toman": d_tmn + w_tmn,
                "native_total": (tot_cents / Decimal(100)).quantize(Decimal("0.01")),
                "native_unit": "USD",
            },
            tot_cents,
        )

    raw_cryptobot, cb_cents = _build_crypto_inflow("cryptobot", "کریپتوبات تلگرام (@CryptoBot)")
    raw_ccpayment, ccp_cents = _build_crypto_inflow("ccpayment", "درگاه کریپتوی CCPayment")
    total_external_usd_inflow_cents = cb_cents + ccp_cents

    online_toman_pool = raw_zibal["total_toman"] + raw_zarinpal["total_toman"] + raw_c2c["total_toman"]
    gateway_inflows = [
        GatewayInflowRow(**raw_zibal, toman_share_percent=_pct(raw_zibal["total_toman"], online_toman_pool)),
        GatewayInflowRow(**raw_zarinpal, toman_share_percent=_pct(raw_zarinpal["total_toman"], online_toman_pool)),
        GatewayInflowRow(**raw_c2c, toman_share_percent=_pct(raw_c2c["total_toman"], online_toman_pool)),
        GatewayInflowRow(**raw_stars, toman_share_percent=0),
        GatewayInflowRow(**raw_cryptobot, toman_share_percent=0),
        GatewayInflowRow(**raw_ccpayment, toman_share_percent=0),
    ]
    total_external_toman_inflow = online_toman_pool
    total_external_stars_inflow = int(raw_stars["native_total"])

    # 4. Wallet & Credit Ledger Summary
    all_confirmed_credit = CreditEntry.objects.filter(confirmed=True, unit=TOMAN_UNIT)
    wallet_liability = all_confirmed_credit.aggregate(
        total=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
    )["total"]

    cust_balance_sq = (
        CreditEntry.objects.filter(customer_id=OuterRef("pk"), confirmed=True, unit=TOMAN_UNIT)
        .order_by()
        .values("customer_id")
        .annotate(b=Sum("amount"))
        .values("b")
    )
    positive_wallets_count = (
        Customer.objects.annotate(bal=Coalesce(Subquery(cust_balance_sq), _ZERO, output_field=_DEC_FIELD))
        .filter(bal__gt=0)
        .count()
    )

    period_credits = all_confirmed_credit.filter(_range_q("created_at", window))
    credit_period_agg = period_credits.aggregate(
        gw_topups_toman=Coalesce(
            Sum("amount", filter=Q(kind=CreditEntry.Kind.TOPUP, wallet_topup__isnull=False)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        gw_topups_cnt=Count("pk", filter=Q(kind=CreditEntry.Kind.TOPUP, wallet_topup__isnull=False)),
        manual_topups_toman=Coalesce(
            Sum("amount", filter=Q(kind=CreditEntry.Kind.TOPUP, wallet_topup__isnull=True) | Q(kind=CreditEntry.Kind.MANUAL, amount__gt=0)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        manual_topups_cnt=Count(
            "pk",
            filter=Q(kind=CreditEntry.Kind.TOPUP, wallet_topup__isnull=True) | Q(kind=CreditEntry.Kind.MANUAL, amount__gt=0),
        ),
        manual_deductions_toman=Coalesce(
            Sum(-F("amount"), filter=Q(kind=CreditEntry.Kind.DEDUCTION) | Q(kind=CreditEntry.Kind.MANUAL, amount__lt=0)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        manual_deductions_cnt=Count(
            "pk",
            filter=Q(kind=CreditEntry.Kind.DEDUCTION) | Q(kind=CreditEntry.Kind.MANUAL, amount__lt=0),
        ),
        purchases_toman=Coalesce(
            Sum(-F("amount"), filter=Q(kind=CreditEntry.Kind.PURCHASE)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
        purchases_cnt=Count("pk", filter=Q(kind=CreditEntry.Kind.PURCHASE)),
        refunds_toman=Coalesce(
            Sum("amount", filter=Q(kind=CreditEntry.Kind.REFUND)),
            _ZERO,
            output_field=_DEC_FIELD,
        ),
    )

    # 5. Daily Revenue & Top-Up Trend (up to 30 most recent active days in window)
    daily_order_map = {
        row["day"]: row
        for row in confirmed_toman_orders.annotate(day=TruncDate("placed_at", tzinfo=tz))
        .values("day")
        .annotate(
            cnt=Count("pk"),
            sales=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
            disc=Coalesce(Sum("discount_amount"), _ZERO, output_field=_DEC_FIELD),
        )
        .order_by()
        if row["day"] is not None
    }
    daily_topup_map = {
        row["day"]: row["topups"]
        for row in WalletTopUp.objects.filter(
            _range_q("settled_at", window),
            status=WalletTopUp.Status.CONFIRMED,
            credit_unit=TOMAN_UNIT,
        )
        .annotate(day=TruncDate("settled_at", tzinfo=tz))
        .values("day")
        .annotate(topups=Coalesce(Sum("credit_amount"), _ZERO, output_field=_DEC_FIELD))
        .order_by()
        if row["day"] is not None
    }

    all_days = sorted(set(daily_order_map) | set(daily_topup_map), reverse=True)[:30]
    max_day_sales = max(
        ((daily_order_map.get(d, {}).get("sales", _ZERO) + daily_topup_map.get(d, _ZERO)) for d in all_days),
        default=_ZERO,
    )
    daily_rows = []
    for d in all_days:
        o_row = daily_order_map.get(d)
        sales_val = o_row["sales"] if o_row else _ZERO
        disc_val = o_row["disc"] if o_row else _ZERO
        cnt_val = o_row["cnt"] if o_row else 0
        topup_val = daily_topup_map.get(d, _ZERO)
        combined = sales_val + topup_val
        bar_pct = max(4, _pct(combined, max_day_sales)) if combined > 0 else 0
        daily_rows.append(
            DailyFinanceRow(
                day=d,
                day_label=formats.date_format(d, "DATE_FORMAT"),
                orders_count=cnt_val,
                sales_toman=sales_val,
                discount_toman=disc_val,
                wallet_topups_toman=topup_val,
                bar_percent=bar_pct,
            )
        )

    # 6. Top 10 Products/Plans & Top 10 Discount Codes (from historical Order snapshots)
    top_plans = [
        TopPlanRow(
            product_name=row["product_name"],
            plan_name=row["plan_name"],
            orders_count=row["cnt"],
            discount_toman=row["disc"],
            net_sales_toman=row["sales"],
        )
        for row in confirmed_toman_orders.values("product_name", "plan_name")
        .annotate(
            cnt=Count("pk"),
            disc=Coalesce(Sum("discount_amount"), _ZERO, output_field=_DEC_FIELD),
            sales=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
        )
        .order_by("-sales", "-cnt", "product_name")[:10]
    ]

    top_coupons = [
        TopCouponRow(
            code=row["discount_code_text"],
            orders_count=row["cnt"],
            discount_toman=row["disc"],
            net_sales_toman=row["sales"],
        )
        for row in confirmed_toman_orders.exclude(discount_code_text="")
        .values("discount_code_text")
        .annotate(
            cnt=Count("pk"),
            disc=Coalesce(Sum("discount_amount"), _ZERO, output_field=_DEC_FIELD),
            sales=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
        )
        .order_by("-disc", "-cnt", "discount_code_text")[:10]
    ]

    # 7. Operational & Financial Review Alerts
    review_receipts = [
        (row["settled_unit"], Decimal(int(row["total"])))
        for row in PaymentReceipt.objects.filter(
            _range_q("settled_at", window),
            outcome=PaymentReceipt.Outcome.REVIEW,
        )
        .values("settled_unit")
        .annotate(total=Coalesce(Sum("settled_amount"), Decimal(0)))
        .order_by("settled_unit")
    ]

    # USD Sales & USD Wallet Liability
    usd_orders_agg = orders_in_window.filter(status=Order.Status.CONFIRMED, unit=USD_CENTS_UNIT).aggregate(
        cnt=Count("pk"),
        billed_cents=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
    )
    wallet_liability_usd_cents = CreditEntry.objects.filter(confirmed=True, unit=USD_CENTS_UNIT).aggregate(
        total=Coalesce(Sum("amount"), _ZERO, output_field=_DEC_FIELD),
    )["total"]
    cust_usd_sq = (
        CreditEntry.objects.filter(customer_id=OuterRef("pk"), confirmed=True, unit=USD_CENTS_UNIT)
        .order_by()
        .values("customer_id")
        .annotate(b=Sum("amount"))
        .values("b")
    )
    positive_usd_wallets_count = (
        Customer.objects.annotate(ubal=Coalesce(Subquery(cust_usd_sq), _ZERO, output_field=_DEC_FIELD))
        .filter(ubal__gt=0)
        .count()
    )

    return FinancialDashboardReport(
        window=window,
        confirmed_orders_count=status_counts.get(Order.Status.CONFIRMED, 0),
        pending_orders_count=status_counts.get(Order.Status.PENDING, 0),
        expired_orders_count=status_counts.get(Order.Status.EXPIRED, 0),
        cancelled_orders_count=status_counts.get(Order.Status.CANCELLED, 0),
        free_orders_count=sales_agg["free_count"],
        discounted_orders_count=sales_agg["discounted_count"],
        gross_catalog_sales_toman=sales_agg["gross"],
        total_discount_toman=sales_agg["discount"],
        billed_order_sales_toman=billed_total,
        settled_sales_toman=settled_sales,
        refunded_sales_toman=refunded_sales,
        net_settled_sales_toman=net_settled_sales,
        total_external_toman_inflow=total_external_toman_inflow,
        total_external_stars_inflow=total_external_stars_inflow,
        gateway_inflows=gateway_inflows,
        sales_by_method=sales_by_method,
        wallet_liability_toman=wallet_liability,
        positive_wallet_customers_count=positive_wallets_count,
        period_gateway_topups_toman=credit_period_agg["gw_topups_toman"],
        period_gateway_topups_count=credit_period_agg["gw_topups_cnt"],
        period_manual_topups_toman=credit_period_agg["manual_topups_toman"],
        period_manual_topups_count=credit_period_agg["manual_topups_cnt"],
        period_manual_deductions_toman=credit_period_agg["manual_deductions_toman"],
        period_manual_deductions_count=credit_period_agg["manual_deductions_cnt"],
        period_wallet_purchases_toman=credit_period_agg["purchases_toman"],
        period_wallet_purchases_count=credit_period_agg["purchases_cnt"],
        period_wallet_refunds_toman=credit_period_agg["refunds_toman"],
        daily_rows=daily_rows,
        top_plans=top_plans,
        top_coupons=top_coupons,
        review_orders_count=financial_review_order_ids().count(),
        review_attempts_count=PaymentAttempt.objects.filter(status=PaymentAttempt.Status.REVIEW).count(),
        review_topups_count=WalletTopUp.objects.filter(status=WalletTopUp.Status.REVIEW).count(),
        delayed_deliveries_count=delayed_deliveries().count(),
        low_stock_plans_count=low_stock_plans().count(),
        review_receipt_totals=review_receipts,
        confirmed_usd_orders_count=usd_orders_agg["cnt"],
        billed_order_sales_usd_cents=usd_orders_agg["billed_cents"],
        total_external_usd_inflow_cents=total_external_usd_inflow_cents,
        wallet_liability_usd_cents=wallet_liability_usd_cents,
        positive_usd_wallet_customers_count=positive_usd_wallets_count,
    )


def _safe_csv_cell(value) -> str:
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def render_financial_report_csv(report: FinancialDashboardReport) -> str:
    """Export UTF-8-BOM CSV suitable for direct opening in Excel with Persian headers."""
    buf = StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)

    writer.writerow(["گزارش مالی فروشگاه دیجیتال", _safe_csv_cell(report.window.label)])
    writer.writerow([])

    writer.writerow(["شاخص‌های کلیدی فروش و مالی", "مقدار", "واحد"])
    writer.writerow(["تعداد سفارش‌های تأییدشده", report.confirmed_orders_count, "سفارش"])
    writer.writerow(["ارزش ناخالص سفارش‌ها (پیش از تخفیف)", report.gross_catalog_sales_toman, TOMAN_UNIT])
    writer.writerow(["مجموع تخفیف‌های اعمال‌شده", report.total_discount_toman, TOMAN_UNIT])
    writer.writerow(["فروش نهایی سفارش‌ها (پس از تخفیف)", report.billed_order_sales_toman, TOMAN_UNIT])
    writer.writerow(["مبالغ بازگشتی ثبت‌شده", report.refunded_sales_toman, TOMAN_UNIT])
    writer.writerow(["تسویهٔ خالص سفارش‌ها", report.net_settled_sales_toman, TOMAN_UNIT])
    writer.writerow(["ورودی نقدی کل درگاه‌های تومانی (سفارش + شارژ کیف‌پول)", report.total_external_toman_inflow, TOMAN_UNIT])
    writer.writerow(["ورودی کل استارز تلگرام (سفارش + شارژ کیف‌پول)", report.total_external_stars_inflow, "XTR"])
    writer.writerow(["فروش دلاری سفارش‌ها (کریپتو و کیف‌پول دلاری)", cents_to_api_usd_str(report.billed_order_sales_usd_cents), "USD"])
    writer.writerow(["ورودی کل کریپتو (CryptoBot + CCPayment)", cents_to_api_usd_str(report.total_external_usd_inflow_cents), "USD"])
    writer.writerow(["ماندهٔ کل اعتبار کیف‌پول تومانی مشتریان (تعهد جاری)", report.wallet_liability_toman, TOMAN_UNIT])
    writer.writerow(["ماندهٔ کل اعتبار کیف‌پول دلاری مشتریان (تعهد جاری)", cents_to_api_usd_str(report.wallet_liability_usd_cents), "USD"])
    writer.writerow([])

    writer.writerow([
        "تفکیک ورودی واقعی درگاه‌ها",
        "تعداد سفارش مستقیم",
        "فروش مستقیم (تومان)",
        "تعداد شارژ کیف‌پول",
        "شارژ کیف‌پول (تومان)",
        "مجموع تومانی",
        "مجموع در واحد درگاه",
        "واحد درگاه",
    ])
    for gw in report.gateway_inflows:
        writer.writerow([
            _safe_csv_cell(gw.label),
            gw.direct_orders_count,
            gw.direct_toman,
            gw.topups_count,
            gw.topups_toman,
            gw.total_toman,
            gw.native_total,
            gw.native_unit,
        ])
    writer.writerow([])

    writer.writerow(["روند روزانه", "تعداد سفارش قطعی", "فروش سفارش‌ها (تومان)", "تخفیف روز (تومان)", "شارژ درگاهی کیف‌پول (تومان)"])
    for d in report.daily_rows:
        writer.writerow([d.day.isoformat(), d.orders_count, d.sales_toman, d.discount_toman, d.wallet_topups_toman])
    writer.writerow([])

    writer.writerow(["پرفروش‌ترین محصولات و پلن‌ها", "پلن", "تعداد فروش", "جمع تخفیف (تومان)", "فروش نهایی (تومان)"])
    for p in report.top_plans:
        writer.writerow([
            _safe_csv_cell(p.product_name),
            _safe_csv_cell(p.plan_name),
            p.orders_count,
            p.discount_toman,
            p.net_sales_toman,
        ])

    return buf.getvalue()
