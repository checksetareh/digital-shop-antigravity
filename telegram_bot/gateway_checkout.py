"""Unified Telegram checkout UI for Toman web gateways (random Zibal/Zarinpal) and Stars (XTR)."""

from decimal import Decimal
from dataclasses import dataclass, replace
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.signing import b62_decode, b62_encode
from django.db import connections
from django.utils import timezone

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from orders.crypto_gateways import (
    CRYPTO_PROVIDERS,
    adapter_for_crypto_attempt,
    is_ccpayment_ready,
    is_cryptobot_ready,
    start_crypto_order_checkout,
)
from orders.discounts import DiscountQuote, preview_discount_for_plan
from orders.card_to_card import has_eligible_card_to_card_card
from orders.exchange_rates import format_money_amount, format_usd_cents
from orders.gateways import (
    adapter_for_web_attempt,
    compute_plan_stars_price,
    confirm_stars_successful_payment,
    get_gateway_runtime_config,
    has_active_toman_gateway,
    start_stars_checkout,
    start_toman_gateway_checkout,
    validate_stars_pre_checkout,
)
from orders.models import Order, PaymentAttempt, WalletTopUp
from orders.phone_verification import PhoneVerificationRequired
from orders.security_guards import ActiveReservationsCapReached
from orders.services import get_or_update_customer
from orders.vip import AutomaticVipQuote
from orders.wallet_topups import (
    confirm_stars_wallet_topup,
    has_applied_topup_credit,
    validate_stars_topup_pre_checkout,
)
from . import customer_input_checkout, discount_checkout, quantity_checkout, terms_checkout
from .catalog import (
    ACCOUNT,
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    PURCHASES,
    _button,
    _message,
    _number,
    _shorten,
    _text_length,
    render_zibal_notice,
)


PREFIX = "catalog:g:"
TOMAN_PREFIX = PREFIX + "t:"
STARS_PREFIX = PREFIX + "s:"
C2C_ORDER_PREFIX = PREFIX + "c2c:"
CRYPTOBOT_PREFIX = PREFIX + "cb:"
CCPAYMENT_PREFIX = PREFIX + "ccp:"
CHECK_PREFIX = PREFIX + "c:"
PRIVATE_NOTICE = "پرداخت سفارش فقط در گفت‌وگوی خصوصی خودتان با ربات امکان‌پذیر است."
STALE_NOTICE = "این دکمهٔ پرداخت منقضی شده است. پلن مورد نظر را دوباره از ویترین باز کنید."
BACK_TTL = 3600
_PLAN_PRICE_RE = re.compile(r"([0-9A-Za-z]{1,11})\.([0-9A-Za-z]{1,11})")
_MAX_TOMAN = 10**12


@dataclass(frozen=True, slots=True)
class StarsInvoiceEnvelope:
    menu: CatalogMenu
    title: str
    description: str
    payload: str
    stars_amount: int
    price_label: str


def _back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-gateway:back:{bot_id}:{telegram_id}:{message_id}"


def _parse_plan_and_price(data: str, prefix: str) -> tuple[int, int] | None:
    if not data.startswith(prefix):
        return None
    match = _PLAN_PRICE_RE.fullmatch(data[len(prefix):])
    if not match:
        return None
    plan_id = b62_decode(match[1])
    price = b62_decode(match[2])
    if 0 < plan_id <= MAX_OBJECT_ID and 0 <= price <= _MAX_TOMAN:
        return plan_id, price
    return None


def _parse_order_id(data: str) -> int | None:
    if not data.startswith(CHECK_PREFIX):
        return None
    raw = data[len(CHECK_PREFIX):]
    if not raw or len(raw) > 11 or not raw.isalnum():
        return None
    order_id = b62_decode(raw)
    return order_id if 0 < order_id <= MAX_OBJECT_ID else None


def attach_gateway_options(
    menu: CatalogMenu,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    summary_callback: str,
    quantity: int = 1,
    discount_quote: DiscountQuote | None = None,
    vip_quote: AutomaticVipQuote | None = None,
) -> CatalogMenu:
    """Add unified Toman payment button and/or Telegram Stars button to an in-stock paid summary."""
    selection = menu.selection
    if selection is None or not selection.is_purchasable:
        return menu
    if selection.quoted_price is not None and selection.price != selection.quoted_price:
        return menu

    qty = max(1, int(quantity))
    gross_price = selection.price * qty
    resolved_vip = (
        discount_checkout.get_vip_quote_for_telegram_user(user.id, gross_price)
        if vip_quote is None
        else vip_quote
    )
    effective_price = discount_quote.final_price if discount_quote is not None else resolved_vip.price_after_vip
    if effective_price <= 0:
        return menu

    cfg = get_gateway_runtime_config()
    gateway_rows: list[list[InlineKeyboardButton]] = []
    packed = f"{b62_encode(selection.plan_id)}.{b62_encode(int(selection.price))}"

    if selection.usd_price_cents is not None and selection.usd_price_cents > 0:
        gross_usd = Decimal(selection.usd_price_cents * qty)
        vip_usd = discount_checkout.get_vip_quote_for_telegram_user(user.id, gross_usd)
        effective_usd_cents = int(vip_usd.price_after_vip)
        if discount_quote is not None:
            try:
                customer_obj = get_or_update_customer(
                    telegram_id=user.id, display_name=user.full_name, username=user.username,
                )
                usd_disc = preview_discount_for_plan(
                    raw_code=discount_quote.code,
                    customer=customer_obj,
                    plan_id=selection.plan_id,
                    quantity=qty,
                    currency_unit=USD_CENTS_UNIT,
                )
                effective_usd_cents = int(usd_disc.final_price)
            except ValidationError:
                pass
        if effective_usd_cents > 0:
            packed_usd = f"{b62_encode(selection.plan_id)}.{b62_encode(int(selection.usd_price_cents))}"
            usd_lbl = format_usd_cents(effective_usd_cents, include_persian_unit=False)
            if cfg.cryptobot_enabled and is_cryptobot_ready(cfg):
                gateway_rows.append([
                    InlineKeyboardButton(
                        text=f"💎 پرداخت کریپتو — CryptoBot ({usd_lbl})",
                        callback_data=f"{CRYPTOBOT_PREFIX}{packed_usd}",
                    )
                ])
            if cfg.ccpayment_enabled and is_ccpayment_ready(cfg):
                gateway_rows.append([
                    InlineKeyboardButton(
                        text=f"🪙 پرداخت کریپتو — CCPayment ({usd_lbl})",
                        callback_data=f"{CCPAYMENT_PREFIX}{packed_usd}",
                    )
                ])

    if has_active_toman_gateway(cfg):
        toman_label = f"💳 پرداخت آنلاین تومانی ({_number(effective_price)} {TOMAN_UNIT})"
        gateway_rows.append([InlineKeyboardButton(text=toman_label, callback_data=f"{TOMAN_PREFIX}{packed}")])

    stars_amount = compute_plan_stars_price(
        plan_stars_price=selection.stars_price,
        base_toman_price=gross_price,
        final_toman_price=effective_price,
        quantity=qty,
        cfg=cfg,
    )
    if stars_amount is not None:
        stars_label = f"⭐ پرداخت با استارز ({_number(stars_amount)} ⭐)"
        gateway_rows.append([InlineKeyboardButton(text=stars_label, callback_data=f"{STARS_PREFIX}{packed}")])

    if has_eligible_card_to_card_card(effective_price, cfg=cfg):
        c2c_label = f"💳 پرداخت کارت‌به‌کارت ({_number(effective_price)} {TOMAN_UNIT})"
        gateway_rows.append([InlineKeyboardButton(text=c2c_label, callback_data=f"{C2C_ORDER_PREFIX}{packed}")])

    if not gateway_rows:
        return menu

    cache.set(_back_key(bot_id, user.id, message_id), summary_callback, BACK_TTL)
    rows = [*gateway_rows, *menu.markup.inline_keyboard]
    return replace(menu, markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _render_reservation_cap_notice(exc: ActiveReservationsCapReached, back_callback: str) -> CatalogMenu:
    from . import admin_security

    title = "⏳ سقف سفارش‌های باز هم‌زمان تکمیل است"
    rows = [
        [
            InlineKeyboardButton(
                text="⏳ مشاهده و لغو سفارش‌های ناتمام قبلی من",
                callback_data=admin_security.BUYER_VIEW_OPEN_RES,
            )
        ],
        [_button("↩️ بازگشت", back_callback or HOME), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, " ".join(exc.messages)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_toman_invoice_menu(order: Order, attempt: PaymentAttempt, url: str, back_callback: str) -> CatalogMenu:
    title = "💳 پرداخت آنلاین سفارش"
    details = [
        f"شمارهٔ سفارش · {order.number}",
        f"محصول · {' '.join(order.product_name.split())}",
        f"پلن · {' '.join(order.plan_name.split())} ({_number(order.duration_days)} روز)",
    ]
    if order.quantity > 1:
        details.append(f"تعداد · {_number(order.quantity)} عدد (تحویل یک‌جا در فایل txt)")
    if order.customer_input:
        details.append(f"مشخصات اکانت شما · {order.customer_input}")
    if order.discount_amount:
        if order.vip_discount_amount > 0 and order.discount_code_text:
            coupon_amt = order.discount_amount - order.vip_discount_amount
            details.append(
                f"تخفیف کل · −{_number(order.discount_amount)} {order.unit} "
                f"(VIP {_number(order.vip_discount_percent_snapshot)}٪ + کد {order.discount_code_text}: −{_number(coupon_amt)})"
            )
        elif order.vip_discount_amount > 0:
            details.append(
                f"تخفیف خودکار حساب · {_number(order.vip_discount_percent_snapshot)}٪ (−{_number(order.vip_discount_amount)} {order.unit})"
            )
        elif order.discount_code_text:
            details.append(f"کد تخفیف · {order.discount_code_text} (−{_number(order.discount_amount)} {order.unit})")
        else:
            details.append(f"تخفیف · {_number(order.discount_amount)} {order.unit}")
    details.append(f"مبلغ قابل پرداخت · {_number(order.amount)} {order.unit}")

    check_cb = f"{CHECK_PREFIX}{b62_encode(order.pk)}"
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    if url:
        guide = "برای تکمیل خرید وارد درگاه بانکی شوید. پس از پرداخت موفق، محتوای سفارش خودکار در همین گفت‌وگو ارسال می‌شود."
        rows = [
            [InlineKeyboardButton(text=f"💳 ورود به درگاه پرداخت ({_number(order.amount)} {order.unit})", url=url)],
            [_button("🔄 بررسی وضعیت سفارش", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    else:
        guide = "وضعیت این درخواست پرداخت در حال بررسی است. کمی بعد وضعیت سفارش را بررسی کنید."
        rows = [
            [_button("🔄 بررسی وضعیت سفارش", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    text = _message(title, "\n".join(details), guide)
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_crypto_invoice_menu(order: Order, attempt: PaymentAttempt, url: str, back_callback: str) -> CatalogMenu:
    prov_title = "CryptoBot (@CryptoBot)" if attempt.provider == "cryptobot" else "CCPayment"
    title = f"💎 پرداخت کریپتویی سفارش ({prov_title})"
    details = [
        f"شمارهٔ سفارش · {order.number}",
        f"محصول · {' '.join(order.product_name.split())}",
        f"پلن · {' '.join(order.plan_name.split())} ({_number(order.duration_days)} روز)",
    ]
    if order.quantity > 1:
        details.append(f"تعداد · {_number(order.quantity)} عدد (تحویل یک‌جا در فایل txt)")
    if order.customer_input:
        details.append(f"مشخصات اکانت شما · {order.customer_input}")
    if order.discount_amount:
        details.append(
            f"تخفیف اعمال‌شده · −{format_money_amount(order.discount_amount, order.unit)}"
            + (f" ({order.discount_code_text})" if order.discount_code_text else "")
        )
    details.append(f"مبلغ دلاری قابل پرداخت · {format_money_amount(order.amount, order.unit)}")

    check_cb = f"{CHECK_PREFIX}{b62_encode(order.pk)}"
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    usd_short = format_usd_cents(order.amount, include_persian_unit=False)
    if url:
        btn_icon = "💎" if attempt.provider == "cryptobot" else "🪙"
        guide = (
            "روی دکمهٔ پرداخت کریپتو بزنید و ارز دیجیتال دلخواه (USDT, TON, TRX, BTC و...) را پرداخت کنید. "
            "بلافاصله پس از تأیید تراکنش، سفارش در همین گفت‌وگو تحویل می‌شود."
        )
        rows = [
            [InlineKeyboardButton(text=f"{btn_icon} پرداخت با {prov_title} ({usd_short})", url=url)],
            [_button("🔄 بررسی وضعیت سفارش", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    else:
        guide = "وضعیت این فاکتور کریپتو در حال بررسی است. کمی بعد وضعیت سفارش را بررسی کنید."
        rows = [
            [_button("🔄 بررسی وضعیت سفارش", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    return CatalogMenu(_message(title, "\n".join(details), guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def prepare_crypto_checkout_sync(
    data: str,
    *,
    provider: str,
    user: User,
    bot_id: int,
    message_id: int,
) -> CatalogMenu:
    """Reserve order in USD cents and issue a CCPayment or CryptoBot hosted invoice."""
    try:
        prefix = CRYPTOBOT_PREFIX if provider == "cryptobot" else CCPAYMENT_PREFIX
        parsed = _parse_plan_and_price(data, prefix)
        if parsed is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        plan_id, quoted_usd_cents = parsed
        saved_back = cache.get(_back_key(bot_id, user.id, message_id))
        back_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        qty = quantity_checkout.peek_selected_quantity(bot_id, user.id, message_id, plan_id)

        quote, expiry_notice = discount_checkout.get_active_discount_quote(
            bot_id=bot_id, user=user, message_id=message_id, plan_id=plan_id, quantity=qty,
        )
        if expiry_notice:
            return render_zibal_notice(expiry_notice, back_cb)

        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        applied_code = quote.code if quote is not None else None
        saved_cust_input = customer_input_checkout.get_saved_customer_input(bot_id, user.id, plan_id)
        terms_ok = terms_checkout.has_accepted_terms_for_plan(bot_id, user.id, plan_id)
        order, attempt, url = start_crypto_order_checkout(
            customer=customer,
            plan_id=plan_id,
            provider=provider,
            quoted_usd_cents=quoted_usd_cents,
            quantity=qty,
            discount_code=applied_code,
            customer_input=saved_cust_input,
            terms_accepted=terms_ok,
        )
        discount_checkout.clear_active_coupon(bot_id, user.id, message_id)
        quantity_checkout.clear_selected_quantity(bot_id, user.id, message_id)
        customer_input_checkout.clear_saved_customer_input(bot_id, user.id, plan_id)
        terms_checkout.clear_accepted_terms_for_plan(bot_id, user.id, plan_id)
        return _render_crypto_invoice_menu(order, attempt, url, back_cb)
    except PhoneVerificationRequired as exc:
        from . import phone_verification_bot

        return phone_verification_bot.build_phone_verification_prompt_envelope(
            bot_id=bot_id,
            chat_id=user.id,
            target_message_id=message_id,
            resume_callback=locals().get("back_cb", HOME),
            reason_text=" ".join(exc.messages),
        )
    except ActiveReservationsCapReached as exc:
        return _render_reservation_cap_notice(exc, locals().get("back_cb", HOME))
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), HOME)
    except ImproperlyConfigured:
        return render_zibal_notice("تنظیمات کلید API درگاه کریپتو کامل نیست.", HOME)
    finally:
        connections.close_all()


def prepare_toman_checkout_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> CatalogMenu:
    """Execute Toman reservation + random Zibal/Zarinpal gateway link creation outside the catalog pool."""
    try:
        parsed = _parse_plan_and_price(data, TOMAN_PREFIX)
        if parsed is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        plan_id, quoted_price = parsed
        saved_back = cache.get(_back_key(bot_id, user.id, message_id))
        back_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        qty = quantity_checkout.peek_selected_quantity(bot_id, user.id, message_id, plan_id)

        quote, expiry_notice = discount_checkout.get_active_discount_quote(
            bot_id=bot_id, user=user, message_id=message_id, plan_id=plan_id, quantity=qty,
        )
        if expiry_notice:
            return render_zibal_notice(expiry_notice, back_cb)

        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        applied_code = quote.code if quote is not None else None
        saved_cust_input = customer_input_checkout.get_saved_customer_input(bot_id, user.id, plan_id)
        terms_ok = terms_checkout.has_accepted_terms_for_plan(bot_id, user.id, plan_id)
        order, attempt, url = start_toman_gateway_checkout(
            customer=customer,
            plan_id=plan_id,
            quoted_price=quoted_price,
            quantity=qty,
            discount_code=applied_code,
            customer_input=saved_cust_input,
            terms_accepted=terms_ok,
        )
        discount_checkout.clear_active_coupon(bot_id, user.id, message_id)
        quantity_checkout.clear_selected_quantity(bot_id, user.id, message_id)
        customer_input_checkout.clear_saved_customer_input(bot_id, user.id, plan_id)
        terms_checkout.clear_accepted_terms_for_plan(bot_id, user.id, plan_id)
        return _render_toman_invoice_menu(order, attempt, url, back_cb)
    except PhoneVerificationRequired as exc:
        from . import phone_verification_bot

        return phone_verification_bot.build_phone_verification_prompt_envelope(
            bot_id=bot_id,
            chat_id=user.id,
            target_message_id=message_id,
            resume_callback=locals().get("back_cb", HOME),
            reason_text=" ".join(exc.messages),
        )
    except ActiveReservationsCapReached as exc:
        return _render_reservation_cap_notice(exc, locals().get("back_cb", HOME))
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), HOME)
    except ImproperlyConfigured:
        return render_zibal_notice("تنظیمات فنی درگاه پرداخت کامل نیست.", HOME)
    finally:
        connections.close_all()


def prepare_stars_checkout_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> StarsInvoiceEnvelope | CatalogMenu:
    try:
        parsed = _parse_plan_and_price(data, STARS_PREFIX)
        if parsed is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        plan_id, quoted_price = parsed
        saved_back = cache.get(_back_key(bot_id, user.id, message_id))
        back_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        qty = quantity_checkout.peek_selected_quantity(bot_id, user.id, message_id, plan_id)

        quote, expiry_notice = discount_checkout.get_active_discount_quote(
            bot_id=bot_id, user=user, message_id=message_id, plan_id=plan_id, quantity=qty,
        )
        if expiry_notice:
            return render_zibal_notice(expiry_notice, back_cb)

        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        applied_code = quote.code if quote is not None else None
        saved_cust_input = customer_input_checkout.get_saved_customer_input(bot_id, user.id, plan_id)
        terms_ok = terms_checkout.has_accepted_terms_for_plan(bot_id, user.id, plan_id)
        order, attempt, payload = start_stars_checkout(
            bot_id=bot_id,
            customer=customer,
            plan_id=plan_id,
            quoted_price=quoted_price,
            quantity=qty,
            discount_code=applied_code,
            customer_input=saved_cust_input,
            terms_accepted=terms_ok,
        )
        discount_checkout.clear_active_coupon(bot_id, user.id, message_id)
        quantity_checkout.clear_selected_quantity(bot_id, user.id, message_id)
        customer_input_checkout.clear_saved_customer_input(bot_id, user.id, plan_id)
        terms_checkout.clear_accepted_terms_for_plan(bot_id, user.id, plan_id)

        stars_amount = int(attempt.expected_amount)
        title = "⭐ صورتحساب Telegram Stars ارسال شد"
        qty_line = f"تعداد · {_number(order.quantity)} عدد\n" if order.quantity > 1 else ""
        details = (
            f"شمارهٔ سفارش · {order.number}\n"
            f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}\n"
            f"{qty_line}"
            f"مبلغ استارز · {_number(stars_amount)} ⭐"
        )
        guide = "صورتحساب پرداخت استارز در پیام پایین ارسال شد. روی دکمهٔ پرداخت استارز بزنید تا سفارش بلافاصله تحویل شود."
        check_cb = f"{CHECK_PREFIX}{b62_encode(order.pk)}"
        rows = [
            [_button("🔄 بررسی وضعیت سفارش", check_cb)],
            [_button("↩️ بازگشت", back_cb), _button(HOME_LABEL, HOME)],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        menu = CatalogMenu(_message(title, details, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])
        inv_title = _shorten(" ".join(order.product_name.split()), 32)
        inv_desc = _shorten(
            f"{' '.join(order.plan_name.split())} ({_number(order.duration_days)} روز) · سفارش {order.number}",
            255,
        )
        price_label = _shorten(" ".join(order.plan_name.split()), 48)
        return StarsInvoiceEnvelope(
            menu=menu,
            title=inv_title,
            description=inv_desc,
            payload=payload,
            stars_amount=stars_amount,
            price_label=price_label,
        )
    except PhoneVerificationRequired as exc:
        from . import phone_verification_bot

        return phone_verification_bot.build_phone_verification_prompt_envelope(
            bot_id=bot_id,
            chat_id=user.id,
            target_message_id=message_id,
            resume_callback=locals().get("back_cb", HOME),
            reason_text=" ".join(exc.messages),
        )
    except ActiveReservationsCapReached as exc:
        return _render_reservation_cap_notice(exc, locals().get("back_cb", HOME))
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), HOME)
    finally:
        connections.close_all()


def check_gateway_order_status_sync(data: str, *, user: User, bot_id: int, message_id: int) -> CatalogMenu:
    try:
        order_id = _parse_order_id(data)
        if order_id is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        order = (
            Order.objects.select_related("customer")
            .filter(pk=order_id, customer__telegram_id=user.id)
            .first()
        )
        if order is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        if order.status == Order.Status.PENDING:
            from orders.auto_reconcile import auto_reconcile_order_if_needed

            reconciled = auto_reconcile_order_if_needed(order.pk)
            if reconciled is not None:
                order = reconciled
        saved_back = cache.get(_back_key(bot_id, user.id, message_id))
        back_cb = saved_back if isinstance(saved_back, str) and saved_back else HOME

        if order.status == Order.Status.CONFIRMED:
            title = "✅ پرداخت سفارش تأیید شده است"
            body = (
                f"شمارهٔ سفارش · {order.number}\n"
                f"محصول · {' '.join(order.product_name.split())} — {' '.join(order.plan_name.split())}"
            )
            rows = [
                [_button("🧾 جزئیات این خرید", f"{PURCHASES}:detail:{order.pk}:1")],
                [_button(HOME_LABEL, HOME)],
            ]
            bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
            return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

        crypto_attempt = (
            order.payment_attempts.select_related("order")
            .filter(provider__in=CRYPTO_PROVIDERS)
            .order_by("-pk")
            .first()
        )
        if (
            crypto_attempt is not None
            and crypto_attempt.status == PaymentAttempt.Status.PENDING
            and order.status == Order.Status.PENDING
            and order.reserved_until
            and order.reserved_until > timezone.now()
        ):
            url = crypto_attempt.checkout_url or (adapter_for_crypto_attempt(crypto_attempt).checkout_url(crypto_attempt) or "")
            if url:
                return _render_crypto_invoice_menu(order, crypto_attempt, url, back_cb)

        web_attempt = (
            order.payment_attempts.select_related("order")
            .filter(channel=PaymentAttempt.Channel.WEB, provider__in=("zibal", "zarinpal"))
            .order_by("-pk")
            .first()
        )
        if (
            web_attempt is not None
            and web_attempt.status == PaymentAttempt.Status.PENDING
            and order.status == Order.Status.PENDING
            and order.reserved_until
            and order.reserved_until > timezone.now()
        ):
            url = adapter_for_web_attempt(web_attempt).checkout_url(web_attempt) or ""
            if url:
                return _render_toman_invoice_menu(order, web_attempt, url, back_cb)

        expired = order.status == Order.Status.EXPIRED or (
            order.status == Order.Status.PENDING and order.reserved_until and order.reserved_until <= timezone.now()
        )
        if order.payment_unknown and expired:
            state = "در حال بررسی مالی · مهلت رزرو به پایان رسیده است."
        elif expired:
            state = "مهلت رزرو این سفارش به پایان رسیده است."
        elif order.status == Order.Status.CANCELLED:
            state = "این سفارش لغو شده است."
        else:
            state = "در انتظار تکمیل پرداخت"
        return render_zibal_notice(f"شمارهٔ سفارش · {order.number}\nوضعیت · {state}", back_cb)
    finally:
        connections.close_all()


@dataclass(frozen=True, slots=True)
class StarsPaymentNotification:
    text: str
    markup: InlineKeyboardMarkup | None = None


def run_stars_pre_checkout_sync(
    *,
    bot_id: int,
    telegram_user_id: int,
    invoice_payload: str,
    currency: str,
    total_amount: int,
) -> tuple[bool, str]:
    try:
        if invoice_payload.startswith("w."):
            return validate_stars_topup_pre_checkout(
                bot_id=bot_id,
                telegram_user_id=telegram_user_id,
                invoice_payload=invoice_payload,
                currency=currency,
                total_amount=total_amount,
            )
        return validate_stars_pre_checkout(
            bot_id=bot_id,
            telegram_user_id=telegram_user_id,
            invoice_payload=invoice_payload,
            currency=currency,
            total_amount=total_amount,
        )
    finally:
        connections.close_all()


def run_stars_successful_payment_sync(
    *,
    bot_id: int,
    telegram_user_id: int,
    invoice_payload: str,
    currency: str,
    total_amount: int,
    telegram_payment_charge_id: str,
    provider_payment_charge_id: str,
) -> StarsPaymentNotification:
    """Settle either a product order Stars invoice or a wallet top-up Stars invoice."""
    try:
        if invoice_payload.startswith("w."):
            topup, new_balance = confirm_stars_wallet_topup(
                bot_id=bot_id,
                telegram_user_id=telegram_user_id,
                invoice_payload=invoice_payload,
                currency=currency,
                total_amount=total_amount,
                telegram_payment_charge_id=telegram_payment_charge_id,
                provider_payment_charge_id=provider_payment_charge_id,
            )
            if topup is not None and has_applied_topup_credit(topup) and new_balance is not None:
                text = (
                    f"✅ کیف‌پول شما با موفقیت شارژ شد!\n"
                    f"شمارهٔ تراکنش · {topup.number}\n"
                    f"مبلغ افزوده‌شده · {_number(topup.credit_amount)} {topup.credit_unit}\n"
                    f"👛 اعتبار فعلی کیف‌پول · {_number(new_balance)} {TOMAN_UNIT}"
                )
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[[_button("👤 حساب من", ACCOUNT), _button(HOME_LABEL, HOME)]]
                )
                return StarsPaymentNotification(text=text, markup=markup)
            return StarsPaymentNotification(text="پرداخت شارژ کیف‌پول دریافت شد و در حال بررسی است.")

        attempt = confirm_stars_successful_payment(
            bot_id=bot_id,
            telegram_user_id=telegram_user_id,
            invoice_payload=invoice_payload,
            currency=currency,
            total_amount=total_amount,
            telegram_payment_charge_id=telegram_payment_charge_id,
            provider_payment_charge_id=provider_payment_charge_id,
        )
        if attempt is not None:
            attempt.order.refresh_from_db()
            if attempt.order.status == Order.Status.CONFIRMED:
                follow_up = (
                    "👨‍💻 سفارش شما ثبت شد و توسط اپراتور انجام و نتیجه در همین گفت‌وگو برایتان ارسال خواهد شد."
                    if attempt.order.is_manual_fulfillment
                    else "📦 سفارش شما در صف تحویل ثبت شد و محتوای آن در همین گفت‌وگو ارسال می‌شود."
                )
                text = (
                    f"✅ پرداخت استارز با موفقیت تأیید شد!\n"
                    f"شمارهٔ سفارش · {attempt.order.number}\n\n"
                    f"{follow_up}"
                )
                return StarsPaymentNotification(text=text)
        return StarsPaymentNotification(text="پرداخت شما دریافت شد و در حال بررسی است.")
    finally:
        connections.close_all()


def stars_labeled_prices(envelope: StarsInvoiceEnvelope) -> list[LabeledPrice]:
    return [LabeledPrice(label=envelope.price_label, amount=envelope.stars_amount)]
